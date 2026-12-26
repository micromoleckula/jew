"""Tests for SQLite Store behavior using temporary databases."""

from __future__ import annotations

import unittest

import services
from constants import (
    DEFAULT_BANK_TITLE,
    DEFAULT_DEBT_TITLE,
    KIND_DEBT,
    KIND_EXPENSE,
    KIND_SETTLEMENT,
    SCOPE_COMBINED,
    SCOPE_PERSONAL,
    SCOPE_SHARED,
)
from store import BankFullError
from tests.support import CHAT_ID, RATES, create_temp_store, seed_bank


class StoreTestCase(unittest.TestCase):
    max_members = 5

    def setUp(self):
        self.st = create_temp_store(self, max_members=self.max_members)
        seed_bank(self.st)

    def join(self, uid, username=None, display=None):
        member, created = self.st.join(
            CHAT_ID, uid, username, display or f"User {uid}")
        return member

    def join_many(self, *ids):
        for uid in ids:
            self.join(uid)


class BankAndMembersTests(StoreTestCase):
    def test_ensure_bank_and_panel(self):
        bank = self.st.get_bank(CHAT_ID)
        self.assertEqual(bank["title"], "Тестовый банк")
        self.assertIsInstance(bank["created_at"], int)

        self.st.ensure_bank(CHAT_ID, "Новое имя")
        self.assertEqual(self.st.get_bank(CHAT_ID)["title"], "Новое имя")

        self.st.set_panel_message_id(CHAT_ID, 777)
        self.assertEqual(self.st.get_bank(CHAT_ID)["panel_message_id"], 777)
        self.assertIsNone(self.st.get_bank(12345))

    def test_join_and_rejoin(self):
        member, created = self.st.join(
            CHAT_ID, 1, "alice", "Alice A")
        self.assertTrue(created)
        self.assertEqual(member["user_id"], 1)
        self.assertEqual(member["username"], "alice")
        self.assertEqual(member["display_name"], "Alice A")
        self.assertEqual(member["currency"], "USD")
        self.assertEqual(member["chat_id"], CHAT_ID)
        self.assertIsInstance(member["joined_at"], int)

        updated, created_again = self.st.join(
            CHAT_ID, 1, "alice2", "Alice B")
        self.assertFalse(created_again)
        self.assertEqual(updated["username"], "alice2")
        self.assertEqual(updated["display_name"], "Alice B")
        self.assertEqual(len(self.st.list_members(CHAT_ID)), 1)

        banks = self.st.list_user_banks(1)
        self.assertEqual(banks, [{"chat_id": CHAT_ID, "title": "Тестовый банк"}])

    def test_bank_full(self):
        st = create_temp_store(self, max_members=2)
        seed_bank(st)
        st.join(CHAT_ID, 1, "a", "A")
        st.join(CHAT_ID, 2, "b", "B")
        with self.assertRaises(BankFullError):
            st.join(CHAT_ID, 3, "c", "C")
        self.assertEqual(len(st.list_members(CHAT_ID)), 2)

        st.remove_member(CHAT_ID, 2)
        member, created = st.join(CHAT_ID, 3, "c", "C")
        self.assertTrue(created)
        self.assertEqual(member["user_id"], 3)
        self.assertEqual(st.max_members, 2)

    def test_bank_title_default_constant(self):
        self.assertTrue(DEFAULT_BANK_TITLE)


