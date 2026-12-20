"""/jewish — общий банк трат для группового чата.

Команды: /jewish (панель), /jewish <товар сумма валюта>, /add, /balance,
/join, /help. Трата делится поровну между участниками банка; участник с
привязкой платит через своего плательщика; третью лицо может закрыть
чужой долг (подарок: долг списывается). Суммы хранятся в USD-центах по
курсу на момент траты, каждый видит суммы в своей валюте.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import time
from datetime import datetime

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from money import (
    CURRENCIES,
    RatesUnavailable,
    format_money,
    format_signed,
    from_base_cents,
    parse_expense_text,
    parse_simple_amount,
    to_base_cents,
)
from store import BankFullError, Store, simplify_debts

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("jewish")

HISTORY_PAGE = 8
STATE_TTL = 10 * 60
STATE_KIND = "fsm"
# Public base URL of the Mini App (no trailing slash). Set from WEBAPP_URL /
# APP_URL env or by the webhook layer (app.py) from the request Host.
WEBAPP_URL = ""


def set_webapp_base(url: str = ""):
    global WEBAPP_URL
    env_url = (os.environ.get("WEBAPP_URL") or os.environ.get("APP_URL") or "").rstrip("/")
    WEBAPP_URL = env_url or (url or "").rstrip("/")


BOT_USERNAME = ""


def set_bot_username(name: str = ""):
    global BOT_USERNAME
    BOT_USERNAME = (name or "").lstrip("@")


def webapp_start_param(chat_id: int) -> str:
    """Encode chat_id for t.me ?startapp= (allowed: A-Za-z0-9_-).

    Group ids are negative (-100...); a leading '-' is fragile in links,
    so encode as g<abs> for groups and p<id> otherwise. The Mini App
    decodes both this form and a raw signed integer.
    """
    return f"g{abs(int(chat_id))}" if int(chat_id) < 0 else f"p{int(chat_id)}"


def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


# ---------------------------------------------------------------- helpers
def store(ctx: ContextTypes.DEFAULT_TYPE) -> Store:
    return ctx.application.bot_data["store"]


def get_state(st: Store, chat_id: int, user_id: int):
    state = st.get_draft(chat_id, user_id, STATE_KIND)
    if not state:
        return None
    if time.time() - float(state.get("ts", 0)) > STATE_TTL:
        st.delete_draft(chat_id, user_id, STATE_KIND)
        return None
    return state


def set_state(st: Store, chat_id: int, user_id: int, state: dict):
    payload = dict(state)
    payload["ts"] = time.time()
    st.set_draft(chat_id, user_id, STATE_KIND, payload)


def esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


def display_name(user) -> str:
    name = (getattr(user, "first_name", None) or "").strip()
    if getattr(user, "last_name", None):
        name = (name + " " + user.last_name).strip()
    if not name:
        username = getattr(user, "username", None)
        name = ("@" + username) if username else str(user.id)
    return name[:60]


def member_label(member: dict, uid: int = None) -> str:
    uid = member["user_id"] if uid is None else uid
    name = member.get("display_name") or ""
    username = member.get("username")
    if username:
        return "@" + username
    return name or str(uid)


def name_map(st: Store, chat_id: int):
    return {m["user_id"]: member_label(m) for m in st.list_members(chat_id)}


def name_of(names: dict, uid) -> str:
    return names.get(uid, str(uid))


def short(text: str, limit: int = 18) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def fmt_in(cents_base: int, code: str, rates: dict) -> str:
    return format_money(from_base_cents(cents_base, code, rates), code)


def fmt_signed_in(cents_base: int, code: str, rates: dict) -> str:
    return format_signed(from_base_cents(cents_base, code, rates), code)


def viewer_currency(st: Store, chat_id: int, user_id: int) -> str:
    member = st.get_member(chat_id, user_id)
    return member["currency"] if member and member.get("currency") in CURRENCIES else "USD"


async def get_rates(ctx: ContextTypes.DEFAULT_TYPE, required: bool = False):
    st = store(ctx)
    cached = st.get_rates()
    if cached:
        return cached
    try:
        rates = await asyncio.to_thread(__import__("money").fetch_rates)
        st.set_rates(rates)
        return rates
    except Exception:
        cached = st.get_rates_any()
        if cached:
            return cached
        if required:
            raise RatesUnavailable("rates unavailable")
        return {"USD": 1.0, "EUR": 0.92, "GEL": 2.7, "UAH": 41.0}


def menu_keyboard(is_member: bool, currency: str, chat_id=None):
    rows = []
    if not is_member:
        rows.append([InlineKeyboardButton("✅ Вступить в общий банк", callback_data="join")])
    else:
        rows.append([InlineKeyboardButton("➕ Добавить трату", callback_data="add")])
    rows.append([
        InlineKeyboardButton("💰 Балансы", callback_data="view:balances"),
        InlineKeyboardButton("🧾 История", callback_data="view:history:0"),
    ])
    if is_member:
        rows.append([
            InlineKeyboardButton("💸 Оплатить долг", callback_data="settle"),
            InlineKeyboardButton("🔗 Привязка", callback_data="link"),
        ])
        rows.append([
            InlineKeyboardButton("📌 Повесить долг", callback_data="debt"),
            InlineKeyboardButton("👥 Участники", callback_data="view:members"),
        ])
        rows.append([
            InlineKeyboardButton(f"🌍 Валюта: {currency}", callback_data="view:currency"),
            InlineKeyboardButton("📖 Инструкция", callback_data="view:instruction"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("👥 Участники", callback_data="view:members"),
            InlineKeyboardButton(f"🌍 Валюта: {currency}", callback_data="view:currency"),
        ])
        rows.append([
            InlineKeyboardButton("📖 Инструкция", callback_data="view:instruction"),
        ])
    # NOTE: web_app buttons (inline AND reply-keyboard) are private-chat
    # only in Telegram ("Web app buttons can be used in private chats
    # only"). In groups the Mini App is launched via a direct t.me link
    # with startapp=<chat_id> (requires Main Mini App set at BotFather)
    # or via the bot Menu Button.
    if BOT_USERNAME and chat_id is not None:
        rows.append([InlineKeyboardButton(
            "🌐 Открыть банк",
            url=f"https://t.me/{BOT_USERNAME}?startapp={webapp_start_param(chat_id)}")])
    return InlineKeyboardMarkup(rows)


def render_main(st: Store, chat_id: int, viewer_id: int, rates: dict):
    bank = st.get_bank(chat_id) or {}
    members = st.list_members(chat_id)
    member = st.get_member(chat_id, viewer_id)
    currency = viewer_currency(st, chat_id, viewer_id)
    lines = [
        "💎 <b>Общий банк</b>" + (f" · {esc(bank['title'])}" if bank.get("title") else ""),
        f"👥 В банке: {len(members)}/{st.max_members}",
    ]
    if member:
        bal = st.balances(chat_id).get(viewer_id, 0)
        lines.append(f"💼 Твой баланс: <b>{fmt_signed_in(bal, currency, rates)}</b>")
        if bal > 0:
            lines.append("Тебе должны — ты в плюсе 🙂")
        elif bal < 0:
            lines.append("Ты должен банку — закрой кнопкой «💸 Оплатить долг»")
        else:
            lines.append("Всё в ноль 🎉")
    else:
        lines.append("")
        lines.append("👋 Ты ещё не в банке. Нажми «✅ Вступить в общий банк» — и новые траты поделятся и на тебя.")
    total = st.total_expenses_base(chat_id)
    if total:
        lines.append(f"📊 Всего потрачено: {fmt_in(total, currency, rates)}")
    lines.append("")
    if WEBAPP_URL or BOT_USERNAME:
        lines.append("<i>🌐 Удобнее всего — в Mini App: кнопка «🌐 Открыть банк» ниже или «💎 Банк» в меню бота.</i>")
    else:
        lines.append("<i>Траты делятся поровну между участниками. Суммы видны каждому в его валюте.</i>")
    return "\n".join(lines), menu_keyboard(member is not None, currency, chat_id)


def render_balances(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    members = st.list_members(chat_id)
    balances = st.balances(chat_id)
    lines = [f"💰 <b>Балансы</b> <i>(в {currency}, по текущему курсу)</i>", ""]
    ordered = sorted(members, key=lambda m: -balances.get(m["user_id"], 0))
    for m in ordered:
        bal = balances.get(m["user_id"], 0)
        label = member_label(m)
        mark = " &larr; ты" if m["user_id"] == viewer_id else ""
        if bal > 0:
            note = "ему должны"
        elif bal < 0:
            note = "должен"
        else:
            note = "в ноль"
        line = f"• {esc(label)}: <b>{fmt_signed_in(bal, currency, rates)}</b> ({note}){mark}"
        if m.get("link_payer"):
            payer = next((x for x in members if x["user_id"] == m["link_payer"]), None)
            if payer:
                line += f"\n  🔗 платит за него {esc(member_label(payer))}"
        lines.append(line)
    transfers = simplify_debts(balances)
    if transfers:
        lines.append("")
        lines.append("↔️ <b>Проще всего так:</b>")
        for debtor, creditor, cents in transfers:
            names = {m["user_id"]: member_label(m) for m in members}
            lines.append(
                f"• {esc(name_of(names, debtor))} → {esc(name_of(names, creditor))}: "
                f"{fmt_in(cents, currency, rates)}"
            )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Меню", callback_data="menu")]])
    return "\n".join(lines), kb


def _entry_kind_text(r, names: dict) -> str:
    if r["kind"] == "settlement":
        return f"закрытие долга {name_of(names, r['debtor'])}"
    if r["kind"] == "debt":
        return f"долг {name_of(names, r['debtor'])} → {name_of(names, r['payer'])}"
    return f"трата «{r['title']}»"


def render_history(st: Store, chat_id: int, viewer_id: int, offset: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    total = st.history_count(chat_id)
    if total and offset >= total:
        offset = ((total - 1) // HISTORY_PAGE) * HISTORY_PAGE
    rows = st.history(chat_id, HISTORY_PAGE, offset)
    lines = [f"🧾 <b>История</b> <i>(суммы {currency})</i>", ""]
    if not rows:
        lines.append("Пока пусто. Добавь первую трату кнопкой «➕ Добавить трату».")
    for r in rows:
        when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m %H:%M")
        base_usd = fmt_in(r["amount_base"], "USD", rates)
        if r["kind"] == "settlement":
            lines.append(
                f"💸 <b>{esc(name_of(names, r['payer']))}</b> закрыл(а) долг "
                f"<b>{esc(name_of(names, r['debtor']))}</b>: {base_usd} · {when}"
            )
        elif r["kind"] == "debt":
            original = format_money(r["amount_minor"], r["currency"])
            approx = ""
            if r["currency"] != currency:
                approx = f" ≈ {fmt_in(r['amount_base'], currency, rates)}"
            title = r.get("title") or "Долг"
            prefix = "📌" if title == "Долг" else f"📌 {esc(title)}:"
            lines.append(
                f"{prefix} <b>{esc(name_of(names, r['debtor']))}</b> должен(на) "
                f"<b>{esc(name_of(names, r['payer']))}</b> — <b>{original}</b>{approx} · {when}"
            )
        else:
            original = format_money(r["amount_minor"], r["currency"])
            approx = ""
            if r["currency"] != currency:
                approx = f" ≈ {fmt_in(r['amount_base'], currency, rates)}"
            lines.append(
                f"🛒 {esc(r['title'])} — <b>{original}</b>{approx}\n"
                f"   платил(а) {esc(name_of(names, r['payer']))} · {when}"
            )
    page = offset // HISTORY_PAGE
    pages = max(1, (total + HISTORY_PAGE - 1) // HISTORY_PAGE)
    lines.append(f"\nСтраница {page + 1}/{pages}")
    out_rows = []
    if total:
        out_rows.append([InlineKeyboardButton(
            "🗑 Удалить запись", callback_data=f"del:list:{offset}")])
    buttons = []
    if offset > 0:
        buttons.append(InlineKeyboardButton("⬅️ Раньше", callback_data=f"view:history:{offset - HISTORY_PAGE}"))
    if offset + HISTORY_PAGE < total:
        buttons.append(InlineKeyboardButton("➡️ Позже", callback_data=f"view:history:{offset + HISTORY_PAGE}"))
    buttons.append(InlineKeyboardButton("↩️ Меню", callback_data="menu"))
    out_rows.append(buttons)
    return "\n".join(lines), InlineKeyboardMarkup(out_rows)


def render_history_delete_list(st: Store, chat_id: int, viewer_id: int, offset: int, rates: dict):
    names = name_map(st, chat_id)
    total = st.history_count(chat_id)
    if total and offset >= total:
        offset = ((total - 1) // HISTORY_PAGE) * HISTORY_PAGE
    rows = st.history(chat_id, HISTORY_PAGE, offset)
    lines = [
        "🗑 <b>Удалить запись из истории</b>",
        "",
        "Выбери запись — она исчезнет, а балансы пересчитаются автоматически.",
        "",
    ]
    if not rows:
        lines.append("В истории пока нечего удалять.")
    buttons = []
    for r in rows:
        when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m")
        desc = _entry_kind_text(r, names)
        lines.append(f"• №{r['id']} · {esc(desc)} · {when}")
        buttons.append([InlineKeyboardButton(
            short(f"🗑 №{r['id']} · {desc}", 56),
            callback_data=f"del:confirm:{r['id']}:{offset}")])
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton("⬅️ Раньше", callback_data=f"del:list:{offset - HISTORY_PAGE}"))
    if offset + HISTORY_PAGE < total:
        nav.append(InlineKeyboardButton("➡️ Позже", callback_data=f"del:list:{offset + HISTORY_PAGE}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("↩️ Назад к истории", callback_data=f"view:history:{offset}")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_history_delete_confirm(st: Store, chat_id: int, viewer_id: int,
                                  entry_id: int, offset: int, rates: dict):
    names = name_map(st, chat_id)
    r = st.get_entry(chat_id, entry_id)
    if not r:
        return None, None
    desc = _entry_kind_text(r, names)
    desc = desc[:1].upper() + desc[1:]
    if r["kind"] == "settlement":
        warn = "Долг вернётся в балансы участников."
    elif r["kind"] == "debt":
        warn = "Балансы должника и получателя пересчитаются."
    else:
        warn = "Доли участников пересчитаются."
    text = (
        f"🗑 <b>Удалить запись №{r['id']}</b>\n\n"
        f"{esc(desc)}\n\n"
        f"⚠️ {warn} Действие нельзя отменить."
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Да, удалить", callback_data=f"del:yes:{r['id']}:{offset}"),
        InlineKeyboardButton("↩️ Отмена", callback_data=f"del:list:{offset}"),
    ]])
    return text, kb


def render_debt_debtor(st: Store, chat_id: int, viewer_id: int, rates: dict):
    members = st.list_members(chat_id)
    lines = [
        "📌 <b>Повесить долг на участника</b>",
        "",
        "Долг ляжет только на выбранного человека — остальных это не коснётся.",
        "Сначала выбери, <b>кто должен</b>:",
    ]
    buttons = []
    for m in members:
        mark = " (ты)" if m["user_id"] == viewer_id else ""
        buttons.append([InlineKeyboardButton(
            f"{member_label(m)}{mark}", callback_data=f"debt:who:{m['user_id']}")])
    buttons.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_debt_creditor(st: Store, chat_id: int, viewer_id: int,
                         debtor_id: int, rates: dict):
    members = st.list_members(chat_id)
    names = name_map(st, chat_id)
    lines = [
        "📌 <b>Повесить долг на участника</b>",
        "",
        f"Должник: <b>{esc(name_of(names, debtor_id))}</b>",
        "Теперь выбери, <b>кому он должен</b>:",
    ]
    buttons = []
    for m in members:
        if m["user_id"] == debtor_id:
            continue
        mark = " (ты)" if m["user_id"] == viewer_id else ""
        buttons.append([InlineKeyboardButton(
            f"{member_label(m)}{mark}",
            callback_data=f"debt:cred:{debtor_id}:{m['user_id']}")])
    buttons.append([InlineKeyboardButton("↩️ Назад", callback_data="debt")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_members(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    members = st.list_members(chat_id)
    balances = st.balances(chat_id)
    lines = [f"👥 <b>Участники</b> ({len(members)}/{st.max_members})", ""]
    if not members:
        lines.append("Пока никого. Нажми «Вступить в общий банк».")
    for i, m in enumerate(members, 1):
        bal = balances.get(m["user_id"], 0)
        extra = ""
        if m.get("link_payer"):
            payer = next((x for x in members if x["user_id"] == m["link_payer"]), None)
            if payer:
                extra = f" · 🔗 платит {esc(member_label(payer))}"
        lines.append(
            f"{i}. {esc(member_label(m))} — {fmt_signed_in(bal, currency, rates)}{extra}"
        )
    buttons = []
    if st.get_member(chat_id, viewer_id):
        buttons.append(InlineKeyboardButton("🚪 Покинуть банк", callback_data="leave"))
    buttons.append(InlineKeyboardButton("↩️ Меню", callback_data="menu"))
    return "\n".join(lines), InlineKeyboardMarkup([buttons])


def render_currency(st: Store, chat_id: int, viewer_id: int):
    current = viewer_currency(st, chat_id, viewer_id)
    rows = []
    codes = list(CURRENCIES.keys())
    for i in range(0, len(codes), 2):
        row = []
        for code in codes[i:i + 2]:
            mark = " ✅" if code == current else ""
            row.append(InlineKeyboardButton(
                f"{code} {CURRENCIES[code]}{mark}", callback_data=f"cur:{code}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    text = (
        "🌍 <b>Твоя валюта отображения</b>\n\n"
        "Суммы в панелях и балансах будут показаны в этой валюте. "
        "Записывать траты можно в любой из четырёх — курс зафиксируется в момент записи."
    )
    return text, InlineKeyboardMarkup(rows)


INSTRUCTION_TEXT = (
    "📖 <b>Как работает общий банк</b>\n\n"
    "🌐 <b>Самый удобный способ — Mini App.</b> На панели /jewish нажми "
    "«🌐 Открыть банк» (или кнопку «💎 Банк» в меню бота): там в одном экране "
    "траты, балансы, долги, привязки и история, а суммы показаны в твоей валюте.\n\n"
    "<b>1. Вступи в банк</b>\n"
    "На панели /jewish нажми «✅ Вступить в общий банк» (в банке до 5 человек). "
    "С этого момента новые траты делятся и на тебя.\n\n"
    "<b>2. Добавь трату</b>\n"
    "Кнопка «➕ Добавить трату» или одной командой: "
    "<code>/jewish Продукты 120 GEL</code>\n"
    "Формат: товар + сумма + валюта — <code>Такси 45$</code>, <code>Ужин 300 грн</code>, "
    "<code>Coffee $12.50</code>. Потом проверь карточку, при необходимости смени, кто платил, "
    "и нажми «✅ Добавить». Сумма поделится поровну между всеми участниками.\n\n"
    "<b>3. Валюта 🌍</b>\n"
    "Каждый выбирает свою валюту отображения (USD, EUR, GEL, UAH). Писать траты можно "
    "в любой из четырёх — курс зафиксируется в момент записи.\n\n"
    "<b>4. Балансы 💰</b>\n"
    "<code>+</code> — тебе должны, <code>−</code> — ты должен. Внизу — подсказка, "
    "кто кому переводит одной суммой.\n\n"
    "<b>5. Оплатить долг 💸</b>\n"
    "Можно погасить свой долг или закрыть долг другого человека (полностью или частично). "
    "Чужой долг списывается как подарок — баланс плательщика не меняется.\n\n"
    "<b>📌 Повесить долг на участника</b>\n"
    "Кнопка «📌 Повесить долг»: выбери, кто должен и кому, и сумму — сумма ляжет "
    "только на выбранного человека, остальных это не коснётся.\n\n"
    "<b>6. Привязка 🔗</b>\n"
    "Привяжи участника к другому: доли привязанного автоматически платит его плательщик "
    "(«платит за двоих»).\n\n"
    "<b>Прочее</b>\n"
    "🧾 История — последние траты и оплаты; любую запись можно удалить кнопкой "
    "«🗑 Удалить запись» (балансы пересчитаются). 👥 Участники — состав и кнопка выхода "
    "(выйти можно только при нулевом балансе). Команды: /balance, /join, /help.\n\n"
    "⚙️ Если бот не видит твой ответ на запрос суммы — отвечай <b>реплаем</b> на сообщение бота "
    "или отключи прайваси у @BotFather (/setprivacy → Disable)."
)


def render_instruction():
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Меню", callback_data="menu")]])
    return INSTRUCTION_TEXT, kb


def render_leave_confirm():
    text = "🚪 <b>Выйти из банка?</b>\n\nВыйти можно только при балансе 0."
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🚪 Да, выйти", callback_data="leave:yes"),
        InlineKeyboardButton("↩️ Отмена", callback_data="view:members"),
    ]])
    return text, kb


# -------------------------------------------------------------- panel I/O
async def edit_message(query_or_message, text, kb):
    try:
        if hasattr(query_or_message, "edit_message_text"):
            await query_or_message.edit_message_text(
                text, reply_markup=kb, parse_mode="HTML")
        else:
            await query_or_message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def show_panel(ctx, chat_id: int, viewer_id: int, screen="main", offset=0):
    st = store(ctx)
    st.ensure_bank(chat_id, None)
    rates = await get_rates(ctx)
    if screen == "balances":
        text, kb = render_balances(st, chat_id, viewer_id, rates)
    elif screen == "history":
        text, kb = render_history(st, chat_id, viewer_id, offset, rates)
    elif screen == "members":
        text, kb = render_members(st, chat_id, viewer_id, rates)
    elif screen == "currency":
        text, kb = render_currency(st, chat_id, viewer_id)
    elif screen == "instruction":
        text, kb = render_instruction()
    else:
        text, kb = render_main(st, chat_id, viewer_id, rates)
    bot = ctx.application.bot
    panel_id = get_user_panel_id(st, chat_id, viewer_id)
    if panel_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=panel_id,
                text=text, reply_markup=kb, parse_mode="HTML")
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    msg = await bot.send_message(
        chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")
    set_user_panel_id(st, chat_id, viewer_id, msg.message_id)


def get_user_panel_id(st: Store, chat_id: int, user_id: int):
    """Each member has their OWN panel message (stored as a bot_draft);
    navigating it never changes anyone else's screen."""
    draft = st.get_draft(chat_id, user_id, f"panel:{user_id}")
    if draft and draft.get("message_id"):
        return int(draft["message_id"])
    return None


