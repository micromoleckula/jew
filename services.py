"""Shared domain services used by both the bot and the Mini App API."""

from __future__ import annotations

import time

import extras
from constants import (
    DEFAULT_CURRENCY,
    MAX_NAME_LENGTH,
    SCOPE_PERSONAL,
    SCOPE_SHARED,
    SECONDS_PER_DAY,
)
from money import format_money, from_base_cents
from store import Store


def build_display_name(first_name="", last_name="", username=None, user_id=None) -> str:
    """Human-readable Telegram name with username/id fallback."""
    name = ((first_name or "") + " " + (last_name or "")).strip()
    if not name:
        name = ("@" + username) if username else str(user_id)
    return name[:MAX_NAME_LENGTH]


def display_name(user) -> str:
    """Telegram User object -> display name."""
    return build_display_name(
        getattr(user, "first_name", None),
        getattr(user, "last_name", None),
        getattr(user, "username", None),
        getattr(user, "id", None),
    )


def member_label(member: dict, uid: int | None = None) -> str:
    """Label for a stored member row: @username, display name or id."""
    uid = member["user_id"] if uid is None else uid
    username = member.get("username")
    if username:
        return "@" + username
    return member.get("display_name") or str(uid)


def member_name_map(st: Store, chat_id: int) -> dict:
    """{user_id: label} for all members of a bank."""
    return {m["user_id"]: member_label(m) for m in st.list_members(chat_id)}


def close_all_debts(st: Store, chat_id: int) -> int:
    """Settle every current combined transfer on behalf of its debtor."""
    transfers = st.combined_transfers(chat_id)
    closed = 0
    for t in transfers:
        debtor_id, creditor_id = int(t["from_id"]), int(t["to_id"])
        if (not st.get_member(chat_id, debtor_id)
                or not st.get_member(chat_id, creditor_id)):
            continue
        try:
            if t.get("personal_base"):
                st.add_settlement(
                    chat_id, debtor_id, debtor_id,
                    int(t["personal_base"]),
                    creditor=creditor_id, scope=SCOPE_PERSONAL)
            if t.get("shared_base"):
                st.add_settlement(
                    chat_id, debtor_id, debtor_id,
                    int(t["shared_base"]),
                    creditor=creditor_id, scope=SCOPE_SHARED)
            closed += 1
        except ValueError:
            continue
    return closed


def build_reminder_message(st: Store, chat_id: int, rates: dict,
                           style: str | None = None,
                           now: float | None = None,
                           currency: str | None = None) -> tuple[str, int]:
    """Build the group reminder text.

    By default every debtor sees the amount in their own currency; pass
    ``currency`` to force one display currency (used by the Mini App action).

    Returns (text, number_of_debtors). Empty text means there is nobody to
    remind. Seeded deterministically per chat/day so retries do not spam
    different lines.
    """
    style = style or st.get_reminder_style(chat_id)
    outgoing: dict[int, int] = {}
    for t in st.combined_transfers(chat_id):
        uid = int(t["from_id"])
        outgoing[uid] = outgoing.get(uid, 0) + int(t["amount_base"])
    debtors = []
    for m in st.list_members(chat_id):
        uid = int(m["user_id"])
        if outgoing.get(uid, 0) > 0:
            debtors.append((m, outgoing[uid]))
    if not debtors:
        return "", 0

    ts = time.time() if now is None else now
    seed = f"{chat_id}:{int(ts // SECONDS_PER_DAY)}"
    lines = []
    for m, debt in debtors:
        code = currency or m.get("currency") or DEFAULT_CURRENCY
        total = format_money(from_base_cents(int(debt), code, rates), code)
        line = extras.nudge_line(
            seed + ":" + str(m["user_id"]), style=style).format(
                name=extras.escape_for_telegram(member_label(m)), total=total)
        lines.append(line)
    text = "\n".join(lines)
    header = extras.remind_header(style)
    if header:
        text = header + "\n\n" + text
    return text, len(debtors)
