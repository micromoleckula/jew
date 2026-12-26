"""Money parsing, formatting and currency conversion helpers.

Canonical money inside the bot is USD cents locked at the moment an expense
is created. Display converts from USD cents to the viewer's currency using
current rates.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from constants import (
    DEFAULT_CURRENCY,
    HTTP_TIMEOUT_SECONDS,
    RATES_FUTURE_TOLERANCE_SECONDS,
    RATES_MAX_AGE_SECONDS,
    SECONDS_PER_DAY,
)

log = logging.getLogger("jewish.money")

CURRENCIES = {
    "USD": "$",
    "EUR": "\u20ac",
    "GEL": "\u20be",  # Georgian lari
    "UAH": "\u20b4",  # hryvnia
}

ALIASES = {
    "USD": ["USD", "$", "\u0434\u043e\u043b\u043b", "\u0434\u043e\u043b\u043b\u0430\u0440"],
    "EUR": ["EUR", "\u20ac", "\u0435\u0432\u0440\u043e"],
    "GEL": ["GEL", "\u20be", "\u043b\u0430\u0440\u0438"],
    "UAH": ["UAH", "\u20b4", "\u0433\u0440\u043d", "\u0433\u0440\u0438\u0432\u043d\u044c\u043d"],
}

_NUM_RE = re.compile(
    r"\d{1,3}(?:[ \u00a0]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
)


def _build_currency_patterns():
    patterns = []
    for code, aliases in ALIASES.items():
        parts = []
        for alias in aliases:
            if alias[0].isalpha() and len(alias) > 1:
                parts.append(r"\b" + re.escape(alias) + r"\b\.?")
            else:
                parts.append(re.escape(alias))
        patterns.append((code, re.compile("|".join(parts), re.IGNORECASE)))
    return patterns


_CURRENCY_PATTERNS = _build_currency_patterns()


# Last-resort display rates if every provider is unreachable and no cached
# rates exist (expenses/debts still refuse to record without live rates).
FALLBACK_RATES = {"USD": 1.0, "EUR": 0.937, "GEL": 2.586, "UAH": 45.38}

# Reject quotes older than this from providers that expose an update time.
MAX_RATE_AGE = RATES_MAX_AGE_SECONDS


class RatesUnavailable(Exception):
    pass


def _http_json(url: str, timeout: float = HTTP_TIMEOUT_SECONDS):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "jewish-bot/2.0 (currency rates)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_ts(value):
    """ISO string / epoch -> unix seconds; None if absent or unparseable."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        pass
    try:
        dt = datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(dt.timestamp()) + SECONDS_PER_DAY // 2
    except ValueError:
        return None


def _check_fresh(ts, source: str):
    if ts is None:
        return
    age = time.time() - int(ts)
    if age > MAX_RATE_AGE:
        raise RatesUnavailable(f"{source}: stale quote ({int(age // 3600)}h old)")
    if age < -RATES_FUTURE_TOLERANCE_SECONDS:
        raise RatesUnavailable(f"{source}: quote timestamp in the future")


def _normalize_rates(raw) -> dict:
    if not isinstance(raw, dict):
        raise RatesUnavailable("rates payload is not a mapping")
    out = {"USD": 1.0}
    for code in CURRENCIES:
        if code == "USD":
            continue
        try:
            value = float(raw.get(code))
        except (TypeError, ValueError):
            raise RatesUnavailable(f"missing rate for {code}")
        if not (0 < value < 1_000_000):
            raise RatesUnavailable(f"bad rate for {code}: {value}")
        out[code] = value
    return out


def _fetch_fxratesapi() -> dict:
    """FX Rates API: frequent updates, no key, exposes quote timestamp."""
    data = _http_json(
        "https://api.fxratesapi.com/latest?base=USD&currencies=USD,EUR,GEL,UAH")
    if data.get("success") is False or data.get("base") != "USD":
        raise RatesUnavailable("fxratesapi: bad response")
    ts = data.get("timestamp") or data.get("date")
    _check_fresh(_parse_ts(ts), "fxratesapi")
    return _normalize_rates(data.get("rates") or {})