class ExpenseAndBalanceTests(StoreTestCase):
    def test_equal_split_and_balances(self):
        self.join_many(1, 2, 3)
        eid = self.st.add_expense(
            CHAT_ID, payer=1, added_by=1, title="Обед",
            amount_minor=10000, currency="USD", amount_base=10000,
            category="food", note="  заметка  ")
        self.assertIsInstance(eid, int)

        entry = self.st.get_entry(CHAT_ID, eid)
        self.assertEqual(entry["kind"], KIND_EXPENSE)
        self.assertEqual(entry["title"], "Обед")
        self.assertEqual(entry["note"], "заметка")
        self.assertEqual(entry["category"], "food")
        self.assertEqual(entry["amount_base"], 10000)

        shares = dict(self.st.shares_map(CHAT_ID, [eid])[eid])
        self.assertEqual(shares, {1: 3334, 2: 3333, 3: 3333})
        self.assertEqual(
            self.st.balances(CHAT_ID), {1: 6666, 2: -3333, 3: -3333})
        self.assertEqual(self.st.total_expenses_base(CHAT_ID), 10000)
        self.assertEqual(self.st.history_count(CHAT_ID), 1)
        self.assertEqual(len(self.st.history(CHAT_ID)), 1)
        self.assertEqual(len(self.st.all_entries(CHAT_ID)), 1)

        transfers = self.st.combined_transfers(CHAT_ID)
        self.assertEqual(
            {(t["from_id"], t["to_id"]): t["amount_base"] for t in transfers},
            {(2, 1): 3333, (3, 1): 3333},
        )
        for t in transfers:
            self.assertEqual(t["shared_base"], 3333)
            self.assertEqual(t["personal_base"], 0)

    def test_participants_split(self):
        self.join_many(1, 2, 3)
        eid = self.st.add_expense(
            CHAT_ID, payer=1, added_by=1, title="Такси",
            amount_minor=5000, currency="USD", amount_base=5000,
            participants=[2, 3])
        shares = dict(self.st.shares_map(CHAT_ID, [eid])[eid])
        self.assertEqual(shares, {2: 2500, 3: 2500})
        self.assertEqual(self.st.balances(CHAT_ID), {1: 5000, 2: -2500, 3: -2500})

    def test_weights_and_exact_split(self):
        self.join_many(1, 2, 3)
        wid = self.st.add_expense(
            CHAT_ID, payer=1, added_by=1, title="Веса",
            amount_minor=10000, currency="USD", amount_base=10000,
            split_mode="weights", split_values={1: 1, 2: 3})
        wshares = dict(self.st.shares_map(CHAT_ID, [wid])[wid])
        self.assertEqual(wshares, {1: 2500, 2: 7500})

        xid = self.st.add_expense(
            CHAT_ID, payer=2, added_by=2, title="Точно",
            amount_minor=5000, currency="USD", amount_base=5000,
            split_mode="exact", split_values={1: 1000, 2: 4000})
        xshares = dict(self.st.shares_map(CHAT_ID, [xid])[xid])
        self.assertEqual(xshares, {1: 1000, 2: 4000})

    def test_add_expense_validation(self):
        with self.assertRaises(ValueError):
            self.st.add_expense(
                CHAT_ID, 1, 1, "Нет участников", 100, "USD", 100)
        self.join_many(1, 2)
        with self.assertRaises(ValueError):
            self.st.add_expense(
                CHAT_ID, 1, 1, "Плохие доли", 100, "USD", 100,
                split_mode="exact", split_values={999: 100})