def set_user_panel_id(st: Store, chat_id: int, user_id: int, message_id: int):
    st.set_draft(chat_id, user_id, f"panel:{user_id}", {"message_id": int(message_id)})


async def edit_user_panel(ctx, chat_id: int, user_id: int, text, kb):
    """Edit this user's own panel in place. Returns its id or None."""
    panel_id = get_user_panel_id(store(ctx), chat_id, user_id)
    if panel_id:
        try:
            await ctx.application.bot.edit_message_text(
                chat_id=chat_id, message_id=panel_id,
                text=text, reply_markup=kb, parse_mode="HTML")
            return panel_id
        except Exception:
            pass  # panel too old/deleted: caller falls back to a reply
    return None


async def send_as_user_panel(update, ctx, text, kb=None):
    """Show text on the caller's own panel; send a new personal message
    only if they have no editable panel yet. Returns the message id."""
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    edited = await edit_user_panel(ctx, chat_id, user_id, text, kb)
    if edited:
        return edited
    msg = await update.effective_message.reply_text(
        text, reply_markup=kb, parse_mode="HTML")
    set_user_panel_id(store(ctx), chat_id, user_id, msg.message_id)
    return msg.message_id


async def require_member(ctx, chat_id, user_id) -> bool:
    return store(ctx).get_member(chat_id, user_id) is not None


