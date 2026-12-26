"""/jewish — общий банк трат для группового чата.

Команды: /jewish (панель), /jewish <товар сумма валюта>, /add, /balance,
/join, /help. Трата делится поровну между участниками банка; участник с
привязкой платит через своего плательщика; третью лицо может закрыть
чужой долг (подарок: долг списывается). Суммы хранятся в USD-центах по
курсу на момент траты, каждый видит суммы в своей валюте.
"""

from __future__ import annotations

import asyncio
import base64
import html
import io
import logging
import os
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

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
    FALLBACK_RATES,
    RatesUnavailable,
    format_money,
    format_signed,
    from_base_cents,
    parse_expense_text,
    parse_simple_amount,
    parse_to_minor,
    to_base_cents,
)
import extras
import statement as statement_mod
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
        return dict(FALLBACK_RATES)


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
            InlineKeyboardButton("⚡ Шаблоны", callback_data="tpl:list"),
            InlineKeyboardButton("🔁 Регулярные", callback_data="rec:list"),
        ])
        rows.append([
            InlineKeyboardButton("📄 Выписка", callback_data="view:statement"),
            InlineKeyboardButton("🎭 Стиль", callback_data="view:remind_style"),
        ])
        rows.append([
            InlineKeyboardButton("🔔 Напомнить", callback_data="remind"),
            InlineKeyboardButton(f"🌍 Валюта: {currency}", callback_data="view:currency"),
        ])
        rows.append([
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


def _split_obligations(st: Store, chat_id: int):
    """(shared_balances, personal_out_by_debtor) for reminders/digest."""
    shared = st.shared_balances(chat_id)
    personal_out: dict[int, int] = {}
    for (debtor_id, _creditor_id), cents in st.personal_debts_map(chat_id).items():
        personal_out[debtor_id] = personal_out.get(debtor_id, 0) + int(cents)
    return shared, personal_out


def _obligation_text(shared_debt: int, personal_debt: int, fmt) -> str:
    if shared_debt and personal_debt:
        return (f"{fmt(personal_debt)} (личный долг) и "
                f"{fmt(shared_debt)} (общие траты)")
    if personal_debt:
        return f"{fmt(personal_debt)} (личный долг)"
    return fmt(shared_debt)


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
        balances = st.balances(chat_id)
        bal = balances.get(viewer_id, 0)
        shared_bal = st.shared_balances(chat_id).get(viewer_id, 0)
        personal_bal = bal - shared_bal
        lines.append(f"💼 Твой баланс: <b>{fmt_signed_in(bal, currency, rates)}</b>")
        if shared_bal and personal_bal:
            lines.append(
                f"🏦 По общим тратам: <b>{fmt_signed_in(shared_bal, currency, rates)}</b> · "
                f"📌 Личные долги: <b>{fmt_signed_in(personal_bal, currency, rates)}</b>")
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
    shared_balances = st.shared_balances(chat_id)
    personal_balances = {m["user_id"]: balances.get(m["user_id"], 0)
                         - shared_balances.get(m["user_id"], 0)
                         for m in members}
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
        shared_bal = shared_balances.get(m["user_id"], 0)
        personal_bal = personal_balances.get(m["user_id"], 0)
        if shared_bal and personal_bal:
            note += (f"; общие {fmt_signed_in(shared_bal, currency, rates)}"
                     f", личные {fmt_signed_in(personal_bal, currency, rates)}")
        line = f"• {esc(label)}: <b>{fmt_signed_in(bal, currency, rates)}</b> ({note}){mark}"
        if m.get("link_payer"):
            payer = next((x for x in members if x["user_id"] == m["link_payer"]), None)
            if payer:
                line += f"\n  🔗 платит за него {esc(member_label(payer))}"
        lines.append(line)
    names = {m["user_id"]: member_label(m) for m in members}
    transfers = simplify_debts(st.shared_balances(chat_id))
    personal_pairs = st.personal_debts(chat_id)
    if transfers:
        lines.append("")
        lines.append("↔️ <b>По общим тратам:</b>")
        for debtor, creditor, cents in transfers:
            lines.append(
                f"• {esc(name_of(names, debtor))} → {esc(name_of(names, creditor))}: "
                f"{fmt_in(cents, currency, rates)}"
            )
    if personal_pairs:
        lines.append("")
        lines.append("📌 <b>Личные долги:</b>")
        for debtor, creditor, cents in personal_pairs:
            lines.append(
                f"• {esc(name_of(names, debtor))} → {esc(name_of(names, creditor))}: "
                f"{fmt_in(cents, currency, rates)}"
            )
    rows = [[InlineKeyboardButton("📊 Итоги месяца", callback_data="view:stats")]]
    if transfers or personal_pairs:
        rows.append([InlineKeyboardButton(
            "🧹 Закрыть все долги", callback_data="settle_all")])
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _entry_kind_text(r, names: dict) -> str:
    if r["kind"] == "settlement":
        return f"закрытие долга {name_of(names, r['debtor'])}"
    if r["kind"] == "debt":
        return f"долг {name_of(names, r['debtor'])} → {name_of(names, r['payer'])}"
    return f"трата «{r['title']}»"


def _settlement_target_html(st: Store, chat_id: int, entry_id: int, names: dict,
                            currency: str, rates: dict) -> str:
    """Sentence fragment naming the creditor(s) of a settlement."""
    allocs = st.settlement_allocations(chat_id, entry_id)
    if len(allocs) == 1:
        return f" перед <b>{esc(name_of(names, allocs[0][0]))}</b>"
    if allocs:
        parts = ", ".join(
            f"{esc(name_of(names, uid))} — {fmt_in(cents, currency, rates)}"
            for uid, cents in allocs)
        return f" <i>(кредиторы: {parts})</i>"
    return ""


def _hist_cb(kind, offset: int) -> str:
    return f"hist:{kind}:{offset}" if kind else f"view:history:{offset}"


def render_history(st: Store, chat_id: int, viewer_id: int, offset: int, rates: dict,
                   kind=None):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    if kind:
        total = st.history_filtered_count(chat_id, kind=kind)
    else:
        total = st.history_count(chat_id)
    if total and offset >= total:
        offset = ((total - 1) // HISTORY_PAGE) * HISTORY_PAGE
    if kind:
        rows = st.history_filtered(chat_id, kind=kind, limit=HISTORY_PAGE, offset=offset)
    else:
        rows = st.history(chat_id, HISTORY_PAGE, offset)
    lines = [f"🧾 <b>История</b> <i>(суммы {currency})</i>", ""]
    if not rows:
        lines.append("Пока пусто. Добавь первую трату кнопкой «➕ Добавить трату»." if not kind
                     else "По этому фильтру пока ничего нет.")
    for r in rows:
        when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m %H:%M")
        base_usd = fmt_in(r["amount_base"], "USD", rates)
        if r["kind"] == "settlement":
            target = _settlement_target_html(
                st, chat_id, r["id"], names, currency, rates)
            lines.append(
                f"💸 <b>{esc(name_of(names, r['payer']))}</b> закрыл(а) долг "
                f"<b>{esc(name_of(names, r['debtor']))}</b>{target}: "
                f"{base_usd} · {when}"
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
            cat = extras.category_meta(r.get("category"))
            note = f"\n   📝 {esc(r['note'])}" if r.get("note") else ""
            lines.append(
                f"{cat['emoji']} {esc(r['title'])} — <b>{original}</b>{approx}\n"
                f"   платил(а) {esc(name_of(names, r['payer']))} · {when}{note}"
            )
    page = offset // HISTORY_PAGE
    pages = max(1, (total + HISTORY_PAGE - 1) // HISTORY_PAGE)
    lines.append(f"\nСтраница {page + 1}/{pages}")
    out_rows = []
    filter_row = []
    for code, label in ((None, "Все"), ("expense", "🛒 Траты"),
                        ("debt", "📌 Долги"), ("settlement", "💸 Закрытия")):
        mark = " ✅" if (kind or None) == code else ""
        cb = "view:history:0" if code is None else f"hist:{code}:0"
        filter_row.append(InlineKeyboardButton(label + mark, callback_data=cb))
    out_rows.append(filter_row)
    if total:
        out_rows.append([
            InlineKeyboardButton("🗑 Удалить", callback_data=f"del:list:{offset}"),
            InlineKeyboardButton("✏️ Изменить", callback_data="edit:list:0"),
        ])
    out_rows.append([
        InlineKeyboardButton("♻️ Корзина", callback_data="trash"),
        InlineKeyboardButton("📤 CSV", callback_data="export"),
        InlineKeyboardButton("⚡ Шаблоны", callback_data="tpl:list"),
    ])
    out_rows.append([
        InlineKeyboardButton("📊 Итоги", callback_data="view:stats"),
        InlineKeyboardButton("🔔 Напомнить", callback_data="remind"),
    ])
    buttons = []
    if offset > 0:
        buttons.append(InlineKeyboardButton(
            "⬅️ Раньше", callback_data=_hist_cb(kind, offset - HISTORY_PAGE)))
    if offset + HISTORY_PAGE < total:
        buttons.append(InlineKeyboardButton(
            "➡️ Позже", callback_data=_hist_cb(kind, offset + HISTORY_PAGE)))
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
        "Выбери запись — она исчезнет, а балансы пересчитаются автоматически. "
        "Удалить можно только свои записи (кто добавил или платил); вернуть — 24 часа в корзине.",
        "",
    ]
    if not rows:
        lines.append("В истории пока нечего удалять.")
    buttons = []
    for r in rows:
        when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m")
        desc = _entry_kind_text(r, names)
        lines.append(f"• №{r['id']} · {esc(desc)} · {when}")
        own = "" if st.can_modify(r, viewer_id) else " 🔒"
        buttons.append([InlineKeyboardButton(
            short(f"🗑 №{r['id']} · {desc}{own}", 56),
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
        f"⚠️ {warn} Само удаление нельзя отменить, но 24 часа запись можно вернуть из корзины."
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Да, удалить", callback_data=f"del:yes:{r['id']}:{offset}"),
        InlineKeyboardButton("↩️ Отмена", callback_data=f"del:list:{offset}"),
    ]])
    return text, kb


def render_trash(st: Store, chat_id: int, viewer_id: int, rates: dict):
    names = name_map(st, chat_id)
    rows = st.list_deleted(chat_id)
    lines = [
        "♻️ <b>Корзина</b>",
        "",
        "Удалённые записи можно вернуть в течение 24 часов.",
        "",
    ]
    if not rows:
        lines.append("Корзина пуста.")
    buttons = []
    for r in rows:
        when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m")
        desc = _entry_kind_text(r, names)
        lines.append(f"• №{r['id']} · {esc(desc)} · {when}")
        buttons.append([InlineKeyboardButton(
            short(f"↩️ Вернуть №{r['id']} · {desc}", 56),
            callback_data=f"restore:{r['id']}")])
    buttons.append([
        InlineKeyboardButton("🧾 История", callback_data="view:history:0"),
        InlineKeyboardButton("↩️ Меню", callback_data="menu"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_stats(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    stats = st.stats(chat_id)
    lines = [
        f"📊 <b>Итоги месяца · {stats['ym']}</b>",
        "",
        f"Потрачено: <b>{fmt_in(stats['spent_base'], currency, rates)}</b>"
        f" · операций: {stats['count']}",
    ]
    if stats["by_category"]:
        lines.append("")
        lines.append("🏷 <b>По категориям</b>")
        for item in stats["by_category"]:
            meta = extras.category_meta(item["category"])
            lines.append(
                f"• {meta['emoji']} {meta['label']}: "
                f"{fmt_in(item['amount_base'], currency, rates)}")
    if stats["by_payer"]:
        lines.append("")
        lines.append("👤 <b>Кто больше платил</b>")
        for item in stats["by_payer"][:5]:
            lines.append(
                f"• {esc(name_of(names, item['user_id']))}: "
                f"{fmt_in(item['paid_base'], currency, rates)}")
    if not stats["count"]:
        lines.append("")
        lines.append("В этом месяце трат ещё нет — начни с вкладки «Траты».")
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("💰 Балансы", callback_data="view:balances"),
        InlineKeyboardButton("↩️ Меню", callback_data="menu"),
    ]])
    return "\n".join(lines), kb


def render_statement_screen(st: Store, chat_id: int, viewer_id: int, rates: dict,
                            ym_raw="all"):
    ym = statement_mod.normalize_ym(ym_raw)
    if ym == "":
        ym = None
    report = statement_mod.build_statement(
        st, chat_id, viewer_id, rates, ym=ym)
    preview = statement_mod.truncate_for_preview(
        statement_mod.render_statement(report, html_mode=True), 3000)
    slug = "all" if ym is None else ym
    now = datetime.now()
    cur_ym = f"{now.year:04d}-{now.month:02d}"

    def label_for(code, base):
        mark = "✅ " if ym == code else ""
        return f"{mark}{base}"

    rows = [[
        InlineKeyboardButton(label_for(None, "📅 Всё время"),
                             callback_data="stmt:view:all"),
        InlineKeyboardButton(label_for(cur_ym, "📅 Этот месяц"),
                             callback_data=f"stmt:view:{cur_ym}"),
    ]]
    months = [m for m in (report.get("available_months") or [])
              if m != cur_ym]
    if ym is not None and ym != cur_ym:
        if ym in months:
            months.remove(ym)
        months.insert(0, ym)
    row = []
    for m in months[:4]:
        title = statement_mod.period_label(m)
        title = title[:1].upper() + title[1:]
        row.append(InlineKeyboardButton(
            label_for(m, title), callback_data=f"stmt:view:{m}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("📤 В чат", callback_data=f"stmt:send:{slug}"),
        InlineKeyboardButton("⬇️ CSV", callback_data=f"stmt:csv:{slug}"),
    ])
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return preview, InlineKeyboardMarkup(rows)


async def _send_statement_text(ctx, chat_id: int, text: str, slug: str,
                               bank_title: str, period_label: str):
    bot = ctx.application.bot
    if len(text) <= 4000:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
        return
    await bot.send_message(
        chat_id=chat_id, parse_mode="HTML",
        text=(f"📄 <b>Выписка · {esc(bank_title)}</b>\n"
              f"<i>{esc(period_label)}</i>\n\n"
              "Полная выписка во вложении 👇"))
    from telegram import InputFile
    buf = io.BytesIO(text.encode("utf-8"))
    buf.name = f"statement-{slug}.txt"
    await bot.send_document(
        chat_id=chat_id,
        document=InputFile(buf, filename=f"statement-{slug}.txt"),
        caption="📄 Выписка по банку")


def render_templates(st: Store, chat_id: int, viewer_id: int, rates: dict):
    rows = st.list_templates(chat_id, viewer_id)
    currency = viewer_currency(st, chat_id, viewer_id)
    lines = [
        "⚡ <b>Быстрые траты</b>",
        "",
        "Шаблоны сохраняются кнопкой «⭐ В шаблоны» при подтверждении траты. "
        "Нажми на шаблон — сразу откроется подтверждение.",
        "",
    ]
    buttons = []
    if not rows:
        lines.append("Пока шаблонов нет.")
    for r in rows:
        amount = format_money(r["amount_minor"], r["currency"])
        meta = extras.category_meta(r.get("category"))
        lines.append(f"• {meta['emoji']} {esc(r['title'])} — {amount}")
        buttons.append([
            InlineKeyboardButton(
                short(f"⚡ {r['title']} · {amount}", 40),
                callback_data=f"tpl:use:{r['id']}"),
            InlineKeyboardButton("🗑", callback_data=f"tpl:del:{r['id']}"),
        ])
    buttons.append([
        InlineKeyboardButton("➕ Добавить трату", callback_data="add"),
        InlineKeyboardButton("↩️ Меню", callback_data="menu"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_recurring(st: Store, chat_id: int, viewer_id: int, rates: dict,
                     flash: str = None):
    rows = st.list_recurring(chat_id)
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    lines = ["🔁 <b>Регулярные платежи</b>", ""]
    if flash:
        lines.extend([flash, ""])
    lines.append(
        "Бот напомнит в чате в выбранный день месяца — в напоминании будут "
        "кнопки «✅ Добавить» и «Пропустить». Напоминание приходит один раз в месяц."
    )
    lines.append("")
    buttons = []
    if not rows:
        lines.append("Пока регулярных платежей нет.")
    for r in rows:
        minor, code = int(r["amount_minor"]), r["currency"]
        amount = format_money(minor, code)
        if code != currency:
            try:
                total = to_base_cents(minor, code, rates)
                amount += f" ≈ {fmt_in(total, currency, rates)}"
            except Exception:
                pass
        meta = extras.category_meta(r.get("category"))
        lines.append(
            f"• {meta['emoji']} <b>{esc(r['title'])}</b> — {amount} · "
            f"{int(r['day_of_month'])}-го числа · платит "
            f"{esc(name_of(names, r.get('payer')))}")
        buttons.append([InlineKeyboardButton(
            short(f"🗑 {r['title']} · {int(r['day_of_month'])}-го", 44),
            callback_data=f"rec:del:{r['id']}")])
    buttons.append([InlineKeyboardButton("➕ Добавить платёж", callback_data="rec:new")])
    buttons.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_recurring_confirm(st: Store, chat_id: int, viewer_id: int,
                             draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    minor, code = int(draft["amount_minor"]), draft["currency"]
    amount = format_money(minor, code)
    if code != currency:
        try:
            total = to_base_cents(minor, code, rates)
            amount += f" ≈ {fmt_in(total, currency, rates)}"
        except Exception:
            pass
    payer = draft.get("payer") or viewer_id
    lines = [
        "🔁 <b>Новый регулярный платёж</b>",
        "",
        f"Название: <b>{esc(draft.get('title', ''))}</b>",
        f"Сумма: {amount}",
        f"День месяца: <b>{int(draft.get('day_of_month', 1))}-е число</b>",
        f"Платит: {esc(name_of(names, payer))}",
        "",
        "Сохранить платёж? Бот напомнит в чате в этот день.",
    ]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Сохранить", callback_data="rec:create")],
        [InlineKeyboardButton("❌ Отмена", callback_data="rec:cancel")],
    ])
    return "\n".join(lines), kb


def render_edit_list(st: Store, chat_id: int, viewer_id: int, offset: int, rates: dict):
    names = name_map(st, chat_id)
    rows = [r for r in st.all_entries(chat_id) if st.can_modify(r, viewer_id)]
    total = len(rows)
    if total and offset >= total:
        offset = ((total - 1) // HISTORY_PAGE) * HISTORY_PAGE
    page_rows = rows[offset:offset + HISTORY_PAGE]
    lines = [
        "✏️ <b>Изменить запись</b>",
        "",
        "Менять можно траты и долги, которые добавил ты или которые оплачивал(а) ты.",
        "",
    ]
    buttons = []
    if not page_rows:
        lines.append("Пока нечего редактировать.")
    for r in page_rows:
        when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m")
        desc = _entry_kind_text(r, names)
        lines.append(f"• №{r['id']} · {esc(desc)} · {when}")
        buttons.append([InlineKeyboardButton(
            short(f"✏️ №{r['id']} · {desc}", 56),
            callback_data=f"edit:open:{r['id']}:{offset}")])
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton("⬅️ Раньше", callback_data=f"edit:list:{offset - HISTORY_PAGE}"))
    if offset + HISTORY_PAGE < total:
        nav.append(InlineKeyboardButton("➡️ Позже", callback_data=f"edit:list:{offset + HISTORY_PAGE}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("↩️ История", callback_data="view:history:0")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def render_entry_manage(st: Store, chat_id: int, viewer_id: int, entry_id: int,
                        rates: dict, flash: str = ""):
    r = st.get_entry(chat_id, entry_id)
    names = name_map(st, chat_id)
    if not r:
        return "⚠️ Запись не найдена или удалена.", InlineKeyboardMarkup([[
            InlineKeyboardButton("🧾 История", callback_data="view:history:0")]])
    if not st.can_modify(r, viewer_id):
        return ("🔒 Менять можно только свои записи (кто добавил или платил).",
                InlineKeyboardMarkup([[InlineKeyboardButton("🧾 История", callback_data="view:history:0")]]))
    currency = viewer_currency(st, chat_id, viewer_id)
    when = datetime.fromtimestamp(r["created_at"]).strftime("%d.%m.%Y %H:%M")
    original = format_money(r["amount_minor"], r["currency"])
    approx = ""
    if r["currency"] != currency:
        approx = f" ≈ {fmt_in(r['amount_base'], currency, rates)}"
    lines = ["✏️ <b>Изменить запись №%s</b>" % r["id"]]
    if flash:
        lines += ["", flash]
    lines.append("")
    if r["kind"] == "expense":
        cat = extras.category_meta(r.get("category"))
        lines += [
            f"🛒 <b>{esc(r['title'])}</b>",
            f"💵 {original}{approx}",
            f"🏷 {cat['emoji']} {cat['label']}",
            f"👤 Платил(а): {esc(name_of(names, r['payer']))}",
        ]
    elif r["kind"] == "debt":
        lines += [
            f"📌 <b>{esc(r['title'] or 'Долг')}</b>",
            f"💵 {original}{approx}",
            f"👤 Должник: {esc(name_of(names, r['debtor']))}",
            f"💰 Получатель: {esc(name_of(names, r['payer']))}",
        ]
    else:
        lines += [
            "💸 Закрытие долга",
            f"💵 {original}{approx}",
            f"👤 Платил(а): {esc(name_of(names, r['payer']))}",
            f"🧑 Должник: {esc(name_of(names, r['debtor']))}",
        ]
        allocs = st.settlement_allocations(chat_id, entry_id)
        if len(allocs) == 1:
            lines.append(f"🎯 Кому: {esc(name_of(names, allocs[0][0]))}")
        elif allocs:
            parts = ", ".join(
                f"{esc(name_of(names, uid))} — {fmt_in(cents, currency, rates)}"
                for uid, cents in allocs)
            lines.append(f"🎯 Кому (распределение): {parts}")
    if r.get("note"):
        lines.append(f"📝 {esc(r['note'])}")
    if st.get_receipt(chat_id, entry_id):
        lines.append("📎 Чек прикреплён")
    lines.append(f"🕒 {when}")
    rows = [
        [InlineKeyboardButton("✏️ Название", callback_data=f"edit:title:{r['id']}"),
         InlineKeyboardButton("💵 Сумма", callback_data=f"edit:amount:{r['id']}")],
    ]
    if r["kind"] == "expense":
        rows.append([
            InlineKeyboardButton("🏷 Категория", callback_data=f"edit:cat:{r['id']}"),
            InlineKeyboardButton("📝 Заметка", callback_data=f"edit:note:{r['id']}"),
        ])
    else:
        rows.append([InlineKeyboardButton("📝 Заметка", callback_data=f"edit:note:{r['id']}")])
    if r["kind"] == "debt":
        cat_row = [
            InlineKeyboardButton("📌 Должник", callback_data=f"edit:debtor:{r['id']}"),
            InlineKeyboardButton("💰 Получатель", callback_data=f"edit:payer:{r['id']}"),
        ]
    else:
        cat_row = [
            InlineKeyboardButton("👤 Плательщик", callback_data=f"edit:payer:{r['id']}"),
        ]
    rows.append(cat_row)
    rec_row = [InlineKeyboardButton("📎 Прикрепить чек", callback_data=f"edit:receipt:{r['id']}")]
    if st.get_receipt(chat_id, entry_id):
        rec_row.append(InlineKeyboardButton("🗑 Убрать чек", callback_data=f"edit:receipt_off:{r['id']}"))
    rows.append(rec_row)
    rows.append([
        InlineKeyboardButton("🗑 Удалить", callback_data=f"del:confirm:{r['id']}:0"),
        InlineKeyboardButton("↩️ К истории", callback_data="view:history:0"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_entry_member_choice(st: Store, chat_id: int, viewer_id: int, entry_id: int,
                               field: str, rates: dict):
    r = st.get_entry(chat_id, entry_id)
    if not r or not st.can_modify(r, viewer_id):
        return "⚠️ Запись недоступна.", InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Назад", callback_data="view:history:0")]])
    if r["kind"] == "settlement":
        return "Закрытие долга менять нельзя.", InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Назад", callback_data=f"edit:open:{entry_id}:0")]])
    if field == "debtor" and r["kind"] != "debt":
        return "У траты нет должника.", InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Назад", callback_data=f"edit:open:{entry_id}:0")]])
    members = st.list_members(chat_id)
    current = r["debtor"] if field == "debtor" else r["payer"]
    title = "Кто должен" if field == "debtor" else ("Кто получает" if r["kind"] == "debt" else "Кто платил(а)")
    lines = [f"👤 <b>{title}</b>", "", f"Запись №{entry_id}"]
    rows = []
    row = []
    for m in members:
        mark = " ✅" if m["user_id"] == current else ""
        cb = f"edit:set{'debtor' if field == 'debtor' else 'payer'}:{entry_id}:{m['user_id']}"
        row.append(InlineKeyboardButton(
            f"{short(member_label(m), 14)}{mark}", callback_data=cb))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Назад", callback_data=f"edit:open:{entry_id}:0")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_entry_categories(entry_id: int, active: str):
    rows = []
    row = []
    for code, meta in extras.CATEGORIES.items():
        mark = " ✅" if code == active else ""
        row.append(InlineKeyboardButton(
            f"{meta['emoji']} {meta['label']}{mark}",
            callback_data=f"edit:setcat:{entry_id}:{code}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Назад", callback_data=f"edit:open:{entry_id}:0")])
    return "🏷 <b>Категория</b>\n\nВыбери новую категорию:", InlineKeyboardMarkup(rows)


def render_settle_all_confirm(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    transfers = simplify_debts(st.shared_balances(chat_id))
    personal_pairs = st.personal_debts(chat_id)
    lines = [
        "🧹 <b>Закрыть все долги</b>",
        "",
        "Все долги в банке будут погашены от имени их должников, балансы станут нулевыми:",
        "",
    ]
    if transfers:
        lines.append("🏦 <b>По общим тратам:</b>")
        for d, c, cents in transfers:
            lines.append(f"• {esc(name_of(names, d))} → {esc(name_of(names, c))}: "
                         f"{fmt_in(cents, currency, rates)}")
    if personal_pairs:
        lines.append("📌 <b>Личные долги:</b>")
        for d, c, cents in personal_pairs:
            lines.append(f"• {esc(name_of(names, d))} → {esc(name_of(names, c))}: "
                         f"{fmt_in(cents, currency, rates)}")
    lines += ["", "Продолжить?"]
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🧹 Да, закрыть все", callback_data="settle_all:yes"),
        InlineKeyboardButton("↩️ Отмена", callback_data="view:balances"),
    ]])
    return "\n".join(lines), kb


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
    "и нажми «✅ Добавить». Сумма делится поровну между всеми участниками — или на выбранных "
    "(«👥 Делить не на всех») и неравными долями («⚖️ Неравные доли»). Категорию можно "
    "выбрать в карточке, а удачную трату сохранить в «⭐ В шаблоны».\n\n"
    "<b>3. Валюта 🌍</b>\n"
    "Каждый выбирает свою валюту отображения (USD, EUR, GEL, UAH). Писать траты можно "
    "в любой из четырёх — курс зафиксируется в момент записи.\n\n"
    "<b>4. Балансы 💰</b>\n"
    "<code>+</code> — тебе должны, <code>−</code> — ты должен. Внизу — подсказка, "
    "кто кому переводит одной суммой.\n\n"
    "<b>5. Оплатить долг 💸</b>\n"
    "Можно погасить свой долг или закрыть долг другого человека (полностью или частично). "
    "На экране суммы выбери, <b>кому именно</b> отдаём долг: одному из кредиторов или "
    "всем пропорционально. Чужой долг списывается как подарок — баланс плательщика "
    "не меняется. Кнопка «🧹 Закрыть все долги» в балансах гасит все долги разом.\n\n"
    "<b>📌 Повесить долг на участника</b>\n"
    "Кнопка «📌 Повесить долг»: выбери, кто должен и кому, и сумму — сумма ляжет "
    "только на выбранного человека, остальных это не коснётся.\n\n"
    "<b>6. Привязка 🔗</b>\n"
    "Привяжи участника к другому: доли привязанного автоматически платит его плательщик "
    "(«платит за двоих»).\n\n"
    "<b>Прочее</b>\n"
    "🧾 История — последние траты и оплаты с фильтром «Все / Траты / Долги / Закрытия». "
    "Любую свою запись можно изменить («✏️ Изменить»: название, сумма, категория, участник, "
    "заметка, чек) или удалить («🗑 Удалить»); после удаления 24 часа доступна «♻️ Корзина». "
    "«📤 CSV» пришлёт историю файлом, «📄 Выписка» (команда /statement) — подробный отчёт: "
    "кто что заплатил, доли, личные долги, кто кому платит и закрытия долгов за период "
    "(можно отправить в чат или скачать CSV), «📊 Итоги» покажет траты месяца по категориям. "
    "🔔 Напомнить — напоминание должникам в чат; «🎭 Стиль» переключает обычный тон, "
    "«Рофлан-едишн» (маты и коллекторский вайб) и «Сопрано-едишн» (семья, дон и "
    "разговор по-семейному). "
    "⚡ Шаблоны — быстрые траты в один тап. 👥 Участники — состав и кнопка выхода "
    "(выйти можно только при нулевом балансе). Команды: /balance, /stats, /statement, /join, /help.\n\n"
    "⚙️ Если бот не видит твой ответ на запрос суммы — отвечай <b>реплаем</b> на сообщение бота "
    "или отключи прайваси у @BotFather (/setprivacy → Disable)."
)


def render_reminder_style(st: Store, chat_id: int, viewer_id: int, flash: str = None):
    current = st.get_reminder_style(chat_id)
    lines = ["🎭 <b>Стиль напоминаний</b>", ""]
    if flash:
        lines.extend([flash, ""])
    lines.extend([
        "Выбери, каким тоном банк напоминает о долгах, регулярных платежах "
        "и присылает недельную сводку.",
        "",
        "🙂 <b>Обычные</b> — коротко, по-доброму, с лёгкой иронией.",
        "🤬 <b>Рофлан-едишн</b> — маты, наглость, коллекторский вайб и полная хуйня. "
        "На свой страх и риск.",
        "🕴 <b>Сопрано-едишн</b> — мафиозная семья, дон, консильери и разговор "
        "по-семейному в лучших традициях Нью-Джерси.",
        "",
        "Сейчас: <b>%s</b>" % ({
            "rofl": "🤬 Рофлан-едишн",
            "soprano": "🕴 Сопрано-едишн",
        }.get(current, "🙂 Обычные")),
    ])

    def mark(style, label):
        return ("✅ " if style == current else "") + label

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            mark("default", "🙂 Обычные"), callback_data="remind_style:default")],
        [InlineKeyboardButton(
            mark("rofl", "🤬 Рофлан-едишн"), callback_data="remind_style:rofl")],
        [InlineKeyboardButton(
            mark("soprano", "🕴 Сопрано-едишн"), callback_data="remind_style:soprano")],
        [InlineKeyboardButton("↩️ Меню", callback_data="menu")],
    ])
    return "\n".join(lines), kb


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
    elif screen == "stats":
        text, kb = render_stats(st, chat_id, viewer_id, rates)
    elif screen == "statement":
        text, kb = render_statement_screen(st, chat_id, viewer_id, rates)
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
def _draft_order(st: Store, chat_id: int, draft: dict):
    members = st.list_members(chat_id)
    chosen = draft.get("participants")
    if chosen is not None:
        ids = {int(x) for x in chosen}
        ordered = [m for m in members if m["user_id"] in ids]
    else:
        ordered = members
    return ordered


def render_expense_confirm(st: Store, chat_id: int, draft: dict, rates: dict, viewer_id: int):
    currency = viewer_currency(st, chat_id, viewer_id)
    members = st.list_members(chat_id)
    names = {m["user_id"]: member_label(m) for m in members}
    by_id = {m["user_id"]: m for m in members}
    payer_id = draft["payer"]
    original = format_money(draft["amount_minor"], draft["currency"])
    cat = extras.normalize_category(draft.get("category"))
    cat_meta = extras.category_meta(cat)
    mode = draft.get("split_mode") or "equal"
    split_values = draft.get("split_values") or {}
    lines = [
        "🧾 <b>Подтверди трату</b>",
        "",
        f"🛒 {esc(draft['title'])}",
        f"💵 {original}" + (
            f" ≈ {fmt_in(draft['amount_base'], currency, rates)}"
            if draft["currency"] != currency else ""
        ),
        f"👤 Платил(а): <b>{esc(name_of(names, payer_id))}</b>",
        f"🏷 Категория: {cat_meta['emoji']} {cat_meta['label']}",
    ]
    if mode in ("exact", "weights") and split_values:
        parts = []
        for raw_uid, val in split_values.items():
            uid = int(raw_uid)
            if uid not in by_id:
                continue
            if mode == "exact":
                shown = format_money(int(val), draft["currency"])
            else:
                shown = str(val)
            parts.append(f"{esc(short(member_label(by_id[uid]), 14))} — {shown}")
        head = "⚖️ Своими суммами" if mode == "exact" else "⚖️ Долями"
        lines.append(head + ": " + ", ".join(parts))
    elif draft.get("participants") is not None:
        chosen = [by_id[int(x)] for x in draft["participants"] if int(x) in by_id]
        lines.append(
            (f"👥 Делим на {len(chosen)}: " +
             ", ".join(esc(member_label(m)) for m in chosen))
            if chosen else "👥 Пока никто не выбран — открой «Делить не на всех»")
    else:
        lines.append(
            f"👥 Делим на {len(members)} чел. поровну"
            + ("" if len(members) >= st.max_members else f" (сейчас в банке {len(members)})"))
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
        InlineKeyboardButton("👥 Делить не на всех", callback_data="exp:parts"),
        InlineKeyboardButton("⚖️ Неравные доли", callback_data="exp:shares"),
    ])
    rows.append([
        InlineKeyboardButton(f"🏷 {cat_meta['emoji']} {cat_meta['label']}", callback_data="exp:cat"),
        InlineKeyboardButton("⭐ В шаблоны", callback_data="exp:tpl"),
    ])
    rows.append([
        InlineKeyboardButton("✅ Добавить трату", callback_data="exp:confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="exp:cancel"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_expense_categories(active: str):
    rows = []
    row = []
    for code, meta in extras.CATEGORIES.items():
        mark = " ✅" if code == active else ""
        row.append(InlineKeyboardButton(
            f"{meta['emoji']} {meta['label']}{mark}",
            callback_data=f"exp:setcat:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Назад", callback_data="exp:back")])
    return (
        "🏷 <b>Категория траты</b>\n\nВыбери, к чему она относится — это нужно для итогов месяца.",
        InlineKeyboardMarkup(rows))


def render_expense_parts(st: Store, chat_id: int, draft: dict):
    members = st.list_members(chat_id)
    chosen = ({int(x) for x in draft["participants"]}
              if draft.get("participants") is not None
              else {m["user_id"] for m in members})
    lines = [
        "👥 <b>На кого делим</b>",
        "",
        "Отметь участников — сумма разделится поровну только между ними.",
    ]
    rows = []
    row = []
    for m in members:
        mark = " ✅" if m["user_id"] in chosen else " ⬜"
        row.append(InlineKeyboardButton(
            f"{short(member_label(m), 12)}{mark}",
            callback_data=f"exp:part:{m['user_id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        InlineKeyboardButton("👥 Все участники", callback_data="exp:parts:all"),
        InlineKeyboardButton("✅ Готово", callback_data="exp:parts:done"),
    ])
    rows.append([InlineKeyboardButton("↩️ Назад", callback_data="exp:back")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_expense_shares_mode(st: Store, chat_id: int, draft: dict):
    text = (
        "⚖️ <b>Неравные доли</b>\n\n"
        "Как делим сумму?\n"
        "• <b>Суммами</b> — например 500, 300, 200 (в валюте траты).\n"
        "• <b>Долями</b> — например 2, 1, 1 (больше число — больше доля)."
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💵 Суммами", callback_data="exp:sharemode:exact")],
        [InlineKeyboardButton("⚖️ Долями", callback_data="exp:sharemode:weights")],
        [InlineKeyboardButton("↩️ Назад", callback_data="exp:back")],
    ])
    return text, kb


def render_expense_shares_prompt(st: Store, chat_id: int, draft: dict, mode: str):
    members = _draft_order(st, chat_id, draft)
    lines = ["⚖️ <b>Неравные доли</b>", "", "Участники по порядку:"]
    for i, m in enumerate(members, 1):
        lines.append(f"{i}. {esc(member_label(m))}")
    if mode == "exact":
        lines += [
            "",
            f"Напиши через запятую суммы в {draft['currency']} для каждого, "
            f"например: <code>500, 300, 200</code>.\n"
            f"Сумма должна совпасть с {format_money(draft['amount_minor'], draft['currency'])}.",
        ]
    else:
        lines += [
            "",
            "Напиши через запятую доли, например: <code>2, 1, 1</code>.\n"
            "Можно 0 — тогда с этого участника ничего не делим.",
        ]
    lines += ["", "💡 Ответь <b>реплаем</b> на это сообщение."]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="exp:cancel")]])
    return "\n".join(lines), kb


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
        "category": extras.guess_category(title),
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
def _settle_scope(draft: dict) -> str:
    return "personal" if draft.get("scope") == "personal" else "shared"


