"""Vercel entrypoint: FastAPI app = Telegram webhook bot + Mini App API.

Vercel's Python runtime loads the module-level ``app`` (FastAPI/ASGI):

- ``POST /api/telegram`` — Telegram updates fed to the python-telegram-bot
  Application from bot.py (personal chat panels, /jewish, notifications).
- ``GET /`` — the Mini App page (web/index.html). Opened from the panel
  button or the chat Menu Button; per-user screens, no shared flipping.
- ``GET /api/state``, ``POST /api/join|expense|settle|debt|link|currency|leave``
  (also unified ``POST /api/action``) — Mini App API. Auth is Telegram signed
  initData sent as ``Authorization: Bearer <initData>`` (the
  ``X-Telegram-Init-Data`` header is accepted too). Business logic lives in
  ``api_actions.py`` so the legacy stdlib server can reuse it too.
- ``GET /api/history|receipt|export|statement`` — reading, CSV and reports.
- ``GET /api/cron`` — housekeeping (purge old trash, recurring reminders,
  weekly digest). Optional ``CRON_SECRET``; Vercel Cron calls it daily via
  vercel.json. Housekeeping also piggybacks on webhook updates (throttled)
  and on PTB's job_queue in polling mode.
- Expense/settlement actions via the Mini App post a short notification
  message into the group chat.

Env: BOT_TOKEN (or TELEGRAM_BOT_TOKEN), DATABASE_URL (Neon, pooled),
optional TELEGRAM_WEBHOOK_SECRET / WEBHOOK_SECRET, CRON_SECRET,
WEBAPP_DEV_USER_ID (local debug), MAX_MEMBERS.
"""

from __future__ import annotations

import asyncio
import hmac
import io
import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)

import bot as botmod
import config
import extras
import statement as statement_mod
from api_actions import do_action
from api_views import entry_dict as _entry_dict, state_payload as _state_payload
from bot import build_application, get_token, load_env, make_store, post_init, set_webapp_base
from constants import (
    ACTION_ROUTES,
    API_RATES_UNAVAILABLE,
    APP_NAME,
    CONTENT_TYPE_CSV,
    CONTENT_TYPE_TEXT,
    DEFAULT_HISTORY_LIMIT,
    HISTORY_CSV_FILENAME,
    KINDS,
    MAX_HISTORY_PAGE_LIMIT,
    MAX_REQUEST_BODY_BYTES,
    MAX_SEARCH_LENGTH,
    MAX_STATEMENT_MESSAGE_LENGTH,
    STATEMENT_ALL_SLUG,
    STATEMENT_CSV_FILENAME,
    STATEMENT_FILENAME_PREFIX,
    STATEMENT_TXT_FILENAME,
)
from errors import ApiError
from money import CURRENCIES, RatesUnavailable
from rates import get_rates
from services import member_name_map
from store import BankFullError, Store  # noqa: F401  (BankFullError kept for callers)
from validation import parse_int
from web_auth import decode_start_param, validate_init_data

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("jewish-web")

_ptb_app = None
_store: Store | None = None
_init_lock: asyncio.Lock | None = None
_public_base = ""
_menu_button_set = False
_warned_missing_webhook_secret = False
_warned_missing_cron_secret = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "web", "index.html")


def _load_local_env():
    load_env(os.path.join(BASE_DIR, ".env"))


def _get_store() -> Store:
    global _store
    if _store is None:
        _load_local_env()
        _store = make_store()
    return _store


async def _ensure_initialized():
    global _ptb_app, _init_lock
    if _ptb_app is not None:
        return _ptb_app
    if _init_lock is None:
        _init_lock = asyncio.Lock()
    async with _init_lock:
        if _ptb_app is not None:
            return _ptb_app
        _load_local_env()
        if not get_token():
            raise RuntimeError("BOT_TOKEN/TELEGRAM_BOT_TOKEN is not set")
        set_webapp_base(_public_base)
        ptb_app = build_application(_get_store())
        await ptb_app.initialize()
        try:
            await post_init(ptb_app)
        except Exception:
            log.exception("post_init (set_my_commands) failed; continuing")
        _ptb_app = ptb_app
        log.info("application initialized (db=%s)",
                 "postgres" if os.environ.get("DATABASE_URL") else "sqlite")
        return _ptb_app


def _capture_public_base(request: Request) -> str:
    global _public_base
    configured = config.webapp_base_url()
    if configured:
        _public_base = configured
        set_webapp_base(_public_base)
        return _public_base
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).strip()
    if host:
        proto = (request.headers.get("x-forwarded-proto") or "https").strip() or "https"
        _public_base = f"{proto}://{host}"
        set_webapp_base(_public_base)
    return _public_base