def clear_state(st: Store, chat_id: int, user_id: int):
    st.delete_draft(chat_id, user_id, STATE_KIND)


# --------------------------------------------------------- expense drafting
def render_expense_confirm(st: Store, chat_id: int, draft: dict, rates: dict, viewer_id: int):
    currency = viewer_currency(st, chat_id, viewer_id)
    members = st.list_members(chat_id)
    names = {m["user_id"]: member_label(m) for m in members}
    payer_id = draft["payer"]
    original = format_money(draft["amount_minor"], draft["currency"])
    lines = [
        "🧾 <b>Подтверди трату</b>",
        "",
        f"🛒 {esc(draft['title'])}",
        f"💵 {original}" + (
            f" ≈ {fmt_in(draft['amount_base'], currency, rates)}"
            if draft["currency"] != currency else ""
        ),
        f"👤 Платил(а): <b>{esc(name_of(names, payer_id))}</b>",
        f"👥 Делим на {len(members)} чел. поровну"
        + ("" if len(members) >= st.max_members else f" (сейчас в банке {len(members)})"),
    ]
    linked = [m for m in members if m.get("link_payer")]
    if linked:
        notes = []
        for m in linked:
            payer = next((x for x in members if x["user_id"] == m["link_payer"]), None)
            if payer:
                notes.append(f"{esc(member_label(m))} → {esc(member_label(payer))}")
        if notes:
            lines.append("🔗 Доли с привязкой: " + ", ".join(notes))
    lines.append("")
    lines.append("Выбери, кто платил, и нажми «Добавить».")
    rows = []
    row = []
    for m in members:
        mark = " ✅" if m["user_id"] == payer_id else ""
        row.append(InlineKeyboardButton(
            f"{short(member_label(m), 14)}{mark}",
            callback_data=f"exp:payer:{m['user_id']}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("✅ Добавить трату", callback_data="exp:confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="exp:cancel"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_expense_draft(ctx, chat_id, user_id, text):
    """Returns (draft, rates) or raises ValueError with user-facing text."""
    st = store(ctx)
    member = st.get_member(chat_id, user_id)
    if not member:
        raise ValueError("Ты не в банке. Сначала нажми «Вступить в общий банк» в /jewish")
    default_currency = member.get("currency") or "USD"
    title, minor, code = parse_expense_text(text, default_currency)
    rates = await get_rates(ctx, required=True)
    payer = member.get("link_payer") or user_id
    if not st.get_member(chat_id, payer):
        payer = user_id
    draft = {
        "title": title,
        "amount_minor": minor,
        "currency": code,
        "amount_base": to_base_cents(minor, code, rates),
        "payer": payer,
        "added_by": user_id,
    }
    return draft, rates


def expense_prompt():
    text = (
        "➕ <b>Новая трата</b>\n\n"
        "Напиши одной строкой товар и сумму с валютой, например:\n"
        "<code>Продукты 120 GEL</code>\n"
        "<code>Такси — 45$</code>\n"
        "<code>Ужин 300 грн</code>\n"
        "<code>Coffee $12.50</code>\n\n"
        "💡 Ответь <b>реплаем</b> на это сообщение (так работает даже с включённым privacy mode)."
    )
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Отмена", callback_data="exp:cancel")]])
    return text, kb


async def start_expense_prompt(update, ctx):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    st = store(ctx)
    st.ensure_bank(chat_id, update.effective_chat.title)
    if not await require_member(ctx, chat_id, user_id):
        await show_panel(ctx, chat_id, user_id, "main")
        return
    text, kb = expense_prompt()
    prompt_id = await send_as_user_panel(update, ctx, text, kb)
    set_state(st, chat_id, user_id, {
        "step": "expense_input", "prompt_message_id": prompt_id})


# ------------------------------------------------------------- settlements
def render_settle_debtors(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    balances = st.balances(chat_id)
    members = st.list_members(chat_id)
    debtors = [m for m in members if balances.get(m["user_id"], 0) < 0]
    lines = ["💸 <b>Оплатить долг</b>", "", "Чей долг закрываем?"]
    rows = []
    for m in debtors:
        debt = -balances[m["user_id"]]
        label = f"{short(member_label(m), 12)} — {fmt_in(debt, currency, rates)}"
        rows.append([InlineKeyboardButton(label, callback_data=f"set:debtor:{m['user_id']}")])
    if not rows:
        lines.append("Долгов нет 🎉")
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_settle_payers(st: Store, chat_id: int, draft: dict):
    members = st.list_members(chat_id)
    names = {m["user_id"]: member_label(m) for m in members}
    text = (
        "💸 <b>Оплатить долг</b>\n\n"
        f"Долг закрывает: <b>{esc(name_of(names, draft['debtor']))}</b>\n"
        "Кто платит? (можно за другого — его доля спишется как подарок, баланс плательщика не меняется)"
    )
    rows = []
    row = []
    for m in members:
        mark = " ✅" if m["user_id"] == draft.get("payer") else ""
        row.append(InlineKeyboardButton(
            f"{short(member_label(m), 14)}{mark}",
            callback_data=f"set:payer:{m['user_id']}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return text, InlineKeyboardMarkup(rows)


def render_settle_amount(st: Store, chat_id: int, viewer_id: int, draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    debt = -st.balances(chat_id).get(draft["debtor"], 0)
    text = (
        "💸 <b>Оплатить долг</b>\n\n"
        f"Долг <b>{esc(name_of(names, draft['debtor']))}</b>: "
        f"<b>{fmt_in(max(debt, 0), currency, rates)}</b>\n"
        f"Платит <b>{esc(name_of(names, draft['payer']))}</b>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"✅ Погасить полностью ({fmt_in(max(debt, 0), currency, rates)})",
            callback_data="set:full")],
        [InlineKeyboardButton("✏️ Другая сумма…", callback_data="set:custom")],
        [InlineKeyboardButton("↩️ Меню", callback_data="menu")],
    ])
    return text, kb


def render_settle_confirm(st: Store, chat_id: int, viewer_id: int, draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    text = (
        "💸 <b>Подтвердить оплату долга</b>\n\n"
        f"{esc(name_of(names, draft['payer']))} закрывает долг "
        f"{esc(name_of(names, draft['debtor']))} на "
        f"<b>{fmt_in(draft['amount_base'], currency, rates)}</b>\n\n"
        "Долг спишется, кредиторам вернутся их суммы."
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Подтвердить", callback_data="set:confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="set:cancel"),
    ]])
    return text, kb


# ------------------------------------------------------------------- link
def render_link_who(st: Store, chat_id: int, viewer_id: int):
    members = st.list_members(chat_id)
    names = {m["user_id"]: member_label(m) for m in members}
    lines = [
        "🔗 <b>Привязка плательщика</b>", "",
        "Траты привязанного человека автоматически платит другой участник — "
        "его доля уходит тому, кто за него платит.",
    ]
    linked = [m for m in members if m.get("link_payer")]
    if linked:
        lines.append("")
        lines.append("Сейчас связано:")
        for m in linked:
            payer = next((x for x in members if x["user_id"] == m["link_payer"]), None)
            if payer:
                lines.append(
                    f"• {esc(member_label(m))} платит через {esc(member_label(payer))}")
    lines.append("")
    lines.append("Кого привязать?")
    rows = []
    for m in members:
        rows.append([InlineKeyboardButton(
            short(member_label(m), 24), callback_data=f"lnk:who:{m['user_id']}")])
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_link_payer(st: Store, chat_id: int, who_id: int):
    members = st.list_members(chat_id)
    names = {m["user_id"]: member_label(m) for m in members}
    who = st.get_member(chat_id, who_id)
    text = (
        "🔗 <b>Привязка плательщика</b>\n\n"
        f"За {esc(member_label(who) if who else str(who_id))} будет платить:"
    )
    rows = []
    for m in members:
        if m["user_id"] == who_id:
            continue
        rows.append([InlineKeyboardButton(
            short(member_label(m), 24), callback_data=f"lnk:payer:{who_id}:{m['user_id']}")])
    if who and who.get("link_payer"):
        rows.append([InlineKeyboardButton(
            "✖️ Снять привязку", callback_data=f"lnk:off:{who_id}")])
    rows.append([InlineKeyboardButton("↩️ К выбору участника", callback_data="link")])
    return text, InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- commands
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if getattr(chat, "type", "") == "private":
        kb = None
        if WEBAPP_URL:
            # web_app inline buttons are allowed in private chats.
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                "💎 Открыть банк", web_app=WebAppInfo(url=f"{WEBAPP_URL}/"))]])
        lines = [
            "👋 <b>Привет! Я помогаю делить общие траты.</b>",
            "",
            "Добавь меня в группу и напиши там <code>/jewish</code> — "
            "все участники вступят в общий банк, а я буду считать, кто кому сколько должен.",
            "",
            "🧾 Траты делятся поровну, суммы каждый видит в своей валюте "
            "(USD, EUR, GEL, UAH), а долг можно закрыть за себя или за другого.",
        ]
        if kb:
            lines.append("")
            lines.append("Открыть свои банки можно кнопкой ниже или «💎 Банк» в меню.")
        await update.effective_message.reply_text(
            "\n".join(lines), reply_markup=kb, parse_mode="HTML")
        return
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "main")


