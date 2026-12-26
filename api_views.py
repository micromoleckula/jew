"""Read-only JSON payload builders shared by the FastAPI and stdlib servers."""

from __future__ import annotations

from constants import (
    DEFAULT_BANK_TITLE,
    DEFAULT_CATEGORY,
    DEFAULT_CURRENCY,
    HISTORY_STATE_LIMIT,
    KIND_SETTLEMENT,
)
import extras
from services import member_name_map
from store import Store


def entry_dict(r: dict, names: dict, viewer_id: int, receipts: set | None = None,
                allocs: dict | None = None) -> dict:
    item = {
        "id": r["id"],
        "kind": r["kind"],
        "title": r["title"],
        "category": r.get("category") or DEFAULT_CATEGORY,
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
    if r["kind"] == KIND_SETTLEMENT:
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


def state_payload(st: Store, chat_id: int, user: dict, rates: dict) -> dict:
    user_id = int(user["id"])
    bank = st.get_bank(chat_id) or {}
    members = st.list_members(chat_id)
    member = st.get_member(chat_id, user_id)
    base = {
        "chat_id": chat_id,
        "bank_title": bank.get("title") or DEFAULT_BANK_TITLE,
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
    transfers = st.combined_transfers(chat_id)
    names = member_name_map(st, chat_id)
    receipts = st.receipt_ids(chat_id)
    history_rows = st.history(chat_id, HISTORY_STATE_LIMIT, 0)
    deleted_rows = st.list_deleted(chat_id)
    allocs = st.settlement_allocations_map(
        chat_id, [r["id"] for r in history_rows + deleted_rows])
    history = [
        entry_dict(r, names, user_id, receipts, allocs)
        for r in history_rows
    ]
    deleted = []
    for r in deleted_rows:
        item = entry_dict(r, names, user_id, receipts, allocs)
        item["deleted_at"] = r.get("deleted_at")
        deleted.append(item)
    recurring = [{
        "id": r["id"], "title": r["title"],
        "amount_minor": r["amount_minor"], "currency": r["currency"],
        "category": r.get("category") or DEFAULT_CATEGORY,
        "payer_id": r.get("payer"),
        "payer_name": names.get(r.get("payer"), ""),
        "day_of_month": r.get("day_of_month"),
        "last_run_ym": r.get("last_run_ym"),
    } for r in st.list_recurring(chat_id)]
    templates = [{
        "id": r["id"], "title": r["title"],
        "amount_minor": r["amount_minor"], "currency": r["currency"],
        "category": r.get("category") or DEFAULT_CATEGORY,
    } for r in st.list_templates(chat_id, user_id)]
    base.update({
        "viewer": {
            "id": user_id,
            "currency": member.get("currency") or DEFAULT_CURRENCY,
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
            "from_id": t["from_id"],
            "from_name": names.get(t["from_id"], str(t["from_id"])),
            "to_id": t["to_id"],
            "to_name": names.get(t["to_id"], str(t["to_id"])),
            "amount_base": t["amount_base"],
        } for t in transfers],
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
