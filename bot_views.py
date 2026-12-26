"""Pure rendering helpers for the /jewish Telegram bot.

Moved out of ``bot.py`` to keep that module focused on handlers and I/O.
Every public name here is re-exported from ``bot.py`` so existing callers
(``bot.render_main`` and friends) keep working.
"""

from __future__ import annotations

import sys
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from money import (
    CURRENCIES,
    format_money,
    format_signed,
    from_base_cents,
    to_base_cents,
)
import extras
import statement as statement_mod
from constants import (
    DEFAULT_CURRENCY,
    DEFAULT_DEBT_TITLE,
    HISTORY_PAGE_SIZE,
    KIND_DEBT,
    KIND_EXPENSE,
    KIND_SETTLEMENT,
    MAX_SHORT_TEXT_DEFAULT,
    SPLIT_EQUAL,
    SPLIT_EXACT,
    SPLIT_WEIGHTS,
    STATEMENT_ALL_SLUG,
    STATEMENT_MONTH_BUTTONS,
    STATEMENT_PREVIEW_LENGTH,
    STATS_TOP_PAYERS,
)
from services import member_label, member_name_map as name_map
from store import Store
from time_utils import current_ym
from web_auth import encode_start_param

HISTORY_PAGE = HISTORY_PAGE_SIZE


def _bot_global(name: str, default: str = "") -> str:
    """Read a mutable setting (WEBAPP_URL/BOT_USERNAME) from ``bot`` lazily.

    The bot module updates these at runtime via set_webapp_base and
    post_init, so render helpers must look them up when called.
    """
    bot_mod = sys.modules.get("bot")
    if bot_mod is not None:
        return getattr(bot_mod, name, default)
    return default


def esc(text) -> str:
    """Escape user text for Telegram HTML parse_mode."""
    return extras.escape_for_telegram(text)


def name_of(names: dict, uid) -> str:
    return names.get(uid, str(uid))


def short(text: str, limit: int = MAX_SHORT_TEXT_DEFAULT) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def fmt_in(cents_base: int, code: str, rates: dict) -> str:
    return format_money(from_base_cents(cents_base, code, rates), code)


def fmt_signed_in(cents_base: int, code: str, rates: dict) -> str:
    return format_signed(from_base_cents(cents_base, code, rates), code)


def viewer_currency(st: Store, chat_id: int, user_id: int) -> str:
    member = st.get_member(chat_id, user_id)
    return (member["currency"] if member and member.get("currency") in CURRENCIES
            else DEFAULT_CURRENCY)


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
    bot_username = _bot_global("BOT_USERNAME")
    if bot_username and chat_id is not None:
        rows.append([InlineKeyboardButton(
            "🌐 Открыть банк",
            url=f"https://t.me/{bot_username}?startapp={encode_start_param(chat_id)}")])
    return InlineKeyboardMarkup(rows)


def _outgoing_totals(st: Store, chat_id: int) -> dict[int, int]:
    """Total merged outgoing transfers per debtor (reminders/digest)."""
    totals: dict[int, int] = {}
    for t in st.combined_transfers(chat_id):
        uid = int(t["from_id"])
        totals[uid] = totals.get(uid, 0) + int(t["amount_base"])
    return totals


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
        lines.append(f"💼 Твой баланс: <b>{fmt_signed_in(bal, currency, rates)}</b>")
        if bal > 0:
            lines.append("Тебе должны — ты в плюсе 🙂")
        elif bal < 0:
            lines.append("Ты должен банку — закрой кнопкой «💸 Оплатить долг»")
        else:
            lines.append("Всё в ноль 🎉")
        transfers = st.combined_transfers(chat_id)
        out_rows = [t for t in transfers if int(t["from_id"]) == int(viewer_id)]
        in_rows = [t for t in transfers if int(t["to_id"]) == int(viewer_id)]
        if out_rows or in_rows:
            names = {m["user_id"]: member_label(m) for m in members}
            lines.append("")
            if out_rows:
                lines.append("↗ Ты переводишь: " + ", ".join(
                    f"{esc(name_of(names, t['to_id']))} — "
                    f"{fmt_in(int(t['amount_base']), currency, rates)}"
                    for t in out_rows))
            if in_rows:
                lines.append("↙ Ты получаешь: " + ", ".join(
                    f"{esc(name_of(names, t['from_id']))} — "
                    f"{fmt_in(int(t['amount_base']), currency, rates)}"
                    for t in in_rows))
    else:
        lines.append("")
        lines.append("👋 Ты ещё не в банке. Нажми «✅ Вступить в общий банк» — и новые траты поделятся и на тебя.")
    total = st.total_expenses_base(chat_id)
    if total:
        lines.append(f"📊 Всего потрачено: {fmt_in(total, currency, rates)}")
    lines.append("")
    if _bot_global("WEBAPP_URL") or _bot_global("BOT_USERNAME"):
        lines.append("<i>🌐 Удобнее всего — в Mini App: кнопка «🌐 Открыть банк» ниже или «💎 Банк» в меню бота.</i>")
    else:
        lines.append("<i>Траты делятся поровну между участниками. Суммы видны каждому в его валюте.</i>")
    return "\n".join(lines), menu_keyboard(member is not None, currency, chat_id)