# --------------------------------------------------------------------- auth
def _auth(request: Request):
    """Telegram user + init chat from signed initData.

    Mini App sends it as ``Authorization: Bearer <initData>``; the legacy
    ``X-Telegram-Init-Data`` header is accepted as well.
    """
    _load_local_env()
    init_data = request.headers.get("x-telegram-init-data", "") or ""
    authorization = request.headers.get("authorization", "") or ""
    if authorization.lower().startswith("bearer "):
        init_data = authorization[7:].strip() or init_data
    token = get_token()
    if init_data and token:
        parsed = validate_init_data(init_data, token)
        if not parsed:
            raise ApiError(401, "Неподписанный запрос Telegram")
        return parsed["user"], parsed.get("chat"), parsed.get("start_param") or ""
    if config.dev_auth_allowed():
        dev_user_id = os.environ.get("WEBAPP_DEV_USER_ID", "").strip()
        dev_header = (request.headers.get("x-dev-user-id", "") or "").strip()
        if (dev_user_id and dev_header and dev_header.isdigit()
                and dev_header == dev_user_id):
            return {"id": int(dev_header), "first_name": "Dev"}, None, ""
    raise ApiError(401, "Открой это в Telegram (Web App)")


def _chat_id(body=None, query=None) -> int:
    raw = None
    if body is not None:
        raw = body.get("chat_id")
    if raw is None and query is not None:
        raw = query.get("chat_id")
    try:
        return int(raw)
    except Exception:
        raise ApiError(400, "Не указан chat_id")


def _check_chat(init_chat, start_param, chat_id: int):
    # A group launch pins the bank; a t.me startapp launch pins it via the
    # signed start_param. A Menu Button launch in DM pins neither — the
    # client then picks from /api/state's bank list (memberships only).
    if init_chat and init_chat.get("id") and init_chat.get("type") in (
            "group", "supergroup", "channel"):
        if int(init_chat["id"]) != chat_id:
            raise ApiError(403, "Чат не совпадает с запуском Web App")
        return
    pinned = decode_start_param(start_param)
    if pinned is not None and pinned != chat_id:
        raise ApiError(403, "Чат не совпадает с запуском Web App")


def _member_or_403(st: Store, chat_id: int, user_id: int):
    member = st.get_member(chat_id, user_id)
    if not member:
        raise ApiError(403, "Сначала вступи в банк")
    return member


async def _send_statement_to_chat(chat_id: int, text: str, bank_title: str,
                                  period_label: str, slug: str):
    """Send the full statement to the chat: as a message if it fits, else
    as a .txt document with a short caption."""
    ptb_app = await _ensure_initialized()
    if len(text) <= MAX_STATEMENT_MESSAGE_LENGTH:
        await ptb_app.bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
        return
    await ptb_app.bot.send_message(
        chat_id=chat_id, parse_mode="HTML",
        text=(f"📄 <b>Выписка · {botmod.esc(bank_title)}</b>\n"
              f"<i>{botmod.esc(period_label)}</i>\n\n"
              "Полная выписка во вложении 👇"))
    buf = io.BytesIO(text.encode("utf-8"))
    filename = STATEMENT_TXT_FILENAME.format(
        prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
    await ptb_app.bot.send_document(
        chat_id=chat_id,
        document=InputFile(buf, filename=filename),
        caption="📄 Выписка по банку")


async def _notify(chat_id: int, text: str):
    """Best-effort short chat notification about a Mini App action."""
    try:
        ptb_app = await _ensure_initialized()
        kb = None
        if botmod.BOT_USERNAME:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                "🌐 Открыть банк",
                url=(f"https://t.me/{botmod.BOT_USERNAME}"
                     f"?startapp={botmod.webapp_start_param(chat_id)}"))]])
        await ptb_app.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        log.exception("group notification failed")


# --------------------------------------------------------------------- API
async def _dispatch_action(st: Store, action: str, chat_id: int, user: dict,
                           body: dict) -> dict:
    return await do_action(
        st, action, chat_id, user, body,
        notify=_notify, send_statement=_send_statement_to_chat)


app = FastAPI()


@app.middleware("http")
async def _limit_body_size(request: Request, call_next):
    raw_length = request.headers.get("content-length")
    if raw_length:
        try:
            too_large = int(raw_length) > MAX_REQUEST_BODY_BYTES
        except ValueError:
            too_large = False
        if too_large:
            return JSONResponse(
                {"error": "Слишком большой запрос"}, status_code=413)
    return await call_next(request)


@app.get("/api/health")
async def health():
    return {"ok": True, "service": APP_NAME}


@app.get("/")
@app.get("/index.html")
async def index():
    try:
        with open(INDEX_PATH, "rb") as fh:
            return HTMLResponse(content=fh.read())
    except OSError:
        return {"ok": True, "service": APP_NAME}