class PersonalDebtAndSettlementTests(StoreTestCase):
    def test_add_debt_personal_ledger(self):
        self.join_many(1, 2)
        eid = self.st.add_expense(
            CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 5000, 2: -5000})

        did = self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ",
            amount_minor=3000, currency="USD", amount_base=3000, note="до пятницы")
        entry = self.st.get_entry(CHAT_ID, did)
        self.assertEqual(entry["kind"], KIND_DEBT)
        self.assertEqual(entry["note"], "до пятницы")

        self.assertEqual(self.st.shared_balances(CHAT_ID), {1: 5000, 2: -5000})
        self.assertEqual(self.st.personal_debts_map(CHAT_ID), {(2, 1): 3000})
        self.assertEqual(self.st.personal_debts(CHAT_ID), [(2, 1, 3000)])
        self.assertEqual(self.st.balances(CHAT_ID), {1: 8000, 2: -8000})

        transfers = self.st.combined_transfers(CHAT_ID)
        self.assertEqual(len(transfers), 1)
        t = transfers[0]
        self.assertEqual((t["from_id"], t["to_id"], t["amount_base"]),
                         (2, 1, 8000))
        self.assertEqual(t["shared_base"], 5000)
        self.assertEqual(t["personal_base"], 3000)
        self.assertEqual(self.st.outgoing_transfers(CHAT_ID, 2), transfers)

        with self.assertRaises(ValueError):
            self.st.add_debt(
                CHAT_ID, 2, 2, 1, "Ошибка", 100, "USD", 100)
        default_id = self.st.add_debt(
            CHAT_ID, 1, 2, 1, "   ", 100, "USD", 100)
        self.assertEqual(self.st.get_entry(CHAT_ID, default_id)["title"],
                         DEFAULT_DEBT_TITLE)
        self.assertGreater(eid, 0)

    def test_shared_settlement_caps_to_debt(self):
        self.join_many(1, 2, 3)
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        sid = self.st.add_settlement(
            CHAT_ID, payer=2, debtor=2, amount_base=3000,
            creditor=1, scope=SCOPE_SHARED)
        entry = self.st.get_entry(CHAT_ID, sid)
        self.assertEqual(entry["kind"], KIND_SETTLEMENT)
        self.assertEqual(entry["scope"], SCOPE_SHARED)
        self.assertEqual(
            self.st.settlement_allocations(CHAT_ID, sid), [(1, 3000)])
        self.assertEqual(
            self.st.balances(CHAT_ID), {1: 3666, 2: -333, 3: -3333})

        transfers = self.st.combined_transfers(CHAT_ID)
        self.assertEqual(
            {(t["from_id"], t["to_id"]): t["amount_base"] for t in transfers},
            {(2, 1): 333, (3, 1): 3333},
        )

        # Asking for more than owed is capped to the remaining shared debt.
        self.st.add_settlement(
            CHAT_ID, payer=2, debtor=2, amount_base=999999,
            creditor=1, scope=SCOPE_SHARED)
        self.assertEqual(self.st.shared_balances(CHAT_ID)[2], 0)
        self.assertEqual(self.st.shared_balances(CHAT_ID)[1], 3333)

    def test_personal_settlement(self):
        self.join_many(1, 2)
        self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ",
            amount_minor=5000, currency="USD", amount_base=5000)
        sid = self.st.add_settlement(
            CHAT_ID, payer=2, debtor=2, amount_base=2000,
            creditor=1, scope=SCOPE_PERSONAL)
        self.assertEqual(self.st.get_entry(CHAT_ID, sid)["scope"], SCOPE_PERSONAL)
        self.assertEqual(self.st.personal_debts_map(CHAT_ID), {(2, 1): 3000})
        self.assertEqual(self.st.balances(CHAT_ID), {1: 3000, 2: -3000})

        with self.assertRaises(ValueError):
            self.st.add_settlement(
                CHAT_ID, payer=2, debtor=2, amount_base=100, scope=SCOPE_PERSONAL)
        with self.assertRaises(ValueError):
            self.st.add_settlement(
                CHAT_ID, payer=2, debtor=2, amount_base=100,
                creditor=2, scope=SCOPE_PERSONAL)
        with self.assertRaises(ValueError):
            self.st.add_settlement(
                CHAT_ID, payer=2, debtor=2, amount_base=100,
                creditor=999, scope=SCOPE_PERSONAL)

    def test_combined_settlement_legacy_scope(self):
        self.join_many(1, 2)
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        sid = self.st.add_settlement(
            CHAT_ID, payer=2, debtor=2, amount_base=2000, creditor=1)
        self.assertIsNone(self.st.get_entry(CHAT_ID, sid)["scope"])
        self.assertEqual(self.st.balances(CHAT_ID), {1: 3000, 2: -3000})

    def test_close_all_debts_via_services(self):
        self.join_many(1, 2, 3)
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ",
            amount_minor=2000, currency="USD", amount_base=2000)
        self.assertTrue(self.st.combined_transfers(CHAT_ID))

        closed = services.close_all_debts(self.st, CHAT_ID)
        self.assertEqual(closed, 2)
        self.assertEqual(self.st.combined_transfers(CHAT_ID), [])
        self.assertEqual(self.st.personal_debts(CHAT_ID), [])
        self.assertEqual(self.st.balances(CHAT_ID), {1: 0, 2: 0, 3: 0})


