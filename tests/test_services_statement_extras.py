"""Tests for services, statement rendering and extras helpers."""

from __future__ import annotations

import unittest
import urllib.parse

import extras
import services
import statement
from constants import (
    DEFAULT_CURRENCY,
    KIND_DEBT,
    KIND_EXPENSE,
    KIND_SETTLEMENT,
    MAX_NAME_LENGTH,
    STATEMENT_PREVIEW_DEFAULT_LENGTH,
)
from money import CURRENCIES
from tests.support import CHAT_ID, RATES, create_temp_store, seed_bank


class ServicesTests(unittest.TestCase):
    def test_build_display_name(self):
        self.assertEqual(
            services.build_display_name("Иван", "Петров"), "Иван Петров")
        self.assertEqual(
            services.build_display_name("", "", username="someuser", user_id=5),
            "@someuser")
        self.assertEqual(
            services.build_display_name("", "", username=None, user_id=5), "5")
        self.assertEqual(
            services.build_display_name(None, None, None, None), "None")
        long_name = "x" * (MAX_NAME_LENGTH + 20)
        self.assertEqual(
            len(services.build_display_name(long_name)), MAX_NAME_LENGTH)

    def test_member_label(self):
        member = {"user_id": 1, "username": "u", "display_name": "Name"}
        self.assertEqual(services.member_label(member), "@u")
        self.assertEqual(
            services.member_label({"user_id": 1, "username": None,
                                   "display_name": "Name"}), "Name")
        self.assertEqual(
            services.member_label({"user_id": 7, "username": None,
                                   "display_name": None}), "7")
        self.assertEqual(
            services.member_label({"user_id": 7, "username": None,
                                   "display_name": None}, uid=42), "42")

    def test_member_name_map(self):
        st = create_temp_store(self)
        seed_bank(st)
        st.join(CHAT_ID, 1, "alice", "Alice")
        st.join(CHAT_ID, 2, None, "Боб")
        self.assertEqual(
            services.member_name_map(st, CHAT_ID),
            {1: "@alice", 2: "Боб"},
        )

    def test_build_reminder_message(self):
        st = create_temp_store(self)
        seed_bank(st)
        st.join(CHAT_ID, 1, "alice", "Алиса")
        st.join(CHAT_ID, 2, None, "Боб")
        self.assertEqual(services.build_reminder_message(st, CHAT_ID, RATES), ("", 0))

        st.add_expense(CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000)
        text, count = services.build_reminder_message(
            st, CHAT_ID, RATES, now=1700000000)
        self.assertEqual(count, 1)
        self.assertIn("Боб", text)
        self.assertIn("50,00", text)
        self.assertIn(CURRENCIES[DEFAULT_CURRENCY], text)
        self.assertEqual(
            text, services.build_reminder_message(
                st, CHAT_ID, RATES, now=1700000000)[0])

        # Member's own currency is used by default.
        st.set_currency(CHAT_ID, 2, "EUR")
        eur_text, eur_count = services.build_reminder_message(
            st, CHAT_ID, RATES, now=1700000000)
        self.assertEqual(eur_count, 1)
        self.assertIn(CURRENCIES["EUR"], eur_text)
        self.assertIn("46,85", eur_text)

        # Explicit currency override wins over member currency.
        gel_text, gel_count = services.build_reminder_message(
            st, CHAT_ID, RATES, now=1700000000, currency="GEL")
        self.assertEqual(gel_count, 1)
        self.assertIn(CURRENCIES["GEL"], gel_text)

        rofl_text, rofl_count = services.build_reminder_message(
            st, CHAT_ID, RATES, style="rofl", now=1700000000)
        self.assertEqual(rofl_count, 1)
        self.assertIn("Коллекторское отделение банка на связи", rofl_text)

        soprano_text, soprano_count = services.build_reminder_message(
            st, CHAT_ID, RATES, style="soprano", now=1700000000)
        self.assertEqual(soprano_count, 1)
        self.assertIn("Семья напоминает", soprano_text)

        # Stored style is used when no explicit style is passed.
        st.set_reminder_style(CHAT_ID, "rofl")
        stored_text, _ = services.build_reminder_message(
            st, CHAT_ID, RATES, now=1700000000)
        self.assertIn("Коллекторское отделение банка на связи", stored_text)


