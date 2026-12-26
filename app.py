"""Vercel entrypoint: FastAPI app = Telegram webhook bot + Mini App API.

Vercel's Python runtime loads the module-level ``app`` (FastAPI/ASGI):

- ``POST /api/telegram`` — Telegram updates fed to the python-telegram-bot
  Application from bot.py (personal chat panels, /jewish, notifications).
- ``GET /`` — the Mini App page (web/index.html). Opened from the panel
  button or the chat Menu Button; per-user screens, no shared flipping.
- ``GET /api/state``, ``POST /api/join|expense|settle|debt|link|currency|leave``
  (also unified ``POST /api/action``) — Mini App API. ``debt`` hangs a personal
  debt on one member; expenses accept category, note, split_mode
  (all/participants/weights/exact) and split_values. Auth is Telegram signed
  initData sent as ``Authorization: Bearer <initData>`` (the
  ``X-Telegram-Init-Data`` header is accepted too). No extra env needed
  beyond BOT_TOKEN + DATABASE_URL already used by the bot; the public
  base URL for WebApp buttons is derived from the webhook request Host
  (WEBAPP_URL / APP_URL env still override it).
- ``POST /api/update|delete|restore|settle_all|remind|template/add|template/delete|recurring/add|recurring/delete|receipt|statement_send``,
  ``GET /api/history|receipt|export|statement`` — editing, soft delete + restore within
  24h, categories/stats, templates, recurring payments, receipts (<=2MB data
  URL), CSV export, statement/report (text/CSV/JSON), “close all debts”, chat
  reminders. Permissions: author or payer (settlement debtor for gift
  settlements); enforced server-side.
- ``GET /api/cron`` — housekeeping (purge old trash, monthly recurring
  reminders, weekly digest). Optional ``CRON_SECRET``; Vercel Cron calls it
  daily via vercel.json. Housekeeping also piggybacks on webhook updates
  (throttled) and on PTB's job_queue in polling mode.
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
import logging
import os
import time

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
import extras
import statement as statement_mod
from bot import build_application, esc, get_token, load_env, make_store, post_init, set_webapp_base
from money import (
    CURRENCIES,
    FALLBACK_RATES,
    RatesUnavailable,
    fetch_rates,
    format_money,
    from_base_cents,
    parse_to_minor,
    to_base_cents,
)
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
        return dict(FALLBACK_RATES)


def _valid_amount_minor(amount_str) -> int:
    if amount_str is None:
        raise ApiError(400, "Не указана сумма")
    minor = parse_to_minor(str(amount_str).strip().replace(" ", ""))
    if minor <= 0:
        raise ApiError(400, "Сумма должна быть больше нуля")
    return minor


async def _send_statement_to_chat(chat_id: int, text: str, bank_title: str,
                                  period_label: str, slug: str):
    """Send the full statement to the chat: as a message if it fits, else
    as a .txt document with a short caption."""
    ptb_app = await _ensure_initialized()
    if len(text) <= 4000:
        await ptb_app.bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
        return
    await ptb_app.bot.send_message(
        chat_id=chat_id, parse_mode="HTML",
        text=(f"📄 <b>Выписка · {botmod.esc(bank_title)}</b>\n"
              f"<i>{botmod.esc(period_label)}</i>\n\n"
              "Полная выписка во вложении 👇"))
    buf = io.BytesIO(text.encode("utf-8"))
    await ptb_app.bot.send_document(
        chat_id=chat_id,
        document=InputFile(buf, filename=f"statement-{slug}.txt"),
        caption="📄 Выписка по банку")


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
def _entry_dict(r: dict, names: dict, viewer_id: int, receipts: set | None = None,
                allocs: dict | None = None) -> dict:
    item = {
        "id": r["id"],
        "kind": r["kind"],
        "title": r["title"],
        "category": r.get("category") or "other",
        "note": r.get("note") or "",
        "payer_id": r["payer"],
        "payer_name": names.get(r["payer"], str(r["payer"])),
        "debtor_id": r.get("debtor"),
        "debtor_name": names.get(r.get("debtor"), ""),
        "amount_minor": r["amount_minor"],
        "currency": r["currency"],
        "amount_base": r["amount_base"],
        "created_at": r["created_at"],
        "has_receipt": bool(receipts and r["id"] in receipts),
        "can_modify": bool(Store.can_modify(r, viewer_id)),
    }
    if r["kind"] == "settlement":
        raw = (allocs or {}).get(int(r["id"]), [])
        item["allocations"] = [{
            "creditor_id": int(c),
            "creditor_name": names.get(c, str(c)),
            "amount_base": int(v),
        } for c, v in raw]
        if len(raw) == 1:
            item["creditor_id"] = int(raw[0][0])
            item["creditor_name"] = names.get(raw[0][0], str(raw[0][0]))
        else:
            item["creditor_id"] = None
            item["creditor_name"] = ""
    return item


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
        "rates_updated_at": st.get_rates_fetched_at(),
        "reminder_style": st.get_reminder_style(chat_id),
        "is_member": member is not None,
    }
    if not member:
        base["viewer"] = {"id": user_id}
        return base
    balances = st.balances(chat_id)
    shared_balances = st.shared_balances(chat_id)
    personal_map = st.personal_debts_map(chat_id)
    personal_balances = {m["user_id"]: 0 for m in members}
    for (debtor_id, creditor_id), cents in personal_map.items():
        personal_balances[debtor_id] = personal_balances.get(debtor_id, 0) - cents
        personal_balances[creditor_id] = personal_balances.get(creditor_id, 0) + cents
    names = {m["user_id"]: _label(m) for m in members}
    receipts = st.receipt_ids(chat_id)
    history_rows = st.history(chat_id, 20, 0)
    deleted_rows = st.list_deleted(chat_id)
    allocs = st.settlement_allocations_map(
        chat_id, [r["id"] for r in history_rows + deleted_rows])
    history = [
        _entry_dict(r, names, user_id, receipts, allocs)
        for r in history_rows
    ]
    deleted = []
    for r in deleted_rows:
        item = _entry_dict(r, names, user_id, receipts, allocs)
        item["deleted_at"] = r.get("deleted_at")
        deleted.append(item)
    recurring = []
    for r in st.list_recurring(chat_id):
        recurring.append({
            "id": r["id"], "title": r["title"],
            "amount_minor": r["amount_minor"], "currency": r["currency"],
            "category": r.get("category") or "other",
            "payer_id": r.get("payer"),
            "payer_name": names.get(r.get("payer"), ""),
            "day_of_month": r.get("day_of_month"),
            "last_run_ym": r.get("last_run_ym"),
        })
    templates = [{
        "id": r["id"], "title": r["title"],
        "amount_minor": r["amount_minor"], "currency": r["currency"],
        "category": r.get("category") or "other",
    } for r in st.list_templates(chat_id, user_id)]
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
            "shared_balance_base": shared_balances.get(m["user_id"], 0),
            "personal_balance_base": personal_balances.get(m["user_id"], 0),
            "link_payer": m.get("link_payer"),
        } for m in members],
        "total_base": st.total_expenses_base(chat_id),
        "transfers": [{
            "from_id": d,
            "from_name": names.get(d, str(d)),
            "to_id": c,
            "to_name": names.get(c, str(c)),
            "amount_base": v,
        } for d, c, v in simplify_debts(shared_balances)],
        "personal_debts": [{
            "from_id": d,
            "from_name": names.get(d, str(d)),
            "to_id": c,
            "to_name": names.get(c, str(c)),
            "amount_base": v,
        } for d, c, v in st.personal_debts(chat_id)],
        "history": history,
        "history_total": st.history_count(chat_id),
        "deleted": deleted,
        "stats": st.stats(chat_id),
        "templates": templates,
        "recurring": recurring,
        "categories": [
            {"code": code, "label": meta["label"], "emoji": meta["emoji"]}
            for code, meta in extras.CATEGORIES.items()
        ],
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
        category = extras.normalize_category(body.get("category"))
        if not body.get("category"):
            category = extras.guess_category(title)
        note = str(body.get("note") or "").strip()[:500]
        try:
            payer_id = int(body.get("payer_id")) if body.get("payer_id") is not None else user_id
        except Exception:
            raise ApiError(400, "Некорректный плательщик")
        if not st.get_member(chat_id, payer_id):
            raise ApiError(400, "Плательщик должен быть участником банка")
        member_ids = {m["user_id"] for m in st.list_members(chat_id)}
        split_mode = str(body.get("split_mode") or "equal").strip().lower()
        participants = None
        split_values = None
        if split_mode == "participants" or (split_mode == "equal" and body.get("participants")):
            raw = body.get("participants")
            if not isinstance(raw, list) or not raw:
                raise ApiError(400, "Выбери хотя бы одного участника")
            participants = []
            for x in raw:
                try:
                    uid = int(x)
                except Exception:
                    raise ApiError(400, "Некорректный участник")
                if uid not in member_ids:
                    raise ApiError(400, "Участник не найден в банке")
                if uid not in participants:
                    participants.append(uid)
            split_mode = "participants"
        elif split_mode in ("weights", "exact"):
            raw = body.get("split_values")
            if not isinstance(raw, dict) or not raw:
                raise ApiError(400, "Укажи доли для участников")
            cleaned = {}
            for k, v in raw.items():
                try:
                    uid = int(k)
                    num = float(str(v).replace(",", "."))
                    if num != num or num in (float("inf"), float("-inf")):
                        raise ValueError
                    val = (int(round(num * 10000))
                           if split_mode == "weights" else int(round(num)))
                except Exception:
                    raise ApiError(400, "Некорректная доля")
                if uid not in member_ids:
                    raise ApiError(400, "Участник не найден в банке")
                if val > 0:
                    cleaned[uid] = val
            if not cleaned:
                raise ApiError(400, "Укажи положительные доли")
            if split_mode == "exact" and sum(cleaned.values()) != minor:
                raise ApiError(400, "Сумма долей должна совпадать с общей суммой")
            split_values = cleaned
        else:
            split_mode = "equal"
        rates = await _rates(st, required=True)
        amount_base = to_base_cents(minor, currency, rates)
        expense_id = st.add_expense(
            chat_id, payer_id, user_id, title, minor, currency, amount_base,
            category=category, note=note, participants=participants,
            split_mode=split_mode, split_values=split_values)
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
        scope = str(body.get("scope") or "shared").strip().lower()
        if scope not in ("shared", "personal"):
            raise ApiError(400, "Неизвестный тип долга")
        creditor_id = None
        if scope == "personal":
            if body.get("creditor_id") is None:
                raise ApiError(400, "Выбери, кому отдаём личный долг")
            try:
                creditor_id = int(body.get("creditor_id"))
            except Exception:
                raise ApiError(400, "Некорректный получатель платежа")
            if creditor_id == debtor_id:
                raise ApiError(400, "Должник не может платить долг самому себе")
            if not st.get_member(chat_id, creditor_id):
                raise ApiError(400, "Получатель не найден в банке")
            owed = st.personal_debts_map(chat_id).get((debtor_id, creditor_id), 0)
            if owed <= 0:
                raise ApiError(400, "Этому участнику ничего не должны")
            debt = owed
            limit_base = owed
        else:
            shared = st.shared_balances(chat_id)
            debt = -shared.get(debtor_id, 0)
            if debt <= 0:
                raise ApiError(400, "У этого участника нет долга")
            limit_base = debt
            if body.get("creditor_id") is not None:
                try:
                    creditor_id = int(body.get("creditor_id"))
                except Exception:
                    raise ApiError(400, "Некорректный получатель платежа")
                if creditor_id == debtor_id:
                    raise ApiError(400, "Должник не может платить долг самому себе")
                if not st.get_member(chat_id, creditor_id):
                    raise ApiError(400, "Получатель не найден в банке")
                credit = shared.get(creditor_id, 0)
                if credit <= 0:
                    raise ApiError(400, "Этому участнику ничего не должны")
                limit_base = min(debt, credit)
        if body.get("full"):
            amount_base = limit_base
        else:
            currency = str(body.get("currency") or "USD").upper()
            if currency not in CURRENCIES:
                raise ApiError(400, "Неподдерживаемая валюта")
            minor = _valid_amount_minor(body.get("amount"))
            amount_base = to_base_cents(
                minor, currency, await _rates(st, required=True))
            if amount_base > limit_base:
                if creditor_id is not None and amount_base > debt:
                    raise ApiError(400, "Сумма больше долга")
                if creditor_id is not None:
                    raise ApiError(400, "Сумма больше того, что должны выбранному получателю")
                raise ApiError(400, "Сумма больше долга")
        try:
            st.add_settlement(chat_id, payer_id, debtor_id, amount_base,
                              creditor=creditor_id, scope=scope)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        paid = format_money(amount_base, "USD")
        if creditor_id is not None:
            who = esc(names.get(creditor_id, creditor_id))
            if payer_id == debtor_id:
                note = (f"💸 <b>{esc(names.get(payer_id, payer_id))}</b> "
                        f"отдал(а) долг <b>{who}</b> — <b>{paid}</b>")
            else:
                note = (f"🎁 <b>{esc(names.get(payer_id, payer_id))}</b> погасил(а) долг "
                        f"<b>{esc(names.get(debtor_id, debtor_id))}</b> перед "
                        f"<b>{who}</b> — <b>{paid}</b>")
        elif payer_id == debtor_id:
            note = (f"💸 <b>{esc(names.get(payer_id, payer_id))}</b> "
                    f"закрыл(а) свой долг — <b>{paid}</b>")
        else:
            note = (f"🎁 <b>{esc(names.get(payer_id, payer_id))}</b> погасил(а) долг "
                    f"<b>{esc(names.get(debtor_id, debtor_id))}</b> — <b>{paid}</b>")
        await _notify(chat_id, note)
        return {"ok": True, "amount_base": amount_base,
                "creditor_id": creditor_id, "scope": scope}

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
        before = st.balances(chat_id)
        entry_id = st.add_debt(
            chat_id, creditor_id, debtor_id, user_id, title, minor, currency,
            amount_base)
        after = st.balances(chat_id)
        debtor_before = int(before.get(debtor_id, 0))
        debtor_after = int(after.get(debtor_id, 0))
        note = (f"📌 Личный долг: <b>{esc(names.get(debtor_id, debtor_id))}</b> → "
                f"<b>{esc(names.get(creditor_id, creditor_id))}</b> — "
                f"<b>{format_money(minor, currency)}</b>")
        if title != "Долг":
            note += f" · {esc(title)}"
        note += "\n<i>Учитывается отдельно от общих трат.</i>"
        if debtor_before != 0:
            def _signed_in_debt_currency(base_cents):
                val = from_base_cents(base_cents, currency, rates)
                sign = "+" if val > 0 else ""
                return sign + format_money(val, currency)
            note += (f"\nБаланс {esc(names.get(debtor_id, debtor_id))}: "
                     f"{_signed_in_debt_currency(debtor_before)} → "
                     f"{_signed_in_debt_currency(debtor_after)}"
                     " <i>(итог; личный долг учитывается отдельно)</i>")
        await _notify(chat_id, note)
        return {
            "ok": True, "entry_id": entry_id,
            "debtor_balance_before": debtor_before,
            "debtor_balance_after": debtor_after,
            "creditor_balance_before": int(before.get(creditor_id, 0)),
            "creditor_balance_after": int(after.get(creditor_id, 0)),
        }

    if action == "update":
        try:
            entry_id = int(body.get("entry_id"))
        except Exception:
            raise ApiError(400, "Не указана запись")
        entry = st.get_entry(chat_id, entry_id)
        if not entry:
            raise ApiError(404, "Запись не найдена")
        if not st.can_modify(entry, user_id):
            raise ApiError(403, "Менять можно только свои записи (кто добавил или платил)")
        if entry["kind"] == "settlement":
            raise ApiError(400, "Закрытие долга нельзя изменить — удали и создай заново")
        updates = {}
        if "title" in body:
            title = str(body.get("title") or "").strip()[:120]
            if not title:
                raise ApiError(400, "Название не может быть пустым")
            updates["title"] = title
        if "category" in body and body.get("category"):
            updates["category"] = extras.normalize_category(body.get("category"))
        if "note" in body:
            updates["note"] = str(body.get("note") or "").strip()[:500]
        if body.get("amount") is not None or body.get("currency") is not None:
            currency = str(body.get("currency") or entry["currency"]).upper()
            if currency not in CURRENCIES:
                raise ApiError(400, "Неподдерживаемая валюта")
            if body.get("amount") is not None:
                minor = _valid_amount_minor(body.get("amount"))
            else:
                minor = int(entry["amount_minor"])
            rates = await _rates(st, required=True)
            updates.update({
                "amount_minor": minor,
                "currency": currency,
                "amount_base": to_base_cents(minor, currency, rates),
            })
        if body.get("payer_id") is not None:
            try:
                payer_id = int(body.get("payer_id"))
            except Exception:
                raise ApiError(400, "Некорректный участник")
            if not st.get_member(chat_id, payer_id):
                raise ApiError(400, "Участник не найден в банке")
            updates["payer"] = payer_id
        if entry["kind"] == "debt" and body.get("debtor_id") is not None:
            try:
                debtor_id = int(body.get("debtor_id"))
            except Exception:
                raise ApiError(400, "Некорректный должник")
            if not st.get_member(chat_id, debtor_id):
                raise ApiError(400, "Участник не найден в банке")
            updates["debtor"] = debtor_id
        if not updates:
            return {"ok": True}
        try:
            updated = st.update_entry(chat_id, entry_id, updates)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        if not updated:
            raise ApiError(404, "Запись не найдена")
        verb = "трату" if entry["kind"] == "expense" else "долг"
        await _notify(
            chat_id,
            f"✏️ <b>{esc(names.get(user_id, user_id))}</b> изменил(а) {verb} "
            f"«{esc(updated.get('title') or '')}» — "
            f"<b>{format_money(updated['amount_minor'], updated['currency'])}</b>")
        return {"ok": True}

    if action == "delete":
        try:
            entry_id = int(body.get("entry_id"))
        except Exception:
            raise ApiError(400, "Не указана запись")
        entry = st.get_entry(chat_id, entry_id)
        if not entry:
            raise ApiError(404, "Запись уже удалена или не найдена")
        if not st.can_modify(entry, user_id):
            raise ApiError(403, "Удалять можно только свои записи (кто добавил или платил)")
        st.delete_entry(chat_id, entry_id, deleted_by=user_id)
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
            f"🗑 <b>{esc(names.get(user_id, user_id))}</b> удалил(а) из истории {what} "
            f"<i>(вернуть можно 24 ч)</i>")
        return {"ok": True}

    if action == "restore":
        try:
            entry_id = int(body.get("entry_id"))
        except Exception:
            raise ApiError(400, "Не указана запись")
        entry = st.get_entry(chat_id, entry_id, include_deleted=True)
        if not entry or entry.get("deleted_at") is None:
            raise ApiError(404, "Запись не найдена в корзине")
        if not st.restore_entry(chat_id, entry_id, within=24 * 3600):
            raise ApiError(400, "Вернуть можно только в течение 24 часов")
        title = entry.get("title") or ""
        await _notify(
            chat_id,
            f"↩️ <b>{esc(names.get(user_id, user_id))}</b> вернул(а) запись "
            f"«{esc(title)}» из корзины")
        return {"ok": True}

    if action == "settle_all":
        shared_transfers = simplify_debts(st.shared_balances(chat_id))
        personal_pairs = st.personal_debts(chat_id)
        if not shared_transfers and not personal_pairs:
            raise ApiError(400, "Долгов нет — все в расчёте 🎉")
        closed = 0
        for debtor_id, creditor_id, cents in shared_transfers:
            if (not st.get_member(chat_id, debtor_id)
                    or not st.get_member(chat_id, creditor_id)):
                continue
            try:
                st.add_settlement(
                    chat_id, debtor_id, debtor_id, cents,
                    creditor=creditor_id, scope="shared")
                closed += 1
            except ValueError:
                pass
        for debtor_id, creditor_id, cents in personal_pairs:
            if (not st.get_member(chat_id, debtor_id)
                    or not st.get_member(chat_id, creditor_id)):
                continue
            try:
                st.add_settlement(
                    chat_id, debtor_id, debtor_id, cents,
                    creditor=creditor_id, scope="personal")
                closed += 1
            except ValueError:
                pass
        await _notify(
            chat_id,
            f"🧹 <b>{esc(names.get(user_id, user_id))}</b> закрыл(а) все долги — "
            f"в банке ноль 🎉")
        return {"ok": True, "closed": closed}

    if action == "statement_send":
        raw_ym = str(body.get("ym") or "").strip()
        ym = statement_mod.normalize_ym(raw_ym)
        if ym == "":
            raise ApiError(400, "Некорректный месяц")
        rates = await _rates(st)
        data = statement_mod.build_statement(
            st, chat_id, user_id, rates, ym=ym)
        text = statement_mod.render_statement(data, html_mode=False)
        try:
            await _send_statement_to_chat(
                chat_id, text, data["bank_title"], data["period"]["label"],
                "all" if ym is None else ym)
        except Exception:
            log.exception("statement send failed")
            raise ApiError(400, "Не получилось отправить выписку в чат")
        return {"ok": True, "sent": True, "ym": ym}

    if action == "remind":
        shared = st.shared_balances(chat_id)
        personal_out: dict[int, int] = {}
        for (debtor_id, _creditor_id), cents in st.personal_debts_map(chat_id).items():
            personal_out[int(debtor_id)] = personal_out.get(int(debtor_id), 0) + int(cents)
        debtors = []
        for m in st.list_members(chat_id):
            uid = int(m["user_id"])
            shared_debt = max(0, -int(shared.get(uid, 0)))
            personal_debt = int(personal_out.get(uid, 0))
            if shared_debt or personal_debt:
                debtors.append((m, shared_debt, personal_debt))
        if not debtors:
            raise ApiError(400, "Долгов нет — напоминать некому 🎉")
        currency = (st.get_member(chat_id, user_id) or {}).get("currency") or "USD"
        rates = await _rates(st)
        style = st.get_reminder_style(chat_id)
        seed = f"{chat_id}:{int(time.time() // 86400)}"

        def _amt(cents):
            return format_money(
                from_base_cents(int(cents), currency, rates), currency)

        lines = []
        for m, shared_debt, personal_debt in debtors:
            if shared_debt and personal_debt:
                total = (f"{_amt(personal_debt)} (личный долг) и "
                         f"{_amt(shared_debt)} (общие траты)")
            elif personal_debt:
                total = f"{_amt(personal_debt)} (личный долг)"
            else:
                total = _amt(shared_debt)
            lines.append(extras.nudge_line(seed + ":" + str(m["user_id"]), style=style).format(
                name=esc(_label(m)), total=total))
        text = "\n".join(lines)
        header = extras.remind_header(style)
        if header:
            text = header + "\n\n" + text
        await _notify(chat_id, text)
        return {"ok": True, "reminded": len(debtors), "style": style}

    if action == "template_add":
        title = str(body.get("title") or "").strip()[:120]
        if not title:
            raise ApiError(400, "Укажи название")
        currency = str(body.get("currency") or "USD").upper()
        if currency not in CURRENCIES:
            raise ApiError(400, "Неподдерживаемая валюта")
        minor = _valid_amount_minor(body.get("amount"))
        category = extras.normalize_category(body.get("category"))
        if not body.get("category"):
            category = extras.guess_category(title)
        tid = st.add_template(chat_id, user_id, title, minor, currency, category)
        return {"ok": True, "template_id": tid}

    if action == "template_delete":
        try:
            tid = int(body.get("template_id"))
        except Exception:
            raise ApiError(400, "Не указан шаблон")
        if not st.delete_template(chat_id, user_id, tid):
            raise ApiError(404, "Шаблон не найден")
        return {"ok": True}

    if action == "recurring_add":
        title = str(body.get("title") or "").strip()[:120]
        if not title:
            raise ApiError(400, "Укажи название")
        currency = str(body.get("currency") or "USD").upper()
        if currency not in CURRENCIES:
            raise ApiError(400, "Неподдерживаемая валюта")
        minor = _valid_amount_minor(body.get("amount"))
        try:
            day = int(body.get("day_of_month"))
        except Exception:
            raise ApiError(400, "Укажи день месяца 1–31")
        if day < 1 or day > 31:
            raise ApiError(400, "День месяца должен быть от 1 до 31")
        try:
            payer_id = int(body.get("payer_id")) if body.get("payer_id") is not None else user_id
        except Exception:
            raise ApiError(400, "Некорректный плательщик")
        if not st.get_member(chat_id, payer_id):
            raise ApiError(400, "Плательщик должен быть участником банка")
        category = extras.normalize_category(body.get("category"))
        if not body.get("category"):
            category = extras.guess_category(title)
        rid = st.add_recurring(chat_id, title, minor, currency, category,
                               payer_id, day, user_id)
        return {"ok": True, "recurring_id": rid}

    if action == "recurring_delete":
        try:
            rid = int(body.get("recurring_id"))
        except Exception:
            raise ApiError(400, "Не указан платёж")
        if not st.delete_recurring(chat_id, rid):
            raise ApiError(404, "Платёж не найден")
        return {"ok": True}

    if action == "receipt":
        try:
            entry_id = int(body.get("entry_id"))
        except Exception:
            raise ApiError(400, "Не указана запись")
        entry = st.get_entry(chat_id, entry_id)
        if not entry:
            raise ApiError(404, "Запись не найдена")
        if not st.can_modify(entry, user_id):
            raise ApiError(403, "Прикреплять чек можно только к своим записям (кто добавил или платил)")
        if entry["kind"] == "settlement":
            raise ApiError(400, "К закрытию долга чек не прикрепить")
        data = body.get("data")
        if not data:
            st.delete_receipt(chat_id, entry_id)
            return {"ok": True, "has_receipt": False}
        if not isinstance(data, str) or not data.startswith((
                "data:image/jpeg;base64,", "data:image/png;base64,",
                "data:image/webp;base64,", "data:image/gif;base64,")):
            raise ApiError(400, "Чек должен быть картинкой (JPEG, PNG, WebP или GIF)")
        if len(data) > 2_000_000:
            raise ApiError(400, "Фото слишком большое — выбери поменьше")
        st.set_receipt(chat_id, entry_id, data)
        return {"ok": True, "has_receipt": True}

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

    if action == "reminder_style":
        raw = str(body.get("style") or body.get("value") or "").strip().lower()
        if raw not in ("default", "rofl", "рофл", "рофлан", "рофлан-едишн",
                       "рофлан едишн", "рофлан-эдишн", "рофлан эдишн",
                       "roflan", "rofl-edition", "soprano", "сопрано",
                       "сопрано-едишн", "сопрано едишн", "сопрано-эдишн",
                       "сопрано эдишн", "sopranos", "soprano-edition"):
            raise ApiError(400, "Стиль напоминаний: default, rofl или soprano")
        style = extras.normalize_reminder_style(raw)
        st.set_reminder_style(chat_id, style)
        return {"ok": True, "reminder_style": style}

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
        if kind and kind not in ("expense", "debt", "settlement"):
            raise ApiError(400, "Неизвестный фильтр")
        member_raw = (qp.get("member_id") or "").strip()
        member_id = None
        if member_raw:
            try:
                member_id = int(member_raw)
            except Exception:
                raise ApiError(400, "Некорректный участник")
            if not st.get_member(chat_id, member_id):
                raise ApiError(400, "Участник не найден в банке")
        ym = (qp.get("ym") or "").strip() or None
        if ym and not (len(ym) == 7 and ym[4] == "-" and ym[:4].isdigit()
                       and ym[5:].isdigit() and 1 <= int(ym[5:]) <= 12):
            raise ApiError(400, "Некорректный месяц")
        q = (qp.get("q") or "").strip()[:80] or None
        try:
            limit = max(1, min(200, int(qp.get("limit") or 50)))
            offset = max(0, int(qp.get("offset") or 0))
        except Exception:
            limit, offset = 50, 0
        rows = st.history_filtered(chat_id, kind, member_id, ym, q, limit, offset)
        names = {m["user_id"]: _label(m) for m in st.list_members(chat_id)}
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
        try:
            entry_id = int(request.query_params.get("entry_id"))
        except Exception:
            raise ApiError(400, "Не указана запись")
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
        names = {m["user_id"]: _label(m) for m in st.list_members(chat_id)}
        csv_bytes = extras.history_to_csv(st.all_entries(chat_id), names)
        return Response(
            content=csv_bytes,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="bank-history.csv"'},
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
        rates = await _rates(st)
        data = statement_mod.build_statement(
            st, chat_id, int(user["id"]), rates, ym=ym, currency=cur)
        if fmt == "json":
            data["text"] = statement_mod.render_statement(data, html_mode=False)
            data["html"] = statement_mod.render_statement(data, html_mode=True)
            return data
        if fmt in ("text", "txt"):
            text = statement_mod.render_statement(data, html_mode=False)
            fname = "statement-all.txt" if ym is None else f"statement-{ym}.txt"
            return Response(
                content=text,
                media_type="text/plain; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{fname}"'},
            )
        csv_bytes = statement_mod.statement_to_csv(data)
        fname = "statement-all.csv" if ym is None else f"statement-{ym}.csv"
        return Response(
            content=csv_bytes,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    except ApiError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except RatesUnavailable:
        return JSONResponse({"error": "rates unavailable"}, status_code=503)


@app.post("/api/statement_send")
async def api_statement_send(request: Request):
    return await _api_action(request, "statement_send")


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


@app.post("/api/update")
async def api_update(request: Request):
    return await _api_action(request, "update")


@app.post("/api/restore")
async def api_restore(request: Request):
    return await _api_action(request, "restore")


@app.post("/api/settle_all")
async def api_settle_all(request: Request):
    return await _api_action(request, "settle_all")


@app.post("/api/remind")
async def api_remind(request: Request):
    return await _api_action(request, "remind")


@app.post("/api/reminder_style")
async def api_reminder_style(request: Request):
    return await _api_action(request, "reminder_style")


@app.post("/api/receipt")
async def api_receipt_set(request: Request):
    return await _api_action(request, "receipt")


@app.post("/api/template/add")
async def api_template_add(request: Request):
    return await _api_action(request, "template_add")


@app.post("/api/template/delete")
async def api_template_delete(request: Request):
    return await _api_action(request, "template_delete")


@app.post("/api/recurring/add")
async def api_recurring_add(request: Request):
    return await _api_action(request, "recurring_add")


@app.post("/api/recurring/delete")
async def api_recurring_delete(request: Request):
    return await _api_action(request, "recurring_delete")


@app.post("/api/link")
async def api_link(request: Request):
    return await _api_action(request, "link")


@app.post("/api/currency")
async def api_currency(request: Request):
    return await _api_action(request, "currency")


@app.post("/api/leave")
async def api_leave(request: Request):
    return await _api_action(request, "leave")


@app.get("/api/cron")
async def api_cron(request: Request):
    secret = os.environ.get("CRON_SECRET", "")
    if secret:
        provided = request.headers.get("authorization", "")
        if not hmac.compare_digest(provided, f"Bearer {secret}"):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    try:
        ptb_app = await _ensure_initialized()
        result = await botmod.run_housekeeping(ptb_app, force=True)
        return {"ok": True, "result": result}
    except Exception as exc:
        log.exception("cron housekeeping failed")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)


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