@app.get("/api/state")
async def api_state(request: Request):
    try:
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        if not request.query_params.get("chat_id"):
            # Launched without a chat context (e.g. Menu Button): let the
            # client pick one of the banks this user belongs to.
            return {
                "needs_bank": True,
                "banks": st.list_user_banks(int(user["id"])),
            }
        chat_id = _chat_id(query=request.query_params)
        _check_chat(init_chat, start_param, chat_id)
        st.ensure_bank(chat_id, (init_chat or {}).get("title"))
        rates = await get_rates(st)
        return _state_payload(st, chat_id, user, rates)
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except RatesUnavailable:
        return JSONResponse({"error": API_RATES_UNAVAILABLE}, status_code=503)


async def _read_json_body(request: Request) -> dict:
    chunks = []
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_REQUEST_BODY_BYTES:
                raise ApiError(413, "Слишком большой запрос")
            chunks.append(chunk)
    except ApiError:
        raise
    except Exception:
        raise ApiError(400, "Некорректный JSON")
    try:
        body = json.loads(b"".join(chunks).decode("utf-8"))
    except Exception:
        raise ApiError(400, "Некорректный JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "Некорректный JSON")
    return body


async def _api_action(request: Request, action: str | None):
    try:
        body = await _read_json_body(request)
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        chat_id = _chat_id(body=body)
        _check_chat(init_chat, start_param, chat_id)
        return await _dispatch_action(
            st, action or str(body.get("action") or ""), chat_id, user, body)
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except RatesUnavailable:
        return JSONResponse({"error": API_RATES_UNAVAILABLE}, status_code=503)


@app.get("/api/history")
async def api_history(request: Request):
    try:
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        qp = request.query_params
        chat_id = _chat_id(query=qp)
        _check_chat(init_chat, start_param, chat_id)
        _member_or_403(st, chat_id, int(user["id"]))
        kind = (qp.get("kind") or "").strip() or None
        if kind and kind not in KINDS:
            raise ApiError(400, "Неизвестный фильтр")
        member_raw = (qp.get("member_id") or "").strip()
        member_id = None
        if member_raw:
            try:
                member_id = parse_int(member_raw, "Некорректный участник")
            except ApiError:
                raise ApiError(400, "Некорректный участник")
            if not st.get_member(chat_id, member_id):
                raise ApiError(400, "Участник не найден в банке")
        ym = statement_mod.normalize_ym(qp.get("ym"))
        if ym == "":
            raise ApiError(400, "Некорректный месяц")
        q = (qp.get("q") or "").strip()[:MAX_SEARCH_LENGTH] or None
        try:
            limit = max(1, min(MAX_HISTORY_PAGE_LIMIT,
                               int(qp.get("limit") or DEFAULT_HISTORY_LIMIT)))
            offset = max(0, int(qp.get("offset") or 0))
        except Exception:
            limit, offset = DEFAULT_HISTORY_LIMIT, 0
        rows = st.history_filtered(chat_id, kind, member_id, ym, q, limit, offset)
        names = member_name_map(st, chat_id)
        receipts = st.receipt_ids(chat_id)
        allocs = st.settlement_allocations_map(chat_id, [r["id"] for r in rows])
        total = st.history_filtered_count(chat_id, kind, member_id, ym, q)
        return {
            "ok": True,
            "items": [_entry_dict(r, names, int(user["id"]), receipts, allocs)
                      for r in rows],
            "total": total, "limit": limit, "offset": offset,
        }
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)


@app.get("/api/receipt")
async def api_receipt_get(request: Request):
    try:
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        chat_id = _chat_id(query=request.query_params)
        _check_chat(init_chat, start_param, chat_id)
        _member_or_403(st, chat_id, int(user["id"]))
        entry_id = parse_int(request.query_params.get("entry_id"),
                             "Не указана запись")
        return {"ok": True, "data": st.get_receipt(chat_id, entry_id)}
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)


@app.get("/api/export")
async def api_export(request: Request):
    try:
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        chat_id = _chat_id(query=request.query_params)
        _check_chat(init_chat, start_param, chat_id)
        _member_or_403(st, chat_id, int(user["id"]))
        names = member_name_map(st, chat_id)
        csv_bytes = extras.history_to_csv(st.all_entries(chat_id), names)
        return Response(
            content=csv_bytes,
            media_type=CONTENT_TYPE_CSV,
            headers={
                "Content-Disposition":
                    f'attachment; filename="{HISTORY_CSV_FILENAME}"'
            },
        )
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)


