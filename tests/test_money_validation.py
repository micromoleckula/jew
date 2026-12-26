"""Tests for money parsing/formatting/conversion and input validation."""

from __future__ import annotations

import unittest

from constants import DEFAULT_CURRENCY
from errors import ApiError
from money import (
    CURRENCIES,
    RatesUnavailable,
    format_money,
    format_signed,
    from_base_cents,
    parse_expense_text,
    parse_simple_amount,
    parse_to_minor,
    to_base_cents,
)
from tests.support import RATES
from validation import parse_int, valid_amount_minor, valid_currency


class MoneyParsingTests(unittest.TestCase):
    def test_parse_to_minor_basics(self):
        self.assertEqual(parse_to_minor("100"), 10000)
        self.assertEqual(parse_to_minor("1 234,56"), 123456)
        self.assertEqual(parse_to_minor("1,234.56"), 123456)
        self.assertEqual(parse_to_minor("1.234,56"), 123456)
        self.assertEqual(parse_to_minor("0,5"), 50)
        self.assertEqual(parse_to_minor(" 42 "), 4200)
        self.assertEqual(parse_to_minor("0"), 0)

    def test_parse_to_minor_errors(self):
        for bad in (None, "", "   ", "abc", "NaN", "Infinity"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_to_minor(bad)

    def test_parse_expense_text(self):
        self.assertEqual(
            parse_expense_text("Продукты 120 GEL"), ("Продукты", 12000, "GEL"))
        self.assertEqual(
            parse_expense_text("Такси — 45$"), ("Такси", 4500, "USD"))
        self.assertEqual(
            parse_expense_text("Ужин 300 грн"), ("Ужин", 30000, "UAH"))
        self.assertEqual(
            parse_expense_text("Кофе 5", default_currency="EUR"),
            ("Кофе", 500, "EUR"))
        self.assertEqual(
            parse_expense_text("  Обед   12,50 евро  "),
            ("Обед", 1250, "EUR"))

    def test_parse_expense_text_errors(self):
        with self.assertRaises(ValueError):
            parse_expense_text("Просто текст")
        with self.assertRaises(ValueError):
            parse_expense_text("500")
        with self.assertRaises(ValueError):
            parse_expense_text("Продукты 0")
        with self.assertRaises(ValueError):
            parse_expense_text("")

    def test_parse_simple_amount(self):
        self.assertEqual(parse_simple_amount("45"), (4500, DEFAULT_CURRENCY))
        self.assertEqual(parse_simple_amount("45$"), (4500, "USD"))
        self.assertEqual(parse_simple_amount("300 грн"), (30000, "UAH"))
        self.assertEqual(
            parse_simple_amount("12,50", default_currency="EUR"),
            (1250, "EUR"))
        with self.assertRaises(ValueError):
            parse_simple_amount("abc")
        with self.assertRaises(ValueError):
            parse_simple_amount("0,00")


class MoneyFormattingTests(unittest.TestCase):
    def test_format_money(self):
        self.assertEqual(format_money(123456, "USD"), f"1 234,56 {CURRENCIES['USD']}")
        self.assertEqual(format_money(-505, "EUR"), f"-5,05 {CURRENCIES['EUR']}")
        self.assertEqual(format_money(0, "UAH"), f"0,00 {CURRENCIES['UAH']}")
        self.assertEqual(format_money(100, "GEL"), f"1,00 {CURRENCIES['GEL']}")

    def test_format_signed(self):
        self.assertEqual(
            format_signed(123456, "USD"), "+" + format_money(123456, "USD"))
        self.assertEqual(format_signed(0, "USD"), format_money(0, "USD"))
        self.assertEqual(format_signed(-100, "USD"), format_money(-100, "USD"))


class MoneyConversionTests(unittest.TestCase):
    def test_to_and_from_base_cents(self):
        self.assertEqual(to_base_cents(10000, "EUR", RATES), 10672)
        self.assertEqual(from_base_cents(10672, "EUR", RATES), 10000)
        self.assertEqual(to_base_cents(10000, "USD", RATES), 10000)
        self.assertEqual(from_base_cents(10000, "USD", RATES), 10000)

    def test_roundtrip_base_to_minor_and_back(self):
        for base in (100, 1000, 5000, 12345):
            for code in RATES:
                with self.subTest(base=base, code=code):
                    minor = from_base_cents(base, code, RATES)
                    self.assertEqual(to_base_cents(minor, code, RATES), base)

    def test_unsupported_currency_raises(self):
        with self.assertRaises(RatesUnavailable):
            to_base_cents(100, "GBP", RATES)
        with self.assertRaises(RatesUnavailable):
            from_base_cents(100, "GBP", RATES)
        with self.assertRaises(RatesUnavailable):
            to_base_cents(100, "USD", {"USD": 0})


class ValidationTests(unittest.TestCase):
    def _assert_api_error(self, exc_ctx, status=400):
        err = exc_ctx.exception
        self.assertIsInstance(err, ApiError)
        self.assertEqual(err.status, status)
        self.assertTrue(err.message)

    def test_valid_amount_minor(self):
        self.assertEqual(valid_amount_minor("45,50"), 4550)
        self.assertEqual(valid_amount_minor(" 100 "), 10000)
        self.assertEqual(valid_amount_minor("1 000"), 100000)
        self.assertEqual(valid_amount_minor("0.01"), 1)

        for bad in ("0", "0.00", "-5", "", "abc", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ApiError) as ctx:
                    valid_amount_minor(bad)
                self._assert_api_error(ctx)

    def test_valid_currency(self):
        self.assertEqual(valid_currency("eur"), "EUR")
        self.assertEqual(valid_currency("Gel"), "GEL")
        self.assertEqual(valid_currency(None), DEFAULT_CURRENCY)
        self.assertEqual(valid_currency(""), DEFAULT_CURRENCY)
        self.assertEqual(valid_currency("", default="GEL"), "GEL")
        self.assertEqual(valid_currency(None, default="UAH"), "UAH")

        for bad in ("GBP", "XYZ"):
            with self.subTest(bad=bad):
                with self.assertRaises(ApiError) as ctx:
                    valid_currency(bad)
                self._assert_api_error(ctx)
        with self.assertRaises(ApiError) as ctx:
            valid_currency(None, default="")
        self._assert_api_error(ctx)

    def test_parse_int(self):
        self.assertEqual(parse_int("42", "bad"), 42)
        self.assertEqual(parse_int("-7", "bad"), -7)
        self.assertEqual(parse_int(" 5 ", "bad"), 5)
        self.assertEqual(parse_int(12, "bad"), 12)
        for bad in ("x", "", None, "1.5", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ApiError) as ctx:
                    parse_int(bad, "Некорректное число")
                self._assert_api_error(ctx)
                self.assertEqual(ctx.exception.message, "Некорректное число")


if __name__ == "__main__":
    unittest.main()