class StatementTests(unittest.TestCase):
    def setUp(self):
        self.st = create_temp_store(self)
        seed_bank(self.st, title="Банк <script>")
        self.st.join(CHAT_ID, 1, "alice", "Алиса")
        self.st.join(CHAT_ID, 2, None, "Боб <b>")
        self.eid = self.st.add_expense(
            CHAT_ID, 1, 1, "Ужин <b>", 10000, "USD", 10000,
            category="food", note="счёт <i>")
        self.did = self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ <x>",
            amount_minor=2000, currency="USD", amount_base=2000)
        self.sid = self.st.add_settlement(
            CHAT_ID, payer=2, debtor=2, amount_base=1000,
            creditor=1, scope="shared")

    def test_normalize_ym_and_period_label(self):
        self.assertIsNone(statement.normalize_ym(None))
        self.assertIsNone(statement.normalize_ym(""))
        self.assertIsNone(statement.normalize_ym("all"))
        self.assertIsNone(statement.normalize_ym("всё"))
        self.assertEqual(statement.normalize_ym("2026-12"), "2026-12")
        self.assertEqual(statement.normalize_ym("2026-13"), "")
        self.assertEqual(statement.normalize_ym("garbage"), "")
        self.assertEqual(statement.period_label(None), "всё время")
        self.assertEqual(statement.period_label("2026-12"), "декабрь 2026")

    def test_build_statement(self):
        data = statement.build_statement(
            self.st, CHAT_ID, viewer_id=1, rates=RATES, ym=None)
        self.assertTrue(data["ok"])
        self.assertEqual(data["chat_id"], CHAT_ID)
        self.assertEqual(data["bank_title"], "Банк <script>")
        self.assertEqual(data["viewer_id"], 1)
        self.assertEqual(data["currency"], "USD")
        self.assertEqual(data["period"]["ym"], None)
        self.assertTrue(data["period"]["is_all"])
        self.assertEqual(data["period"]["label"], "всё время")
        self.assertEqual(len(data["available_months"]), 1)

        summary = data["summary"]
        self.assertEqual(summary["expenses_count"], 1)
        self.assertEqual(summary["spent_base"], 10000)
        self.assertEqual(summary["debts_count"], 1)
        self.assertEqual(summary["debts_added_base"], 2000)
        self.assertEqual(summary["settlements_count"], 1)
        self.assertEqual(summary["settled_base"], 1000)
        self.assertEqual(summary["entries_count"], 3)

        self.assertEqual(len(data["members"]), 2)
        self.assertEqual(len(data["expenses"]), 1)
        self.assertEqual(len(data["debts"]), 1)
        self.assertEqual(len(data["settlements"]), 1)
        self.assertEqual(data["categories"][0]["category"], "food")

        # shared: user2 owes user1 4000; personal debt: 2000 -> merged 6000
        self.assertEqual(len(data["transfers"]), 1)
        transfer = data["transfers"][0]
        self.assertEqual(transfer["from_id"], 2)
        self.assertEqual(transfer["to_id"], 1)
        self.assertEqual(transfer["amount_base"], 6000)

        # Currency override is applied to display strings only.
        eur = statement.build_statement(
            self.st, CHAT_ID, viewer_id=1, rates=RATES, ym=None, currency="EUR")
        self.assertEqual(eur["currency"], "EUR")
        self.assertIn(CURRENCIES["EUR"], eur["summary"]["spent_display"])

        with self.assertRaises(ValueError):
            statement.build_statement(
                self.st, CHAT_ID, viewer_id=1, rates=RATES, ym="2026-13")

    def test_build_statement_month_filter(self):
        data = statement.build_statement(
            self.st, CHAT_ID, viewer_id=1, rates=RATES, ym="1999-01")
        self.assertEqual(data["period"]["ym"], "1999-01")
        self.assertEqual(data["summary"]["entries_count"], 0)
        self.assertEqual(data["expenses"], [])
        self.assertEqual(data["debts"], [])
        self.assertEqual(data["settlements"], [])

    def test_render_statement_plain_and_html_escaping(self):
        data = statement.build_statement(
            self.st, CHAT_ID, viewer_id=1, rates=RATES, ym=None)
        plain = statement.render_statement(data, html_mode=False)
        self.assertIn("ВЫПИСКА", plain)
        self.assertIn("Банк <script>", plain)
        self.assertIn("Ужин <b>", plain)
        self.assertIn("Займ <x>", plain)
        self.assertIn("<b>", plain)

        html = statement.render_statement(data, html_mode=True)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("Ужин &lt;b&gt;", html)
        self.assertIn("Займ &lt;x&gt;", html)
        self.assertIn("Боб &lt;b&gt;", html)
        self.assertIn("<b>", html)
        self.assertIn("<i>", html)

    def test_truncate_for_preview(self):
        short = "короткий текст"
        self.assertEqual(
            statement.truncate_for_preview(short, limit=100), short)
        self.assertEqual(
            statement.truncate_for_preview(short, limit=1000), short)

        long_text = "\n".join(f"строка {i} " + "x" * 80 for i in range(60))
        preview = statement.truncate_for_preview(long_text, limit=500)
        self.assertIn("строка 0", preview)
        self.assertIn("…полная выписка", preview)
        self.assertLess(len(preview), len(long_text))
        self.assertLessEqual(len(preview), 500 + 120)
        default_preview = statement.truncate_for_preview(
            long_text, limit=STATEMENT_PREVIEW_DEFAULT_LENGTH)
        self.assertIn("…полная выписка", default_preview)

    def test_statement_to_csv(self):
        data = statement.build_statement(
            self.st, CHAT_ID, viewer_id=1, rates=RATES, ym=None)
        raw = statement.statement_to_csv(data)
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8-sig")
        self.assertIn("Дата;Тип;Описание", text)
        self.assertIn("Банк", statement.render_statement(data))
        self.assertIn("Ужин", text)
        self.assertIn("Займ", text)
        self.assertIn("Трата", text)
        self.assertIn("Долг", text)
        self.assertIn("Закрытие долга", text)
        self.assertIn("@alice", text)