@app.get("/api/statement")
async def api_statement(request: Request):
    try:
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        qp = request.query_params
        chat_id = _chat_id(query=qp)
        _check_chat(init_chat, start_param, chat_id)
        _member_or_403(st, chat_id, int(user["id"]))
        ym = statement_mod.normalize_ym(qp.get("ym"))
        if ym == "":
            raise ApiError(400, "Некорректный месяц")
        fmt = str(qp.get("format") or "json").strip().lower()
        if fmt not in ("json", "text", "txt", "csv"):
            raise ApiError(400, "Формат выписки: json, text или csv")
        cur = qp.get("currency")
        if cur:
            cur = cur.strip().upper()
            if cur not in CURRENCIES:
                raise ApiError(400, "Неподдерживаемая валюта")
        rates = await get_rates(st)
        data = statement_mod.build_statement(
            st, chat_id, int(user["id"]), rates, ym=ym, currency=cur)
        if fmt == "json":
            data["text"] = statement_mod.render_statement(data, html_mode=False)
            data["html"] = statement_mod.render_statement(data, html_mode=True)
            return data
        slug = STATEMENT_ALL_SLUG if ym is None else ym
        if fmt in ("text", "txt"):
            text = statement_mod.render_statement(data, html_mode=False)
            filename = STATEMENT_TXT_FILENAME.format(
                prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
            return Response(
                content=text,
                media_type=CONTENT_TYPE_TEXT,
                headers={
                    "Content-Disposition":
                        f'attachment; filename="{filename}"'
                },
            )
        csv_bytes = statement_mod.statement_to_csv(data)
        filename = STATEMENT_CSV_FILENAME.format(
            prefix=STATEMENT_FILENAME_PREFIX, slug=slug)
        return Response(
            content=csv_bytes,
            media_type=CONTENT_TYPE_CSV,
            headers={
                "Content-Disposition":
                    f'attachment; filename="{filename}"'
            },
        )
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except RatesUnavailable:
        return JSONResponse({"error": API_RATES_UNAVAILABLE}, status_code=503)


def _action_endpoint(action: str):
    async def endpoint(request: Request):
        return await _api_action(request, action)
    endpoint.__name__ = f"api_{action}"
    return endpoint


for _action_path, _action_name in ACTION_ROUTES.items():
    app.add_api_route(
        _action_path,
        _action_endpoint(_action_name),
        methods=["POST"],
        name=f"api_{_action_name}",
    )


@app.post("/api/action")
async def api_action_unified(request: Request):
    return await _api_action(request, None)


@app.get("/api/cron")
async def api_cron(request: Request):
    global _warned_missing_cron_secret
    _load_local_env()
    secret = config.cron_secret()
    if not secret:
        if config.is_production():
            if not _warned_missing_cron_secret:
                _warned_missing_cron_secret = True
                log.error(
                    "CRON_SECRET is not set in production; refusing /api/cron")
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    else:
        provided = request.headers.get("authorization", "")
        if not hmac.compare_digest(provided, f"Bearer {secret}"):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    try:
        ptb_app = await _ensure_initialized()
        result = await botmod.run_housekeeping(ptb_app, force=True)
        return {"ok": True, "result": result}
    except Exception:
        log.exception("cron housekeeping failed")
        return JSONResponse({"ok": False, "error": "internal error"}, status_code=503)


@app.post("/api/telegram")
@app.post("/webhook")
@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    global _warned_missing_webhook_secret
    _load_local_env()
    expected_secret = config.webhook_secret()
    if not expected_secret:
        if config.is_production():
            if not _warned_missing_webhook_secret:
                _warned_missing_webhook_secret = True
                log.error(
                    "TELEGRAM_WEBHOOK_SECRET/WEBHOOK_SECRET is not set in "
                    "production; refusing webhook requests")
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    else:
        provided = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(provided, expected_secret):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    base = _capture_public_base(request)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)

    try:
        ptb_app = await _ensure_initialized()
        update = Update.de_json(payload, ptb_app.bot)
        # Default menu button (per-chat buttons are private-chat only);
        # group entry is the t.me startapp link button in the panel.
        global _menu_button_set
        if base and not _menu_button_set:
            _menu_button_set = True
            try:
                await ptb_app.bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="💎 Банк",
                        web_app=WebAppInfo(url=f"{base}/")),
                )
            except Exception:
                log.warning("set_chat_menu_button failed", exc_info=True)
        await ptb_app.process_update(update)
        try:
            await botmod.run_housekeeping(ptb_app)
        except Exception:
            log.warning("housekeeping failed", exc_info=True)
    except Exception:
        log.exception("failed to process telegram update")
        return JSONResponse({"ok": False, "error": "internal error"}, status_code=500)

    return {"ok": True}


# Alias some loaders look for.
application = app
