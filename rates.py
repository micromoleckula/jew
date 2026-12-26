"""Single cached currency-rates service shared by bot, API and legacy server."""

from __future__ import annotations

import asyncio

from constants import API_RATES_UNAVAILABLE
from money import FALLBACK_RATES, RatesUnavailable, fetch_rates


def get_rates_sync(st, required: bool = False) -> dict:
    """Cached rates -> fresh fetch -> stale cache -> fallback / error."""
    cached = st.get_rates()
    if cached:
        return cached
    try:
        rates = fetch_rates()
        st.set_rates(rates)
        return rates
    except Exception:
        cached = st.get_rates_any()
        if cached:
            return cached
        if required:
            raise RatesUnavailable(API_RATES_UNAVAILABLE)
        return dict(FALLBACK_RATES)


async def get_rates(st, required: bool = False) -> dict:
    """Async wrapper: run blocking HTTP fetch in a worker thread."""
    return await asyncio.to_thread(get_rates_sync, st, required)