def render_settle_debtors(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    shared = st.shared_balances(chat_id)
    pair_map = st.personal_debts_map(chat_id)
    outgoing: dict[int, int] = {}
    for (debtor_id, _creditor_id), cents in pair_map.items():
        outgoing[debtor_id] = outgoing.get(debtor_id, 0) + cents
    members = st.list_members(chat_id)
    shared_debtors = [m for m in members if shared.get(m["user_id"], 0) < 0]
    personal_debtors = [m for m in members if outgoing.get(m["user_id"], 0) > 0]
    lines = ["💸 <b>Оплатить долг</b>", ""]
    rows = []
    if shared_debtors:
        lines.append("🏦 <b>По общим тратам</b> — чей долг закрываем?")
        for m in shared_debtors:
            debt = -shared[m["user_id"]]
            label = f"🏦 {short(member_label(m), 12)} — {fmt_in(debt, currency, rates)}"
            rows.append([InlineKeyboardButton(
                label, callback_data=f"set:debtor:{m['user_id']}")])
    if personal_debtors:
        if shared_debtors:
            lines.append("")
        lines.append("📌 <b>Личные долги</b> — чей долг закрываем?")
        for m in personal_debtors:
            debt = outgoing[m["user_id"]]
            label = f"📌 {short(member_label(m), 12)} — {fmt_in(debt, currency, rates)}"
            rows.append([InlineKeyboardButton(
                label, callback_data=f"set:debtor:personal:{m['user_id']}")])
    if not shared_debtors and not personal_debtors:
        lines.append("Долгов нет 🎉")
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_settle_payers(st: Store, chat_id: int, draft: dict):
    members = st.list_members(chat_id)
    names = {m["user_id"]: member_label(m) for m in members}
    kind = "личный долг" if _settle_scope(draft) == "personal" else "долг"
    text = (
        "💸 <b>Оплатить долг</b>\n\n"
        f"Долг закрывает: <b>{esc(name_of(names, draft['debtor']))}</b>\n"
        f"Тип: {kind}\n"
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


def _settle_limits(st: Store, chat_id: int, draft: dict):
    """(debt, creditor or None, spendable limit) for a settlement draft.

    Shared expenses use group net balances; personal debts use the exact
    debtor->creditor pair without cross-member netting.
    """
    debtor = draft.get("debtor")
    if debtor is None:
        return 0, None, 0
    debtor = int(debtor)
    if _settle_scope(draft) == "personal":
        pair_map = st.personal_debts_map(chat_id)
        total = sum(cents for (d, _c), cents in pair_map.items() if d == debtor)
        raw = draft.get("creditor")
        if raw is None:
            return total, None, 0
        try:
            creditor = int(raw)
        except Exception:
            return total, None, 0
        if (creditor == debtor or not st.get_member(chat_id, creditor)):
            return total, None, 0
        owed = pair_map.get((debtor, creditor), 0)
        if owed <= 0:
            return total, None, 0
        return total, creditor, owed
    balances = st.shared_balances(chat_id)
    debt = max(0, -int(balances.get(debtor, 0)))
    raw = draft.get("creditor")
    if raw is None:
        return debt, None, debt
    try:
        creditor = int(raw)
    except Exception:
        return debt, None, debt
    if (creditor == debtor or balances.get(creditor, 0) <= 0
            or not st.get_member(chat_id, creditor)):
        return debt, None, debt
    return debt, creditor, min(debt, int(balances.get(creditor, 0)))


def render_settle_amount(st: Store, chat_id: int, viewer_id: int, draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    scope = _settle_scope(draft)
    pair_map = st.personal_debts_map(chat_id)
    shared = st.shared_balances(chat_id)
    debtor_id = int(draft["debtor"])
    debt, creditor, limit = _settle_limits(st, chat_id, draft)
    if scope == "personal":
        lines = [
            "💸 <b>Оплатить личный долг</b>",
            "",
            f"Долг <b>{esc(name_of(names, debtor_id))}</b>: "
            f"<b>{fmt_in(debt, currency, rates)}</b>",
            f"Платит <b>{esc(name_of(names, draft.get('payer')))}</b>",
        ]
        if creditor is not None:
            direct = pair_map.get((debtor_id, creditor), 0)
            lines.append(
                f"Кому: <b>{esc(name_of(names, creditor))}</b> "
                f"(лично ему должен {fmt_in(direct, currency, rates)})")
            lines.append(f"Можно отдать до <b>{fmt_in(limit, currency, rates)}</b>")
        else:
            lines.append("Кому: <b>выбери получателя личного долга</b>")
            lines.append("<i>Личные долги не смешиваются с общими тратами.</i>")
    else:
        lines = [
            "💸 <b>Оплатить долг</b>",
            "",
            f"Долг <b>{esc(name_of(names, debtor_id))}</b>: "
            f"<b>{fmt_in(debt, currency, rates)}</b>",
            f"Платит <b>{esc(name_of(names, draft.get('payer')))}</b>",
        ]
        if creditor is not None:
            lines.append(
                f"Кому: <b>{esc(name_of(names, creditor))}</b> "
                f"(ему должны {fmt_in(shared.get(creditor, 0), currency, rates)})")
            lines.append(f"Можно отдать до <b>{fmt_in(limit, currency, rates)}</b>")
        else:
            lines.append("Кому: <b>всем кредиторам пропорционально</b>")
            lines.append("<i>Можно выбрать одного человека — тогда долг уйдёт только ему.</i>")

    rows = []
    if scope != "personal":
        all_btn = ("✅ " if creditor is None else "") + "🤝 Всем пропорционально"
        rows.append([InlineKeyboardButton(all_btn, callback_data="set:creditor:all")])
    creditor_row = []
    members = st.list_members(chat_id)
    for m in members:
        uid = int(m["user_id"])
        if uid == debtor_id:
            continue
        if scope == "personal":
            owed = int(pair_map.get((debtor_id, uid), 0))
        else:
            owed = int(shared.get(uid, 0))
        if owed <= 0:
            continue
        mark = " ✅" if uid == creditor else ""
        creditor_row.append(InlineKeyboardButton(
            f"→ {short(member_label(m), 12)} ({fmt_in(owed, currency, rates)}){mark}",
            callback_data=f"set:creditor:{uid}"))
        if len(creditor_row) == 2:
            rows.append(creditor_row)
            creditor_row = []
    if creditor_row:
        rows.append(creditor_row)
    rows.append([InlineKeyboardButton(
        f"✅ Погасить полностью ({fmt_in(limit, currency, rates)})",
        callback_data="set:full")])
    rows.append([InlineKeyboardButton("✏️ Другая сумма…", callback_data="set:custom")])
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_settle_confirm(st: Store, chat_id: int, viewer_id: int, draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    _, creditor, _ = _settle_limits(st, chat_id, draft)
    personal_scope = _settle_scope(draft) == "personal"
    lines = [
        "💸 <b>Подтвердить оплату долга</b>",
        "",
        f"{esc(name_of(names, draft['payer']))} закрывает долг "
        f"{esc(name_of(names, draft['debtor']))} на "
        f"<b>{fmt_in(draft['amount_base'], currency, rates)}</b>",
    ]
    if creditor is not None:
        lines.append(f"Получатель: <b>{esc(name_of(names, creditor))}</b>")
    else:
        lines.append("Распределение: <b>всем кредиторам пропорционально</b>")
    if personal_scope:
        lines += ["", "<i>Личный долг: учитывается отдельно от общих трат.</i>"]
    lines += ["", "Долг спишется, кредиторам вернутся их суммы."]
    text = "\n".join(lines)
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


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "stats")


async def cmd_statement(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    store(ctx).ensure_bank(chat.id, chat.title)
    await show_panel(ctx, chat.id, update.effective_user.id, "statement")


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
async def _edit_or_reply(ctx, message, prompt_id, chat_id: int, text: str, kb):
    sent = False
    if prompt_id:
        try:
            await ctx.application.bot.edit_message_text(
                chat_id=chat_id, message_id=prompt_id, text=text,
                reply_markup=kb, parse_mode="HTML")
            sent = True
        except BadRequest:
            sent = False
    if not sent:
        await message.reply_text(text, reply_markup=kb, parse_mode="HTML")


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

    elif state.get("step") == "expense_shares":
        draft = dict(state.get("draft") or {})
        mode = draft.get("split_mode") or "exact"
        members = _draft_order(st, chat.id, draft)
        tokens = [x.strip() for x in message.text.replace(";", ",").split(",") if x.strip()]
        if len(tokens) != len(members):
            await message.reply_text(
                f"⚠️ Нужно ровно {len(members)} значений через запятую — по одному на участника.")
            return
        split_values = {}
        if mode == "exact":
            total = 0
            try:
                for m, tok in zip(members, tokens):
                    val = int(parse_to_minor(tok))
                    if val <= 0:
                        raise ValueError
                    split_values[str(m["user_id"])] = val
                    total += val
            except Exception:
                await message.reply_text(
                    "⚠️ Не разобрал суммы. Пример: <code>500, 300, 200</code>",
                    parse_mode="HTML")
                return
            if total != int(draft["amount_minor"]):
                await message.reply_text(
                    f"⚠️ Сумма долей {format_money(total, draft['currency'])} не равна "
                    f"сумме траты {format_money(draft['amount_minor'], draft['currency'])}. "
                    "Попробуй ещё раз.")
                return
        else:
            scale = Decimal(10000)
            try:
                for m, tok in zip(members, tokens):
                    d = Decimal(tok.replace(" ", "").replace(",", "."))
                    if d < 0:
                        raise ValueError
                    w = int((d * scale).to_integral_value())
                    if w > 0:
                        split_values[str(m["user_id"])] = w
            except (InvalidOperation, ValueError):
                await message.reply_text(
                    "⚠️ Не разобрал доли. Пример: <code>2, 1, 1</code>",
                    parse_mode="HTML")
                return
            if not split_values:
                await message.reply_text("⚠️ Сумма долей должна быть больше нуля.")
                return
        draft["split_mode"] = mode
        draft["split_values"] = split_values
        set_state(st, chat.id, user.id, {"step": "expense_draft", "draft": draft})
        try:
            rates_req = await get_rates(ctx, required=True)
        except RatesUnavailable:
            rates_req = rates
        text, kb = render_expense_confirm(st, chat.id, draft, rates_req, user.id)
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

    elif state.get("step") in ("edit_title", "edit_note"):
        draft = state.get("draft") or {}
        entry_id = draft.get("entry_id")
        entry = st.get_entry(chat.id, entry_id) if entry_id else None
        if not entry or not st.can_modify(entry, user.id):
            clear_state(st, chat.id, user.id)
            await message.reply_text("⚠️ Запись не найдена или уже недоступна.")
            return
        raw = (message.text or "").strip()
        if state.get("step") == "edit_title":
            if not raw:
                await message.reply_text("⚠️ Название не может быть пустым.")
                return
            updates = {"title": raw[:120]}
            flash = "✅ Название обновлено"
        else:
            updates = {"note": "" if raw in ("-", "—") else raw[:500]}
            flash = "✅ Заметка обновлена" if updates["note"] else "✅ Заметка убрана"
        try:
            st.update_entry(chat.id, entry_id, updates)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        clear_state(st, chat.id, user.id)
        rates_req = await get_rates(ctx)
        text, kb = render_entry_manage(st, chat.id, user.id, entry_id, rates_req, flash=flash)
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

    elif state.get("step") == "edit_amount":
        draft = state.get("draft") or {}
        entry_id = draft.get("entry_id")
        entry = st.get_entry(chat.id, entry_id) if entry_id else None
        if not entry or not st.can_modify(entry, user.id):
            clear_state(st, chat.id, user.id)
            await message.reply_text("⚠️ Запись не найдена или уже недоступна.")
            return
        try:
            minor, code = parse_simple_amount(message.text, entry["currency"])
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        try:
            rates_req = await get_rates(ctx, required=True)
            amount_base = to_base_cents(minor, code, rates_req)
        except RatesUnavailable:
            await message.reply_text("⚠️ Курсы валют временно недоступны, попробуй чуть позже.")
            return
        try:
            st.update_entry(chat.id, entry_id, {
                "amount_minor": minor, "currency": code, "amount_base": amount_base})
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        clear_state(st, chat.id, user.id)
        text, kb = render_entry_manage(st, chat.id, user.id, entry_id, rates_req,
                                       flash="✅ Сумма обновлена")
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

    elif state.get("step") in ("recurring_title", "recurring_amount", "recurring_day"):
        prompt_id = state.get("prompt_message_id")
        draft = dict(state.get("draft") or {})
        member = st.get_member(chat.id, user.id)
        default_currency = (member or {}).get("currency") or "USD"
        cancel_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("❌ Отмена", callback_data="rec:cancel")]])
        if state.get("step") == "recurring_title":
            raw = (message.text or "").strip()
            if not raw:
                await message.reply_text("⚠️ Название не может быть пустым.")
                return
            draft = {"title": raw[:80]}
            set_state(st, chat.id, user.id, {
                "step": "recurring_amount", "draft": draft,
                "prompt_message_id": prompt_id})
            text = (
                "🔁 <b>Новый регулярный платёж</b>\n\n"
                f"Название: <b>{esc(draft['title'])}</b>\n\n"
                f"Напиши сумму — например <code>500</code> или <code>20 $</code> "
                f"(валюта по умолчанию — {default_currency}). "
                "Ответь реплаем на это сообщение.")
            await _edit_or_reply(ctx, message, prompt_id, chat.id, text, cancel_kb)
            return
        if state.get("step") == "recurring_amount":
            try:
                minor, code = parse_simple_amount(message.text, default_currency)
            except ValueError as exc:
                await message.reply_text(f"⚠️ {exc}")
                return
            if minor <= 0 or code not in CURRENCIES:
                await message.reply_text("⚠️ Сумма должна быть больше нуля.")
                return
            draft["amount_minor"] = int(minor)
            draft["currency"] = code
            set_state(st, chat.id, user.id, {
                "step": "recurring_day", "draft": draft,
                "prompt_message_id": prompt_id})
            text = (
                "🔁 <b>Новый регулярный платёж</b>\n\n"
                f"Название: <b>{esc(draft.get('title', ''))}</b>\n"
                f"Сумма: {format_money(int(minor), code)}\n\n"
                "Напиши день месяца числом от 1 до 31 — например <code>15</code>. "
                "В этот день бот напомнит о платеже.")
            await _edit_or_reply(ctx, message, prompt_id, chat.id, text, cancel_kb)
            return
        # recurring_day
        try:
            day = int((message.text or "").strip())
        except ValueError:
            await message.reply_text("⚠️ День месяца — число от 1 до 31.")
            return
        if not 1 <= day <= 31:
            await message.reply_text("⚠️ День месяца — число от 1 до 31.")
            return
        draft["day_of_month"] = day
        payer = (member or {}).get("link_payer") or user.id
        if not st.get_member(chat.id, payer):
            payer = user.id
        draft["payer"] = payer
        draft["category"] = extras.guess_category(draft.get("title", ""))
        set_state(st, chat.id, user.id, {
            "step": "recurring_confirm", "draft": draft,
            "prompt_message_id": prompt_id})
        rates = await get_rates(ctx)
        text, kb = render_recurring_confirm(st, chat.id, user.id, draft, rates)
        await _edit_or_reply(ctx, message, prompt_id, chat.id, text, kb)
        return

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
        debt, creditor, limit = _settle_limits(st, chat.id, draft)
        if debt <= 0:
            await message.reply_text("У этого участника больше нет долга.")
            clear_state(st, chat.id, user.id)
            return
        if creditor is None and draft.get("creditor") is not None:
            await message.reply_text(
                "⚠️ Выбранному получателю уже ничего не должны — начни оплату заново.")
            clear_state(st, chat.id, user.id)
            return
        if amount_base > limit:
            names = name_map(st, chat.id)
            if amount_base > debt:
                why = f"это больше долга ({fmt_in(debt, default_currency, rates)})"
            elif creditor is not None:
                why = (f"этому получателю можно отдать не больше "
                       f"{fmt_in(limit, default_currency, rates)}")
            else:
                why = f"это больше долга ({fmt_in(debt, default_currency, rates)})"
            await message.reply_text(
                f"⚠️ Сумма слишком большая: {why}. "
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
        debtor_before = int(st.balances(chat.id).get(debtor_id, 0))
        st.add_debt(chat.id, creditor_id, debtor_id, user.id, "Долг",
                    minor, code, amount_base)
        debtor_after = int(st.balances(chat.id).get(debtor_id, 0))
        clear_state(st, chat.id, user.id)
        names = name_map(st, chat.id)
        currency = viewer_currency(st, chat.id, user.id)
        if debtor_before != 0:
            balance_line = (
                f"\nБаланс {esc(name_of(names, debtor_id))}: "
                f"{fmt_signed_in(debtor_before, currency, rates)} → "
                f"{fmt_signed_in(debtor_after, currency, rates)}"
                " <i>(итог; личный долг лёг на прежний баланс, "
                "но учитывается отдельно)</i>")
        else:
            balance_line = (
                f"\nБаланс {esc(name_of(names, debtor_id))}: "
                f"{fmt_signed_in(debtor_after, currency, rates)}"
                " <i>(личный долг учитывается отдельно)</i>")
        text = (
            "✅ <b>Личный долг добавлен</b>\n\n"
            f"📌 <b>{esc(name_of(names, debtor_id))}</b> должен(на) "
            f"<b>{esc(name_of(names, creditor_id))}</b> — {format_money(minor, code)}"
            + (f" ≈ {fmt_in(amount_base, currency, rates)}" if code != currency else "")
            + "\n<i>Учитывается отдельно от общих трат.</i>"
            + balance_line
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


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if not chat or not user or not message or not message.photo:
        return
    st = store(ctx)
    state = get_state(st, chat.id, user.id)
    if not state or state.get("step") != "receipt_photo":
        return
    draft = state.get("draft") or {}
    entry_id = draft.get("entry_id")
    entry = st.get_entry(chat.id, entry_id) if entry_id else None
    if not entry or not st.can_modify(entry, user.id):
        clear_state(st, chat.id, user.id)
        await message.reply_text("⚠️ Запись не найдена или уже недоступна.")
        return
    try:
        await message.delete()
    except Exception:
        pass
    photo = message.photo[-1]
    try:
        tg_file = await ctx.application.bot.get_file(photo.file_id)
        raw = bytes(await tg_file.download_as_bytearray())
        if len(raw) > 1_500_000:
            await message.reply_text("⚠️ Фото слишком большое — попробуй меньше или сожми.")
            return
        mime = "image/jpeg"
        data = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
        st.set_receipt(chat.id, entry_id, data)
    except Exception:
        log.exception("receipt photo failed")
        await message.reply_text("⚠️ Не получилось сохранить фото, попробуй ещё раз.")
        return
    clear_state(st, chat.id, user.id)
    rates = await get_rates(ctx)
    text, kb = render_entry_manage(st, chat.id, user.id, entry_id, rates,
                                   flash="📎 Чек прикреплён")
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

    rec_action = data.split(":")[1] if data.startswith("rec:") and ":" in data else ""
    if data.startswith("rec:") and rec_action in ("add", "skip"):
        parts = data.split(":")
        action = rec_action
        try:
            rec_id = int(parts[2])
        except (IndexError, ValueError):
            await alert("Некорректный платёж.")
            return
        rec = st.get_recurring(rec_id)
        if not rec or int(rec.get("chat_id")) != int(chat_id):
            await alert("Платёж не найден.")
            return
        if not member:
            await alert("Ты не участник банка. Нажми «Вступить в общий банк».")
            return
        now = datetime.now()
        ym = f"{now.year:04d}-{now.month:02d}"
        if action == "skip":
            st.set_recurring_last_run(rec_id, ym)
            await query.answer("Пропущено")
            try:
                await query.edit_message_text(
                    f"🔁 «{esc(rec['title'])}» в этом месяце пропущено.",
                    parse_mode="HTML")
            except BadRequest:
                pass
            return
        if action == "add":
            try:
                rates_req = await get_rates(ctx, required=True)
                amount_base = to_base_cents(
                    int(rec["amount_minor"]), rec["currency"], rates_req)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны, попробуй позже.")
                return
            payer_id = rec.get("payer") if st.get_member(chat_id, rec.get("payer")) else user_id
            st.add_expense(
                chat_id, payer_id, user_id, rec["title"],
                int(rec["amount_minor"]), rec["currency"], amount_base,
                category=rec.get("category") or extras.guess_category(rec["title"]))
            st.set_recurring_last_run(rec_id, ym)
            await query.answer("✅ Регулярная трата добавлена")
            try:
                await query.edit_message_text(
                    f"✅ Добавлено: «{esc(rec['title'])}» — "
                    f"{format_money(int(rec['amount_minor']), rec['currency'])}",
                    parse_mode="HTML")
            except BadRequest:
                pass
            return
        await query.answer()
        return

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
        elif screen == "stats":
            text, kb = render_stats(st, chat_id, user_id, rates)
        elif screen == "statement":
            text, kb = render_statement_screen(st, chat_id, user_id, rates)
        elif screen == "remind_style":
            text, kb = render_reminder_style(st, chat_id, user_id)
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

    if data.startswith("rec:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            text, kb = render_recurring(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "new":
            prompt = (
                "🔁 <b>Новый регулярный платёж</b>\n\n"
                "Напиши название — например, «Аренда» или «Интернет». "
                "Ответь реплаем на это сообщение.")
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data="rec:cancel")]])
            set_state(st, chat_id, user_id, {
                "step": "recurring_title",
                "prompt_message_id": query.message.message_id})
            await edit_message(query, prompt, kb)
            await query.answer()
            return
        if action == "del" and len(parts) > 2 and parts[2].isdigit():
            ok = st.delete_recurring(chat_id, int(parts[2]))
            text, kb = render_recurring(
                st, chat_id, user_id, rates,
                flash="✅ Платёж удалён" if ok else "Платёж уже удалён")
            await edit_message(query, text, kb)
            await query.answer("Платёж удалён" if ok else "Не найден")
            return
        if action == "cancel":
            clear_state(st, chat_id, user_id)
            text, kb = render_recurring(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Отменено")
            return
        if action == "create":
            state = get_state(st, chat_id, user_id) or {}
            draft = state.get("draft") or {}
            try:
                title = (draft.get("title") or "").strip()[:80]
                minor = int(draft.get("amount_minor") or 0)
                code = draft.get("currency") or ""
                day = int(draft.get("day_of_month") or 0)
                payer = int(draft.get("payer") or 0)
                if (not title or minor <= 0 or code not in CURRENCIES
                        or not 1 <= day <= 31 or not st.get_member(chat_id, payer)):
                    raise ValueError
            except (TypeError, ValueError):
                clear_state(st, chat_id, user_id)
                await alert("Черновик устарел — начни заново.")
                text, kb = render_recurring(st, chat_id, user_id, rates)
                await edit_message(query, text, kb)
                return
            st.add_recurring(
                chat_id, title, minor, code,
                extras.guess_category(title), payer, day, user_id)
            clear_state(st, chat_id, user_id)
            text, kb = render_recurring(st, chat_id, user_id, rates,
                                        flash=f"✅ «{esc(title)}» сохранён")
            await edit_message(query, text, kb)
            await query.answer("✅ Регулярный платёж добавлен")
            return
        await query.answer()
        return

    if data.startswith("hist:"):
        parts = data.split(":")
        kind = parts[1] if len(parts) > 1 else ""
        if kind not in ("expense", "debt", "settlement"):
            kind = None
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = render_history(st, chat_id, user_id, offset, rates, kind=kind)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data == "trash":
        text, kb = render_trash(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data.startswith("restore:"):
        try:
            entry_id = int(data.split(":", 1)[1])
        except ValueError:
            await alert("Некорректная запись.")
            return
        if st.restore_entry(chat_id, entry_id, within=24 * 3600):
            await query.answer("↩️ Запись возвращена в историю")
        else:
            await alert("Вернуть можно только в течение 24 часов.")
        text, kb = render_trash(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        return

    if data.startswith("remind_style:"):
        raw = data.split(":", 1)[1].strip().lower()
        if raw not in ("default", "rofl", "рофл", "рофлан", "рофлан-едишн",
                       "рофлан едишн", "рофлан-эдишн", "рофлан эдишн",
                       "roflan", "rofl-edition", "soprano", "сопрано",
                       "сопрано-едишн", "сопрано едишн", "сопрано-эдишн",
                       "сопрано эдишн", "sopranos", "soprano-edition"):
            await alert("Неизвестный стиль напоминаний.")
            return
        style = extras.normalize_reminder_style(raw)
        st.set_reminder_style(chat_id, style)
        flashed = "✅ Стиль: " + {
            "rofl": "🤬 Рофлан-едишн",
            "soprano": "🕴 Сопрано-едишн",
        }.get(style, "🙂 Обычные")
        text, kb = render_reminder_style(st, chat_id, user_id, flash=flashed)
        await edit_message(query, text, kb)
        await query.answer("Стиль сохранён")
        return

    if data == "remind":
        shared, personal_out = _split_obligations(st, chat_id)
        members = st.list_members(chat_id)
        debtors = []
        for m in members:
            uid = int(m["user_id"])
            shared_debt = max(0, -int(shared.get(uid, 0)))
            personal_debt = int(personal_out.get(uid, 0))
            if shared_debt or personal_debt:
                debtors.append((m, shared_debt, personal_debt))
        if not debtors:
            await alert("Долгов нет — напоминать некому 🎉")
            return
        style = st.get_reminder_style(chat_id)
        seed = f"{chat_id}:{int(time.time() // 86400)}"
        lines = []
        for m, shared_debt, personal_debt in debtors:
            code = m.get("currency") or "USD"
            total = _obligation_text(
                shared_debt, personal_debt, lambda c: fmt_in(c, code, rates))
            lines.append(extras.nudge_line(seed + ":" + str(m["user_id"]), style=style).format(
                name=esc(member_label(m)), total=total))
        text = "\n".join(lines)
        header = extras.remind_header(style)
        if header:
            text = header + "\n\n" + text
        try:
            await ctx.application.bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML")
            await query.answer("🔔 Напоминание отправлено в чат")
        except Exception:
            log.exception("remind failed")
            await alert("Не получилось отправить напоминание.")
        return

    if data == "export":
        names = name_map(st, chat_id)
        csv_bytes = extras.history_to_csv(st.all_entries(chat_id), names)
        try:
            from telegram import InputFile
            buf = io.BytesIO(csv_bytes)
            buf.name = "bank-history.csv"
            await ctx.application.bot.send_document(
                chat_id=chat_id,
                document=InputFile(buf, filename="bank-history.csv"),
                caption="📤 История банка (CSV)")
            await query.answer("📤 CSV отправлен в чат")
        except Exception:
            log.exception("export failed")
            await alert("Не получилось отправить CSV.")
        return

    if data == "settle_all":
        if not simplify_debts(st.shared_balances(chat_id)) and not st.personal_debts(chat_id):
            await alert("Долгов нет — все в расчёте 🎉")
            return
        text, kb = render_settle_all_confirm(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer()
        return

    if data == "settle_all:yes":
        shared_transfers = simplify_debts(st.shared_balances(chat_id))
        personal_pairs = st.personal_debts(chat_id)
        if not shared_transfers and not personal_pairs:
            await alert("Долгов уже нет 🎉")
            return
        for debtor_id, creditor_id, cents in shared_transfers:
            if (st.get_member(chat_id, debtor_id)
                    and st.get_member(chat_id, creditor_id)):
                try:
                    st.add_settlement(
                        chat_id, debtor_id, debtor_id, cents,
                        creditor=creditor_id, scope="shared")
                except ValueError:
                    pass
        for debtor_id, creditor_id, cents in personal_pairs:
            if (st.get_member(chat_id, debtor_id)
                    and st.get_member(chat_id, creditor_id)):
                try:
                    st.add_settlement(
                        chat_id, debtor_id, debtor_id, cents,
                        creditor=creditor_id, scope="personal")
                except ValueError:
                    pass
        clear_state(st, chat_id, user_id)
        text, kb = render_balances(st, chat_id, user_id, rates)
        await edit_message(query, text, kb)
        await query.answer("🧹 Все долги закрыты")
        return

    if data.startswith("tpl:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            text, kb = render_templates(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "del" and len(parts) > 2 and parts[2].isdigit():
            st.delete_template(chat_id, user_id, int(parts[2]))
            text, kb = render_templates(st, chat_id, user_id, rates)
            await edit_message(query, text, kb)
            await query.answer("Шаблон удалён")
            return
        if action == "use" and len(parts) > 2 and parts[2].isdigit():
            tpl = next((x for x in st.list_templates(chat_id, user_id)
                        if int(x["id"]) == int(parts[2])), None)
            if not tpl:
                await alert("Шаблон не найден.")
                return
            try:
                rates_req = await get_rates(ctx, required=True)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны.")
                return
            payer = member.get("link_payer") or user_id
            if not st.get_member(chat_id, payer):
                payer = user_id
            draft = {
                "title": tpl["title"],
                "amount_minor": int(tpl["amount_minor"]),
                "currency": tpl["currency"],
                "amount_base": to_base_cents(
                    int(tpl["amount_minor"]), tpl["currency"], rates_req),
                "payer": payer,
                "added_by": user_id,
                "category": tpl.get("category") or extras.guess_category(tpl["title"]),
            }
            set_state(st, chat_id, user_id, {"step": "expense_draft", "draft": draft})
            text, kb = render_expense_confirm(st, chat_id, draft, rates_req, user_id)
            await edit_message(query, text, kb)
            await query.answer()
            return

    if data.startswith("edit:"):
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            text, kb = render_edit_list(st, chat_id, user_id, offset, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        try:
            entry_id = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            await alert("Некорректная запись.")
            return
        entry = st.get_entry(chat_id, entry_id)
        if not entry:
            await alert("Запись не найдена или удалена.")
            return
        if not st.can_modify(entry, user_id):
            await alert("Менять можно только свои записи (кто добавил или платил).")
            return
        if action == "open":
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action in ("title", "amount", "note"):
            if entry["kind"] == "settlement":
                await alert("Закрытие долга нельзя изменить.")
                return
            prompts = {
                "title": (f"✏️ <b>Новое название</b>\n\nЗапись №{entry_id}: "
                          f"{esc(entry['title'] or '')}\n\nНапиши название и ответь "
                          "реплаем на это сообщение."),
                "amount": (f"✏️ <b>Новая сумма</b>\n\nЗапись №{entry_id}: "
                           f"{format_money(entry['amount_minor'], entry['currency'])}\n\n"
                           f"Напиши сумму одной строкой, например <code>500</code> или "
                           f"<code>20 $</code> (валюта по умолчанию — {entry['currency']})."),
                "note": (f"📝 <b>Заметка к записи №{entry_id}</b>\n\n"
                         "Напиши текст заметки (или <code>-</code>, чтобы убрать). "
                         "Ответь реплаем на это сообщение."),
            }
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data=f"edit:open:{entry_id}:0")]])
            await edit_message(query, prompts[action], kb)
            set_state(st, chat_id, user_id, {
                "step": f"edit_{action}",
                "draft": {"entry_id": entry_id},
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return
        if action == "cat":
            text, kb = render_entry_categories(entry_id, entry.get("category") or "other")
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "setcat" and len(parts) > 3:
            code = parts[3]
            if code not in extras.CATEGORIES:
                await alert("Неизвестная категория.")
                return
            st.update_entry(chat_id, entry_id, {"category": code})
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates,
                                           flash="✅ Категория обновлена")
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action in ("payer", "debtor"):
            text, kb = render_entry_member_choice(
                st, chat_id, user_id, entry_id, action, rates)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action in ("setpayer", "setdebtor") and len(parts) > 3:
            try:
                uid = int(parts[3])
            except ValueError:
                await alert("Некорректный участник.")
                return
            if not st.get_member(chat_id, uid):
                await alert("Участник не найден в банке.")
                return
            if action == "setdebtor":
                if entry["kind"] != "debt":
                    await alert("У траты нет должника.")
                    return
                if uid == int(entry["payer"]):
                    await alert("Должник и получатель должны быть разными.")
                    return
                updates = {"debtor": uid}
            else:
                if entry["kind"] == "debt" and uid == int(entry["debtor"]):
                    await alert("Должник и получатель должны быть разными.")
                    return
                updates = {"payer": uid}
            try:
                st.update_entry(chat_id, entry_id, updates)
            except ValueError as exc:
                await alert(str(exc))
                return
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates,
                                           flash="✅ Участник обновлён")
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "receipt":
            if entry["kind"] == "settlement":
                await alert("К закрытию долга чек не прикрепить.")
                return
            prompt = (
                "📎 <b>Чек к записи №%s</b>\n\n"
                "Пришли фото чека одним сообщением (ответь на это сообщение)." % entry_id)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data=f"edit:open:{entry_id}:0")]])
            await edit_message(query, prompt, kb)
            set_state(st, chat_id, user_id, {
                "step": "receipt_photo",
                "draft": {"entry_id": entry_id},
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return
        if action == "receipt_off":
            st.delete_receipt(chat_id, entry_id)
            text, kb = render_entry_manage(st, chat_id, user_id, entry_id, rates,
                                           flash="🗑 Чек убран")
            await edit_message(query, text, kb)
            await query.answer()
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
            entry = st.get_entry(chat_id, entry_id)
            if entry and not st.can_modify(entry, user_id):
                await alert("Удалять можно только свои записи (кто добавил или платил).")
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
            entry = st.get_entry(chat_id, entry_id)
            if entry and not st.can_modify(entry, user_id):
                await alert("Удалять можно только свои записи (кто добавил или платил).")
                return
            if st.delete_entry(chat_id, entry_id, deleted_by=user_id):
                await query.answer("🗑 Удалено (вернуть можно 24 ч в корзине)")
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
        if action == "back":
            set_state(st, chat_id, user_id, {"step": "expense_draft", "draft": dict(draft)})
            text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "cat":
            text, kb = render_expense_categories(
                extras.normalize_category(draft.get("category")))
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action.startswith("setcat:"):
            code = action.split(":", 1)[1]
            if code not in extras.CATEGORIES:
                await alert("Неизвестная категория.")
                return
            draft = dict(draft)
            draft["category"] = code
            set_state(st, chat_id, user_id, {"step": "expense_draft", "draft": draft})
            text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
            await edit_message(query, text, kb)
            await query.answer("🏷 Категория выбрана")
            return
        if action == "parts":
            text, kb = render_expense_parts(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action.startswith("part:"):
            try:
                uid = int(action.split(":", 1)[1])
            except ValueError:
                await alert("Некорректный участник.")
                return
            members = st.list_members(chat_id)
            all_ids = {m["user_id"] for m in members}
            if uid not in all_ids:
                await alert("Участник не найден в банке.")
                return
            current = ({int(x) for x in draft["participants"]}
                       if draft.get("participants") is not None else set(all_ids))
            if uid in current:
                current.discard(uid)
            else:
                current.add(uid)
            draft = dict(draft)
            ordered = [m["user_id"] for m in members if m["user_id"] in current]
            draft["participants"] = None if set(ordered) == all_ids else ordered
            draft.pop("split_mode", None)
            draft.pop("split_values", None)
            set_state(st, chat_id, user_id, {"step": "expense_draft", "draft": draft})
            text, kb = render_expense_parts(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "parts:all":
            draft = dict(draft)
            draft["participants"] = None
            draft.pop("split_mode", None)
            draft.pop("split_values", None)
            set_state(st, chat_id, user_id, {"step": "expense_draft", "draft": draft})
            text, kb = render_expense_parts(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "parts:done":
            if draft.get("participants") is not None and not draft.get("participants"):
                await alert("Выбери хотя бы одного участника.")
                return
            set_state(st, chat_id, user_id, {"step": "expense_draft", "draft": dict(draft)})
            text, kb = render_expense_confirm(st, chat_id, draft, rates, user_id)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "shares":
            text, kb = render_expense_shares_mode(st, chat_id, draft)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action.startswith("sharemode:"):
            mode = action.split(":", 1)[1]
            if mode not in ("exact", "weights"):
                await alert("Некорректный режим.")
                return
            draft = dict(draft)
            draft["split_mode"] = mode
            draft.pop("split_values", None)
            text, kb = render_expense_shares_prompt(st, chat_id, draft, mode)
            await edit_message(query, text, kb)
            set_state(st, chat_id, user_id, {
                "step": "expense_shares", "draft": draft,
                "prompt_message_id": query.message.message_id})
            await query.answer()
            return
        if action == "tpl":
            st.add_template(
                chat_id, user_id, draft["title"], int(draft["amount_minor"]),
                draft["currency"],
                draft.get("category") or extras.guess_category(draft["title"]))
            await query.answer("⭐ Шаблон сохранён")
            return
        if action == "confirm":
            try:
                rates_req = await get_rates(ctx, required=True)
            except RatesUnavailable:
                await alert("Курсы валют временно недоступны.")
                return
            mode = draft.get("split_mode") or "equal"
            participants = draft.get("participants")
            split_values = draft.get("split_values")
            if mode not in ("exact", "weights"):
                mode = "equal"
            if mode == "equal" and participants is not None and not participants:
                await alert("Выбери хотя бы одного участника.")
                return
            kwargs = {"category": draft.get("category")
                      or extras.guess_category(draft["title"])}
            if mode in ("exact", "weights") and split_values:
                kwargs["split_mode"] = mode
                kwargs["split_values"] = split_values
            elif participants is not None:
                kwargs["split_mode"] = "participants"
                kwargs["participants"] = participants
            expense_id = st.add_expense(
                chat_id, draft["payer"], draft.get("added_by") or user_id,
                draft["title"], draft["amount_minor"], draft["currency"],
                draft["amount_base"], **kwargs)
            clear_state(st, chat_id, user_id)
            names = name_map(st, chat_id)
            members = st.list_members(chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            if mode in ("exact", "weights") and split_values:
                share_line = "Доли распределены по выбору"
            elif participants is not None:
                share_line = f"Делится на {len(participants)} участников"
            else:
                share = draft["amount_base"] // max(len(members), 1)
                share_line = f"Доля каждого: ≈ {fmt_in(share, currency, rates_req)}"
            cat_meta = extras.category_meta(kwargs["category"])
            text = (
                "✅ <b>Трата добавлена</b>\n\n"
                f"🛒 {esc(draft['title'])} — {format_money(draft['amount_minor'], draft['currency'])}\n"
                f"🏷 {cat_meta['emoji']} {cat_meta['label']}\n"
                f"Платил(а): {esc(name_of(names, draft['payer']))}\n"
                f"{share_line}\n"
                f"№ {expense_id}"
            )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ Меню /jewish", callback_data="menu")]])
            await edit_message(query, text, kb)
            await query.answer("✅ Добавлено")
            return

    if data.startswith("stmt:"):
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else "view"
        arg = parts[2] if len(parts) > 2 else "all"
        ym = statement_mod.normalize_ym(arg)
        if ym == "":
            await alert("Некорректный месяц.")
            return
        slug = "all" if ym is None else ym
        if action == "view":
            text, kb = render_statement_screen(
                st, chat_id, user_id, rates, arg)
            await edit_message(query, text, kb)
            await query.answer()
            return
        if action == "send":
            try:
                report = statement_mod.build_statement(
                    st, chat_id, user_id, rates, ym=ym)
                body_text = statement_mod.render_statement(
                    report, html_mode=False)
                await _send_statement_text(
                    ctx, chat_id, body_text, slug, report["bank_title"],
                    report["period"]["label"])
                await query.answer("📄 Выписка отправлена в чат")
            except Exception:
                log.exception("statement send failed")
                await alert("Не получилось отправить выписку.")
            return
        if action == "csv":
            try:
                report = statement_mod.build_statement(
                    st, chat_id, user_id, rates, ym=ym)
                csv_bytes = statement_mod.statement_to_csv(report)
                from telegram import InputFile
                buf = io.BytesIO(csv_bytes)
                buf.name = f"statement-{slug}.csv"
                await ctx.application.bot.send_document(
                    chat_id=chat_id,
                    document=InputFile(buf, filename=f"statement-{slug}.csv"),
                    caption="📄 Выписка (CSV)")
                await query.answer("⬇️ CSV выписки отправлен в чат")
            except Exception:
                log.exception("statement csv failed")
                await alert("Не получилось отправить CSV выписки.")
            return
        await alert("Неизвестное действие выписки.")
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
            raw_target = rest.split(":", 1)[1]
            scope = "shared"
            if raw_target.startswith("personal:"):
                scope = "personal"
                raw_target = raw_target.split(":", 1)[1]
            try:
                debtor_id = int(raw_target)
            except ValueError:
                await alert("Некорректный должник.")
                return
            draft["debtor"] = debtor_id
            draft["scope"] = scope
            draft.pop("creditor", None)
            if scope == "personal":
                pairs = st.personal_debts_map(chat_id)
                targets = sorted(
                    ((c, cents) for (d, c), cents in pairs.items()
                     if d == debtor_id),
                    key=lambda x: (-x[1], x[0]))
                if not targets:
                    await alert("У этого участника нет личного долга.")
                    return
                draft["creditor"] = targets[0][0]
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
        if rest.startswith("creditor:"):
            raw_creditor = rest.split(":", 1)[1]
            scope = _settle_scope(draft)
            if raw_creditor == "all":
                if scope == "personal":
                    await alert("Для личного долга выбери конкретного получателя.")
                    return
                draft.pop("creditor", None)
            else:
                try:
                    creditor_id = int(raw_creditor)
                except ValueError:
                    await alert("Некорректный получатель.")
                    return
                if creditor_id == draft.get("debtor"):
                    await alert("Должник не может платить сам себе.")
                    return
                if scope == "personal":
                    owed = st.personal_debts_map(chat_id).get(
                        (int(draft["debtor"]), creditor_id), 0)
                else:
                    owed = st.shared_balances(chat_id).get(creditor_id, 0)
                if owed <= 0:
                    await alert("Этому участнику ничего не должны.")
                    return
                draft["creditor"] = creditor_id
            set_state(st, chat_id, user_id, {"step": "settle_draft", "draft": draft})
            text, kb = render_settle_amount(st, chat_id, user_id, draft, rates)
            await edit_message(query, text, kb)
            await query.answer("Получатель выбран")
            return
        if rest == "full":
            debt, creditor, limit = _settle_limits(st, chat_id, draft)
            if debt <= 0:
                await alert("Долга уже нет.")
                return
            if draft.get("creditor") is not None and creditor is None:
                draft.pop("creditor", None)
                set_state(st, chat_id, user_id, {"step": "settle_draft", "draft": draft})
                text, kb = render_settle_amount(st, chat_id, user_id, draft, rates)
                await edit_message(query, text, kb)
                await query.answer("Этому получателю уже ничего не должны — выбери другого.", show_alert=True)
                return
            if limit <= 0:
                await alert("Этому получателю уже ничего не должны.")
                return
            draft["amount_base"] = limit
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
            creditor = draft.get("creditor")
            scope = _settle_scope(draft)
            try:
                st.add_settlement(chat_id, draft["payer"], draft["debtor"],
                                  int(amount), creditor=creditor, scope=scope)
            except ValueError as exc:
                await alert(str(exc))
                return
            clear_state(st, chat_id, user_id)
            names = name_map(st, chat_id)
            currency = viewer_currency(st, chat_id, user_id)
            target = (f" перед {esc(name_of(names, creditor))}"
                      if creditor is not None else "")
            text = (
                "✅ <b>Долг закрыт</b>\n\n"
                f"{esc(name_of(names, draft['payer']))} закрыл(а) долг "
                f"{esc(name_of(names, draft['debtor']))}{target} на "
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


DEFAULT_RATES = dict(FALLBACK_RATES)


async def run_housekeeping(app, now=None, force: bool = False, force_digest: bool = False):
    """Idempotent background chores: purge old trash, recurring payments,
    weekly digest. Called after webhook updates, by /api/cron, and by the
    polling job queue when available."""
    bot_data = getattr(app, "bot_data", None)
    st = bot_data.get("store") if bot_data else None
    if not st:
        return {"skipped": True}
    ts = int(now if now is not None else time.time())
    if not force:
        last = st.get_meta("last_housekeeping")
        try:
            if last and ts - int(last) < 300:
                return {"skipped": True}
        except ValueError:
            pass
    st.set_meta("last_housekeeping", str(ts))
    result = {"purged": 0, "recurring": 0, "digests": 0}
    rates = st.get_rates_any() or dict(DEFAULT_RATES)
    now_dt = datetime.fromtimestamp(ts)
    ym = f"{now_dt.year:04d}-{now_dt.month:02d}"
    for bank in st.all_banks():
        chat_id = bank["chat_id"]
        title = bank.get("title") or "Общий банк"
        try:
            style = st.get_reminder_style(chat_id)
            result["purged"] += int(st.purge_old_deleted(chat_id) or 0)
            for rec in st.list_recurring(chat_id):
                if rec.get("last_run_ym") == ym:
                    continue
                try:
                    day = int(rec.get("day_of_month") or 1)
                except (TypeError, ValueError):
                    day = 1
                if day > now_dt.day:
                    continue
                if not st.list_members(chat_id):
                    continue
                line = extras.recurring_line(
                    f"{chat_id}:{rec['id']}:{ym}", style=style).format(
                    title=esc(rec["title"]),
                    amount=format_money(int(rec["amount_minor"]), rec["currency"]))
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Добавить", callback_data=f"rec:add:{rec['id']}"),
                    InlineKeyboardButton("Пропустить", callback_data=f"rec:skip:{rec['id']}"),
                ]])
                try:
                    await app.bot.send_message(
                        chat_id=chat_id, text=line, reply_markup=kb, parse_mode="HTML")
                    st.set_recurring_last_run(rec["id"], ym)
                    result["recurring"] += 1
                except Exception:
                    log.exception("recurring reminder failed for chat %s", chat_id)

            key = f"digest:{chat_id}"
            last_digest = st.get_meta(key)
            if not last_digest:
                st.set_meta(key, str(ts))
            else:
                try:
                    due = force_digest or ts - int(last_digest) >= 7 * 86400
                except ValueError:
                    due = True
                if due:
                    members = st.list_members(chat_id)
                    if len(members) >= 2:
                        shared, personal_out = _split_obligations(st, chat_id)
                        debtors = []
                        for m in members:
                            uid = int(m["user_id"])
                            shared_debt = max(0, -int(shared.get(uid, 0)))
                            personal_debt = int(personal_out.get(uid, 0))
                            if shared_debt or personal_debt:
                                debtors.append((m, shared_debt, personal_debt))
                        week = st.expenses_since(chat_id, ts - 7 * 86400)
                        week_total = sum(int(r["amount_base"]) for r in week)
                        if debtors or week_total:
                            digest_seed = f"{chat_id}:{ym}:{ts // 86400}"
                            lines = [extras.digest_head(
                                digest_seed, style=style).format(bank=esc(title))]
                            if week_total:
                                lines.append(
                                    f"💸 За неделю потрачено: <b>{format_money(week_total, 'USD')}</b>")
                            if debtors:
                                lines.append("")
                                if style == "rofl":
                                    lines.append("💀 Должники:")
                                elif style == "soprano":
                                    lines.append("🕴 Должники перед семьёй:")
                                else:
                                    lines.append("Долги:")
                                for m, shared_debt, personal_debt in debtors:
                                    code = m.get("currency") or "USD"
                                    total = _obligation_text(
                                        shared_debt, personal_debt,
                                        lambda c, code=code: fmt_in(c, code, rates))
                                    lines.append(f"• {esc(member_label(m))} — <b>{total}</b>")
                            else:
                                lines.append(extras.digest_clear_line(
                                    digest_seed, style=style))
                            await app.bot.send_message(
                                chat_id=chat_id, text="\n".join(lines), parse_mode="HTML")
                            result["digests"] += 1
                        st.set_meta(key, str(ts))
        except Exception:
            log.exception("housekeeping failed for chat %s", chat_id)
    return result


async def housekeeping_job(ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await run_housekeeping(ctx.application, force=True)
    except Exception:
        log.exception("housekeeping job failed")


async def on_error(update, ctx):
    log.exception("update failed", exc_info=ctx.error)


async def post_init(app: Application):
    set_bot_username(app.bot.username)
    await app.bot.set_my_commands([
        BotCommand("jewish", "Панель общего банка"),
        BotCommand("add", "Добавить трату: /add Продукты 120 GEL"),
        BotCommand("balance", "Балансы участников"),
        BotCommand("stats", "Итоги месяца"),
        BotCommand("statement", "Выписка: кто что платил и кто кому платит"),
        BotCommand("join", "Вступить в общий банк"),
        BotCommand("help", "Как пользоваться"),
    ])
    try:
        jq = app.job_queue
        if jq is not None:
            jq.run_repeating(housekeeping_job, interval=6 * 3600, first=300)
    except Exception:
        pass  # job-queue extra not installed (Vercel cron / webhook hooks handle it)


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
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("statement", cmd_statement))
    app.add_handler(CommandHandler("join", cmd_join))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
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