def render_balances(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    members = st.list_members(chat_id)
    balances = st.balances(chat_id)
    lines = [f"💰 <b>Балансы</b> <i>(в {currency}, по текущему курсу)</i>", ""]
    names = {m["user_id"]: member_label(m) for m in members}
    transfers = st.combined_transfers(chat_id)
    out_map: dict[int, list] = {}
    in_map: dict[int, list] = {}
    for t in transfers:
        out_map.setdefault(int(t["from_id"]), []).append(t)
        in_map.setdefault(int(t["to_id"]), []).append(t)
    ordered = sorted(members, key=lambda m: -balances.get(m["user_id"], 0))
    for m in ordered:
        uid = int(m["user_id"])
        bal = balances.get(uid, 0)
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
        if out_map.get(uid):
            line += "\n  ↗ переводит: " + ", ".join(
                f"{esc(name_of(names, t['to_id']))} — "
                f"{fmt_in(int(t['amount_base']), currency, rates)}"
                for t in out_map[uid])
        if in_map.get(uid):
            line += "\n  ↙ получает: " + ", ".join(
                f"{esc(name_of(names, t['from_id']))} — "
                f"{fmt_in(int(t['amount_base']), currency, rates)}"
                for t in in_map[uid])
        lines.append(line)
    if transfers:
        lines.append("")
        lines.append("↔️ <b>Кто кому переводит:</b>")
        for t in transfers:
            lines.append(
                f"• {esc(name_of(names, t['from_id']))} → "
                f"{esc(name_of(names, t['to_id']))}: "
                f"{fmt_in(int(t['amount_base']), currency, rates)}"
            )
    rows = [[InlineKeyboardButton("📊 Итоги месяца", callback_data="view:stats")]]
    if transfers:
        rows.append([InlineKeyboardButton(
            "🧹 Закрыть все долги", callback_data="settle_all")])
    rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _entry_kind_text(r, names: dict) -> str:
    if r["kind"] == KIND_SETTLEMENT:
        return f"закрытие долга {name_of(names, r['debtor'])}"
    if r["kind"] == KIND_DEBT:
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
        base_usd = fmt_in(r["amount_base"], DEFAULT_CURRENCY, rates)
        if r["kind"] == KIND_SETTLEMENT:
            target = _settlement_target_html(
                st, chat_id, r["id"], names, currency, rates)
            lines.append(
                f"💸 <b>{esc(name_of(names, r['payer']))}</b> закрыл(а) долг "
                f"<b>{esc(name_of(names, r['debtor']))}</b>{target}: "
                f"{base_usd} · {when}"
            )
        elif r["kind"] == KIND_DEBT:
            original = format_money(r["amount_minor"], r["currency"])
            approx = ""
            if r["currency"] != currency:
                approx = f" ≈ {fmt_in(r['amount_base'], currency, rates)}"
            title = r.get("title") or DEFAULT_DEBT_TITLE
            prefix = "📌" if title == DEFAULT_DEBT_TITLE else f"📌 {esc(title)}:"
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
    for code, label in ((None, "Все"), (KIND_EXPENSE, "🛒 Траты"),
                        (KIND_DEBT, "📌 Долги"), (KIND_SETTLEMENT, "💸 Закрытия")):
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
    if r["kind"] == KIND_SETTLEMENT:
        warn = "Долг вернётся в балансы участников."
    elif r["kind"] == KIND_DEBT:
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
        for item in stats["by_payer"][:STATS_TOP_PAYERS]:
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
        statement_mod.render_statement(report, html_mode=True), STATEMENT_PREVIEW_LENGTH)
    slug = STATEMENT_ALL_SLUG if ym is None else ym
    cur_ym = current_ym()

    def label_for(code, base):
        mark = "✅ " if ym == code else ""
        return f"{mark}{base}"

    rows = [[
        InlineKeyboardButton(label_for(None, "📅 Всё время"),
                             callback_data=f"stmt:view:{STATEMENT_ALL_SLUG}"),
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
    for m in months[:STATEMENT_MONTH_BUTTONS]:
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
    if r["kind"] == KIND_EXPENSE:
        cat = extras.category_meta(r.get("category"))
        lines += [
            f"🛒 <b>{esc(r['title'])}</b>",
            f"💵 {original}{approx}",
            f"🏷 {cat['emoji']} {cat['label']}",
            f"👤 Платил(а): {esc(name_of(names, r['payer']))}",
        ]
    elif r["kind"] == KIND_DEBT:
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
    if r["kind"] == KIND_EXPENSE:
        rows.append([
            InlineKeyboardButton("🏷 Категория", callback_data=f"edit:cat:{r['id']}"),
            InlineKeyboardButton("📝 Заметка", callback_data=f"edit:note:{r['id']}"),
        ])
    else:
        rows.append([InlineKeyboardButton("📝 Заметка", callback_data=f"edit:note:{r['id']}")])
    if r["kind"] == KIND_DEBT:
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
    if r["kind"] == KIND_SETTLEMENT:
        return "Закрытие долга менять нельзя.", InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Назад", callback_data=f"edit:open:{entry_id}:0")]])
    if field == "debtor" and r["kind"] != KIND_DEBT:
        return "У траты нет должника.", InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Назад", callback_data=f"edit:open:{entry_id}:0")]])
    members = st.list_members(chat_id)
    current = r["debtor"] if field == "debtor" else r["payer"]
    title = "Кто должен" if field == "debtor" else ("Кто получает" if r["kind"] == KIND_DEBT else "Кто платил(а)")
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
    transfers = st.combined_transfers(chat_id)
    lines = [
        "🧹 <b>Закрыть все долги</b>",
        "",
        "Все долги в банке будут погашены от имени их должников, балансы станут нулевыми:",
        "",
    ]
    for t in transfers:
        lines.append(
            f"• {esc(name_of(names, t['from_id']))} → "
            f"{esc(name_of(names, t['to_id']))}: "
            f"{fmt_in(int(t['amount_base']), currency, rates)}")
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
    "кто что заплатил, доли, долги, кто кому платит и закрытия долгов за период "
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
        "Сейчас: <b>%s</b>" % extras.style_label(current),
    ])

    def mark(style):
        label = extras.style_label(style)
        return ("✅ " if style == current else "") + label

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(mark("default"), callback_data="remind_style:default")],
        [InlineKeyboardButton(mark("rofl"), callback_data="remind_style:rofl")],
        [InlineKeyboardButton(mark("soprano"), callback_data="remind_style:soprano")],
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
    mode = draft.get("split_mode") or SPLIT_EQUAL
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
    if mode in (SPLIT_EXACT, SPLIT_WEIGHTS) and split_values:
        parts = []
        for raw_uid, val in split_values.items():
            uid = int(raw_uid)
            if uid not in by_id:
                continue
            if mode == SPLIT_EXACT:
                shown = format_money(int(val), draft["currency"])
            else:
                shown = str(val)
            parts.append(f"{esc(short(member_label(by_id[uid]), 14))} — {shown}")
        head = "⚖️ Своими суммами" if mode == SPLIT_EXACT else "⚖️ Долями"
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
    if mode == SPLIT_EXACT:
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