class TrashAndEditTests(StoreTestCase):
    def test_delete_restore_and_purge(self):
        self.join_many(1, 2)
        eid = self.st.add_expense(
            CHAT_ID, 1, 1, "Удалить", 10000, "USD", 10000)

        self.assertTrue(self.st.delete_entry(CHAT_ID, eid, deleted_by=1))
        self.assertFalse(self.st.delete_entry(CHAT_ID, eid, deleted_by=1))
        self.assertIsNone(self.st.get_entry(CHAT_ID, eid))
        deleted_entry = self.st.get_entry(CHAT_ID, eid, include_deleted=True)
        self.assertIsInstance(deleted_entry["deleted_at"], int)
        self.assertEqual(deleted_entry["deleted_by"], 1)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 0, 2: 0})
        self.assertEqual([r["id"] for r in self.st.list_deleted(CHAT_ID)], [eid])

        self.assertTrue(self.st.restore_entry(CHAT_ID, eid))
        self.assertFalse(self.st.restore_entry(CHAT_ID, eid))
        self.assertIsNotNone(self.st.get_entry(CHAT_ID, eid))
        self.assertEqual(self.st.balances(CHAT_ID), {1: 5000, 2: -5000})

        self.assertTrue(self.st.delete_entry(CHAT_ID, eid, deleted_by=2))
        self.assertEqual(self.st.purge_old_deleted(CHAT_ID), 0)
        self.assertEqual(self.st.purge_old_deleted(CHAT_ID, older_than=-1), 1)
        self.assertIsNone(self.st.get_entry(CHAT_ID, eid, include_deleted=True))
        self.assertEqual(self.st.list_deleted(CHAT_ID), [])
        self.assertEqual(self.st.history_count(CHAT_ID), 0)

    def test_update_entry_and_rescale_shares(self):
        self.join_many(1, 2)
        eid = self.st.add_expense(
            CHAT_ID, 1, 1, "Старое", 10000, "USD", 10000, category="food")
        updated = self.st.update_entry(CHAT_ID, eid, {
            "title": "Новое",
            "category": "fun",
            "note": "обновлено",
            "amount_minor": 12000,
            "currency": "USD",
            "amount_base": 12000,
        })
        self.assertEqual(updated["title"], "Новое")
        self.assertEqual(updated["category"], "fun")
        self.assertEqual(updated["note"], "обновлено")
        self.assertEqual(updated["amount_base"], 12000)
        shares = dict(self.st.shares_map(CHAT_ID, [eid])[eid])
        self.assertEqual(shares, {1: 6000, 2: 6000})
        self.assertEqual(self.st.balances(CHAT_ID), {1: 6000, 2: -6000})

        with self.assertRaises(ValueError):
            self.st.update_entry(CHAT_ID, 999999, {"title": "x"})
        sid = self.st.add_settlement(
            CHAT_ID, payer=2, debtor=2, amount_base=1000,
            creditor=1, scope=SCOPE_SHARED)
        with self.assertRaises(ValueError):
            self.st.update_entry(CHAT_ID, sid, {"title": "x"})

        did = self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Долг",
            amount_minor=500, currency="USD", amount_base=500)
        with self.assertRaises(ValueError):
            self.st.update_entry(CHAT_ID, did, {"payer": 2, "debtor": 2})
        debt = self.st.update_entry(CHAT_ID, did, {"title": "Новый долг"})
        self.assertEqual(debt["title"], "Новый долг")

    def test_can_modify(self):
        self.join_many(1, 2, 3)
        eid = self.st.add_expense(CHAT_ID, 2, 1, "Обед", 1000, "USD", 1000)
        entry = self.st.get_entry(CHAT_ID, eid)
        self.assertTrue(self.st.can_modify(entry, 1))  # author
        self.assertTrue(self.st.can_modify(entry, 2))  # payer
        self.assertFalse(self.st.can_modify(entry, 3))
        self.assertFalse(self.st.can_modify(None, 1))


class TemplatesRecurringMetaTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.join_many(1, 2)

    def test_templates_add_list_delete(self):
        tid = self.st.add_template(
            CHAT_ID, 1, "Кофе", 25000, "USD", "food")
        self.assertEqual(
            self.st.add_template(CHAT_ID, 1, "Кофе", 25000, "USD", "food"), tid)
        tid2 = self.st.add_template(
            CHAT_ID, 1, "Такси", 50000, "USD", "transport")
        self.assertNotEqual(tid, tid2)

        rows = self.st.list_templates(CHAT_ID, 1)
        self.assertEqual({r["id"] for r in rows}, {tid, tid2})
        self.assertEqual(self.st.list_templates(CHAT_ID, 2), [])

        self.assertFalse(self.st.delete_template(CHAT_ID, 2, tid))
        self.assertTrue(self.st.delete_template(CHAT_ID, 1, tid))
        self.assertFalse(self.st.delete_template(CHAT_ID, 1, tid))
        self.assertEqual([r["id"] for r in self.st.list_templates(CHAT_ID, 1)],
                         [tid2])

    def test_recurring_add_list_delete_last_run(self):
        rid = self.st.add_recurring(
            CHAT_ID, "Интернет", 150000, "USD", "bills",
            payer=1, day_of_month=10, created_by=1)
        rid2 = self.st.add_recurring(
            CHAT_ID, "Аренда", 5000000, "USD", "home",
            payer=2, day_of_month=1, created_by=2)
        rows = self.st.list_recurring(CHAT_ID)
        self.assertEqual([r["id"] for r in rows], [rid2, rid])
        self.assertEqual(rows[1]["title"], "Интернет")

        self.assertIsNone(self.st.get_recurring(rid)["last_run_ym"])
        self.st.set_recurring_last_run(rid, "2026-12")
        self.assertEqual(self.st.get_recurring(rid)["last_run_ym"], "2026-12")

        self.assertFalse(self.st.delete_recurring(CHAT_ID, 999999))
        self.assertTrue(self.st.delete_recurring(CHAT_ID, rid))
        self.assertFalse(self.st.delete_recurring(CHAT_ID, rid))
        self.assertEqual([r["id"] for r in self.st.list_recurring(CHAT_ID)],
                         [rid2])

    def test_reminder_style_get_set(self):
        self.assertEqual(self.st.get_reminder_style(CHAT_ID), "default")
        self.st.set_reminder_style(CHAT_ID, "rofl")
        self.assertEqual(self.st.get_reminder_style(CHAT_ID), "rofl")
        self.st.set_reminder_style(CHAT_ID, "soprano")
        self.assertEqual(self.st.get_reminder_style(CHAT_ID), "soprano")
        self.st.set_reminder_style(CHAT_ID, "bogus")
        self.assertEqual(self.st.get_reminder_style(CHAT_ID), "default")

        self.st.set_reminder_style(999, "rofl")
        self.assertEqual(self.st.get_reminder_style(999), "rofl")
        self.assertEqual(self.st.get_reminder_style(CHAT_ID), "default")

    def test_meta_get_set(self):
        self.assertIsNone(self.st.get_meta("missing"))
        self.st.set_meta("k", "v")
        self.assertEqual(self.st.get_meta("k"), "v")
        self.st.set_meta("k", "v2")
        self.assertEqual(self.st.get_meta("k"), "v2")
        self.st.set_meta("num", 123)
        self.assertEqual(self.st.get_meta("num"), "123")

    def test_rates_cache(self):
        self.assertEqual(self.st.get_rates(), RATES)
        self.assertEqual(self.st.get_rates_any(), RATES)
        self.assertIsInstance(self.st.get_rates_fetched_at(), int)

    def test_drafts(self):
        self.assertIsNone(self.st.get_draft(CHAT_ID, 1, "fsm"))
        self.st.set_draft(CHAT_ID, 1, "fsm", {"step": "a"})
        self.assertEqual(self.st.get_draft(CHAT_ID, 1, "fsm"), {"step": "a"})
        self.st.set_draft(CHAT_ID, 1, "fsm", {"step": "b"})
        self.assertEqual(self.st.get_draft(CHAT_ID, 1, "fsm"), {"step": "b"})
        self.st.delete_draft(CHAT_ID, 1, "fsm")
        self.assertIsNone(self.st.get_draft(CHAT_ID, 1, "fsm"))

    def test_stats_and_history_filters(self):
        self.st.add_expense(CHAT_ID, 1, 1, "Продукты", 6000, "USD", 6000,
                            category="groceries")
        self.st.add_expense(CHAT_ID, 2, 2, "Такси", 4000, "USD", 4000,
                            category="transport")
        stats = self.st.stats(CHAT_ID)
        self.assertEqual(stats["spent_base"], 10000)
        self.assertEqual(stats["count"], 2)
        self.assertEqual(
            {row["category"]: row["amount_base"] for row in stats["by_category"]},
            {"groceries": 6000, "transport": 4000})
        self.assertEqual(
            {row["user_id"]: row["paid_base"] for row in stats["by_payer"]},
            {1: 6000, 2: 4000})

        self.assertEqual(
            len(self.st.history_filtered(CHAT_ID, kind=KIND_EXPENSE, q="такс")), 1)
        self.assertEqual(
            self.st.history_filtered_count(CHAT_ID, member_id=1), 1)
        self.assertEqual(len(self.st.entries_for_period(CHAT_ID)), 2)
        months = self.st.available_months(CHAT_ID)
        self.assertEqual(len(months), 1)

    def test_settlement_allocations_map_and_scope(self):
        self.assertEqual(SCOPE_COMBINED, "combined")
        self.assertEqual(self.st.settlement_allocations_map(CHAT_ID), {})


if __name__ == "__main__":
    unittest.main()
