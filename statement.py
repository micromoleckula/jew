"""Human-readable statement ("выписка") for a shared-expense bank.

Builds a structured report for a period (or all time), then renders it as
HTML/plain text for Telegram and as a UTF-8 CSV file. The report explains
who paid what, who owes whom, what was added as personal debt and how debts
were settled.
"""

from __future__ import annotations

import csv
import html
import io
import time
from datetime import datetime

import extras
from money import CURRENCIES, format_money, format_signed, from_base_cents
from store import simplify_debts

MONTHS_RU = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]


def normalize_ym(value):
    """Return 'YYYY-MM' for a valid month or None for 'all'/empty."""
    raw = str(value or "").strip()
    if not raw or raw.lower() in ("all", "все", "всё", "0"):
        return None
    if (len(raw) == 7 and raw[4] == "-" and raw[:4].isdigit()
            and raw[5:].isdigit() and 1 <= int(raw[5:]) <= 12):
        return raw
    return ""


def period_label(ym) -> str:
    if not ym:
        return "всё время"
    try:
        y, m = int(ym[:4]), int(ym[5:7])
        return f"{MONTHS_RU[m - 1]} {y}"
    except Exception:
        return str(ym)


def _label(member) -> str:
    username = member.get("username")
    if username:
        return "@" + username
    return member.get("display_name") or str(member.get("user_id"))


def _money(base_cents: int, currency: str, rates: dict) -> str:
    return format_money(from_base_cents(int(base_cents), currency, rates), currency)


def _signed(base_cents: int, currency: str, rates: dict) -> str:
    return format_signed(from_base_cents(int(base_cents), currency, rates), currency)


def _balance_note(balance: int) -> str:
    if balance > 0:
        return "в плюсе — должны вернуть"
    if balance < 0:
        return "в минусе — нужно заплатить"
    return "в расчёте"


