"""Shared input validation helpers for API handlers and legacy server."""

from __future__ import annotations

from constants import DEFAULT_CURRENCY
from errors import ApiError
from money import CURRENCIES, parse_to_minor


def valid_amount_minor(amount_str) -> int:
    """Parse a positive amount string into minor units or raise ApiError(400)."""
    if amount_str is None:
        raise ApiError(400, "Не указана сумма")
    try:
        minor = parse_to_minor(str(amount_str).strip().replace(" ", ""))
    except (TypeError, ValueError):
        raise ApiError(400, "Не понял сумму")
    if minor <= 0:
        raise ApiError(400, "Сумма должна быть больше нуля")
    return minor


def valid_currency(value, default: str = DEFAULT_CURRENCY) -> str:
    code = str(value or default).upper()
    if code not in CURRENCIES:
        raise ApiError(400, "Неподдерживаемая валюта")
    return code


def parse_int(value, error_message: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(400, error_message)