def _fetch_coinbase() -> dict:
    """Coinbase exchange rates: no key, near-real-time fiat quotes."""
    data = _http_json("https://api.coinbase.com/v2/exchange-rates?currency=USD")
    if data.get("errors"):
        raise RatesUnavailable("coinbase: api errors")
    rates = (data.get("data") or {}).get("rates") or {}
    return _normalize_rates(rates)


def _fetch_erapi() -> dict:
    """open.er-api.com: daily reference rates (kept as a fallback)."""
    data = _http_json("https://open.er-api.com/v6/latest/USD")
    if data.get("result") != "success":
        raise RatesUnavailable("open.er-api: api error")
    _check_fresh(_parse_ts(data.get("time_last_update_unix")), "open.er-api")
    return _normalize_rates(data.get("rates") or {})


def _fetch_currency_api() -> dict:
    """Fawaz Ahmed currency-api on jsDelivr: daily fallback, no key."""
    data = _http_json(
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json")
    _check_fresh(_parse_ts(data.get("date")), "currency-api")
    rows = data.get("usd") or {}
    return _normalize_rates({str(k).upper(): v for k, v in rows.items()})


_PROVIDERS = (
    ("fxratesapi", _fetch_fxratesapi),
    ("coinbase", _fetch_coinbase),
    ("open.er-api", _fetch_erapi),
    ("currency-api", _fetch_currency_api),
)


def fetch_rates() -> dict:
    """Rates per 1 USD from several free APIs, first fresh one wins.

    Primary sources update intraday/hourly; daily providers are only used as
    fallbacks. Quotes older than MAX_RATE_AGE are rejected when a provider
    reports its update time.
    """
    errors = []
    for name, provider in _PROVIDERS:
        try:
            rates = provider()
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("rates provider %s failed: %s", name, exc)
            continue
        if errors:
            log.warning("rates fallback used: %s (%s)", name, "; ".join(errors))
        log.info("rates fetched from %s: %s", name, rates)
        return rates
    raise RatesUnavailable("; ".join(errors) or "no rate providers")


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
    """Parse human money string into minor units or raise ValueError."""
    if s is None:
        raise ValueError("Пустая сумма")
    normalized = str(s).replace("\u00a0", "").replace(" ", "")
    if not normalized:
        raise ValueError("Пустая сумма")
    if "," in normalized and "." in normalized:
        if normalized.rfind(",") > normalized.rfind("."):
            normalized = normalized.replace(".", "").replace(",", ".")
        else:
            normalized = normalized.replace(",", "")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")
    try:
        value = Decimal(normalized)
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Не понял сумму")
    if not value.is_finite():
        raise ValueError("Не понял сумму")
    return _round_int(value * Decimal(100))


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


def parse_expense_text(text: str, default_currency: str = DEFAULT_CURRENCY):
    """'Продукты 120 GEL', 'Такси — 45$', 'Ужин 300 грн' ->
    (title, amount_minor, currency_code)."""
    text = (text or "").strip()
    amount = _find_amount(text)
    if amount is None:
        raise ValueError("Не нашёл сумму. Пример: `Продукты 120 GEL`")
    cur = _find_currency(text, amount.span())
    code = cur[0] if cur else (
        default_currency if default_currency in CURRENCIES else DEFAULT_CURRENCY)
    try:
        minor = parse_to_minor(amount.group())
    except (InvalidOperation, ValueError):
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


def parse_simple_amount(text: str, default_currency: str = DEFAULT_CURRENCY):
    """'45', '45$', '300 грн' -> (amount_minor, currency_code)."""
    text = (text or "").strip()
    amount = _find_amount(text)
    if amount is None:
        raise ValueError("Не нашёл сумму. Пример: `45` или `45 $`")
    cur = _find_currency(text, amount.span())
    code = cur[0] if cur else (
        default_currency if default_currency in CURRENCIES else DEFAULT_CURRENCY)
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