def build_statement(st, chat_id: int, viewer_id: int, rates: dict,
                    ym=None, currency: str | None = None) -> dict:
    """Structured statement for `ym` (YYYY-MM) or all time when ym is None."""
    ym = normalize_ym(ym)
    if ym == "":
        raise ValueError("Некорректный месяц")
    members = st.list_members(chat_id)
    member_ids = {int(m["user_id"]) for m in members}
    names = {int(m["user_id"]): _label(m) for m in members}

    viewer = st.get_member(chat_id, viewer_id) or {}
    code = str(currency or viewer.get("currency") or "USD").upper()
    if code not in CURRENCIES:
        code = "USD"

    balances = st.balances(chat_id)
    shared_balances = st.shared_balances(chat_id)
    entries = st.entries_for_period(chat_id, ym)
    ids = [int(r["id"]) for r in entries]
    shares = st.shares_map(chat_id, ids)
    allocs = st.settlement_allocations_map(chat_id, ids)

    stat: dict[int, dict] = {}

    def person(uid) -> dict:
        uid = int(uid)
        if uid not in stat:
            stat[uid] = {
                "id": uid,
                "name": names.get(uid, str(uid)),
                "is_member": uid in member_ids,
                "paid_base": 0,
                "share_base": 0,
                "lent_base": 0,
                "borrowed_base": 0,
                "settled_debt_base": 0,
                "settled_received_base": 0,
                "gift_paid_base": 0,
            }
        return stat[uid]

    for m in members:
        person(m["user_id"])

    total_spent = 0
    total_debts = 0
    total_settled = 0
    expense_count = 0
    debt_count = 0
    settlement_count = 0
    cat_totals: dict[str, int] = {}
    expenses = []
    debts = []
    settlements = []

    for r in entries:
        eid = int(r["id"])
        kind = r.get("kind")
        when = int(r.get("created_at") or 0)
        if kind == "expense":
            amount = int(r.get("amount_base") or 0)
            expense_count += 1
            total_spent += amount
            cat = extras.normalize_category(r.get("category"))
            cat_totals[cat] = cat_totals.get(cat, 0) + amount
            payer = int(r["payer"])
            person(payer)["paid_base"] += amount
            exp_shares = []
            for debtor, cents in shares.get(eid, []):
                debtor = int(debtor)
                cents = int(cents)
                person(debtor)["share_base"] += cents
                exp_shares.append({
                    "debtor_id": debtor,
                    "debtor_name": names.get(debtor, str(debtor)),
                    "amount_base": cents,
                    "amount_display": _money(cents, code, rates),
                })
            meta = extras.category_meta(cat)
            expenses.append({
                "id": eid,
                "created_at": when,
                "title": r.get("title") or "",
                "category": cat,
                "category_label": meta["label"],
                "category_emoji": meta["emoji"],
                "note": r.get("note") or "",
                "payer_id": payer,
                "payer_name": names.get(payer, str(payer)),
                "amount_minor": int(r.get("amount_minor") or 0),
                "currency": r.get("currency") or "USD",
                "amount_original_display": format_money(
                    int(r.get("amount_minor") or 0), r.get("currency") or "USD"),
                "amount_base": amount,
                "amount_display": _money(amount, code, rates),
                "shares": exp_shares,
            })
        elif kind == "debt":
            amount = int(r.get("amount_base") or 0)
            debt_count += 1
            total_debts += amount
            creditor = int(r["payer"])
            debtor = int(r["debtor"])
            person(creditor)["lent_base"] += amount
            person(debtor)["borrowed_base"] += amount
            debts.append({
                "id": eid,
                "created_at": when,
                "title": r.get("title") or "Долг",
                "note": r.get("note") or "",
                "creditor_id": creditor,
                "creditor_name": names.get(creditor, str(creditor)),
                "debtor_id": debtor,
                "debtor_name": names.get(debtor, str(debtor)),
                "amount_minor": int(r.get("amount_minor") or 0),
                "currency": r.get("currency") or "USD",
                "amount_original_display": format_money(
                    int(r.get("amount_minor") or 0), r.get("currency") or "USD"),
                "amount_base": amount,
                "amount_display": _money(amount, code, rates),
            })
        elif kind == "settlement":
            amount = int(r.get("amount_base") or 0)
            settlement_count += 1
            total_settled += amount
            payer = int(r["payer"])
            debtor = int(r["debtor"])
            person(debtor)["settled_debt_base"] += amount
            if payer != debtor:
                person(payer)["gift_paid_base"] += amount
            alloc_list = []
            for creditor, cents in allocs.get(eid, []):
                creditor = int(creditor)
                cents = int(cents)
                person(creditor)["settled_received_base"] += cents
                alloc_list.append({
                    "creditor_id": creditor,
                    "creditor_name": names.get(creditor, str(creditor)),
                    "amount_base": cents,
                    "amount_display": _money(cents, code, rates),
                })
            settlements.append({
                "id": eid,
                "created_at": when,
                "payer_id": payer,
                "payer_name": names.get(payer, str(payer)),
                "debtor_id": debtor,
                "debtor_name": names.get(debtor, str(debtor)),
                "gift": payer != debtor,
                "amount_base": amount,
                "amount_display": _money(amount, code, rates),
                "allocations": alloc_list,
            })

    out_members = []
    for uid, ps in stat.items():
        balance = int(balances.get(uid, 0))
        shared_balance = int(shared_balances.get(uid, 0))
        personal_balance = balance - shared_balance
        delta = (ps["paid_base"] - ps["share_base"] + ps["lent_base"]
                 - ps["borrowed_base"] + ps["settled_debt_base"]
                 - ps["settled_received_base"])
        entry = dict(ps)
        entry.update({
            "balance_base": balance,
            "balance_display": _signed(balance, code, rates),
            "balance_note": _balance_note(balance),
            "shared_balance_base": shared_balance,
            "shared_balance_display": _signed(shared_balance, code, rates),
            "personal_balance_base": personal_balance,
            "personal_balance_display": _signed(personal_balance, code, rates),
            "period_delta_base": delta,
            "period_delta_display": _signed(delta, code, rates),
            "period_delta_note": (
                "баланс вырос" if delta > 0
                else "баланс уменьшился" if delta < 0 else "без изменений"
            ),
            "paid_display": _money(ps["paid_base"], code, rates),
            "share_display": _money(ps["share_base"], code, rates),
            "lent_display": _money(ps["lent_base"], code, rates),
            "borrowed_display": _money(ps["borrowed_base"], code, rates),
            "settled_debt_display": _money(ps["settled_debt_base"], code, rates),
            "settled_received_display": _money(ps["settled_received_base"], code, rates),
            "gift_paid_display": _money(ps["gift_paid_base"], code, rates),
        })
        out_members.append(entry)
    out_members.sort(key=lambda x: (not x["is_member"], -x["balance_base"], x["id"]))

    transfers = []
    for debtor, creditor, cents in simplify_debts(shared_balances):
        transfers.append({
            "from_id": int(debtor),
            "from_name": names.get(debtor, str(debtor)),
            "to_id": int(creditor),
            "to_name": names.get(creditor, str(creditor)),
            "amount_base": int(cents),
            "amount_display": _money(cents, code, rates),
        })

    personal_debts = []
    for debtor, creditor, cents in st.personal_debts(chat_id):
        personal_debts.append({
            "from_id": int(debtor),
            "from_name": names.get(debtor, str(debtor)),
            "to_id": int(creditor),
            "to_name": names.get(creditor, str(creditor)),
            "amount_base": int(cents),
            "amount_display": _money(cents, code, rates),
        })

    categories = []
    for cat, cents in sorted(cat_totals.items(), key=lambda x: -x[1]):
        meta = extras.category_meta(cat)
        categories.append({
            "category": cat,
            "label": meta["label"],
            "emoji": meta["emoji"],
            "amount_base": cents,
            "amount_display": _money(cents, code, rates),
        })

    bank = st.get_bank(chat_id) or {}
    return {
        "ok": True,
        "chat_id": int(chat_id),
        "bank_title": bank.get("title") or "Общий банк",
        "viewer_id": int(viewer_id),
        "generated_at": int(time.time()),
        "period": {
            "ym": ym,
            "label": period_label(ym),
            "is_all": ym is None,
        },
        "available_months": st.available_months(chat_id),
        "currency": code,
        "summary": {
            "spent_base": total_spent,
            "spent_display": _money(total_spent, code, rates),
            "expenses_count": expense_count,
            "debts_added_base": total_debts,
            "debts_added_display": _money(total_debts, code, rates),
            "debts_count": debt_count,
            "settled_base": total_settled,
            "settled_display": _money(total_settled, code, rates),
            "settlements_count": settlement_count,
            "entries_count": len(entries),
        },
        "members": out_members,
        "transfers": transfers,
        "personal_debts": personal_debts,
        "categories": categories,
        "expenses": expenses,
        "debts": debts,
        "settlements": settlements,
    }


