"""Mini App API action handlers (business logic, no HTTP plumbing).

``do_action`` receives already authenticated context from ``app.py`` and
returns a JSON-serialisable dict or raises ``ApiError``. Side effects that
need Telegram (notifications, statement delivery) are injected as callbacks so
this module stays testable without FastAPI/PTB globals.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

import extras
import statement as statement_mod
from constants import (
    DEFAULT_CURRENCY,
    DEFAULT_DEBT_TITLE,
    KIND_DEBT,
    KIND_EXPENSE,
    KIND_SETTLEMENT,
    MAX_NOTE_LENGTH,
    MAX_RECEIPT_DATA_URL_LENGTH,
    MAX_TITLE_LENGTH,
    RECEIPT_IMAGE_PREFIXES,
    SCOPE_COMBINED,
    SCOPE_PERSONAL,
    SCOPES,
    SPLIT_EQUAL,
    SPLIT_EXACT,
    SPLIT_PARTICIPANTS,
    SPLIT_WEIGHTS,
    STATEMENT_ALL_SLUG,
    TRASH_RESTORE_WINDOW_SECONDS,
)
from errors import ApiError
from money import (
    CURRENCIES,
    format_money,
    from_base_cents,
    to_base_cents,
)
from rates import get_rates
from services import (
    build_display_name,
    build_reminder_message,
    close_all_debts,
    member_label,
)
from store import BankFullError, Store
from validation import parse_int, valid_amount_minor, valid_currency


@dataclass
class ActionContext:
    st: Store
    chat_id: int
    user: dict
    body: dict
    user_id: int
    names: dict
    notify: callable
    send_statement: callable


def _member_or_403(st: Store, chat_id: int, user_id: int):
    member = st.get_member(chat_id, user_id)
    if not member:
        raise ApiError(403, "Сначала вступи в банк")
    return member


def _require_member(ctx: ActionContext, user_id: int, error: str):
    if not ctx.st.get_member(ctx.chat_id, user_id):
        raise ApiError(400, error)


def _category_for(body: dict, title: str) -> str:
    category = extras.normalize_category(body.get("category"))
    if not body.get("category"):
        category = extras.guess_category(title)
    return category


async def _join(st: Store, chat_id: int, user: dict, body: dict) -> dict:
    name = build_display_name(
        user.get("first_name"), user.get("last_name"),
        user.get("username"), user.get("id"))
    st.ensure_bank(chat_id, body.get("chat_title"))
    try:
        st.join(chat_id, int(user["id"]), user.get("username"), name)
    except BankFullError as exc:
        raise ApiError(400, str(exc))
    return {"ok": True}


async def _expense(ctx: ActionContext) -> dict:
    body = ctx.body
    title = str(body.get("title") or "").strip()[:MAX_TITLE_LENGTH]
    if not title:
        raise ApiError(400, "Укажи название траты")
    currency = valid_currency(body.get("currency"))
    minor = valid_amount_minor(body.get("amount"))
    category = _category_for(body, title)
    note = str(body.get("note") or "").strip()[:MAX_NOTE_LENGTH]
    payer_raw = body.get("payer_id")
    payer_id = (parse_int(payer_raw, "Некорректный плательщик")
                if payer_raw is not None else ctx.user_id)
    _require_member(ctx, payer_id, "Плательщик должен быть участником банка")
    member_ids = {m["user_id"] for m in ctx.st.list_members(ctx.chat_id)}
    split_mode = str(body.get("split_mode") or SPLIT_EQUAL).strip().lower()
    participants = None
    split_values = None
    if split_mode == SPLIT_PARTICIPANTS or (
            split_mode == SPLIT_EQUAL and body.get("participants")):
        raw = body.get("participants")
        if not isinstance(raw, list) or not raw:
            raise ApiError(400, "Выбери хотя бы одного участника")
        participants = []
        for x in raw:
            uid = parse_int(x, "Некорректный участник")
            if uid not in member_ids:
                raise ApiError(400, "Участник не найден в банке")
            if uid not in participants:
                participants.append(uid)
        split_mode = SPLIT_PARTICIPANTS
    elif split_mode in (SPLIT_WEIGHTS, SPLIT_EXACT):
        raw = body.get("split_values")
        if not isinstance(raw, dict) or not raw:
            raise ApiError(400, "Укажи доли для участников")
        cleaned = {}
        for k, v in raw.items():
            try:
                uid = int(k)
                dec = Decimal(str(v).strip().replace(",", "."))
                if not dec.is_finite():
                    raise InvalidOperation
                scale = 10000 if split_mode == SPLIT_WEIGHTS else 1
                val = int((dec * scale).to_integral_value(
                    rounding=ROUND_HALF_EVEN))
            except (InvalidOperation, TypeError, ValueError):
                raise ApiError(400, "Некорректная доля")
            if uid not in member_ids:
                raise ApiError(400, "Участник не найден в банке")
            if val > 0:
                cleaned[uid] = val
        if not cleaned:
            raise ApiError(400, "Укажи положительные доли")
        if split_mode == SPLIT_EXACT and sum(cleaned.values()) != minor:
            raise ApiError(400, "Сумма долей должна совпадать с общей суммой")
        split_values = cleaned
    else:
        split_mode = SPLIT_EQUAL
    rates = await get_rates(ctx.st, required=True)
    amount_base = to_base_cents(minor, currency, rates)
    expense_id = ctx.st.add_expense(
        ctx.chat_id, payer_id, ctx.user_id, title, minor, currency, amount_base,
        category=category, note=note, participants=participants,
        split_mode=split_mode, split_values=split_values)
    await ctx.notify(
        ctx.chat_id,
        f"🛒 <b>{extras.escape_for_telegram(ctx.names.get(payer_id, payer_id))}</b> "
        f"добавил(а) трату «{extras.escape_for_telegram(title)}» — "
        f"<b>{format_money(minor, currency)}</b>")
    return {"ok": True, "expense_id": expense_id}


async def _settle(ctx: ActionContext) -> dict:
    body = ctx.body
    st = ctx.st
    chat_id = ctx.chat_id
    try:
        debtor_id = int(body.get("debtor_id"))
        payer_id = int(body.get("payer_id"))
    except Exception:
        raise ApiError(400, "Выбери, чей долг и кто платит")
    if not st.get_member(chat_id, debtor_id) or not st.get_member(chat_id, payer_id):
        raise ApiError(400, "Участник не найден в банке")
    scope = str(body.get("scope") or SCOPE_COMBINED).strip().lower()
    if scope not in SCOPES:
        raise ApiError(400, "Неизвестный тип долга")
    creditor_id = None
    if scope == SCOPE_COMBINED:
        if body.get("creditor_id") is not None:
            creditor_id = parse_int(body.get("creditor_id"),
                                    "Некорректный получатель платежа")
            if creditor_id == debtor_id:
                raise ApiError(400, "Должник не может платить долг самому себе")
            _require_member(ctx, creditor_id, "Получатель не найден в банке")
        outgoing = st.outgoing_transfers(chat_id, debtor_id)
        if not outgoing:
            raise ApiError(400, "Этому участнику ничего не должны")
        debt = sum(int(t["amount_base"]) for t in outgoing)
        if creditor_id is not None:
            outgoing = [t for t in outgoing if t["to_id"] == creditor_id]
            if not outgoing:
                raise ApiError(400, "Этому участнику ничего не должны")
        limit_base = sum(int(t["amount_base"]) for t in outgoing)
    elif scope == SCOPE_PERSONAL:
        if body.get("creditor_id") is None:
            raise ApiError(400, "Выбери, кому отдаём долг")
        creditor_id = parse_int(body.get("creditor_id"),
                                "Некорректный получатель платежа")
        if creditor_id == debtor_id:
            raise ApiError(400, "Должник не может платить долг самому себе")
        _require_member(ctx, creditor_id, "Получатель не найден в банке")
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
            creditor_id = parse_int(body.get("creditor_id"),
                                    "Некорректный получатель платежа")
            if creditor_id == debtor_id:
                raise ApiError(400, "Должник не может платить долг самому себе")
            _require_member(ctx, creditor_id, "Получатель не найден в банке")
            credit = shared.get(creditor_id, 0)
            if credit <= 0:
                raise ApiError(400, "Этому участнику ничего не должны")
            limit_base = min(debt, credit)
    if body.get("full"):
        amount_base = limit_base
    else:
        currency = valid_currency(body.get("currency"))
        minor = valid_amount_minor(body.get("amount"))
        amount_base = to_base_cents(
            minor, currency, await get_rates(st, required=True))
        if amount_base > limit_base:
            if creditor_id is not None and amount_base > debt:
                raise ApiError(400, "Сумма больше долга")
            if creditor_id is not None:
                raise ApiError(400, "Сумма больше того, что должны выбранному получателю")
            raise ApiError(400, "Сумма больше долга")
    try:
        if scope == SCOPE_COMBINED:
            st.close_combined(chat_id, payer_id, debtor_id, amount_base,
                              creditor=creditor_id)
        else:
            st.add_settlement(chat_id, payer_id, debtor_id, amount_base,
                              creditor=creditor_id, scope=scope)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    paid = format_money(amount_base, DEFAULT_CURRENCY)
    names = ctx.names
    who = extras.escape_for_telegram(names.get(creditor_id, creditor_id))
    payer_label = extras.escape_for_telegram(names.get(payer_id, payer_id))
    debtor_label = extras.escape_for_telegram(names.get(debtor_id, debtor_id))
    if creditor_id is not None:
        if payer_id == debtor_id:
            note = (f"💸 <b>{payer_label}</b> отдал(а) долг <b>{who}</b> — "
                    f"<b>{paid}</b>")
        else:
            note = (f"🎁 <b>{payer_label}</b> погасил(а) долг "
                    f"<b>{debtor_label}</b> перед <b>{who}</b> — <b>{paid}</b>")
    elif payer_id == debtor_id:
        note = f"💸 <b>{payer_label}</b> закрыл(а) свой долг — <b>{paid}</b>"
    else:
        note = (f"🎁 <b>{payer_label}</b> погасил(а) долг "
                f"<b>{debtor_label}</b> — <b>{paid}</b>")
    await ctx.notify(chat_id, note)
    return {"ok": True, "amount_base": amount_base,
            "creditor_id": creditor_id, "scope": scope}


async def _debt(ctx: ActionContext) -> dict:
    body = ctx.body
    st = ctx.st
    chat_id = ctx.chat_id
    try:
        debtor_id = int(body.get("debtor_id"))
        creditor_id = (int(body.get("creditor_id"))
                       if body.get("creditor_id") is not None else ctx.user_id)
    except Exception:
        raise ApiError(400, "Выбери, кто должен и кому")
    if debtor_id == creditor_id:
        raise ApiError(400, "Должник и получатель должны быть разными людьми")
    if not st.get_member(chat_id, debtor_id) or not st.get_member(chat_id, creditor_id):
        raise ApiError(400, "Участник не найден в банке")
    title = str(body.get("title") or "").strip()[:MAX_TITLE_LENGTH] or DEFAULT_DEBT_TITLE
    currency = valid_currency(body.get("currency"))
    minor = valid_amount_minor(body.get("amount"))
    rates = await get_rates(st, required=True)
    amount_base = to_base_cents(minor, currency, rates)
    before = st.balances(chat_id)
    entry_id = st.add_debt(
        chat_id, creditor_id, debtor_id, ctx.user_id, title, minor, currency,
        amount_base)
    after = st.balances(chat_id)
    debtor_before = int(before.get(debtor_id, 0))
    debtor_after = int(after.get(debtor_id, 0))
    names = ctx.names
    note = (f"📌 Долг: <b>{extras.escape_for_telegram(names.get(debtor_id, debtor_id))}</b> → "
            f"<b>{extras.escape_for_telegram(names.get(creditor_id, creditor_id))}</b> — "
            f"<b>{format_money(minor, currency)}</b>")
    if title != DEFAULT_DEBT_TITLE:
        note += f" · {extras.escape_for_telegram(title)}"
    if debtor_before != 0:
        def _signed_in_debt_currency(base_cents):
            val = from_base_cents(base_cents, currency, rates)
            sign = "+" if val > 0 else ""
            return sign + format_money(val, currency)
        note += (f"\nБаланс {extras.escape_for_telegram(names.get(debtor_id, debtor_id))}: "
                 f"{_signed_in_debt_currency(debtor_before)} → "
                 f"{_signed_in_debt_currency(debtor_after)}")
    await ctx.notify(chat_id, note)
    return {
        "ok": True, "entry_id": entry_id,
        "debtor_balance_before": debtor_before,
        "debtor_balance_after": debtor_after,
        "creditor_balance_before": int(before.get(creditor_id, 0)),
        "creditor_balance_after": int(after.get(creditor_id, 0)),
    }


async def _update(ctx: ActionContext) -> dict:
    body = ctx.body
    st = ctx.st
    chat_id = ctx.chat_id
    entry_id = parse_int(body.get("entry_id"), "Не указана запись")
    entry = st.get_entry(chat_id, entry_id)
    if not entry:
        raise ApiError(404, "Запись не найдена")
    if not st.can_modify(entry, ctx.user_id):
        raise ApiError(403, "Менять можно только свои записи (кто добавил или платил)")
    if entry["kind"] == KIND_SETTLEMENT:
        raise ApiError(400, "Закрытие долга нельзя изменить — удали и создай заново")
    updates = {}
    if "title" in body:
        title = str(body.get("title") or "").strip()[:MAX_TITLE_LENGTH]
        if not title:
            raise ApiError(400, "Название не может быть пустым")
        updates["title"] = title
    if "category" in body and body.get("category"):
        updates["category"] = extras.normalize_category(body.get("category"))
    if "note" in body:
        updates["note"] = str(body.get("note") or "").strip()[:MAX_NOTE_LENGTH]
    if body.get("amount") is not None or body.get("currency") is not None:
        currency = valid_currency(body.get("currency") or entry["currency"])
        if body.get("amount") is not None:
            minor = valid_amount_minor(body.get("amount"))
        else:
            minor = int(entry["amount_minor"])
        rates = await get_rates(st, required=True)
        updates.update({
            "amount_minor": minor,
            "currency": currency,
            "amount_base": to_base_cents(minor, currency, rates),
        })
    if body.get("payer_id") is not None:
        payer_id = parse_int(body.get("payer_id"), "Некорректный участник")
        _require_member(ctx, payer_id, "Участник не найден в банке")
        updates["payer"] = payer_id
    if entry["kind"] == KIND_DEBT and body.get("debtor_id") is not None:
        debtor_id = parse_int(body.get("debtor_id"), "Некорректный должник")
        _require_member(ctx, debtor_id, "Участник не найден в банке")
        updates["debtor"] = debtor_id
    if not updates:
        return {"ok": True}
    try:
        updated = st.update_entry(chat_id, entry_id, updates)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    if not updated:
        raise ApiError(404, "Запись не найдена")
    verb = "трату" if entry["kind"] == KIND_EXPENSE else "долг"
    await ctx.notify(
        chat_id,
        f"✏️ <b>{extras.escape_for_telegram(ctx.names.get(ctx.user_id, ctx.user_id))}</b> "
        f"изменил(а) {verb} «{extras.escape_for_telegram(updated.get('title') or '')}» — "
        f"<b>{format_money(updated['amount_minor'], updated['currency'])}</b>")
    return {"ok": True}


async def _delete(ctx: ActionContext) -> dict:
    body = ctx.body
    st = ctx.st
    chat_id = ctx.chat_id
    entry_id = parse_int(body.get("entry_id"), "Не указана запись")
    entry = st.get_entry(chat_id, entry_id)
    if not entry:
        raise ApiError(404, "Запись уже удалена или не найдена")
    if not st.can_modify(entry, ctx.user_id):
        raise ApiError(403, "Удалять можно только свои записи (кто добавил или платил)")
    st.delete_entry(chat_id, entry_id, deleted_by=ctx.user_id)
    kind = entry.get("kind")
    names = ctx.names
    if kind == KIND_SETTLEMENT:
        what = (f"закрытие долга "
                f"{extras.escape_for_telegram(names.get(entry.get('debtor'), entry.get('debtor')))}")
    elif kind == KIND_DEBT:
        what = (f"долг {extras.escape_for_telegram(names.get(entry.get('debtor'), entry.get('debtor')))} → "
                f"{extras.escape_for_telegram(names.get(entry.get('payer'), entry.get('payer')))}")
    else:
        what = f"трату «{extras.escape_for_telegram(entry.get('title') or '')}»"
    await ctx.notify(
        chat_id,
        f"🗑 <b>{extras.escape_for_telegram(names.get(ctx.user_id, ctx.user_id))}</b> "
        f"удалил(а) из истории {what} <i>(вернуть можно 24 ч)</i>")
    return {"ok": True}


async def _restore(ctx: ActionContext) -> dict:
    body = ctx.body
    st = ctx.st
    chat_id = ctx.chat_id
    entry_id = parse_int(body.get("entry_id"), "Не указана запись")
    entry = st.get_entry(chat_id, entry_id, include_deleted=True)
    if not entry or entry.get("deleted_at") is None:
        raise ApiError(404, "Запись не найдена в корзине")
    if not st.restore_entry(chat_id, entry_id, within=TRASH_RESTORE_WINDOW_SECONDS):
        raise ApiError(400, "Вернуть можно только в течение 24 часов")
    title = entry.get("title") or ""
    await ctx.notify(
        chat_id,
        f"↩️ <b>{extras.escape_for_telegram(ctx.names.get(ctx.user_id, ctx.user_id))}</b> "
        f"вернул(а) запись «{extras.escape_for_telegram(title)}» из корзины")
    return {"ok": True}


async def _settle_all(ctx: ActionContext) -> dict:
    st = ctx.st
    chat_id = ctx.chat_id
    if not st.combined_transfers(chat_id):
        raise ApiError(400, "Долгов нет — все в расчёте 🎉")
    closed = close_all_debts(st, chat_id)
    await ctx.notify(
        chat_id,
        f"🧹 <b>{extras.escape_for_telegram(ctx.names.get(ctx.user_id, ctx.user_id))}</b> "
        f"закрыл(а) все долги — в банке ноль 🎉")
    return {"ok": True, "closed": closed}


async def _statement_send(ctx: ActionContext) -> dict:
    body = ctx.body
    raw_ym = str(body.get("ym") or "").strip()
    ym = statement_mod.normalize_ym(raw_ym)
    if ym == "":
        raise ApiError(400, "Некорректный месяц")
    rates = await get_rates(ctx.st)
    data = statement_mod.build_statement(
        ctx.st, ctx.chat_id, ctx.user_id, rates, ym=ym)
    text = statement_mod.render_statement(data, html_mode=False)
    try:
        await ctx.send_statement(
            ctx.chat_id, text, data["bank_title"], data["period"]["label"],
            STATEMENT_ALL_SLUG if ym is None else ym)
    except Exception:
        raise ApiError(400, "Не получилось отправить выписку в чат")
    return {"ok": True, "sent": True, "ym": ym}


async def _remind(ctx: ActionContext) -> dict:
    rates = await get_rates(ctx.st)
    style = ctx.st.get_reminder_style(ctx.chat_id)
    member = ctx.st.get_member(ctx.chat_id, ctx.user_id) or {}
    currency = member.get("currency") or DEFAULT_CURRENCY
    text, count = build_reminder_message(
        ctx.st, ctx.chat_id, rates, style=style, currency=currency)
    if not count:
        raise ApiError(400, "Долгов нет — напоминать некому 🎉")
    await ctx.notify(ctx.chat_id, text)
    return {"ok": True, "reminded": count, "style": style}


async def _template_add(ctx: ActionContext) -> dict:
    body = ctx.body
    title = str(body.get("title") or "").strip()[:MAX_TITLE_LENGTH]
    if not title:
        raise ApiError(400, "Укажи название")
    currency = valid_currency(body.get("currency"))
    minor = valid_amount_minor(body.get("amount"))
    category = _category_for(body, title)
    tid = ctx.st.add_template(ctx.chat_id, ctx.user_id, title, minor, currency, category)
    return {"ok": True, "template_id": tid}


async def _template_delete(ctx: ActionContext) -> dict:
    tid = parse_int(ctx.body.get("template_id"), "Не указан шаблон")
    if not ctx.st.delete_template(ctx.chat_id, ctx.user_id, tid):
        raise ApiError(404, "Шаблон не найден")
    return {"ok": True}


async def _recurring_add(ctx: ActionContext) -> dict:
    body = ctx.body
    title = str(body.get("title") or "").strip()[:MAX_TITLE_LENGTH]
    if not title:
        raise ApiError(400, "Укажи название")
    currency = valid_currency(body.get("currency"))
    minor = valid_amount_minor(body.get("amount"))
    day = parse_int(body.get("day_of_month"), "Укажи день месяца 1–31")
    if day < 1 or day > 31:
        raise ApiError(400, "День месяца должен быть от 1 до 31")
    payer_raw = body.get("payer_id")
    payer_id = (parse_int(payer_raw, "Некорректный плательщик")
                if payer_raw is not None else ctx.user_id)
    _require_member(ctx, payer_id, "Плательщик должен быть участником банка")
    category = _category_for(body, title)
    rid = ctx.st.add_recurring(ctx.chat_id, title, minor, currency, category,
                               payer_id, day, ctx.user_id)
    return {"ok": True, "recurring_id": rid}


async def _recurring_delete(ctx: ActionContext) -> dict:
    rid = parse_int(ctx.body.get("recurring_id"), "Не указан платёж")
    if not ctx.st.delete_recurring(ctx.chat_id, rid):
        raise ApiError(404, "Платёж не найден")
    return {"ok": True}


async def _receipt(ctx: ActionContext) -> dict:
    body = ctx.body
    st = ctx.st
    chat_id = ctx.chat_id
    entry_id = parse_int(body.get("entry_id"), "Не указана запись")
    entry = st.get_entry(chat_id, entry_id)
    if not entry:
        raise ApiError(404, "Запись не найдена")
    if not st.can_modify(entry, ctx.user_id):
        raise ApiError(403, "Прикреплять чек можно только к своим записям (кто добавил или платил)")
    if entry["kind"] == KIND_SETTLEMENT:
        raise ApiError(400, "К закрытию долга чек не прикрепить")
    data = body.get("data")
    if not data:
        st.delete_receipt(chat_id, entry_id)
        return {"ok": True, "has_receipt": False}
    if not isinstance(data, str) or not data.startswith(RECEIPT_IMAGE_PREFIXES):
        raise ApiError(400, "Чек должен быть картинкой (JPEG, PNG, WebP или GIF)")
    if len(data) > MAX_RECEIPT_DATA_URL_LENGTH:
        raise ApiError(400, "Фото слишком большое — выбери поменьше")
    st.set_receipt(chat_id, entry_id, data)
    return {"ok": True, "has_receipt": True}


async def _link(ctx: ActionContext) -> dict:
    body = ctx.body
    who_id = parse_int(body.get("who_id"), "Выбери, кого привязывать")
    payer_raw = body.get("payer_id")
    payer_id = None
    if payer_raw is not None:
        payer_id = parse_int(payer_raw, "Некорректный плательщик")
    _require_member(ctx, who_id, "Участник не найден в банке")
    if payer_id is not None and (
        payer_id == who_id or not ctx.st.get_member(ctx.chat_id, payer_id)
    ):
        raise ApiError(400, "Плательщик должен быть другим участником банка")
    ctx.st.set_link(ctx.chat_id, who_id, payer_id)
    return {"ok": True}


async def _currency(ctx: ActionContext) -> dict:
    code = valid_currency(ctx.body.get("code"), default="")
    ctx.st.set_currency(ctx.chat_id, ctx.user_id, code)
    return {"ok": True}


async def _reminder_style(ctx: ActionContext) -> dict:
    raw = str(ctx.body.get("style") or ctx.body.get("value") or "").strip().lower()
    if not extras.is_valid_reminder_style(raw):
        raise ApiError(400, "Стиль напоминаний: default, rofl или soprano")
    style = extras.normalize_reminder_style(raw)
    ctx.st.set_reminder_style(ctx.chat_id, style)
    return {"ok": True, "reminder_style": style}


async def _leave(ctx: ActionContext) -> dict:
    if ctx.st.balances(ctx.chat_id).get(ctx.user_id, 0) != 0:
        raise ApiError(400, "Выйти можно только при нулевом балансе")
    ctx.st.remove_member(ctx.chat_id, ctx.user_id)
    return {"ok": True}


_ACTIONS = {
    "expense": _expense,
    "settle": _settle,
    "debt": _debt,
    "update": _update,
    "delete": _delete,
    "restore": _restore,
    "settle_all": _settle_all,
    "statement_send": _statement_send,
    "remind": _remind,
    "template_add": _template_add,
    "template_delete": _template_delete,
    "recurring_add": _recurring_add,
    "recurring_delete": _recurring_delete,
    "receipt": _receipt,
    "link": _link,
    "currency": _currency,
    "reminder_style": _reminder_style,
    "leave": _leave,
}


async def do_action(st: Store, action: str, chat_id: int, user: dict, body: dict,
                    *, notify, send_statement) -> dict:
    user_id = int(user["id"])
    if action == "join":
        return await _join(st, chat_id, user, body)
    _member_or_403(st, chat_id, user_id)
    handler = _ACTIONS.get(action)
    if not handler:
        raise ApiError(400, "Неизвестное действие")
    names = {m["user_id"]: member_label(m) for m in st.list_members(chat_id)}
    ctx = ActionContext(
        st=st, chat_id=chat_id, user=user, body=body, user_id=user_id,
        names=names, notify=notify, send_statement=send_statement)
    return await handler(ctx)
