"""Money parsing, formatting and currency conversion helpers.

Canonical money inside the bot is USD cents locked at the moment an expense
is created. Display converts from USD cents to the viewer's currency using
current rates.
"""

from __future__ import annotations

import json
import re
import urllib.request
from decimal import Decimal, ROUND_HALF_UP

CURRENCIES = {
    "USD": "$",
    "EUR": "\u20ac",
    "GEL": "\u20be",  # Georgian lari
    "UAH": "\u20b4",  # hryvnia
}

ALIASES = {
    "USD": ["USD", "$", "\u0434\u043e\u043b\u043b", "\u0434\u043e\u043b\u043b\u0430\u0440"],
    "EUR": ["EUR", "\u20ac", "\u0435\u0432\u0440\u043e"],
    "GEL": ["GEL", "\u20be", "\u043b\u0430\u0440\u0438", "\u043b\u0430\u0440\u0438"],
    "UAH": ["UAH", "\u20b4", "\u0433\u0440\u043d", "\u0433\u0440\u0438\u0432\u043d\u044c\u043d"],
}

_NUM_RE = re.compile(
    r"\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
)

_CURRENCY_PATTERNS = []
for _code, _aliases in ALIASES.items():
    _parts = []
    for _a in _aliases:
        if _a[0].isalpha() and len(_a) > 1:
            _parts.append(r"\b" + re.escape(_a) + r"\b\.?")
        else:
            _parts.append(re.escape(_a))
    _CURRENCY_PATTERNS.append((_code, re.compile("|".join(_parts), re.IGNORECASE)))


class RatesUnavailable(Exception):
    pass


def fetch_rates() -> dict:
    """Rates per 1 USD from exchangerate-api (free, no key)."""
    req = urllib.request.Request(
        "https://open.er-api.com/v6/latest/USD",
        headers={"User-Agent": "jewish-bot/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # network errors etc.
        raise RatesUnavailable(str(exc)) from exc
    if data.get("result") != "success":
        raise RatesUnavailable("rates api error")
    rates = data.get("rates") or {}
    out = {}
    for code in CURRENCIES:
        value = rates.get(code)
        if value and float(value) > 0:
            out[code] = float(value)
    if len(out) < len(CURRENCIES):
        raise RatesUnavailable("incomplete rates: %s" % sorted(out))
    return out


def _round_int(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_base_cents(minor: int, code: str, rates: dict) -> int:
    """minor units of `code` -> USD cents."""
    rate = rates.get(code)
    if not rate:
        raise RatesUnavailable(code)
    return _round_int(Decimal(minor) / Decimal(str(rate)))


def from_base_cents(cents: int, code: str, rates: dict) -> int:
    """USD cents -> minor units of `code`."""
    rate = rates.get(code)
    if not rate:
        raise RatesUnavailable(code)
    return _round_int(Decimal(cents) * Decimal(str(rate)))


def parse_to_minor(s: str) -> int:
    s = s.replace("\u00a0", "").replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    return _round_int(Decimal(s) * Decimal(100))


def _find_amount(text: str):
    matches = list(_NUM_RE.finditer(text))
    return matches[-1] if matches else None


def _find_currency(text: str, amount_span=None):
    candidates = []
    for code, pattern in _CURRENCY_PATTERNS:
        for m in pattern.finditer(text):
            candidates.append((code, m.span()))
    if not candidates:
        return None

    def distance(span):
        if amount_span is None:
            return 0
        a, b = span
        x, y = amount_span
        if a <= y and x <= b:
            return 0
        return min(abs(a - y), abs(x - b))

    candidates.sort(key=lambda c: distance(c[1]))
    return candidates[0]


def _strip_spans(text: str, spans) -> str:
    out = []
    last = 0
    for a, b in sorted(spans):
        out.append(text[last:a])
        last = max(last, b)
    out.append(text[last:])
    return "".join(out)


def parse_expense_text(text: str, default_currency: str = "USD"):
    """'Продукты 120 GEL', 'Такси — 45$', 'Ужин 300 грн' ->
    (title, amount_minor, currency_code)."""
    text = (text or "").strip()
    amount = _find_amount(text)
    if amount is None:
        raise ValueError("Не нашёл сумму. Пример: `Продукты 120 GEL`")
    cur = _find_currency(text, amount.span())
    code = cur[0] if cur else (default_currency if default_currency in CURRENCIES else "USD")
    try:
        minor = parse_to_minor(amount.group())
    except Exception:
        raise ValueError("Не понял сумму. Пример: `Продукты 120 GEL`")
    if minor <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    spans = [amount.span()]
    if cur:
        spans.append(cur[1])
    title = _strip_spans(text, spans)
    title = re.sub(r"\s+", " ", title).strip(" \t\u2014\u2013-;:,.|()")
    if not title:
        raise ValueError("Не нашёл название. Пример: `Продукты 120 GEL`")
    return title, minor, code


def parse_simple_amount(text: str, default_currency: str = "USD"):
    """'45', '45$', '300 грн' -> (amount_minor, currency_code)."""
    text = (text or "").strip()
    amount = _find_amount(text)
    if amount is None:
        raise ValueError("Не нашёл сумму. Пример: `45` или `45 $`")
    cur = _find_currency(text, amount.span())
    code = cur[0] if cur else (default_currency if default_currency in CURRENCIES else "USD")
    minor = parse_to_minor(amount.group())
    if minor <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    return minor, code


def format_money(minor: int, code: str) -> str:
    symbol = CURRENCIES.get(code, code)
    sign = "-" if minor < 0 else ""
    value = abs(int(minor))
    whole, cents = divmod(value, 100)
    grouped = f"{whole:,}".replace(",", " ")
    return f"{sign}{grouped},{cents:02d} {symbol}"


def format_signed(minor: int, code: str) -> str:
    if minor > 0:
        return "+" + format_money(minor, code)
    return format_money(minor, code)