def _plural(n, one, few, many):
    a, b = abs(n) % 100, abs(n) % 10
    if 10 < a < 20:
        return many
    if 1 < b < 5:
        return few
    if b == 1:
        return one
    return many


def _when(ts: int) -> str:
    return datetime.fromtimestamp(int(ts or 0)).strftime("%d.%m.%Y %H:%M")


def _day(ts: int) -> str:
    return datetime.fromtimestamp(int(ts or 0)).strftime("%d.%m")


def render_statement(data: dict, html_mode: bool = False) -> str:
    """Readable explanatory statement (Telegram HTML or plain text)."""
    def e(value):
        s = str("" if value is None else value)
        return html.escape(s, quote=False) if html_mode else s

    def b(value):
        escaped = e(value)
        return f"<b>{escaped}</b>" if html_mode else escaped

    title = data.get("bank_title") or "Общий банк"
    period = data.get("period") or {}
    summary = data.get("summary") or {}
    cur = data.get("currency") or "USD"
    lines = [
        "📄 " + b(f"ВЫПИСКА · {title}"),
        f"Период: {e(period.get('label') or 'всё время')} · Валюта: {e(cur)}",
        f"Сформировано: {_when(data.get('generated_at'))}",
        "",
        b("━━ КОРОТКО ━━"),
    ]
    exp_count = int(summary.get("expenses_count") or 0)
    debt_count = int(summary.get("debts_count") or 0)
    set_count = int(summary.get("settlements_count") or 0)
    lines.append(
        f"🛒 Трат: {exp_count} на сумму {b(summary.get('spent_display') or '0')}")
    if debt_count:
        lines.append(
            f"📌 Личных долгов оформлено: {debt_count} на сумму "
            f"{b(summary.get('debts_added_display') or '0')}")
    if set_count:
        lines.append(
            f"💸 Закрыто долгов: {set_count} на сумму "
            f"{b(summary.get('settled_display') or '0')}")
    if not summary.get("entries_count"):
        lines.append("За выбранный период операций нет.")

    lines += [
        "",
        b("━━ КТО ЧТО ЗАПЛАТИЛ ЗА ПЕРИОД ━━"),
        "<i>Итог за период = оплачено − доля в тратах + дано в долг − взято в долг "
        "+ закрыто своего долга − получено в счёт долгов.</i>"
        if html_mode else
        "Итог за период = оплачено − доля в тратах + дано в долг − взято в долг "
        "+ закрыто своего долга − получено в счёт долгов.",
    ]
    for m in data.get("members") or []:
        lines.append(
            f"• {b(m['name'])}: оплатил(а) траты на {m['paid_display']}, "
            f"доля в тратах — {m['share_display']}.")
        details = []
        if m.get("lent_base"):
            details.append(f"дал(а) в долг {m['lent_display']}")
        if m.get("borrowed_base"):
            details.append(f"взял(а) в долг {m['borrowed_display']}")
        if m.get("settled_debt_base"):
            details.append(f"закрыл(а) своего долга на {m['settled_debt_display']}")
        if m.get("settled_received_base"):
            details.append(
                f"получил(а) в счёт долгов {m['settled_received_display']}")
        if m.get("gift_paid_base"):
            details.append(
                f"погасил(а) за другого (подарок) {m['gift_paid_display']}")
        if details:
            lines.append("   " + "; ".join(details) + ".")
        current_line = (
            f"   итог за период: {b(m['period_delta_display'])} "
            f"({m['period_delta_note']}); текущий баланс: "
            f"{b(m['balance_display'])} ({m['balance_note']})")
        if m.get("shared_balance_base") and m.get("personal_balance_base"):
            current_line += (
                f" — по общим тратам: {b(m['shared_balance_display'])}, "
                f"личные долги: {b(m['personal_balance_display'])}")
        lines.append(current_line)

    lines += ["", b("━━ КТО КОМУ ПЛАТИТ (сейчас) ━━")]
    transfers = data.get("transfers") or []
    personal_debts = data.get("personal_debts") or []
    if not transfers and not personal_debts:
        lines.append("Долгов нет — все в расчёте 🎉")
    else:
        if transfers:
            hint = ("По общим тратам — минимальные переводы, чтобы все вышли "
                    "в ноль: «А → Б» значит А переводит Б.")
            lines.append(f"<i>{hint}</i>" if html_mode else hint)
            for t in transfers:
                lines.append(
                    f"• {e(t['from_name'])} → {e(t['to_name'])}: {b(t['amount_display'])}")
        if personal_debts:
            if transfers:
                lines.append("")
            if html_mode:
                lines.append("<i>Личные долги — адресно, без взаимозачёта "
                             "с общими тратами:</i>")
            else:
                lines.append("Личные долги — адресно, без взаимозачёта "
                             "с общими тратами:")
            for t in personal_debts:
                lines.append(
                    f"• {e(t['from_name'])} → {e(t['to_name'])}: {b(t['amount_display'])}")

    lines += ["", b("━━ ТРАТЫ ЗА ПЕРИОД ━━")]
    expenses = data.get("expenses") or []
    if not expenses:
        lines.append("Трат за период нет.")
    for x in expenses:
        when = datetime.fromtimestamp(int(x["created_at"] or 0)).strftime("%d.%m %H:%M")
        orig = x.get("amount_original_display") or ""
        amount = b(x.get("amount_display") or "")
        if x.get("currency") and x["currency"] != cur and orig:
            amount += f" ({orig})"
        lines.append(
            f"• {when} · {x.get('category_emoji', '📦')} {e(x.get('category_label', ''))} · "
            f"«{e(x.get('title', ''))}» — {amount}; платил(а) {e(x.get('payer_name', ''))}")
        exp_shares = x.get("shares") or []
        if exp_shares:
            share_txt = ", ".join(
                f"{s['debtor_name']} — {s['amount_display']}" for s in exp_shares)
            lines.append(f"   доли: {share_txt}")
            owed = [s for s in exp_shares
                    if s["debtor_id"] != x.get("payer_id") and s["amount_base"] > 0]
            if owed:
                owed_txt = ", ".join(
                    f"{s['debtor_name']} → {x['payer_name']} {s['amount_display']}"
                    for s in owed)
                lines.append(f"   по трате: {owed_txt}")
        if x.get("note"):
            lines.append(f"   📝 {e(x['note'])}")

    debts = data.get("debts") or []
    if debts:
        lines += ["", b("━━ ЛИЧНЫЕ ДОЛГИ ЗА ПЕРИОД ━━")]
        for x in debts:
            title_txt = (f"«{e(x['title'])}»: " if x.get("title")
                         and x["title"] != "Долг" else "")
            orig = x.get("amount_original_display") or ""
            amount = b(x.get("amount_display") or "")
            if x.get("currency") and x["currency"] != cur and orig:
                amount += f" ({orig})"
            line = (
                f"• {_day(x['created_at'])} · 📌 {title_txt}"
                f"{e(x['debtor_name'])} должен(на) {e(x['creditor_name'])} — {amount}")
            if x.get("note"):
                line += f" · 📝 {e(x['note'])}"
            lines.append(line)

    settlements = data.get("settlements") or []
    if settlements:
        lines += ["", b("━━ ЗАКРЫТИЯ ДОЛГОВ ЗА ПЕРИОД ━━")]
        for x in settlements:
            allocs = x.get("allocations") or []
            amount = b(x.get("amount_display") or "")
            if x.get("payer_id") == x.get("debtor_id"):
                head = (f"• {_day(x['created_at'])} · 💸 {e(x['debtor_name'])} "
                        f"погасил(а) свой долг")
            else:
                head = (f"• {_day(x['created_at'])} · 💸 {e(x['payer_name'])} "
                        f"погасил(а) за {e(x['debtor_name'])} (подарок)")
            if len(allocs) == 1:
                line = f"{head} перед {e(allocs[0]['creditor_name'])} — {amount}"
            elif allocs:
                parts = ", ".join(
                    f"{a['creditor_name']} — {a['amount_display']}" for a in allocs)
                line = f"{head} — {amount}, распределено: {parts}"
            else:
                line = f"{head} — {amount}"
            lines.append(line)

    lines += [
        "",
        "━━",
        "Балансы и переводы — на момент формирования выписки, с учётом всех "
        "операций банка. Суммы показаны в "
        f"{e(cur)} по текущему курсу; в скобках — исходная валюта операции.",
    ]
    return "\n".join(lines)


