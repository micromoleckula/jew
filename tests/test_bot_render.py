"""Tests for bot.py screen rendering on a populated temporary Store."""

from __future__ import annotations

import unittest
from datetime import datetime

from tests.support import CHAT_ID, RATES, create_temp_store, seed_bank


class BotRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import bot as bot_module
        except ModuleNotFoundError as exc:
            if (exc.name or "").split(".")[0] == "telegram":
                raise unittest.SkipTest(
                    "python-telegram-bot is not installed in this interpreter")
            raise
        from telegram import InlineKeyboardMarkup

        cls.bot = bot_module
        cls.InlineKeyboardMarkup = InlineKeyboardMarkup

    def setUp(self):
        self.st = create_temp_store(self)
        seed_bank(self.st)
        self.st.join(CHAT_ID, 1, "alice", "Алиса")
        self.st.join(CHAT_ID, 2, None, "Боб")
        self.st.add_expense(
            CHAT_ID, 1, 1, "Обед", 10000, "USD", 10000,
            category="food", note="кафе")
        self.st.add_debt(
            CHAT_ID, creditor=1, debtor=2, added_by=1, title="Займ",
            amount_minor=2000, currency="USD", amount_base=2000)

    def _callbacks(self, kb):
        return [
            button.callback_data
            for row in kb.inline_keyboard
            for button in row
            if button.callback_data
        ]

    def test_render_main_member_and_non_member(self):
        text, kb = self.bot.render_main(self.st, CHAT_ID, 1, RATES)
        self.assertIsInstance(text, str)
        self.assertTrue(text)
        self.assertIn("Общий банк", text)
        self.assertIn("2/5", text)
        self.assertIn("70,00", text)
        self.assertIn("получаешь", text)
        self.assertIn("Боб", text)
        self.assertIsInstance(kb, self.InlineKeyboardMarkup)
        callbacks = self._callbacks(kb)
        self.assertIn("add", callbacks)
        self.assertNotIn("join", callbacks)

        text2, kb2 = self.bot.render_main(self.st, CHAT_ID, 99, RATES)
        self.assertIn("не в банке", text2)
        self.assertIsInstance(kb2, self.InlineKeyboardMarkup)
        self.assertIn("join", self._callbacks(kb2))

    def test_render_balances(self):
        text, kb = self.bot.render_balances(self.st, CHAT_ID, 1, RATES)
        self.assertIsInstance(text, str)
        self.assertTrue(text)
        self.assertIn("Балансы", text)
        self.assertIn("@alice", text)
        self.assertIn("Боб", text)
        self.assertIn("→", text)
        self.assertIsInstance(kb, self.InlineKeyboardMarkup)
        callbacks = self._callbacks(kb)
        self.assertIn("settle_all", callbacks)
        self.assertIn("view:stats", callbacks)

    def test_render_history(self):
        text, kb = self.bot.render_history(
            self.st, CHAT_ID, 1, 0, RATES)
        self.assertIsInstance(text, str)
        self.assertTrue(text)
        self.assertIn("История", text)
        self.assertIn("Обед", text)
        self.assertIn("Займ", text)
        self.assertIn("Страница 1/1", text)
        self.assertIsInstance(kb, self.InlineKeyboardMarkup)
        callbacks = self._callbacks(kb)
        self.assertIn("export", callbacks)
        self.assertTrue(any(cb and cb.startswith("hist:") for cb in callbacks))

        filtered_text, _ = self.bot.render_history(
            self.st, CHAT_ID, 1, 0, RATES, kind="debt")
        self.assertIn("Займ", filtered_text)
        self.assertNotIn("Обед", filtered_text)

    def test_render_stats(self):
        text, kb = self.bot.render_stats(self.st, CHAT_ID, 1, RATES)
        self.assertIsInstance(text, str)
        self.assertTrue(text)
        self.assertIn("Итоги месяца", text)
        self.assertIn("Потрачено", text)
        self.assertIn("Еда", text)
        self.assertIn("@alice", text)
        self.assertIsInstance(kb, self.InlineKeyboardMarkup)
        callbacks = self._callbacks(kb)
        self.assertIn("view:balances", callbacks)
        self.assertIn("menu", callbacks)

    def test_render_statement_screen_escaping_and_buttons(self):
        self.st.ensure_bank(CHAT_ID, "Банк <script>")
        preview, kb = self.bot.render_statement_screen(
            self.st, CHAT_ID, 1, RATES)
        self.assertIsInstance(preview, str)
        self.assertTrue(preview)
        self.assertIn("ВЫПИСКА", preview)
        self.assertIn("&lt;script&gt;", preview)
        self.assertNotIn("<script>", preview)
        self.assertIn("Обед", preview)
        self.assertIn("Займ", preview)
        self.assertIsInstance(kb, self.InlineKeyboardMarkup)
        callbacks = self._callbacks(kb)
        self.assertIn("stmt:view:all", callbacks)
        self.assertIn("stmt:send:all", callbacks)
        self.assertIn("stmt:csv:all", callbacks)
        self.assertIn("menu", callbacks)

        current_ym = datetime.now().strftime("%Y-%m")
        month_preview, month_kb = self.bot.render_statement_screen(
            self.st, CHAT_ID, 1, RATES, current_ym)
        self.assertIn("ВЫПИСКА", month_preview)
        month_callbacks = self._callbacks(month_kb)
        self.assertIn(f"stmt:send:{current_ym}", month_callbacks)
        self.assertIn(f"stmt:csv:{current_ym}", month_callbacks)


if __name__ == "__main__":
    unittest.main()