def render_settle_debtors(st: Store, chat_id: int, viewer_id: int, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    members = st.list_members(chat_id)
    outgoing = _outgoing_totals(st, chat_id)
    debtors = sorted(
        (m for m in members if outgoing.get(int(m["user_id"]), 0) > 0),
        key=lambda m: (-outgoing.get(int(m["user_id"]), 0), int(m["user_id"])),
    )
    lines = ["💸 <b>Оплатить долг</b>", ""]
    rows = []
    if debtors:
        lines.append("Чей долг закрываем?")
        for m in debtors:
            debt = outgoing.get(int(m["user_id"]), 0)
            label = f"{short(member_label(m), 14)} — {fmt_in(debt, currency, rates)}"
            rows.append([InlineKeyboardButton(
                label, callback_data=f"set:debtor:{m['user_id']}")])
    else:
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


def _settle_limits(st: Store, chat_id: int, draft: dict):
    """(total outgoing, creditor or None, spendable limit) for a draft.

    Outgoing obligations come from the merged transfer list: a personal debt
    is paid to its creditor and is not capped by unrelated incoming credit.
    """
    debtor = draft.get("debtor")
    if debtor is None:
        return 0, None, 0
    debtor = int(debtor)
    rows = st.outgoing_transfers(chat_id, debtor)
    total = sum(int(t["amount_base"]) for t in rows)
    raw = draft.get("creditor")
    if raw in (None, "all"):
        return total, None, total
    try:
        creditor = int(raw)
    except Exception:
        return total, None, 0
    if (creditor == debtor or not st.get_member(chat_id, creditor)):
        return total, None, 0
    row = next((t for t in rows if int(t["to_id"]) == creditor), None)
    if not row or int(row["amount_base"]) <= 0:
        return total, None, 0
    return total, creditor, int(row["amount_base"])


def render_settle_amount(st: Store, chat_id: int, viewer_id: int, draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    debtor_id = int(draft["debtor"])
    rows_out = st.outgoing_transfers(chat_id, debtor_id)
    total, creditor, limit = _settle_limits(st, chat_id, draft)
    lines = [
        "💸 <b>Оплатить долг</b>",
        "",
        f"Долг <b>{esc(name_of(names, debtor_id))}</b>: "
        f"<b>{fmt_in(total, currency, rates)}</b>",
        f"Платит <b>{esc(name_of(names, draft.get('payer')))}</b>",
    ]
    if creditor is not None:
        lines.append(f"Кому: <b>{esc(name_of(names, creditor))}</b>")
        lines.append(f"Можно отдать до <b>{fmt_in(limit, currency, rates)}</b>")
    elif len(rows_out) == 1:
        only = int(rows_out[0]["to_id"])
        lines.append(f"Кому: <b>{esc(name_of(names, only))}</b>")
        lines.append(f"Можно отдать до <b>{fmt_in(limit, currency, rates)}</b>")
    else:
        lines.append("Кому: <b>всем кредиторам пропорционально</b>")
        lines.append("<i>Можно выбрать одного получателя ниже.</i>")

    kb_rows = [[InlineKeyboardButton(
        ("✅ " if creditor is None else "") + "🤝 Всем пропорционально",
        callback_data="set:creditor:all")]]
    creditor_row = []
    for t in rows_out:
        uid = int(t["to_id"])
        if uid == debtor_id:
            continue
        owed = int(t["amount_base"])
        mark = " ✅" if uid == creditor else ""
        creditor_row.append(InlineKeyboardButton(
            f"→ {short(name_of(names, uid), 12)} ({fmt_in(owed, currency, rates)}){mark}",
            callback_data=f"set:creditor:{uid}"))
        if len(creditor_row) == 2:
            kb_rows.append(creditor_row)
            creditor_row = []
    if creditor_row:
        kb_rows.append(creditor_row)
    kb_rows.append([InlineKeyboardButton(
        f"✅ Погасить полностью ({fmt_in(limit, currency, rates)})",
        callback_data="set:full")])
    kb_rows.append([InlineKeyboardButton("✏️ Другая сумма…", callback_data="set:custom")])
    kb_rows.append([InlineKeyboardButton("↩️ Меню", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


def render_settle_confirm(st: Store, chat_id: int, viewer_id: int, draft: dict, rates: dict):
    currency = viewer_currency(st, chat_id, viewer_id)
    names = name_map(st, chat_id)
    creditor = draft.get("creditor")
    if creditor is None:
        rows_out = st.outgoing_transfers(chat_id, int(draft["debtor"]))
        if len(rows_out) == 1:
            creditor = int(rows_out[0]["to_id"])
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
    lines += ["", "Долг спишется, кредиторам вернутся их суммы."]
    text = "\n".join(lines)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Подтвердить", callback_data="set:confirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="set:cancel"),
    ]])
    return text, kb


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
