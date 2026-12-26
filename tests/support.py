"""Shared test helpers: temporary SQLite stores and deterministic rates."""

from __future__ import annotations

import os
import tempfile

from constants import DEFAULT_MAX_MEMBERS
from store import Store

RATES = {"USD": 1.0, "EUR": 0.937, "GEL": 2.586, "UAH": 45.38}
CHAT_ID = -1001234567890


def create_temp_store(testcase, max_members: int = DEFAULT_MAX_MEMBERS) -> Store:
    """Create a Store backed by a temporary SQLite DB, cleaned up by the test."""
    tmp = tempfile.TemporaryDirectory(prefix="jewish-bank-test-")
    testcase.addCleanup(tmp.cleanup)
    st = Store(os.path.join(tmp.name, "test.db"), max_members=max_members)

    def _close():
        conn = getattr(st, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    testcase.addCleanup(_close)
    return st


def seed_bank(st: Store, title: str = "Тестовый банк",
              chat_id: int = CHAT_ID) -> Store:
    st.ensure_bank(chat_id, title)
    st.set_rates(dict(RATES))
    return st
