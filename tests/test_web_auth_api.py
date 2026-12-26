"""Tests for web_auth, API read payloads and API action handlers."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import unittest
import urllib.parse

import api_actions
import api_views
import services
from constants import (
    MAX_INIT_DATA_AGE_SECONDS,
    SCOPE_COMBINED,
    SCOPE_PERSONAL,
    SCOPE_SHARED,
    STATEMENT_ALL_SLUG,
)
from errors import ApiError
from money import CURRENCIES
from tests.support import CHAT_ID, RATES, create_temp_store, seed_bank
from web_auth import (
    decode_start_param,
    encode_start_param,
    validate_init_data,
)


class WebAuthTests(unittest.TestCase):
    def test_start_param_roundtrip(self):
        for chat_id in (-1001234567890, -12345, 123456789, 1):
            with self.subTest(chat_id=chat_id):
                param = encode_start_param(chat_id)
                self.assertEqual(decode_start_param(param), chat_id)
        self.assertEqual(encode_start_param(-100123), "g100123")
        self.assertEqual(encode_start_param(777), "p777")
        self.assertEqual(decode_start_param("g123"), -123)
        self.assertEqual(decode_start_param("p123"), 123)
        self.assertEqual(decode_start_param("-123"), -123)
        self.assertEqual(decode_start_param("123"), 123)
        for bad in (None, "", "g", "p", "gabc", "pabc", "xyz"):
            with self.subTest(bad=bad):
                self.assertIsNone(decode_start_param(bad))

    def test_validate_init_data_rejects_unsigned(self):
        self.assertIsNone(validate_init_data("", "token"))
        self.assertIsNone(validate_init_data("user=1", ""))
        self.assertIsNone(validate_init_data("user=1&auth_date=1", "token"))
        self.assertIsNone(validate_init_data("garbage-without-hash", "token"))

    @staticmethod
    def _signed_init_data(token, user, auth_date=None, extra=None):
        data = {
            "auth_date": str(int(time.time() if auth_date is None else auth_date)),
            "query_id": "AAH_test_query",
            "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False),
        }
        if extra:
            data.update(extra)
        data_check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        signature = hmac.new(
            secret, data_check.encode(), hashlib.sha256).hexdigest()
        return urllib.parse.urlencode({**data, "hash": signature})

    def test_validate_init_data_accepts_valid_signature(self):
        token = "123456:TEST_SECRET"
        user = {"id": 42, "first_name": "Аня", "username": "anya"}
        extra = {
            "chat": json.dumps({"id": -100123, "title": "Банк"},
                               separators=(",", ":")),
            "start_param": "g100123",
        }
        init_data = self._signed_init_data(token, user, extra=extra)
        result = validate_init_data(init_data, token)
        self.assertIsNotNone(result)
        self.assertEqual(result["user"]["id"], 42)
        self.assertEqual(result["chat"]["id"], -100123)
        self.assertEqual(result["start_param"], "g100123")

        # Tampering with the payload invalidates the signature.
        tampered = init_data.replace("g100123", "g999999")
        self.assertIsNone(validate_init_data(tampered, token))

    def test_validate_init_data_rejects_stale_or_invalid_user(self):
        token = "123456:TEST_SECRET"
        user = {"id": 42}
        stale = self._signed_init_data(
            token, user, auth_date=time.time() - MAX_INIT_DATA_AGE_SECONDS - 60)
        self.assertIsNone(validate_init_data(stale, token))

        no_id = self._signed_init_data(token, {"first_name": "NoId"})
        self.assertIsNone(validate_init_data(no_id, token))


class StatePayloadTests(unittest.TestCase):
    def setUp(self):
        self.st = create_temp_store(self)
        seed_bank(self.st)

    def test_state_payload_non_member(self):
        payload = api_views.state_payload(
            self.st, CHAT_ID, {"id": 99}, RATES)
        self.assertFalse(payload["is_member"])
        self.assertEqual(payload["viewer"], {"id": 99})
        self.assertEqual(payload["chat_id"], CHAT_ID)
        self.assertEqual(payload["bank_title"], "Тестовый банк")
        self.assertEqual(payload["member_count"], 0)
        self.assertEqual(payload["max_members"], self.st.max_members)
        self.assertEqual(payload["rates"], RATES)
        self.assertEqual(payload["reminder_style"], "default")
        self.assertIsInstance(payload["rates_updated_at"], int)
        self.assertNotIn("history", payload)
        self.assertNotIn("members", payload)

    def test_state_payload_member(self):
        self.st.join(CHAT_ID, 1, "alice", "Alice")
        self.st.join(CHAT_ID, 2, None, "Bob")
        e1 = self.st.add_expense(
            CHAT_ID, 1, 1, "Продукты", 10000, "USD", 10000,
            category="groceries")
        self.st.set_receipt(CHAT_ID, e1, "data:image/png;base64,AAAA")
        e2 = self.st.add_expense(
            CHAT_ID, 1, 1, "Такси", 3000, "USD", 3000, category="transport")
        self.st.delete_entry(CHAT_ID, e2, deleted_by=1)
        d = self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ",
            amount_minor=2000, currency="USD", amount_base=2000)
        self.st.add_template(CHAT_ID, 1, "Кофе", 250, "USD", "food")
        self.st.add_recurring(
            CHAT_ID, "Интернет", 1500, "USD", "bills",
            payer=1, day_of_month=10, created_by=1)

        payload = api_views.state_payload(
            self.st, CHAT_ID, {"id": 1}, RATES)
        self.assertTrue(payload["is_member"])
        self.assertEqual(payload["member_count"], 2)
        self.assertEqual(payload["viewer"], {
            "id": 1, "currency": "USD", "link_payer": None})

        members = {m["id"]: m for m in payload["members"]}
        self.assertEqual(set(members), {1, 2})
        self.assertEqual(members[1]["name"], "@alice")
        self.assertEqual(members[2]["name"], "Bob")
        self.assertEqual(members[1]["balance_base"], 7000)
        self.assertEqual(members[2]["balance_base"], -7000)

        self.assertEqual(len(payload["transfers"]), 1)
        transfer = payload["transfers"][0]
        self.assertEqual(transfer["from_id"], 2)
        self.assertEqual(transfer["to_id"], 1)
        self.assertEqual(transfer["from_name"], "Bob")
        self.assertEqual(transfer["to_name"], "@alice")
        self.assertEqual(transfer["amount_base"], 7000)

        history = {item["id"]: item for item in payload["history"]}
        self.assertEqual(set(history), {e1, d})
        self.assertEqual(payload["history_total"], 2)
        self.assertTrue(history[e1]["has_receipt"])
        self.assertTrue(history[e1]["can_modify"])
        self.assertEqual(history[e1]["category"], "groceries")
        self.assertEqual(history[e1]["payer_name"], "@alice")
        self.assertFalse(history[d]["has_receipt"])
        self.assertEqual(history[d]["kind"], "debt")
        self.assertEqual(history[d]["debtor_id"], 2)
        self.assertEqual(history[d]["debtor_name"], "Bob")
        for item in payload["history"]:
            self.assertIn("created_at", item)
            self.assertIn("note", item)

        self.assertEqual(len(payload["deleted"]), 1)
        self.assertEqual(payload["deleted"][0]["id"], e2)
        self.assertIsInstance(payload["deleted"][0]["deleted_at"], int)

        self.assertEqual(payload["total_base"], 10000)
        self.assertEqual(payload["stats"]["spent_base"], 10000)
        self.assertEqual(payload["stats"]["count"], 1)

        self.assertEqual(len(payload["templates"]), 1)
        self.assertEqual(payload["templates"][0]["title"], "Кофе")
        self.assertEqual(len(payload["recurring"]), 1)
        self.assertEqual(payload["recurring"][0]["title"], "Интернет")
        self.assertEqual(payload["recurring"][0]["payer_name"], "@alice")

        self.assertTrue(payload["categories"])
        for cat in payload["categories"]:
            self.assertEqual(set(cat), {"code", "label", "emoji"})


class ApiActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.st = create_temp_store(self)
        seed_bank(self.st)
        self.notifications = []
        self.statements = []

        async def notify(*args, **kwargs):
            self.notifications.append((args, kwargs))

        async def send_statement(*args, **kwargs):
            self.statements.append((args, kwargs))

        self.notify = notify
        self.send_statement = send_statement

    def add_members(self, *members):
        for uid, username, display in members:
            self.st.join(CHAT_ID, uid, username, display)

    def default_members(self):
        self.add_members(
            (1, "alice", "Алиса"),
            (2, None, "Боб"),
        )

    async def call(self, action, uid, body=None, user=None, chat_id=CHAT_ID,
                   notify=None, send_statement=None):
        user = user or {"id": uid, "first_name": f"U{uid}",
                        "last_name": "", "username": None}
        return await api_actions.do_action(
            self.st, action, chat_id, user, body or {},
            notify=notify or self.notify,
            send_statement=send_statement or self.send_statement)

    async def expect_error(self, action, uid, body=None, status=400,
                           chat_id=CHAT_ID):
        with self.assertRaises(ApiError) as ctx:
            await self.call(action, uid, body, chat_id=chat_id)
        self.assertEqual(ctx.exception.status, status)
        self.assertTrue(ctx.exception.message)
        return ctx.exception

    async def test_join_and_non_member_forbidden(self):
        user = {"id": 1, "first_name": "Аня", "last_name": "П",
                "username": "anya"}
        res = await self.call(
            "join", 1, {"chat_title": "Новый банк"}, user=user)
        self.assertEqual(res, {"ok": True})
        bank = self.st.get_bank(CHAT_ID)
        self.assertEqual(bank["title"], "Новый банк")
        member = self.st.get_member(CHAT_ID, 1)
        self.assertEqual(member["display_name"], "Аня П")
        self.assertEqual(member["username"], "anya")

        err = await self.expect_error(
            "expense", 2,
            {"title": "Кофе", "amount": "5", "currency": "USD"},
            status=403)
        self.assertIn("вступ", err.message)

        err = await self.expect_error("does_not_exist", 1, {}, status=400)
        self.assertIn("действие", err.message.lower())

    async def test_join_when_bank_full(self):
        st = create_temp_store(self, max_members=1)
        seed_bank(st)
        st.join(CHAT_ID, 1, "a", "A")

        async def noop(*args, **kwargs):
            pass

        with self.assertRaises(ApiError) as ctx:
            await api_actions.do_action(
                st, "join", CHAT_ID, {"id": 2, "first_name": "B"},
                {"chat_title": "Банк"}, notify=noop, send_statement=noop)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(len(st.list_members(CHAT_ID)), 1)

    async def test_expense_action(self):
        self.default_members()
        res = await self.call(
            "expense", 1,
            {"title": "Продукты", "amount": "100", "currency": "USD"})
        self.assertTrue(res["ok"])
        eid = res["expense_id"]
        entry = self.st.get_entry(CHAT_ID, eid)
        self.assertEqual(entry["title"], "Продукты")
        self.assertEqual(entry["amount_minor"], 10000)
        self.assertEqual(entry["currency"], "USD")
        self.assertEqual(entry["amount_base"], 10000)
        self.assertEqual(entry["category"], "groceries")
        self.assertEqual(entry["payer"], 1)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 5000, 2: -5000})
        self.assertEqual(len(self.notifications), 1)
        note_args = self.notifications[0][0]
        self.assertEqual(note_args[0], CHAT_ID)
        self.assertIn("Продукты", note_args[1])

        # Foreign currency is converted to USD cents using rates.
        res2 = await self.call(
            "expense", 2,
            {"title": "Кафе", "amount": "10,50", "currency": "eur",
             "category": "food", "note": " обед ", "participants": [1, 2]})
        entry2 = self.st.get_entry(CHAT_ID, res2["expense_id"])
        self.assertEqual(entry2["amount_minor"], 1050)
        self.assertEqual(entry2["currency"], "EUR")
        self.assertEqual(entry2["amount_base"], 1121)
        self.assertEqual(entry2["category"], "food")
        self.assertEqual(entry2["note"], "обед")
        self.assertEqual(entry2["payer"], 2)
        shares = dict(
            self.st.shares_map(CHAT_ID, [entry2["id"]])[entry2["id"]])
        self.assertEqual(shares, {1: 561, 2: 560})
        self.assertEqual(self.st.balances(CHAT_ID), {1: 4439, 2: -4439})
        second_note = self.notifications[1][0][1]
        self.assertIn("Кафе", second_note)
        self.assertIn(CURRENCIES["EUR"], second_note)

        await self.expect_error(
            "expense", 1, {"title": "", "amount": "5", "currency": "USD"})
        await self.expect_error(
            "expense", 1, {"title": "X", "amount": "abc", "currency": "USD"})
        await self.expect_error(
            "expense", 1, {"title": "X", "amount": "5", "currency": "GBP"})
        await self.expect_error(
            "expense", 1,
            {"title": "X", "amount": "5", "currency": "USD", "payer_id": 99})

    async def test_debt_action(self):
        self.default_members()
        res = await self.call(
            "debt", 1,
            {"debtor_id": 2, "amount": "50", "currency": "USD",
             "title": "Займ"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["debtor_balance_before"], 0)
        self.assertEqual(res["debtor_balance_after"], -5000)
        self.assertEqual(res["creditor_balance_before"], 0)
        self.assertEqual(res["creditor_balance_after"], 5000)
        entry = self.st.get_entry(CHAT_ID, res["entry_id"])
        self.assertEqual(entry["kind"], "debt")
        self.assertEqual(entry["title"], "Займ")
        self.assertEqual(self.st.personal_debts(CHAT_ID), [(2, 1, 5000)])
        self.assertIn("Долг", self.notifications[0][0][1])

        await self.expect_error(
            "debt", 1, {"debtor_id": 1, "amount": "5", "currency": "USD"})
        await self.expect_error(
            "debt", 1, {"debtor_id": 99, "amount": "5", "currency": "USD"})

    async def test_settle_action_combined_and_personal(self):
        self.default_members()
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)

        res = await self.call(
            "settle", 2,
            {"debtor_id": 2, "payer_id": 2, "amount": "20",
             "currency": "USD"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["amount_base"], 2000)
        self.assertEqual(res["scope"], SCOPE_COMBINED)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 3000, 2: -3000})
        self.assertEqual(len(self.notifications), 1)

        res_full = await self.call(
            "settle", 2, {"debtor_id": 2, "payer_id": 2, "full": True})
        self.assertTrue(res_full["ok"])
        self.assertEqual(res_full["amount_base"], 3000)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 0, 2: 0})
        self.assertEqual(self.st.combined_transfers(CHAT_ID), [])

        await self.expect_error(
            "settle", 2, {"debtor_id": 2, "payer_id": 2, "full": True})

        self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ",
            amount_minor=2000, currency="USD", amount_base=2000)
        res_personal = await self.call(
            "settle", 2,
            {"debtor_id": 2, "payer_id": 2, "scope": SCOPE_PERSONAL,
             "creditor_id": 1, "full": True})
        self.assertTrue(res_personal["ok"])
        self.assertEqual(res_personal["scope"], SCOPE_PERSONAL)
        self.assertEqual(res_personal["amount_base"], 2000)
        self.assertEqual(self.st.personal_debts(CHAT_ID), [])
        self.assertEqual(self.st.balances(CHAT_ID), {1: 0, 2: 0})

        self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ 2",
            amount_minor=1000, currency="USD", amount_base=1000)
        await self.expect_error(
            "settle", 2,
            {"debtor_id": 2, "payer_id": 2, "scope": SCOPE_PERSONAL,
             "full": True})
        await self.expect_error(
            "settle", 2, {"debtor_id": 2, "payer_id": 2, "scope": "shared",
                          "full": True})

    async def test_remind_and_reminder_style(self):
        self.default_members()
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)

        res = await self.call("remind", 1)
        self.assertEqual(res, {"ok": True, "reminded": 1, "style": "default"})
        self.assertEqual(len(self.notifications), 1)
        text = self.notifications[0][0][1]
        self.assertIn("Боб", text)
        self.assertIn("50,00", text)

        res_style = await self.call(
            "reminder_style", 1, {"style": "рофл"})
        self.assertEqual(res_style, {"ok": True, "reminder_style": "rofl"})
        self.assertEqual(self.st.get_reminder_style(CHAT_ID), "rofl")

        res2 = await self.call("remind", 1)
        self.assertEqual(res2["style"], "rofl")
        text2 = self.notifications[1][0][1]
        self.assertIn("Коллекторское отделение банка на связи", text2)

        await self.expect_error("reminder_style", 1, {"style": "bogus"})

        # No debt -> nothing to remind about.
        new_chat = -100999888
        self.st.ensure_bank(new_chat, "Пустой банк")
        self.st.join(new_chat, 1, "a", "A")
        await self.expect_error("remind", 1, {}, chat_id=new_chat)

    async def test_currency_and_leave(self):
        self.add_members(
            (1, "alice", "Алиса"),
            (2, None, "Боб"),
            (3, None, "Вика"),
        )
        res = await self.call("currency", 1, {"code": "eur"})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(self.st.get_member(CHAT_ID, 1)["currency"], "EUR")
        await self.expect_error("currency", 1, {"code": "GBP"})
        await self.expect_error("currency", 1, {})

        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        self.assertTrue(all(v != 0 for v in self.st.balances(CHAT_ID).values()))
        err = await self.expect_error("leave", 2)
        self.assertIn("баланс", err.message.lower())
        self.assertIsNotNone(self.st.get_member(CHAT_ID, 2))

        services.close_all_debts(self.st, CHAT_ID)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 0, 2: 0, 3: 0})
        self.assertEqual(await self.call("leave", 2), {"ok": True})
        self.assertIsNone(self.st.get_member(CHAT_ID, 2))
        await self.expect_error("leave", 2, status=403)
        await self.expect_error("leave", 99, status=403)

    async def test_statement_send(self):
        self.default_members()
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)

        res = await self.call("statement_send", 1, {"ym": "all"})
        self.assertEqual(res, {"ok": True, "sent": True, "ym": None})
        self.assertEqual(len(self.statements), 1)
        args, kwargs = self.statements[0]
        self.assertEqual(kwargs, {})
        self.assertEqual(args[0], CHAT_ID)
        self.assertIn("ВЫПИСКА", args[1])
        self.assertEqual(args[2], "Тестовый банк")
        self.assertTrue(args[3])
        self.assertEqual(args[4], STATEMENT_ALL_SLUG)

        await self.expect_error("statement_send", 1, {"ym": "2026-13"})
        self.assertEqual(len(self.statements), 1)

        async def boom(*args, **kwargs):
            raise RuntimeError("network down")

        err = None
        with self.assertRaises(ApiError) as ctx:
            await self.call(
                "statement_send", 1, {"ym": "all"}, send_statement=boom)
        err = ctx.exception
        self.assertEqual(err.status, 400)
        self.assertIn("выписку", err.message.lower())

    async def test_templates_and_recurring_actions(self):
        self.default_members()
        res = await self.call(
            "template_add", 1,
            {"title": "Кофе", "amount": "2,50", "currency": "USD"})
        self.assertTrue(res["ok"])
        tid = res["template_id"]
        templates = self.st.list_templates(CHAT_ID, 1)
        self.assertEqual(len(templates), 1)
        self.assertEqual(templates[0]["amount_minor"], 250)
        self.assertEqual(templates[0]["category"], "food")
        self.assertEqual(
            await self.call("template_delete", 1, {"template_id": tid}),
            {"ok": True})
        await self.expect_error("template_delete", 1, {"template_id": tid},
                                status=404)

        res = await self.call(
            "recurring_add", 1,
            {"title": "Интернет", "amount": "15", "currency": "USD",
             "day_of_month": 10})
        self.assertTrue(res["ok"])
        rid = res["recurring_id"]
        rows = self.st.list_recurring(CHAT_ID)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["day_of_month"], 10)
        self.assertEqual(rows[0]["payer"], 1)
        await self.expect_error(
            "recurring_add", 1,
            {"title": "X", "amount": "5", "currency": "USD",
             "day_of_month": 40})
        self.assertEqual(
            await self.call("recurring_delete", 1, {"recurring_id": rid}),
            {"ok": True})
        await self.expect_error(
            "recurring_delete", 1, {"recurring_id": rid}, status=404)

    async def test_settle_all_action(self):
        self.default_members()
        self.st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        res = await self.call("settle_all", 1)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["closed"], 1)
        self.assertEqual(self.st.balances(CHAT_ID), {1: 0, 2: 0})
        await self.expect_error("settle_all", 1)


if __name__ == "__main__":
    unittest.main()