async def cmd_jewish(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    st = store(ctx)
    st.ensure_bank(chat.id, chat.title)
    args = " ".join(ctx.args or []).strip()
    if args:
        # /jewish Продукты 120 GEL  -> draft confirm
        try:
            draft, rates = await build_expense_draft(ctx, chat.id, user.id, args)
        except ValueError as exc:
            await update.effective_message.reply_text(
                f"🤔 Не разобрал трату: {esc(str(exc))}\n\n"
                "Пиши так: <code>/jewish Продукты 120 GEL</code>\n"
                "Или открой Mini App — кнопка «🌐 Открыть банк» на панели.",
                parse_mode="HTML")
            return
        except RatesUnavailable:
            await update.effective_message.reply_text(
                "⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        set_state(st, chat.id, user.id, {"step": "expense_draft", "draft": draft})
        text, kb = render_expense_confirm(st, chat.id, draft, rates, user.id)
        await send_as_user_panel(update, ctx, text, kb)
        return
    await show_panel(ctx, chat.id, user.id, "main")


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = " ".join(ctx.args or []).strip()
    if args:
        ctx.args = [args]
        await cmd_jewish(update, ctx)
    else:
        await start_expense_prompt(update, ctx)


async def cmd_balance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "balances")


async def cmd_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    st = store(ctx)
    st.ensure_bank(chat.id, chat.title)
    try:
        st.join(chat.id, user.id, user.username, display_name(user))
    except BankFullError as exc:
        await update.effective_message.reply_text(f"⚠️ {exc}")
        return
    await show_panel(ctx, chat.id, user.id, "main")


HELP_TEXT = INSTRUCTION_TEXT


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP_TEXT, parse_mode="HTML")


