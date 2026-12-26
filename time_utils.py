"""Time helpers shared by the bot, store and statement code.

All date math that needs a "current month" goes through ``current_ym`` so the
timezone decision lives in one place.
"""

from __future__ import annotations

from datetime import datetime


def current_ym(now: datetime | None = None) -> str:
    """Return the current month as ``YYYY-MM`` (server local time)."""
    value = now if now is not None else datetime.now()
    return f"{value.year:04d}-{value.month:02d}"
