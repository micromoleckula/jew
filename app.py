"""Vercel entrypoint: FastAPI app = Telegram webhook bot + Mini App API.

Vercel's Python runtime loads the module-level ``app`` (FastAPI/ASGI):

- ``POST /api/telegram`` — Telegram updates fed to the python-telegram-bot
  Application from bot.py (personal chat panels, /jewish, notifications).
- ``GET /`` — the Mini App page (web/index.html). Opened from the panel
  button or the chat Menu Button; per-user screens, no shared flipping.
- ``GET /api/state``, ``POST /api/join|expense|settle|debt|delete|link|currency|leave``
  (also unified ``POST /api/action``) — Mini App API. ``debt`` hangs a personal
  debt on one member; ``delete`` removes a history entry and recomputes balances. Auth is Telegram
  signed initData sent as ``Authorization: Bearer <initData>`` (the
  ``X-Telegram-Init-Data`` header is accepted too). No extra env needed
  beyond BOT_TOKEN + DATABASE_URL already used by the bot; the public
  base URL for WebApp buttons is derived from the webhook request Host
  (WEBAPP_URL / APP_URL env still override it).
- Expense/settlement actions via the Mini App post a short notification
  message into the group chat.

Env: BOT_TOKEN (or TELEGRAM_BOT_TOKEN), DATABASE_URL (Neon, pooled),
optional TELEGRAM_WEBHOOK_SECRET / WEBHOOK_SECRET, MAX_MEMBERS.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)

import bot as botmod
from bot import build_application, esc, get_token, load_env, make_store, post_init, set_webapp_base
from money import CURRENCIES, RatesUnavailable, fetch_rates, format_money, parse_to_minor, to_base_cents
from store import BankFullError, Store, simplify_debts
from webserver import validate_init_data

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("jewish-web")

_ptb_app = None
_store: Store | None = None
_init_lock: asyncio.Lock | None = None
_public_base = ""
_menu_button_set = False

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
class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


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
    dev_user_id = os.environ.get("WEBAPP_DEV_USER_ID", "")
    dev_header = request.headers.get("x-dev-user-id", "")
    if dev_user_id and dev_header and dev_header == str(dev_user_id):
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


def _decode_start_param(value):
    """t.me startapp value -> chat_id (mirrors webapp_start_param in bot.py)."""
    if not value:
        return None
    value = str(value).strip()
    try:
        if value[0] == "g" and value[1:].isdigit():
            return -int(value[1:])
        if value[0] == "p" and value[1:].isdigit():
            return int(value[1:])
        return int(value)
    except Exception:
        return None


def _check_chat(init_chat, start_param, chat_id: int):
    # A group launch pins the bank; a t.me startapp launch pins it via the
    # signed start_param. A Menu Button launch in DM pins neither — the
    # client then picks from /api/state's bank list (memberships only).
    if init_chat and init_chat.get("id") and init_chat.get("type") in (
            "group", "supergroup", "channel"):
        if int(init_chat["id"]) != chat_id:
            raise ApiError(403, "Чат не совпадает с запуском Web App")
        return
    pinned = _decode_start_param(start_param)
    if pinned is not None and pinned != chat_id:
        raise ApiError(403, "Чат не совпадает с запуском Web App")


def _label(m) -> str:
    return (m.get("username") and "@" + m["username"]) or m.get("display_name") or str(m["user_id"])


def _member_or_403(st: Store, chat_id: int, user_id: int):
    member = st.get_member(chat_id, user_id)
    if not member:
        raise ApiError(403, "Сначала вступи в банк")
    return member


async def _rates(st: Store, required: bool = False):
    cached = st.get_rates()
    if cached:
        return cached
    try:
        rates = await asyncio.to_thread(fetch_rates)
        st.set_rates(rates)
        return rates
    except Exception:
        cached = st.get_rates_any()
        if cached:
            return cached
        if required:
            raise RatesUnavailable("rates unavailable")
        return {"USD": 1.0, "EUR": 0.92, "GEL": 2.7, "UAH": 41.0}


def _valid_amount_minor(amount_str) -> int:
    if amount_str is None:
        raise ApiError(400, "Не указана сумма")
    minor = parse_to_minor(str(amount_str).strip().replace(" ", ""))
    if minor <= 0:
        raise ApiError(400, "Сумма должна быть больше нуля")
    return minor


async def _notify(chat_id: int, text: str):
    """Best-effort short chat notification about a Mini App action."""
    try:
        ptb_app = await _ensure_initialized()
        kb = None
        if botmod.BOT_USERNAME:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                "🌐 Открыть банк",
                url=f"https://t.me/{botmod.BOT_USERNAME}?startapp={botmod.webapp_start_param(chat_id)}")]])
        await ptb_app.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        log.exception("group notification failed")


# --------------------------------------------------------------------- API
def _state_payload(st: Store, chat_id: int, user: dict, rates: dict) -> dict:
    user_id = int(user["id"])
    bank = st.get_bank(chat_id) or {}
    members = st.list_members(chat_id)
    member = st.get_member(chat_id, user_id)
    base = {
        "chat_id": chat_id,
        "bank_title": bank.get("title") or "Общий банк",
        "member_count": len(members),
        "max_members": st.max_members,
        "rates": rates,
        "is_member": member is not None,
    }
    if not member:
        base["viewer"] = {"id": user_id}
        return base
    balances = st.balances(chat_id)
    names = {m["user_id"]: _label(m) for m in members}
    history = []
    for r in st.history(chat_id, 20, 0):
        history.append({
            "id": r["id"],
            "kind": r["kind"],
            "title": r["title"],
            "payer_id": r["payer"],
            "payer_name": names.get(r["payer"], str(r["payer"])),
            "debtor_id": r.get("debtor"),
            "debtor_name": names.get(r.get("debtor"), ""),
            "amount_minor": r["amount_minor"],
            "currency": r["currency"],
            "amount_base": r["amount_base"],
            "created_at": r["created_at"],
        })
    base.update({
        "viewer": {
            "id": user_id,
            "currency": member.get("currency") or "USD",
            "link_payer": member.get("link_payer"),
        },
        "members": [{
            "id": m["user_id"],
            "name": names[m["user_id"]],
            "balance_base": balances.get(m["user_id"], 0),
            "link_payer": m.get("link_payer"),
        } for m in members],
        "total_base": st.total_expenses_base(chat_id),
        "transfers": [{
            "from_id": d,
            "from_name": names.get(d, str(d)),
            "to_id": c,
            "to_name": names.get(c, str(c)),
            "amount_base": v,
        } for d, c, v in simplify_debts(balances)],
        "history": history,
    })
    return base


async def _do_action(st: Store, action: str, chat_id: int, user: dict, body: dict) -> dict:
    user_id = int(user["id"])
    if action == "join":
        name = ((user.get("first_name") or "") + " " + (user.get("last_name") or "")).strip()
        st.ensure_bank(chat_id, body.get("chat_title"))
        try:
            st.join(chat_id, user_id, user.get("username"), name or str(user_id))
        except BankFullError as exc:
            raise ApiError(400, str(exc))
        return {"ok": True}

    _member_or_403(st, chat_id, user_id)
    names = {m["user_id"]: _label(m) for m in st.list_members(chat_id)}

    if action == "expense":
        title = str(body.get("title") or "").strip()[:120]
        if not title:
            raise ApiError(400, "Укажи название траты")
        currency = str(body.get("currency") or "USD").upper()
        if currency not in CURRENCIES:
            raise ApiError(400, "Неподдерживаемая валюта")
        minor = _valid_amount_minor(body.get("amount"))
        try:
            payer_id = int(body.get("payer_id")) if body.get("payer_id") is not None else user_id
        except Exception:
            raise ApiError(400, "Некорректный плательщик")
        if not st.get_member(chat_id, payer_id):
            raise ApiError(400, "Плательщик должен быть участником банка")
        rates = await _rates(st, required=True)
        amount_base = to_base_cents(minor, currency, rates)
        expense_id = st.add_expense(
            chat_id, payer_id, user_id, title, minor, currency, amount_base)
        await _notify(
            chat_id,
            f"🛒 <b>{esc(names.get(payer_id, payer_id))}</b> добавил(а) трату "
            f"«{esc(title)}» — <b>{format_money(minor, currency)}</b>")
        return {"ok": True, "expense_id": expense_id}

    if action == "settle":
        try:
            debtor_id = int(body.get("debtor_id"))
            payer_id = int(body.get("payer_id"))
        except Exception:
            raise ApiError(400, "Выбери, чей долг и кто платит")
        if not st.get_member(chat_id, debtor_id) or not st.get_member(chat_id, payer_id):
            raise ApiError(400, "Участник не найден в банке")
        debt = -st.balances(chat_id).get(debtor_id, 0)
        if debt <= 0:
            raise ApiError(400, "У этого участника нет долга")
        if body.get("full"):
            amount_base = debt
        else:
            currency = str(body.get("currency") or "USD").upper()
            if currency not in CURRENCIES:
                raise ApiError(400, "Неподдерживаемая валюта")
            minor = _valid_amount_minor(body.get("amount"))
            amount_base = to_base_cents(
                minor, currency, await _rates(st, required=True))
            if amount_base > debt:
                raise ApiError(400, "Сумма больше долга")
        st.add_settlement(chat_id, payer_id, debtor_id, amount_base)
        paid = format_money(amount_base, "USD")
        if payer_id == debtor_id:
            note = (f"💸 <b>{esc(names.get(payer_id, payer_id))}</b> "
                    f"закрыл(а) свой долг — <b>{paid}</b>")
        else:
            note = (f"🎁 <b>{esc(names.get(payer_id, payer_id))}</b> погасил(а) долг "
                    f"<b>{esc(names.get(debtor_id, debtor_id))}</b> — <b>{paid}</b>")
        await _notify(chat_id, note)
        return {"ok": True}

    if action == "debt":
        try:
            debtor_id = int(body.get("debtor_id"))
            creditor_id = (int(body.get("creditor_id"))
                           if body.get("creditor_id") is not None else user_id)
        except Exception:
            raise ApiError(400, "Выбери, кто должен и кому")
        if debtor_id == creditor_id:
            raise ApiError(400, "Должник и получатель должны быть разными людьми")
        if not st.get_member(chat_id, debtor_id) or not st.get_member(chat_id, creditor_id):
            raise ApiError(400, "Участник не найден в банке")
        title = str(body.get("title") or "").strip()[:120] or "Долг"
        currency = str(body.get("currency") or "USD").upper()
        if currency not in CURRENCIES:
            raise ApiError(400, "Неподдерживаемая валюта")
        minor = _valid_amount_minor(body.get("amount"))
        rates = await _rates(st, required=True)
        amount_base = to_base_cents(minor, currency, rates)
        entry_id = st.add_debt(
            chat_id, creditor_id, debtor_id, user_id, title, minor, currency,
            amount_base)
        note = (f"📌 Долг: <b>{esc(names.get(debtor_id, debtor_id))}</b> → "
                f"<b>{esc(names.get(creditor_id, creditor_id))}</b> — "
                f"<b>{format_money(minor, currency)}</b>")
        if title != "Долг":
            note += f" · {esc(title)}"
        await _notify(chat_id, note)
        return {"ok": True, "entry_id": entry_id}

    if action == "delete":
        try:
            entry_id = int(body.get("entry_id"))
        except Exception:
            raise ApiError(400, "Не указана запись")
        entry = st.get_entry(chat_id, entry_id)
        if not entry:
            raise ApiError(404, "Запись уже удалена или не найдена")
        st.delete_entry(chat_id, entry_id)
        kind = entry.get("kind")
        if kind == "settlement":
            what = (f"закрытие долга "
                    f"{esc(names.get(entry.get('debtor'), entry.get('debtor')))}")
        elif kind == "debt":
            what = (f"долг {esc(names.get(entry.get('debtor'), entry.get('debtor')))} → "
                    f"{esc(names.get(entry.get('payer'), entry.get('payer')))}")
        else:
            what = f"трату «{esc(entry.get('title') or '')}»"
        await _notify(
            chat_id,
            f"🗑 <b>{esc(names.get(user_id, user_id))}</b> удалил(а) из истории {what}")
        return {"ok": True}

    if action == "link":
        try:
            who_id = int(body.get("who_id"))
        except Exception:
            raise ApiError(400, "Выбери, кого привязывать")
        payer_raw = body.get("payer_id")
        payer_id = None
        if payer_raw is not None:
            try:
                payer_id = int(payer_raw)
            except Exception:
                raise ApiError(400, "Некорректный плательщик")
        if not st.get_member(chat_id, who_id):
            raise ApiError(400, "Участник не найден в банке")
        if payer_id is not None and (
            payer_id == who_id or not st.get_member(chat_id, payer_id)
        ):
            raise ApiError(400, "Плательщик должен быть другим участником банка")
        st.set_link(chat_id, who_id, payer_id)
        return {"ok": True}

    if action == "currency":
        code = str(body.get("code") or "").upper()
        if code not in CURRENCIES:
            raise ApiError(400, "Неподдерживаемая валюта")
        st.set_currency(chat_id, user_id, code)
        return {"ok": True}

    if action == "leave":
        if st.balances(chat_id).get(user_id, 0) != 0:
            raise ApiError(400, "Выйти можно только при нулевом балансе")
        st.remove_member(chat_id, user_id)
        return {"ok": True}

    raise ApiError(400, "Неизвестное действие")


app = FastAPI()


@app.get("/api/health")
async def health():
    return {"ok": True, "service": "jewish-bot"}


@app.get("/")
@app.get("/index.html")
async def index():
    try:
        with open(INDEX_PATH, "rb") as fh:
            return HTMLResponse(content=fh.read())
    except OSError:
        return {"ok": True, "service": "jewish-bot"}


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
        rates = await _rates(st)
        return _state_payload(st, chat_id, user, rates)
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except RatesUnavailable:
        return JSONResponse({"error": "rates unavailable"}, status_code=503)


async def _api_action(request: Request, action: str | None):
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ApiError(400, "Некорректный JSON")
        st = _get_store()
        user, init_chat, start_param = _auth(request)
        chat_id = _chat_id(body=body)
        _check_chat(init_chat, start_param, chat_id)
        return await _do_action(st, action or str(body.get("action") or ""), chat_id, user, body)
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except RatesUnavailable:
        return JSONResponse({"error": "rates unavailable"}, status_code=503)


@app.post("/api/action")
async def api_action_unified(request: Request):
    return await _api_action(request, None)


@app.post("/api/join")
async def api_join(request: Request):
    return await _api_action(request, "join")


@app.post("/api/expense")
async def api_expense(request: Request):
    return await _api_action(request, "expense")


@app.post("/api/settle")
async def api_settle(request: Request):
    return await _api_action(request, "settle")


@app.post("/api/debt")
async def api_debt(request: Request):
    return await _api_action(request, "debt")


@app.post("/api/delete")
async def api_delete(request: Request):
    return await _api_action(request, "delete")


@app.post("/api/link")
async def api_link(request: Request):
    return await _api_action(request, "link")


@app.post("/api/currency")
async def api_currency(request: Request):
    return await _api_action(request, "currency")


@app.post("/api/leave")
async def api_leave(request: Request):
    return await _api_action(request, "leave")


@app.post("/api/telegram")
@app.post("/webhook")
@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    base = _capture_public_base(request)
    expected_secret = (
        os.environ.get("TELEGRAM_WEBHOOK_SECRET")
        or os.environ.get("WEBHOOK_SECRET")
        or ""
    )
    if expected_secret:
        provided = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(provided, expected_secret):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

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
    except Exception:
        log.exception("failed to process telegram update")
        return JSONResponse({"ok": False, "error": "internal error"}, status_code=500)

    return {"ok": True}


# Alias some loaders look for.
application = app