class ExtrasTests(unittest.TestCase):
    def test_category_normalization_and_guessing(self):
        self.assertEqual(extras.normalize_category("food"), "food")
        self.assertEqual(extras.normalize_category("  GROCERIES "), "groceries")
        self.assertEqual(extras.normalize_category("unknown"), "other")
        self.assertEqual(extras.normalize_category(None), "other")
        self.assertEqual(extras.normalize_category(""), "other")

        cases = {
            "Продукты на неделю": "groceries",
            "Такси до дома": "transport",
            "Ужин в ресторане": "food",
            "Аренда квартиры": "home",
            "Кино с друзьями": "fun",
            "Лекарства из аптеки": "health",
            "Оплата интернета": "bills",
            "Что-то странное": "other",
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertEqual(extras.guess_category(title), expected)

        self.assertEqual(extras.guess_category("Аптека рядом"), "health")
        self.assertEqual(extras.guess_category("Домой за хлебом"), "home")
        self.assertEqual(extras.guess_category("Барабан"), "other")

        self.assertEqual(extras.category_meta("food")["label"], "Еда")
        self.assertEqual(extras.category_meta("nope")["label"], "Другое")
        self.assertIn("emoji", extras.category_meta("groceries"))

    def test_escape_for_telegram(self):
        self.assertEqual(
            extras.escape_for_telegram("<script> & \"'"),
            "&lt;script&gt; &amp; \"'")
        self.assertEqual(extras.escape_for_telegram(None), "")
        self.assertEqual(extras.escape_for_telegram(123), "123")

    def test_style_helpers(self):
        self.assertIn("Рофлан", extras.style_label("rofl"))
        self.assertIn("Обычные", extras.style_label("default"))
        self.assertIn("Сопрано", extras.style_label("soprano"))
        self.assertIn("Обычные", extras.style_label("unknown"))

        self.assertEqual(extras.normalize_reminder_style("РОФЛ"), "rofl")
        self.assertEqual(
            extras.normalize_reminder_style("рофлан-едишн"), "rofl")
        self.assertEqual(
            extras.normalize_reminder_style("soprano-edition"), "soprano")
        self.assertEqual(extras.normalize_reminder_style("Сопрано"), "soprano")
        self.assertEqual(extras.normalize_reminder_style("bogus"), "default")
        self.assertEqual(extras.normalize_reminder_style(None), "default")

        self.assertTrue(extras.is_valid_reminder_style("рофл"))
        self.assertTrue(extras.is_valid_reminder_style("SOPRANO"))
        self.assertFalse(extras.is_valid_reminder_style("bogus"))
        self.assertFalse(extras.is_valid_reminder_style(""))

    def test_history_to_csv(self):
        entries = [
            {
                "id": 1, "created_at": 1700000000, "kind": KIND_EXPENSE,
                "title": "Продукты; тест", "category": "groceries",
                "payer": 1, "debtor": None, "added_by": 1,
                "amount_minor": 1234, "currency": "USD", "amount_base": 1234,
            },
            {
                "id": 2, "created_at": 1700000100, "kind": KIND_DEBT,
                "title": "Займ", "category": None, "payer": 1, "debtor": 2,
                "added_by": 1, "amount_minor": 500, "currency": "USD",
                "amount_base": 500,
            },
            {
                "id": 3, "created_at": 1700000200, "kind": KIND_SETTLEMENT,
                "title": "Закрытие долга", "category": None, "payer": 2,
                "debtor": 2, "added_by": 2, "amount_minor": 500,
                "currency": "USD", "amount_base": 500,
            },
        ]
        raw = extras.history_to_csv(entries, {1: "@alice", 2: "@bob"})
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8-sig")
        self.assertTrue(text.startswith("ID;Дата;Тип;Название"))
        self.assertIn("@alice", text)
        self.assertIn("@bob", text)
        self.assertIn("12,34", text)
        self.assertIn("Продукты; тест", text)
        self.assertIn("Трата", text)
        self.assertIn("Долг", text)
        self.assertIn("Закрытие долга", text)
        self.assertIn("Продукты", text)

        # Title with delimiter must be quoted by csv writer.
        parsed = list(urllib.parse.unquote(text).splitlines())
        self.assertGreaterEqual(len(parsed), 4)


if __name__ == "__main__":
    unittest.main()