# ------------------------------------------------------------------ text
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if not message or not message.text:
        return
    st = store(ctx)
    state = get_state(st, chat.id, user.id)
    if not state:
        return
    # In groups with privacy mode only replies to the bot / commands arrive,
    # which is exactly the flow we want.
    try:
        await message.delete()
    except Exception:
        pass

    if state.get("step") == "expense_input":
        try:
            draft, rates = await build_expense_draft(ctx, chat.id, user.id, message.text)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}", parse_mode="HTML")
            return
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        set_state(st, chat.id, user.id, {"step": "expense_draft", "draft": draft})
        text, kb = render_expense_confirm(st, chat.id, draft, rates, user.id)
        prompt_id = state.get("prompt_message_id")
        sent = False
        if prompt_id:
            try:
                await ctx.application.bot.edit_message_text(
                    chat_id=chat.id, message_id=prompt_id, text=text,
                    reply_markup=kb, parse_mode="HTML")
                sent = True
            except BadRequest:
                sent = False
        if not sent:
            await message.reply_text(text, reply_markup=kb, parse_mode="HTML")

    elif state.get("step") == "settle_custom":
        draft = state.get("draft") or {}
        member = st.get_member(chat.id, user.id)
        default_currency = (member or {}).get("currency") or "USD"
        try:
            minor, code = parse_simple_amount(message.text, default_currency)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        try:
            rates = await get_rates(ctx, required=True)
            amount_base = to_base_cents(minor, code, rates)
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        debt = -st.balances(chat.id).get(draft.get("debtor"), 0)
        if debt <= 0:
            await message.reply_text("У этого участника больше нет долга.")
            clear_state(st, chat.id, user.id)
            return
        if amount_base > debt:
            await message.reply_text(
                f"⚠️ Это больше долга ({fmt_in(debt, default_currency, rates)}). "
                "Напиши сумму меньше или нажми «Погасить полностью».")
            return
        draft = dict(draft)
        draft["amount_base"] = amount_base
        set_state(st, chat.id, user.id, {"step": "settle_draft", "draft": draft})
        text, kb = render_settle_confirm(st, chat.id, user.id, draft, rates)
        sent = False
        prompt_id = state.get("prompt_message_id")
        if prompt_id:
            try:
                await ctx.application.bot.edit_message_text(
                    chat_id=chat.id, message_id=prompt_id, text=text,
                    reply_markup=kb, parse_mode="HTML")
                sent = True
            except BadRequest:
                sent = False
        if not sent:
            await message.reply_text(text, reply_markup=kb, parse_mode="HTML")

    elif state.get("step") == "debt_amount":
        draft = state.get("draft") or {}
        member = st.get_member(chat.id, user.id)
        default_currency = (member or {}).get("currency") or "USD"
        try:
            minor, code = parse_simple_amount(message.text, default_currency)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        try:
            rates = await get_rates(ctx, required=True)
            amount_base = to_base_cents(minor, code, rates)
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        debtor_id, creditor_id = draft.get("debtor"), draft.get("creditor")
        if (not debtor_id or not creditor_id or debtor_id == creditor_id
                or not st.get_member(chat.id, debtor_id)
                or not st.get_member(chat.id, creditor_id)):
            await message.reply_text(
                "⚠️ Участники изменились — начни заново: /jewish → «📌 Повесить долг».")
            clear_state(st, chat.id, user.id)
            return
        st.add_debt(chat.id, creditor_id, debtor_id, user.id, "Долг",
                    minor, code, amount_base)
        clear_state(st, chat.id, user.id)
        names = name_map(st, chat.id)
        currency = viewer_currency(st, chat.id, user.id)
        text = (
            "✅ <b>Долг повешен</b>\n\n"
            f"📌 <b>{esc(name_of(names, debtor_id))}</b> должен(на) "
            f"<b>{esc(name_of(names, creditor_id))}</b> — {format_money(minor, code)}"
            + (f" ≈ {fmt_in(amount_base, currency, rates)}" if code != currency else "")
            + f"\nБаланс {esc(name_of(names, debtor_id))}: "
            f"{fmt_signed_in(st.balances(chat.id).get(debtor_id, 0), currency, rates)}"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
        sent = False
        prompt_id = state.get("prompt_message_id")
        if prompt_id:
            try:
                await ctx.application.bot.edit_message_text(
                    chat_id=chat.id, message_id=prompt_id, text=text,
                    reply_markup=kb, parse_mode="HTML")
                sent = True
            except BadRequest:
                sent = False
        if not sent:
            await message.reply_text(text, reply_markup=kb, parse_mode="HTML")


# -------------------------------------------------------------- callbacks
async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        return
    chat_id = query.message.chat.id
    user = query.from_user
    user_id = user.id
    data = query.data or ""
    st = store(ctx)
    st.ensure_bank(chat_id, query.message.chat.title)
    rates = await get_rates(ctx)
    member = st.get_member(chat_id, user_id)

    def alert(text):
        return query.answer(text, show_alert=True)

    # Panels are personal: never let a click on someone else's panel
    # change it (or act as for them).
    my_panel = get_user_panel_id(st, chat_id, user_id)
    if query.message.message_id != my_panel:
        await alert("Это панель другого участника. Открой свою командой /jewish")
        return

    if data == "menu":
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data == "join":
        try:
            st.join(chat_id, user_id, user.username, display_name(user))
        except BankFullError as exc:
            await alert(str(exc))
            return
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer("✅ Ты в банке")
        return

    if data.startswith("view:"):
        parts = data.split(":")
        screen = parts[1] if len(parts) > 1 else "main"
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if screen == "balances":
            text, kb = render_balances(st, chat_id, user_id, rates)
        elif screen == "history":
            text, kb = render_history(st, chat_id, user_id, offset, rates)
        elif screen == "members":
            text, kb = render_members(st, chat_id, user_id, rates)
        elif screen == "currency":
            text, kb = render_currency(st, chat_id, user_id)
        elif screen == "instruction":
            text, kb = render_instruction()
        else:
            text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data.startswith("cur:"):
        if not member:
            await alert("Сначала вступи в банк.")
            return
        code = data[4:]
        if code in CURRENCIES:
            st.set_currency(chat_id, user_id, code)
        text, kb = render_currency(st, chat_id, user_id)
        await edit_message(query, text, kb)
        await query.answer(f"Валюта: {code}")
        return

    if data == "leave":
        if not member:
            await alert("Ты не в банке.")
            return
        text, kb = render_leave_confirm()
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data == "leave:yes":
        if not member:
            await alert("Ты не в банке.")
            return
        bal = st.balances(chat_id).get(user_id, 0)
        if bal != 0:
            currency = viewer_currency(st, chat_id, user_id)
            await alert(
                f"Выйти можно только при нулевом балансе. Твой баланс: "
                f"{fmt_signed_in(bal, currency, rates)}")
            return
        st.remove_member(chat_id, user_id)
        clear_state(st, chat_id, user_id)
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer("Ты вышел из банка")
        return

    # Everything below requires membership.
    if not member:
        await alert("Ты не участник банка. Нажми «Вступить в общий банк».")
        text, kb = render_main(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        return

    if data == "debt":
        text, kb = render_debt_debtor(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data.startswith("debt:"):
        action = data[5:]
        if action == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_main(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return
        if action.startswith("who:"):
            try:
                debtor_id = int(action.split(":", 1)[1])
            except ValueError:
                await alert("Некорректный участник.")
                return
            if not st.get_member(chat_id, debtor_id):
                await alert("Участник не найден в банке.")
                return
            if len(st.list_members(chat_id)) < 2:
                await alert("В банке пока один участник — нужен хотя бы ещё один.")
                return
            text, kb = render_debt_creditor(st, chat_id, user_id, debtor_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action.startswith("cred:"):
            parts = action.split(":")
            if len(parts) != 3:
                await alert("Некорректный выбор.")
                return
            try:
                debtor_id, creditor_id = int(parts[1]), int(parts[2])
            except ValueError:
                await alert("Некорректный выбор.")
                return
            if (debtor_id == creditor_id or not st.get_member(chat_id, debtor_id)
                    or not st.get_member(chat_id, creditor_id)):
                await alert("Некорректный выбор.")
                return
            names = name_map(st, chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            text = (
                f"✏️ <b>Сумма долга</b>\n\n"
                f"📌 <b>{esc(name_of(names, debtor_id))}</b> → "
                f"<b>{esc(name_of(names, creditor_id))}</b>\n"
                f"Напиши сумму одной строкой, например <code>500</code> или "
                f"<code>20 $</code> (валюта по умолчанию — {currency})."
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Отмена", callback_data="debt:cancel")]])
            await edit_message(query, text, kb)
            set_state(st, chat_id, user_id, {
                "step": "debt_amount",
                "draft": {"debtor": debtor_id, "creditor": creditor_id},
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return

    if data.startswith("del:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        offset = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        if action == "list":
            offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            text, kb = render_history_delete_list(st, chat_id, user_id, offset, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "confirm" and len(parts) >= 3:
            try:
                entry_id = int(parts[2])
            except ValueError:
                await alert("Некорректная запись.")
                return
            text, kb = render_history_delete_confirm(
                st, chat_id, user_id, entry_id, offset, rates)
            if text is None:
                await alert("Запись уже удалена.")
                text, kb = render_history_delete_list(st, chat_id, user_id, offset, rates)
                await edit_message(query, text, kb)
                return
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "yes" and len(parts) >= 3:
            try:
                entry_id = int(parts[2])
            except ValueError:
                await alert("Некорректная запись.")
                return
            if st.delete_entry(chat_id, entry_id):
                await query.answer("🗑 Удалено из истории")
            else:
                await alert("Запись уже удалена.")
            text, kb = render_history(st, chat_id, user_id, offset, rates)
            await edit_message(query, text, kb)
            return

    if data == "add":
        await query.answer()
        await start_expense_prompt_from_query(query, ctx, chat_id, user_id)
        return

    if data.startswith("exp:"):
        action = data[4:]
        if action == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_main(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return
        state = get_state(st, chat_id, user_id) or {}
        draft = state.get("draft")
        if not draft:
            await alert("Трата устарела, добавь её заново.")
            return
        if action.startswith("payer:"):
            payer_id = int(action.split(":", 1)[1])
            if st.get_member(chat_id, payer_id):
                draft = dict(draft)
                draft["payer"] = payer_id
                set_state(st, chat_id, user_id,
                                {"step": "expense_draft", "draft": draft})
                text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
                await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "confirm":
            try:
                rates_req = await get_rates(ctx, required=True)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны.")
                return
            expense_id = st.add_expense(
                chat_id, draft["payer"], draft["added_by"], draft["title"],
                draft["amount_minor"], draft["currency"], draft["amount_base"])
            clear_state(st, chat_id, user_id)
            names = name_map(st, chat_id)
            members = st.list_members(chat_id)
            share = draft["amount_base"] // max(len(members), 1)
            currency = viewer_currency(st, chat_id, user_id)
            text = (
                "✅ <b>Трата добавлена</b>\n\n"
                f"🛒 {esc(draft['title'])} — {format_money(draft['amount_minor'], draft['currency'])}\n"
                f"Платил(а): {esc(name_of(names, draft['payer']))}\n"
                f"Доля каждого: ≈ {fmt_in(share, currency, rates_req)}\n"
                f"№ {expense_id}"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
            await edit_message(query, text, kb)
            await query.answer("✅ Добавлено")
            return

    if data == "settle":
        text, kb = render_settle_debtors(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data.startswith("set:"):
        state = get_state(st, chat_id, user_id) or {}
        draft = dict(state.get("draft") or {})
        rest = data[4:]
        if rest.startswith("debtor:"):
            draft["debtor"] = int(rest.split(":", 1)[1])
            draft.setdefault("payer", user_id)
            set_state(st, chat_id, user_id, {"step": "settle_draft", "draft": draft})
            text, kb = render_settle_payers(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if rest.startswith("payer:"):
            draft["payer"] = int(rest.split(":", 1)[1])
            set_state(st, chat_id, user_id, {"step": "settle_draft", "draft": draft})
            text, kb = render_settle_amount(st, chat_id, user_id, draft, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if rest == "full":
            debt = -st.balances(chat_id).get(draft.get("debtor"), 0)
            if debt <= 0:
                await alert("Долга уже нет.")
                return
            draft["amount_base"] = debt
            set_state(st, chat_id, user_id, {"step": "settle_draft", "draft": draft})
            text, kb = render_settle_confirm(st, chat_id, user_id, draft, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if rest == "custom":
            text = (
                "✏️ Напиши сумму одной строкой, например <code>45</code> или <code>45 $</code> "
                "(ответь реплаем на это сообщение)."
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Отмена", callback_data="set:cancel")]])
            await edit_message(query, text, kb)
            set_state(st, chat_id, user_id, {
                "step": "settle_custom", "draft": draft,
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return
        if rest == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_main(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return
        if rest == "confirm":
            amount = draft.get("amount_base")
            if not amount or not draft.get("debtor") or not draft.get("payer"):
                await alert("Оплата устарела, начни заново.")
                return
            try:
                st.add_settlement(chat_id, draft["payer"], draft["debtor"], int(amount))
            except ValueError as exc:
                await alert(str(exc))
                return
            clear_state(st, chat_id, user_id)
            names = name_map(st, chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            text = (
                "✅ <b>Долг закрыт</b>\n\n"
                f"{esc(name_of(names, draft['payer']))} закрыл(а) долг "
                f"{esc(name_of(names, draft['debtor']))} на "
                f"{fmt_in(int(amount), currency, rates)}.\n"
                f"Баланс {esc(name_of(names, draft['debtor']))}: "
                f"{fmt_signed_in(st.balances(chat_id).get(draft['debtor'], 0), currency, rates)}"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
            await edit_message(query, text, kb)
            await query.answer("✅ Долг закрыт")
            return

    if data == "link":
        text, kb = render_link_who(st, chat_id, user_id)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data.startswith("lnk:"):
        rest = data[4:]
        if rest.startswith("who:"):
            who_id = int(rest.split(":", 1)[1])
            text, kb = render_link_payer(st, chat_id, who_id)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if rest.startswith("payer:"):
            _, who_s, payer_s = rest.split(":")
            who_id, payer_id = int(who_s), int(payer_s)
            members = st.list_members(chat_id)
            ids = {m["user_id"] for m in members}
            if who_id in ids and payer_id in ids and who_id != payer_id:
                st.set_link(chat_id, who_id, payer_id)
                text, kb = render_link_who(st, chat_id, user_id)
                await edit_message(query, text, kb)
                await query.answer("✅ Привязка сохранена")
                return
            await alert("Некорректный выбор.")
            return
        if rest.startswith("off:"):
            who_id = int(rest.split(":", 1)[1])
            st.set_link(chat_id, who_id, None)
            text, kb = render_link_who(st, chat_id, user_id)
            await edit_message(query, text, kb)
            await query.answer("Привязка снята")
            return

    await query.answer()


async def start_expense_prompt_from_query(query, ctx, chat_id, user_id):
    st = store(ctx)
    text, kb = expense_prompt()
    await edit_message(query, text, kb)
    set_state(st, chat_id, user_id, {
        "step": "expense_input", "prompt_message_id": query.message.message_id})


async def on_error(update, ctx):
    log.exception("update failed", exc_info=ctx.error)


async def post_init(app: Application):
    set_bot_username(app.bot.username)
    await app.bot.set_my_commands([
        BotCommand("jewish", "Панель общего банка"),
        BotCommand("add", "Добавить трату: /add Продукты 120 GEL"),
        BotCommand("balance", "Балансы участников"),
        BotCommand("join", "Вступить в общий банк"),
        BotCommand("help", "Как пользоваться"),
    ])


def get_token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or ""


def make_store() -> Store:
    try:
        max_members = int(os.environ.get("MAX_MEMBERS", "5"))
    except ValueError:
        max_members = 5
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        return Store(max_members=max_members, database_url=database_url)
    return Store(os.environ.get("DB_PATH", "jewish.db"), max_members=max_members)


def build_application(app_store: Store) -> Application:
    token = get_token()
    if not token:
        raise SystemExit(
            "Нет TELEGRAM_BOT_TOKEN. Создай бота у @BotFather и укажи токен "
            "в .env (см. .env.example) или в переменной окружения.")
    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .build()
    )
    app.bot_data["store"] = app_store
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("jewish", cmd_jewish))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("balance", cmd_balance))
    app.add_handler(CommandHandler("join", cmd_join))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main():
    load_env()
    if not get_token():
        raise SystemExit(
            "Нет TELEGRAM_BOT_TOKEN. Создай бота у @BotFather и укажи токен "
            "в .env (см. .env.example) или в переменной окружения.")
    app_store = make_store()
    app = build_application(app_store)
    where = "postgres" if os.environ.get("DATABASE_URL") else os.environ.get("DB_PATH", "jewish.db")
    log.info("jewish bot starting (polling, db=%s)", where)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