def truncate_for_preview(text: str, limit: int = 3200) -> str:
    """Cut HTML/text text at a line boundary so tags stay balanced."""
    if len(text) <= limit:
        return text
    out = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > limit:
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out) + "\n\n…полная выписка — нажми «📤 В чат» или «⬇️ CSV»."


def statement_to_csv(data: dict) -> bytes:
    """UTF-8 BOM CSV (semicolon-delimited, Excel-friendly)."""
    cur = data.get("currency") or "USD"
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow([
        "Дата", "Тип", "Описание", "Кто платил", "Должник",
        "Получатель / кредиторы", "Сумма", "Валюта", "Сумма USD",
        f"Сумма {cur}", "Доли / распределение", "Заметка",
    ])

    def num(minor, _code):
        return f"{int(minor) / 100:.2f}".replace(".", ",")

    operations = []
    for x in data.get("expenses") or []:
        operations.append((int(x["created_at"]), int(x["id"]), "expense", x))
    for x in data.get("debts") or []:
        operations.append((int(x["created_at"]), int(x["id"]), "debt", x))
    for x in data.get("settlements") or []:
        operations.append((int(x["created_at"]), int(x["id"]), "settlement", x))
    operations.sort(key=lambda x: (x[0], x[1]))

    for ts, _id, kind, x in operations:
        when = _when(ts)
        if kind == "expense":
            shares = "; ".join(
                f"{s['debtor_name']}: {s['amount_display']}"
                for s in x.get("shares") or [])
            title = f"{x.get('category_label', '')}: {x.get('title', '')}"
            w.writerow([
                when, "Трата", title, x.get("payer_name", ""), "",
                x.get("payer_name", ""), num(x.get("amount_minor"), x.get("currency")),
                x.get("currency", ""), num(x.get("amount_base"), "USD"),
                x.get("amount_display", ""), shares, x.get("note", ""),
            ])
        elif kind == "debt":
            w.writerow([
                when, "Долг", x.get("title", "Долг"), x.get("creditor_name", ""),
                x.get("debtor_name", ""), x.get("creditor_name", ""),
                num(x.get("amount_minor"), x.get("currency")),
                x.get("currency", ""), num(x.get("amount_base"), "USD"),
                x.get("amount_display", ""), "", x.get("note", ""),
            ])
        else:
            allocs = "; ".join(
                f"{a['creditor_name']}: {a['amount_display']}"
                for a in x.get("allocations") or [])
            credits = ", ".join(
                a["creditor_name"] for a in x.get("allocations") or [])
            note = "подарок за должника" if x.get("gift") else ""
            w.writerow([
                when, "Закрытие долга", "Закрытие долга",
                x.get("payer_name", ""), x.get("debtor_name", ""), credits,
                num(x.get("amount_base"), "USD"), "USD",
                num(x.get("amount_base"), "USD"), x.get("amount_display", ""),
                allocs, note,
            ])
    return ("\ufeff" + out.getvalue()).encode("utf-8")
