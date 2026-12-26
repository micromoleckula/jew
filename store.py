"""Storage: banks (one per chat), members, expenses, settlements.

Two backends with the same API:
- SQLite (local polling bot, default when no DATABASE_URL)
- Postgres/Neon (serverless webhook on Vercel, when DATABASE_URL is set)

Postgres tables use TIMESTAMPTZ columns (compatible with the schema created
by the Next.js version); SQLite keeps epoch integers. Public methods always
expose epoch seconds.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from constants import (
    DEFAULT_CATEGORY,
    DEFAULT_CURRENCY,
    DEFAULT_DEBT_TITLE,
    DEFAULT_MAX_MEMBERS,
    DEFAULT_SETTLEMENT_TITLE,
    DEFAULT_REMINDER_STYLE,
    HISTORY_PAGE_SIZE,
    KIND_DEBT,
    KIND_EXPENSE,
    KIND_SETTLEMENT,
    META_REMINDER_STYLE_PREFIX,
    RATES_CACHE_TTL_SECONDS,
    REMINDER_STYLES,
    SCOPE_PERSONAL,
    SCOPE_SHARED,
    SPLIT_EXACT,
    SPLIT_EQUAL,
    SPLIT_WEIGHTS,
    STORED_SCOPES,
    TEMPLATES_LIMIT,
    TRASH_PURGE_AFTER_SECONDS,
    TRASH_RESTORE_WINDOW_SECONDS,
    TRASH_VISIBLE_SECONDS,
)
from time_utils import current_ym

SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS banks (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    panel_message_id INTEGER,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS members (
    chat_id INTEGER,
    user_id INTEGER,
    username TEXT,
    display_name TEXT,
    currency TEXT DEFAULT '{DEFAULT_CURRENCY}',
    link_payer INTEGER,
    joined_at INTEGER,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    kind TEXT,
    title TEXT,
    payer INTEGER,
    added_by INTEGER,
    debtor INTEGER,
    amount_minor INTEGER,
    currency TEXT,
    amount_base INTEGER,
    category TEXT,
    note TEXT,
    deleted_at INTEGER,
    deleted_by INTEGER,
    scope TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS shares (
    expense_id INTEGER,
    chat_id INTEGER,
    debtor INTEGER,
    cents INTEGER
);
CREATE TABLE IF NOT EXISTS settlement_allocations (
    expense_id INTEGER,
    chat_id INTEGER,
    creditor INTEGER,
    cents INTEGER
);
CREATE TABLE IF NOT EXISTS rates_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    rates_json TEXT,
    fetched_at INTEGER
);
CREATE TABLE IF NOT EXISTS bot_drafts (
    chat_id INTEGER,
    user_id INTEGER,
    kind TEXT,
    payload TEXT,
    created_at INTEGER,
    PRIMARY KEY (chat_id, user_id, kind)
);
CREATE TABLE IF NOT EXISTS receipts (
    entry_id INTEGER PRIMARY KEY,
    chat_id INTEGER,
    data TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS expense_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    user_id INTEGER,
    title TEXT,
    amount_minor INTEGER,
    currency TEXT,
    category TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS recurring_expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    title TEXT,
    amount_minor INTEGER,
    currency TEXT,
    category TEXT,
    payer INTEGER,
    day_of_month INTEGER,
    created_by INTEGER,
    last_run_ym TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_expenses_chat_deleted
    ON expenses(chat_id, deleted_at);
CREATE INDEX IF NOT EXISTS idx_expenses_chat_id
    ON expenses(chat_id, id);
CREATE INDEX IF NOT EXISTS idx_shares_expense
    ON shares(expense_id);
CREATE INDEX IF NOT EXISTS idx_shares_chat
    ON shares(chat_id);
CREATE INDEX IF NOT EXISTS idx_settlement_allocations_expense
    ON settlement_allocations(expense_id);
CREATE INDEX IF NOT EXISTS idx_settlement_allocations_chat
    ON settlement_allocations(chat_id);
CREATE INDEX IF NOT EXISTS idx_receipts_chat
    ON receipts(chat_id);
CREATE INDEX IF NOT EXISTS idx_expense_templates_chat_user
    ON expense_templates(chat_id, user_id);
CREATE INDEX IF NOT EXISTS idx_recurring_expenses_chat
    ON recurring_expenses(chat_id);
CREATE INDEX IF NOT EXISTS idx_members_user
    ON members(user_id);
"""

PG_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS banks (
        chat_id BIGINT PRIMARY KEY,
        title TEXT,
        panel_message_id BIGINT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS members (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        username TEXT,
        display_name TEXT,
        currency TEXT NOT NULL DEFAULT '{DEFAULT_CURRENCY}',
        link_payer BIGINT,
        joined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS expenses (
        id BIGSERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT,
        payer BIGINT,
        added_by BIGINT,
        debtor BIGINT,
        amount_minor BIGINT,
        currency TEXT,
        amount_base BIGINT,
        category TEXT,
        note TEXT,
        deleted_at BIGINT,
        deleted_by BIGINT,
        scope TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shares (
        expense_id BIGINT NOT NULL,
        chat_id BIGINT NOT NULL,
        debtor BIGINT NOT NULL,
        cents BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settlement_allocations (
        expense_id BIGINT NOT NULL,
        chat_id BIGINT NOT NULL,
        creditor BIGINT NOT NULL,
        cents BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rates_cache (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        rates_json TEXT,
        fetched_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_drafts (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (chat_id, user_id, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS receipts (
        entry_id BIGINT PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        data TEXT NOT NULL,
        created_at BIGINT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS expense_templates (
        id BIGSERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        title TEXT,
        amount_minor BIGINT,
        currency TEXT,
        category TEXT,
        created_at BIGINT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recurring_expenses (
        id BIGSERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        title TEXT,
        amount_minor BIGINT,
        currency TEXT,
        category TEXT,
        payer BIGINT,
        day_of_month INTEGER,
        created_by BIGINT,
        last_run_ym TEXT,
        created_at BIGINT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_expenses_chat_deleted
        ON expenses(chat_id, deleted_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_expenses_chat_id
        ON expenses(chat_id, id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_shares_expense
        ON shares(expense_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_shares_chat
        ON shares(chat_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_settlement_allocations_expense
        ON settlement_allocations(expense_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_settlement_allocations_chat
        ON settlement_allocations(chat_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_receipts_chat
        ON receipts(chat_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_expense_templates_chat_user
        ON expense_templates(chat_id, user_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_recurring_expenses_chat
        ON recurring_expenses(chat_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_members_user
        ON members(user_id)
    """,
]


class BankFullError(Exception):
    pass


def _epoch(value):
    """datetime (Postgres) or int (SQLite) -> epoch seconds int."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp())
    return int(value)


def _member(row):
    if row is None:
        return None
    keys = ("user_id", "username", "display_name", "currency", "link_payer", "joined_at")
    member = {k: row[k] for k in keys}
    member["chat_id"] = row["chat_id"]
    member["joined_at"] = _epoch(member.get("joined_at"))
    return member


class Store:
    """Precedence: explicit database_url > explicit path > DATABASE_URL env
    > local jewish.db file."""

    def __init__(self, path: str | None = None,
                 max_members: int = DEFAULT_MAX_MEMBERS,
                 database_url: str | None = None):
        self.max_members = max_members
        self._lock = threading.RLock()
        # Tracks statements already executed in the current _transaction() so
        # a connection drop mid-transaction is never silently retried and
        # committed as a partial transaction.
        self._tx_active = False
        self._tx_statements = 0
        url = database_url or (None if path else os.environ.get("DATABASE_URL"))
        self._is_pg = bool(url)
        self._database_url = url
        with self._lock:
            if self._is_pg:
                import psycopg
                from psycopg.rows import dict_row

                self._conn = psycopg.connect(
                    url, row_factory=dict_row, connect_timeout=15, keepalives=1
                )
                for stmt in PG_SCHEMA:
                    self._conn.execute(stmt)
                for col, decl in (
                    ("category", "TEXT"),
                    ("note", "TEXT"),
                    ("deleted_at", "BIGINT"),
                    ("deleted_by", "BIGINT"),
                    ("scope", "TEXT"),
                ):
                    self._conn.execute(
                        f"ALTER TABLE expenses ADD COLUMN IF NOT EXISTS {col} {decl}")
                self._conn.commit()
            else:
                self._conn = sqlite3.connect(path or "jewish.db", check_same_thread=False)
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.executescript(SQLITE_SCHEMA)
                cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(expenses)")}
                for col, decl in (
                    ("category", "TEXT"),
                    ("note", "TEXT"),
                    ("deleted_at", "INTEGER"),
                    ("deleted_by", "INTEGER"),
                    ("scope", "TEXT"),
                ):
                    if col not in cols:
                        self._conn.execute(f"ALTER TABLE expenses ADD COLUMN {col} {decl}")
                self._conn.commit()

    # -- low-level helpers (SQL written with ? placeholders) -------------
    def _pg_reconnect(self):
        import psycopg
        from psycopg.rows import dict_row

        try:
            self._conn.close()
        except Exception:
            pass
        self._conn = psycopg.connect(
            self._database_url, row_factory=dict_row, connect_timeout=15, keepalives=1
        )

    def _note_tx_statement(self):
        if self._tx_active:
            self._tx_statements += 1

    def _pg_tx_lost(self):
        # The connection died after statements were already executed in the
        # current transaction: the server discarded them, so retrying only the
        # latest statement would risk committing a partial transaction.
        self._pg_reconnect()
        raise RuntimeError(
            "Postgres connection lost mid-transaction; transaction was rolled back"
        )

    def _exec(self, sql, params=()):
        if self._is_pg:
            sql = sql.replace("?", "%s")
            import psycopg

            if self._conn.closed:
                self._pg_reconnect()
                if self._tx_active and self._tx_statements:
                    raise RuntimeError(
                        "Postgres connection lost mid-transaction; "
                        "transaction was rolled back"
                    )
            try:
                cur = self._conn.execute(sql, params)
            except psycopg.OperationalError:
                # Neon pooler may drop idle serverless connections; retry once
                # only when no earlier statement of a transaction can be lost.
                if self._tx_active and self._tx_statements:
                    self._pg_tx_lost()
                self._pg_reconnect()
                cur = self._conn.execute(sql, params)
            self._note_tx_statement()
            return cur
        cur = self._conn.execute(sql, params)
        self._note_tx_statement()
        return cur

    def _execmany(self, sql, seq):
        if self._is_pg:
            sql = sql.replace("?", "%s")
            import psycopg

            if self._conn.closed:
                self._pg_reconnect()
                if self._tx_active and self._tx_statements:
                    raise RuntimeError(
                        "Postgres connection lost mid-transaction; "
                        "transaction was rolled back"
                    )
            try:
                cur = self._conn.cursor()
                cur.executemany(sql, seq)
            except psycopg.OperationalError:
                if self._tx_active and self._tx_statements:
                    self._pg_tx_lost()
                self._pg_reconnect()
                cur = self._conn.cursor()
                cur.executemany(sql, seq)
            self._note_tx_statement()
            return cur
        cur = self._conn.executemany(sql, seq)
        self._note_tx_statement()
        return cur

    def _commit(self):
        if self._is_pg and self._conn.closed:
            # Do not report success: the pending transaction was dropped with
            # the old connection. Reconnect for subsequent calls and surface
            # the failure to the caller.
            self._pg_reconnect()
            raise RuntimeError(
                "Postgres connection was closed before commit; "
                "pending transaction was lost"
            )
        self._conn.commit()

    def _rollback(self):
        """Best-effort rollback that never masks the original exception."""
        try:
            if self._is_pg and self._conn.closed:
                return
            self._conn.rollback()
        except Exception:
            pass

    @contextmanager
    def _transaction(self):
        """Serialize a write block under the lock and commit/rollback atomically."""
        with self._lock:
            self._tx_active = True
            self._tx_statements = 0
            try:
                yield
                self._commit()
            except BaseException:
                self._rollback()
                raise
            finally:
                self._tx_active = False
                self._tx_statements = 0

    # ---- banks / panel -------------------------------------------------
    def ensure_bank(self, chat_id: int, title: str | None):
        with self._transaction():
            if self._is_pg:
                self._exec(
                    "INSERT INTO banks(chat_id, title) VALUES (?, ?) "
                    "ON CONFLICT (chat_id) DO NOTHING",
                    (chat_id, title),
                )
            else:
                self._exec(
                    "INSERT OR IGNORE INTO banks(chat_id, title, created_at) VALUES (?, ?, ?)",
                    (chat_id, title, int(time.time())),
                )
            if title:
                self._exec(
                    "UPDATE banks SET title=? WHERE chat_id=?", (title, chat_id)
                )

    def get_bank(self, chat_id: int):
        with self._lock:
            row = self._exec(
                "SELECT * FROM banks WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return dict(row) if row else None

    def set_panel_message_id(self, chat_id: int, message_id: int):
        with self._transaction():
            self._exec(
                "UPDATE banks SET panel_message_id=? WHERE chat_id=?",
                (message_id, chat_id),
            )

    # ---- members -------------------------------------------------------
    def list_members(self, chat_id: int):
        with self._lock:
            rows = self._exec(
                "SELECT * FROM members WHERE chat_id=? ORDER BY joined_at, user_id",
                (chat_id,),
            ).fetchall()
            return [_member(r) for r in rows]

    def get_member(self, chat_id: int, user_id: int):
        with self._lock:
            row = self._exec(
                "SELECT * FROM members WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            ).fetchone()
            return _member(row)

    def list_user_banks(self, user_id: int):
        """Banks (chat_id/title) where this user is a member."""
        with self._lock:
            rows = self._exec(
                "SELECT b.chat_id AS chat_id, b.title AS title FROM banks b "
                "JOIN members m ON m.chat_id = b.chat_id WHERE m.user_id=? "
                "ORDER BY b.chat_id",
                (user_id,),
            ).fetchall()
            return [{"chat_id": int(r["chat_id"]), "title": r["title"]} for r in rows]

    def join(self, chat_id: int, user_id: int, username, display_name):
        with self._transaction():
            existing = self.get_member(chat_id, user_id)
            if existing:
                self._exec(
                    "UPDATE members SET username=?, display_name=? "
                    "WHERE chat_id=? AND user_id=?",
                    (username, display_name, chat_id, user_id),
                )
                return self.get_member(chat_id, user_id), False
            count = len(self.list_members(chat_id))
            if count >= self.max_members:
                raise BankFullError(
                    "В банке уже %d человек. Кто-то должен выйти." % self.max_members
                )
            if self._is_pg:
                self._exec(
                    "INSERT INTO members(chat_id, user_id, username, display_name, currency) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (chat_id, user_id, username, display_name, DEFAULT_CURRENCY),
                )
            else:
                self._exec(
                    "INSERT INTO members(chat_id, user_id, username, display_name, "
                    "currency, joined_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (chat_id, user_id, username, display_name, DEFAULT_CURRENCY,
                     int(time.time())),
                )
            return self.get_member(chat_id, user_id), True

    def remove_member(self, chat_id: int, user_id: int):
        with self._transaction():
            self._exec(
                "DELETE FROM members WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            )
            self._exec(
                "UPDATE members SET link_payer=NULL WHERE chat_id=? AND link_payer=?",
                (chat_id, user_id),
            )

    def set_currency(self, chat_id: int, user_id: int, code: str):
        with self._transaction():
            self._exec(
                "UPDATE members SET currency=? WHERE chat_id=? AND user_id=?",
                (code, chat_id, user_id),
            )

    def set_link(self, chat_id: int, member_id: int, payer_id):
        with self._transaction():
            self._exec(
                "UPDATE members SET link_payer=? WHERE chat_id=? AND user_id=?",
                (payer_id, chat_id, member_id),
            )

    # ---- rates cache ---------------------------------------------------
    def get_rates(self, max_age: int = RATES_CACHE_TTL_SECONDS):
        with self._lock:
            row = self._exec(
                "SELECT rates_json, fetched_at FROM rates_cache WHERE id=1"
            ).fetchone()
            if not row:
                return None
            fetched = _epoch(row["fetched_at"])
            if fetched is None or int(time.time()) - fetched > max_age:
                return None
            return json.loads(row["rates_json"])

    def get_rates_any(self):
        with self._lock:
            row = self._exec(
                "SELECT rates_json FROM rates_cache WHERE id=1"
            ).fetchone()
            return json.loads(row["rates_json"]) if row else None

    def get_rates_fetched_at(self):
        with self._lock:
            row = self._exec(
                "SELECT fetched_at FROM rates_cache WHERE id=1"
            ).fetchone()
            return _epoch(row["fetched_at"]) if row else None

    def set_rates(self, rates: dict):
        with self._transaction():
            if self._is_pg:
                self._exec(
                    "INSERT INTO rates_cache(id, rates_json, fetched_at) VALUES (1, ?, now()) "
                    "ON CONFLICT(id) DO UPDATE SET rates_json=excluded.rates_json, "
                    "fetched_at=excluded.fetched_at",
                    (json.dumps(rates),),
                )
            else:
                self._exec(
                    "INSERT INTO rates_cache(id, rates_json, fetched_at) VALUES (1, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET rates_json=excluded.rates_json, "
                    "fetched_at=excluded.fetched_at",
                    (json.dumps(rates), int(time.time())),
                )

    # ---- bot drafts (serverless-safe FSM) ------------------------------
    def set_draft(self, chat_id: int, user_id: int, kind: str, payload: dict):
        with self._transaction():
            if self._is_pg:
                self._exec(
                    "INSERT INTO bot_drafts(chat_id, user_id, kind, payload) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (chat_id, user_id, kind) DO UPDATE SET payload=excluded.payload, created_at=now()",
                    (chat_id, user_id, kind, json.dumps(payload)),
                )
            else:
                self._exec(
                    "INSERT INTO bot_drafts(chat_id, user_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(chat_id, user_id, kind) DO UPDATE SET payload=excluded.payload, created_at=excluded.created_at",
                    (chat_id, user_id, kind, json.dumps(payload), int(time.time())),
                )

    def get_draft(self, chat_id: int, user_id: int, kind: str):
        with self._lock:
            row = self._exec(
                "SELECT payload FROM bot_drafts WHERE chat_id=? AND user_id=? AND kind=?",
                (chat_id, user_id, kind),
            ).fetchone()
            if not row:
                return None
            payload = row["payload"]
            return payload if isinstance(payload, dict) else json.loads(payload)

    def delete_draft(self, chat_id: int, user_id: int, kind: str):
        with self._transaction():
            self._exec(
                "DELETE FROM bot_drafts WHERE chat_id=? AND user_id=? AND kind=?",
                (chat_id, user_id, kind),
            )

    # ---- expenses / balances -------------------------------------------
    @staticmethod
    def _split_cents(total: int, weights: dict) -> dict:
        """Largest-remainder split of `total` cents by positive weights."""
        items = [(int(uid), int(w)) for uid, w in weights.items() if int(w) > 0]
        tw = sum(w for _, w in items)
        if tw <= 0:
            raise ValueError("no positive shares")
        alloc = {}
        rem = []
        allocated = 0
        for uid, w in items:
            num = total * w
            base = num // tw
            alloc[uid] = base
            allocated += base
            rem.append((uid, num - base * tw))
        rem.sort(key=lambda x: (-x[1], x[0]))
        i = 0
        while allocated < total and rem:
            alloc[rem[i % len(rem)][0]] += 1
            allocated += 1
            i += 1
        return {u: c for u, c in alloc.items() if c > 0}

    def add_expense(self, chat_id, payer, added_by, title, amount_minor,
                    currency, amount_base, category=None, note=None,
                    participants=None, split_mode=SPLIT_EQUAL, split_values=None) -> int:
        """Record an expense. Default: split equally among all current members
        (a member with a link-payer redirects his share to that payer).
        Optional `participants` limits the split to chosen members, and
        `split_mode` 'weights'/'exact' with `split_values` {uid: number}
        splits proportionally / by given shares."""
        members = self.list_members(chat_id)
        if not members:
            raise ValueError("no members")
        member_ids = {m["user_id"] for m in members}
        links = {m["user_id"]: m.get("link_payer") for m in members}
        if split_mode in (SPLIT_WEIGHTS, SPLIT_EXACT) and split_values:
            weights = {}
            for raw_id, raw_val in split_values.items():
                try:
                    uid = int(raw_id)
                    val = int(raw_val)
                except Exception:
                    continue
                if uid in member_ids and val > 0:
                    weights[uid] = val
            if not weights:
                raise ValueError("no valid shares")
            raw_shares = self._split_cents(amount_base, weights)
        elif participants is not None:
            chosen = [m for m in members if m["user_id"] in {
                int(x) for x in participants if str(x).lstrip("-").isdigit()
            }]
            if not chosen:
                raise ValueError("no participants")
            raw_shares = self._split_cents(
                amount_base, {m["user_id"]: 1 for m in chosen})
        else:
            # legacy equal split (order-aware remainder, same as before)
            n = len(members)
            base_share = amount_base // n
            remainder = amount_base - base_share * n
            raw_shares = {}
            for i, m in enumerate(members):
                raw_shares[m["user_id"]] = base_share + (1 if i < remainder else 0)
        shares: dict[int, int] = {}
        for uid, cents in raw_shares.items():
            if cents <= 0:
                continue
            link = links.get(uid)
            effective = link if link and link != uid and link in member_ids else uid
            shares[effective] = shares.get(effective, 0) + cents
        with self._transaction():
            note_val = (note or "").strip() or None
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "amount_minor, currency, amount_base, category, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, KIND_EXPENSE, title, payer, added_by, amount_minor,
                     currency, amount_base, category or DEFAULT_CATEGORY, note_val),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "amount_minor, currency, amount_base, category, note, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, KIND_EXPENSE, title, payer, added_by, amount_minor,
                     currency, amount_base, category or DEFAULT_CATEGORY, note_val,
                     int(time.time())),
                )
            expense_id = int(cur.fetchone()["id"])
            self._execmany(
                "INSERT INTO shares(expense_id, chat_id, debtor, cents) VALUES (?, ?, ?, ?)",
                [(expense_id, chat_id, d, c) for d, c in shares.items() if c],
            )
            return expense_id

    def _rescale_shares(self, chat_id: int, entry_id: int, new_total: int):
        rows = self._exec(
            "SELECT debtor, cents FROM shares WHERE chat_id=? AND expense_id=?",
            (chat_id, int(entry_id)),
        ).fetchall()
        old = {int(r["debtor"]): int(r["cents"]) for r in rows}
        self._exec(
            "DELETE FROM shares WHERE chat_id=? AND expense_id=?",
            (chat_id, int(entry_id)),
        )
        if old and sum(old.values()) > 0:
            alloc = self._split_cents(int(new_total), old)
            self._execmany(
                "INSERT INTO shares(expense_id, chat_id, debtor, cents) VALUES (?, ?, ?, ?)",
                [(int(entry_id), chat_id, d, c) for d, c in alloc.items() if c],
            )

    def update_entry(self, chat_id: int, entry_id: int, updates: dict):
        """Edit an expense or debt. Returns updated entry or raises ValueError."""
        entry = self.get_entry(chat_id, entry_id)
        if not entry:
            raise ValueError("Запись не найдена")
        kind = entry["kind"]
        if kind == KIND_SETTLEMENT:
            raise ValueError("Закрытие долга нельзя изменить — удали и создай заново")
        allowed = {
            KIND_EXPENSE: {"title", "category", "note", "payer",
                           "amount_minor", "currency", "amount_base"},
            KIND_DEBT: {"title", "category", "note", "payer", "debtor",
                        "amount_minor", "currency", "amount_base"},
        }[kind]
        fields = {k: v for k, v in updates.items() if k in allowed and v is not None}
        if not fields:
            return entry
        if kind == KIND_DEBT:
            payer = int(fields.get("payer", entry["payer"]))
            debtor = int(fields.get("debtor", entry["debtor"]))
            if payer == debtor:
                raise ValueError("Должник и получатель должны быть разными людьми")
        with self._transaction():
            sets = ", ".join(f"{k}=?" for k in fields)
            params = list(fields.values()) + [chat_id, int(entry_id)]
            self._exec(
                f"UPDATE expenses SET {sets} WHERE chat_id=? AND id=? AND deleted_at IS NULL",
                tuple(params),
            )
            if kind == KIND_EXPENSE and "amount_base" in fields:
                self._rescale_shares(chat_id, int(entry_id), int(fields["amount_base"]))
        return self.get_entry(chat_id, entry_id)

    @staticmethod
    def compute_allocations(balances: dict, amount: int):
        """Spread `amount` over creditors (positive balances) proportionally."""
        creditors = sorted(
            ((uid, bal) for uid, bal in balances.items() if bal > 0),
            key=lambda x: -x[1],
        )
        total = sum(b for _, b in creditors)
        if total <= 0 or amount <= 0:
            return []
        amount = min(amount, total)
        allocs = []
        allocated = 0
        for uid, bal in creditors:
            exact = amount * bal
            cents, rem = divmod(exact, total)
            cents = min(cents, bal)
            allocs.append([uid, cents, rem])
            allocated += cents
        leftover = amount - allocated
        allocs.sort(key=lambda a: -a[2])
        i = 0
        while leftover > 0 and allocs:
            entry = allocs[i % len(allocs)]
            entry[1] += 1
            leftover -= 1
            i += 1
        return [(uid, cents) for uid, cents, _ in allocs if cents > 0]

    def add_settlement(self, chat_id, payer, debtor, amount_base,
                       creditor=None, scope=None) -> int:
        """Close `amount_base` of debtor's debt as a gift paid by `payer`:
        debtor balance += amount, creditors' balances -= allocations.

        `scope="personal"` closes a personal debt (kind='debt') for one exact
        pair without touching shared-expense balances. `scope="shared"` closes
        shared-expense debt only. `scope=None` keeps legacy total-balance
        behaviour (used by old data and backwards-compatible callers).

        With `creditor` the repayment goes to that one member only (capped
        by what they are owed); without it the amount is spread across all
        creditors proportionally (legacy behaviour)."""
        if scope not in STORED_SCOPES:
            raise ValueError("Неизвестный тип долга")
        if scope == SCOPE_PERSONAL:
            if creditor is None:
                raise ValueError("Выбери, кому отдаём личный долг")
            debtor = int(debtor)
            creditor = int(creditor)
            if creditor == debtor:
                raise ValueError("Должник не может платить долг самому себе")
            if not self.get_member(chat_id, creditor):
                raise ValueError("Участник не найден в банке")
            owed = self.personal_debts_map(chat_id).get((debtor, creditor), 0)
            if owed <= 0:
                raise ValueError("Этому участнику ничего не должны")
            amount_base = min(int(amount_base), owed)
            if amount_base <= 0:
                raise ValueError("Сумма должна быть больше нуля")
            allocations = [(creditor, amount_base)]
            stored_scope = SCOPE_PERSONAL
        else:
            balances = (self.shared_balances(chat_id) if scope == SCOPE_SHARED
                        else self.balances(chat_id))
            debt = -balances.get(debtor, 0)
            if debt <= 0:
                raise ValueError("У этого участника нет долга")
            if creditor is not None:
                creditor = int(creditor)
                if creditor == int(debtor):
                    raise ValueError("Должник не может платить долг самому себе")
                if not self.get_member(chat_id, creditor):
                    raise ValueError("Участник не найден в банке")
                credit = balances.get(creditor, 0)
                if credit <= 0:
                    raise ValueError("Этому участнику ничего не должны")
                amount_base = min(int(amount_base), debt, credit)
                if amount_base <= 0:
                    raise ValueError("Сумма должна быть больше нуля")
                allocations = [(creditor, amount_base)]
            else:
                amount_base = min(int(amount_base), debt)
                if amount_base <= 0:
                    raise ValueError("Сумма должна быть больше нуля")
                allocations = self.compute_allocations(balances, amount_base)
            stored_scope = SCOPE_SHARED if scope == SCOPE_SHARED else None
        with self._transaction():
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, debtor, "
                    "amount_minor, currency, amount_base, scope) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, KIND_SETTLEMENT, DEFAULT_SETTLEMENT_TITLE, payer,
                     debtor, amount_base, DEFAULT_CURRENCY, amount_base,
                     stored_scope),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, debtor, "
                    "amount_minor, currency, amount_base, scope, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, KIND_SETTLEMENT, DEFAULT_SETTLEMENT_TITLE, payer,
                     debtor, amount_base, DEFAULT_CURRENCY, amount_base,
                     stored_scope, int(time.time())),
                )
            expense_id = int(cur.fetchone()["id"])
            self._execmany(
                "INSERT INTO settlement_allocations(expense_id, chat_id, creditor, cents) "
                "VALUES (?, ?, ?, ?)",
                [(expense_id, chat_id, c, v) for c, v in allocations],
            )
            return expense_id

    def add_debt(self, chat_id, creditor, debtor, added_by, title,
                 amount_minor, currency, amount_base, note=None) -> int:
        """Hang a personal debt on one member: debtor owes creditor only."""
        if int(creditor) == int(debtor):
            raise ValueError("creditor and debtor must differ")
        title = (title or "").strip() or DEFAULT_DEBT_TITLE
        note_val = (note or "").strip() or None
        with self._transaction():
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "debtor, amount_minor, currency, amount_base, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, KIND_DEBT, title, creditor, added_by, debtor,
                     amount_minor, currency, amount_base, note_val),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "debtor, amount_minor, currency, amount_base, note, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, KIND_DEBT, title, creditor, added_by, debtor,
                     amount_minor, currency, amount_base, note_val,
                     int(time.time())),
                )
            expense_id = int(cur.fetchone()["id"])
            return expense_id

    @staticmethod
    def can_modify(entry: dict, user_id: int) -> bool:
        """Who may edit/delete a history entry: its author or the payer
        (for settlements also the debtor)."""
        if not entry:
            return False
        uid = int(user_id)
        kind = entry.get("kind")
        payer = entry.get("payer")
        debtor = entry.get("debtor")
        added_by = entry.get("added_by")
        if uid == added_by or uid == payer:
            return True
        if kind == KIND_SETTLEMENT and uid == debtor:
            return True
        return False

    def get_entry(self, chat_id: int, entry_id: int, include_deleted: bool = False):
        """Single history row (expense / settlement / debt) or None."""
        with self._lock:
            row = self._exec(
                "SELECT * FROM expenses WHERE chat_id=? AND id=?",
                (chat_id, int(entry_id)),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["created_at"] = _epoch(d.get("created_at"))
            if d.get("deleted_at") is not None:
                d["deleted_at"] = _epoch(d.get("deleted_at"))
                if not include_deleted:
                    return None
            else:
                d["deleted_at"] = None
            return d

    def delete_entry(self, chat_id: int, entry_id: int, deleted_by=None) -> bool:
        """Soft-delete a history entry (can be restored within 24h);
        balances recompute from active rows."""
        entry_id = int(entry_id)
        with self._transaction():
            row = self._exec(
                "SELECT id FROM expenses WHERE chat_id=? AND id=? AND deleted_at IS NULL",
                (chat_id, entry_id),
            ).fetchone()
            if not row:
                return False
            self._exec(
                "UPDATE expenses SET deleted_at=?, deleted_by=? "
                "WHERE chat_id=? AND id=? AND deleted_at IS NULL",
                (int(time.time()), deleted_by, chat_id, entry_id),
            )
            return True

    def restore_entry(self, chat_id: int, entry_id: int,
                      within: int = TRASH_RESTORE_WINDOW_SECONDS) -> bool:
        entry = self.get_entry(chat_id, entry_id, include_deleted=True)
        if not entry or entry.get("deleted_at") is None:
            return False
        if int(time.time()) - int(entry["deleted_at"]) > within:
            return False
        with self._transaction():
            self._exec(
                "UPDATE expenses SET deleted_at=NULL, deleted_by=NULL "
                "WHERE chat_id=? AND id=?",
                (chat_id, int(entry_id)),
            )
            return True

    def list_deleted(self, chat_id: int, within: int = TRASH_VISIBLE_SECONDS):
        since = int(time.time()) - int(within)
        with self._lock:
            rows = self._exec(
                "SELECT * FROM expenses WHERE chat_id=? AND deleted_at IS NOT NULL "
                "AND deleted_at >= ? ORDER BY deleted_at DESC, id DESC",
                (chat_id, since),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["created_at"] = _epoch(d.get("created_at"))
                d["deleted_at"] = _epoch(d.get("deleted_at"))
                out.append(d)
            return out

    def purge_old_deleted(self, chat_id: int,
                          older_than: int = TRASH_PURGE_AFTER_SECONDS):
        cutoff = int(time.time()) - int(older_than)
        with self._transaction():
            rows = self._exec(
                "SELECT id FROM expenses WHERE chat_id=? AND deleted_at IS NOT NULL "
                "AND deleted_at < ?",
                (chat_id, cutoff),
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            for eid in ids:
                self._exec("DELETE FROM receipts WHERE chat_id=? AND entry_id=?", (chat_id, eid))
                self._exec("DELETE FROM shares WHERE chat_id=? AND expense_id=?", (chat_id, eid))
                self._exec("DELETE FROM settlement_allocations WHERE chat_id=? AND expense_id=?", (chat_id, eid))
                self._exec("DELETE FROM expenses WHERE chat_id=? AND id=?", (chat_id, eid))
            return len(ids)

    def _ledger_maps(self, chat_id: int):
        """Split operations into shared-expense and personal-debt ledgers.

        Shared expenses are netted across the group (simplify_debts).
        Personal debts (kind='debt') stay attached to their exact
        (debtor, creditor) pair, without cross-member netting.

        Returns (shared_balances, personal_effects) where personal_effects maps
        (debtor, creditor) -> signed cents (positive: debtor owes creditor).
        """
        shared = {int(m["user_id"]): 0 for m in self.list_members(chat_id)}
        with self._lock:
            rows = self._exec(
                "SELECT id, kind, payer, debtor, amount_base, scope FROM expenses "
                "WHERE chat_id=? AND deleted_at IS NULL "
                "ORDER BY created_at, id",
                (chat_id,),
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            shares = self.shares_map(chat_id, ids) if ids else {}
            allocs = self.settlement_allocations_map(chat_id, ids) if ids else {}
        personal_eff: dict[tuple[int, int], int] = {}

        def add_shared(uid: int, cents: int):
            if cents:
                uid = int(uid)
                shared[uid] = shared.get(uid, 0) + int(cents)

        for row in rows:
            kind = row["kind"]
            eid = int(row["id"])
            amount = int(row["amount_base"] or 0)
            if kind == KIND_EXPENSE:
                add_shared(row["payer"], amount)
                for debtor, cents in shares.get(eid, []):
                    add_shared(debtor, -int(cents))
            elif kind == KIND_DEBT:
                key = (int(row["debtor"]), int(row["payer"]))
                personal_eff[key] = personal_eff.get(key, 0) + amount
            elif kind == KIND_SETTLEMENT:
                debtor = int(row["debtor"])
                scope = row["scope"]
                alloc_list = allocs.get(eid, [])
                allocated_total = 0
                for creditor, cents in alloc_list:
                    creditor = int(creditor)
                    cents = int(cents)
                    allocated_total += cents
                    if scope == SCOPE_PERSONAL:
                        personal_part = cents
                    elif scope == SCOPE_SHARED:
                        personal_part = 0
                    else:
                        # Legacy untagged settlement: first cover an open
                        # personal debt to the same creditor, if any.
                        key = (debtor, creditor)
                        outstanding = max(0, personal_eff.get(key, 0))
                        personal_part = min(cents, outstanding)
                    if personal_part:
                        key = (debtor, creditor)
                        personal_eff[key] = personal_eff.get(key, 0) - personal_part
                    shared_part = cents - personal_part
                    if shared_part:
                        add_shared(debtor, shared_part)
                        add_shared(creditor, -shared_part)
                leftover = amount - allocated_total
                if leftover:
                    add_shared(debtor, leftover)
        return shared, personal_eff

    def shared_balances(self, chat_id: int) -> dict:
        """user_id -> USD cents from shared expenses only."""
        shared, _ = self._ledger_maps(chat_id)
        return shared

    def personal_debts_map(self, chat_id: int) -> dict[tuple[int, int], int]:
        """{(debtor, creditor): cents} personal debts left, pairwise."""
        _, effects = self._ledger_maps(chat_id)
        unordered: dict[tuple[int, int], int] = {}
        for (debtor, creditor), cents in effects.items():
            if debtor == creditor or not cents:
                continue
            if debtor < creditor:
                key = (debtor, creditor)
                val = cents
            else:
                key = (creditor, debtor)
                val = -cents
            unordered[key] = unordered.get(key, 0) + val
        out: dict[tuple[int, int], int] = {}
        for (a, b), cents in unordered.items():
            if cents > 0:
                out[(a, b)] = cents
            elif cents < 0:
                out[(b, a)] = -cents
        return out

    def personal_debts(self, chat_id: int):
        """[(debtor, creditor, cents), ...] exact personal debts."""
        pairs = self.personal_debts_map(chat_id)
        return sorted(
            ((d, c, v) for (d, c), v in pairs.items()),
            key=lambda x: (-x[2], x[0], x[1]),
        )

    def combined_transfers(self, chat_id: int):
        """Current transfers as one merged list.

        Shared-expense minimal transfers are merged with directed personal
        debts. Obligations between the same two people offset each other, but
        a personal debt is never passed through a third participant.
        Each row: from_id, to_id, amount_base, shared_base, personal_base.
        """
        shared = self.shared_balances(chat_id)
        personal = self.personal_debts_map(chat_id)
        return combine_transfers(
            simplify_debts(shared),
            [(d, c, v) for (d, c), v in personal.items()],
        )

    def outgoing_transfers(self, chat_id: int, debtor_id: int):
        """Merged transfers where `debtor_id` is the one who pays."""
        debtor_id = int(debtor_id)
        return [t for t in self.combined_transfers(chat_id)
                if t["from_id"] == debtor_id]

    def close_combined(self, chat_id: int, payer, debtor, amount_base,
                       creditor=None):
        """Settle part/all of the merged transfers owed by `debtor`.

        Without `creditor` the amount is spread proportionally over all
        outgoing rows; with `creditor` only that pair is paid. Each row is
        recorded as a personal and/or shared settlement so both ledgers stay
        consistent without netting across unrelated people.
        """
        if amount_base is None:
            raise ValueError("Сумма должна быть больше нуля")
        try:
            amount_base = int(amount_base)
        except Exception:
            raise ValueError("Сумма должна быть больше нуля")
        if amount_base <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        debtor = int(debtor)
        if not self.get_member(chat_id, debtor):
            raise ValueError("Участник не найден в банке")
        rows = self.outgoing_transfers(chat_id, debtor)
        if creditor is not None:
            creditor = int(creditor)
            if creditor == debtor:
                raise ValueError("Должник не может платить долг самому себе")
            if not self.get_member(chat_id, creditor):
                raise ValueError("Участник не найден в банке")
            rows = [t for t in rows if t["to_id"] == creditor]
        if not rows:
            raise ValueError("Этому участнику ничего не должны")
        total = sum(int(t["amount_base"]) for t in rows)
        amount = min(amount_base, total)
        if amount <= 0:
            raise ValueError("Сумма должна быть больше нуля")
        if amount >= total:
            alloc = [int(t["amount_base"]) for t in rows]
        elif len(rows) == 1:
            alloc = [amount]
        else:
            alloc = [0] * len(rows)
            rems = []
            allocated = 0
            for i, t in enumerate(rows):
                exact = amount * int(t["amount_base"])
                cents, rem = divmod(exact, total)
                cents = min(cents, int(t["amount_base"]))
                alloc[i] = cents
                allocated += cents
                rems.append((rem, i))
            leftover = amount - allocated
            rems.sort(key=lambda x: (-x[0], x[1]))
            i = 0
            while leftover > 0:
                idx = rems[i % len(rems)][1]
                if alloc[idx] < int(rows[idx]["amount_base"]):
                    alloc[idx] += 1
                    leftover -= 1
                i += 1
        created = []
        settled = 0
        for t, cents in zip(rows, alloc):
            if cents <= 0:
                continue
            personal = min(int(t.get("personal_base") or 0), cents)
            shared = cents - personal
            if personal > 0:
                self.add_settlement(
                    chat_id, payer, debtor, personal,
                    creditor=t["to_id"], scope=SCOPE_PERSONAL)
                created.append((t["to_id"], personal, SCOPE_PERSONAL))
                settled += personal
            if shared > 0:
                self.add_settlement(
                    chat_id, payer, debtor, shared,
                    creditor=t["to_id"], scope=SCOPE_SHARED)
                created.append((t["to_id"], shared, SCOPE_SHARED))
                settled += shared
        return {"amount_base": settled, "parts": created}

    def balances(self, chat_id: int) -> dict:
        """user_id -> total USD cents (shared + personal). Positive: owed."""
        shared, personal_eff = self._ledger_maps(chat_id)
        result = dict(shared)
        for (debtor, creditor), cents in personal_eff.items():
            result[debtor] = result.get(debtor, 0) - cents
            result[creditor] = result.get(creditor, 0) + cents
        for m in self.list_members(chat_id):
            result.setdefault(int(m["user_id"]), 0)
        return result

    def shares_map(self, chat_id: int, expense_ids=None) -> dict:
        """{expense_id: [(debtor, cents), ...]} for active share rows."""
        wanted = None
        if expense_ids is not None:
            wanted = {int(x) for x in expense_ids}
            if not wanted:
                return {}
        with self._lock:
            rows = self._exec(
                "SELECT expense_id, debtor, cents FROM shares WHERE chat_id=?",
                (chat_id,),
            ).fetchall()
        out: dict[int, list[tuple[int, int]]] = {}
        for r in rows:
            eid = int(r["expense_id"])
            if wanted is not None and eid not in wanted:
                continue
            cents = int(r["cents"] or 0)
            if cents > 0:
                out.setdefault(eid, []).append((int(r["debtor"]), cents))
        return out

    def settlement_allocations_map(self, chat_id: int, expense_ids=None) -> dict:
        """{expense_id: [(creditor, cents), ...]} for settlements."""
        wanted = None
        if expense_ids is not None:
            wanted = {int(x) for x in expense_ids}
            if not wanted:
                return {}
        with self._lock:
            rows = self._exec(
                "SELECT expense_id, creditor, cents FROM settlement_allocations "
                "WHERE chat_id=? ORDER BY expense_id, creditor",
                (chat_id,),
            ).fetchall()
        out: dict[int, list[tuple[int, int]]] = {}
        for r in rows:
            eid = int(r["expense_id"])
            if wanted is not None and eid not in wanted:
                continue
            cents = int(r["cents"] or 0)
            if cents > 0:
                out.setdefault(eid, []).append((int(r["creditor"]), cents))
        return out

    def settlement_allocations(self, chat_id: int, expense_id: int):
        return self.settlement_allocations_map(chat_id, [expense_id]).get(
            int(expense_id), [])

    def total_expenses_base(self, chat_id: int) -> int:
        with self._lock:
            row = self._exec(
                "SELECT COALESCE(SUM(amount_base), 0) AS t FROM expenses "
                "WHERE chat_id=? AND kind=? AND deleted_at IS NULL",
                (chat_id, KIND_EXPENSE),
            ).fetchone()
            return int(row["t"])

    def history(self, chat_id: int, limit: int = HISTORY_PAGE_SIZE, offset: int = 0):
        with self._lock:
            rows = self._exec(
                "SELECT * FROM expenses WHERE chat_id=? AND deleted_at IS NULL "
                "ORDER BY id DESC LIMIT ? OFFSET ?",
                (chat_id, limit, offset),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["created_at"] = _epoch(d.get("created_at"))
                out.append(d)
            return out

    def history_count(self, chat_id: int) -> int:
        with self._lock:
            row = self._exec(
                "SELECT COUNT(*) AS c FROM expenses WHERE chat_id=? AND deleted_at IS NULL",
                (chat_id,),
            ).fetchone()
            return int(row["c"])

    def all_entries(self, chat_id: int, limit: int = 10000):
        with self._lock:
            rows = self._exec(
                "SELECT * FROM expenses WHERE chat_id=? AND deleted_at IS NULL "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["created_at"] = _epoch(d.get("created_at"))
                out.append(d)
            return out

    def _filter_clause(self, chat_id, kind=None, member_id=None, ym=None):
        where = ["chat_id=?", "deleted_at IS NULL"]
        params = [int(chat_id)]
        if kind and kind != "all":
            where.append("kind=?")
            params.append(kind)
        if member_id is not None:
            where.append("(payer=? OR debtor=? OR added_by=?)")
            mid = int(member_id)
            params.extend([mid, mid, mid])
        if ym:
            bounds = self._month_bounds(ym)
            if bounds:
                start, end = bounds
                if self._is_pg:
                    where.append(
                        "created_at >= to_timestamp(?::double precision) "
                        "AND created_at < to_timestamp(?::double precision)")
                    params.extend([start, end])
                else:
                    where.append("created_at >= ? AND created_at < ?")
                    params.extend([start, end])
        return " AND ".join(where), params

    @staticmethod
    def _month_bounds(ym):
        try:
            y, m = int(str(ym)[:4]), int(str(ym)[5:7])
            if m < 1 or m > 12:
                return None
            start = int(datetime(y, m, 1).timestamp())
            ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
            end = int(datetime(ny, nm, 1).timestamp())
            return start, end
        except Exception:
            return None

    def _filtered_rows(self, chat_id, kind=None, member_id=None, ym=None):
        where, params = self._filter_clause(chat_id, kind, member_id, ym)
        with self._lock:
            rows = self._exec(
                f"SELECT * FROM expenses WHERE {where} ORDER BY id DESC",
                tuple(params),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["created_at"] = _epoch(d.get("created_at"))
            if d.get("deleted_at") is not None:
                d["deleted_at"] = _epoch(d.get("deleted_at"))
            out.append(d)
        return out

    def entries_for_period(self, chat_id: int, ym=None):
        """Active entries oldest first (for statements/reports)."""
        rows = self._filtered_rows(chat_id, None, None, ym)
        rows.sort(key=lambda r: (int(r.get("created_at") or 0), int(r.get("id") or 0)))
        return rows

    def available_months(self, chat_id: int):
        """Distinct months with active entries, newest first (YYYY-MM)."""
        with self._lock:
            rows = self._exec(
                "SELECT created_at FROM expenses WHERE chat_id=? AND deleted_at IS NULL",
                (chat_id,),
            ).fetchall()
        months = set()
        for r in rows:
            ts = _epoch(r["created_at"])
            if ts:
                # Month grouping kept in local time for now (see AUDIT M6).
                months.add(datetime.fromtimestamp(ts).strftime("%Y-%m"))
        return sorted(months, reverse=True)

    def history_filtered(self, chat_id: int, kind=None, member_id=None, ym=None,
                         q=None, limit: int = 20, offset: int = 0):
        rows = self._filtered_rows(chat_id, kind, member_id, ym)
        query = str(q or "").strip().lower()
        if query:
            rows = [r for r in rows
                    if query in str(r.get("title") or "").lower()]
        start = max(0, int(offset))
        return rows[start:start + max(0, int(limit))]

    def history_filtered_count(self, chat_id: int, kind=None, member_id=None,
                               ym=None, q=None) -> int:
        rows = self._filtered_rows(chat_id, kind, member_id, ym)
        query = str(q or "").strip().lower()
        if query:
            rows = [r for r in rows
                    if query in str(r.get("title") or "").lower()]
        return len(rows)

    def stats(self, chat_id: int, ym: str | None = None) -> dict:
        """Monthly summary: spent base, by category and by payer."""
        ym = ym or current_ym()
        where, params = self._filter_clause(chat_id, KIND_EXPENSE, None, ym)
        with self._lock:
            rows = self._exec(
                f"SELECT category, payer, amount_base FROM expenses WHERE {where}",
                tuple(params),
            ).fetchall()
        by_cat: dict[str, int] = {}
        by_payer: dict[int, int] = {}
        total = 0
        for r in rows:
            amt = int(r["amount_base"] or 0)
            total += amt
            cat = r["category"] or DEFAULT_CATEGORY
            by_cat[cat] = by_cat.get(cat, 0) + amt
            pid = int(r["payer"])
            by_payer[pid] = by_payer.get(pid, 0) + amt
        return {
            "ym": ym,
            "spent_base": total,
            "count": len(rows),
            "by_category": [
                {"category": c, "amount_base": v}
                for c, v in sorted(by_cat.items(), key=lambda x: -x[1])
            ],
            "by_payer": [
                {"user_id": u, "paid_base": v}
                for u, v in sorted(by_payer.items(), key=lambda x: -x[1])
            ],
        }

    def expenses_since(self, chat_id: int, since_ts: int):
        if self._is_pg:
            cond = "created_at >= to_timestamp(?::double precision)"
        else:
            cond = "created_at >= ?"
        with self._lock:
            rows = self._exec(
                "SELECT * FROM expenses WHERE chat_id=? AND kind=? "
                f"AND deleted_at IS NULL AND {cond} ORDER BY id DESC",
                (chat_id, KIND_EXPENSE, int(since_ts)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["created_at"] = _epoch(d.get("created_at"))
                out.append(d)
            return out

    # ---- receipts / templates / recurring / meta ------------------------
    def set_receipt(self, chat_id: int, entry_id: int, data: str):
        with self._transaction():
            self._exec("DELETE FROM receipts WHERE chat_id=? AND entry_id=?",
                       (chat_id, int(entry_id)))
            self._exec(
                "INSERT INTO receipts(entry_id, chat_id, data, created_at) VALUES (?, ?, ?, ?)",
                (int(entry_id), chat_id, data, int(time.time())),
            )

    def get_receipt(self, chat_id: int, entry_id: int):
        with self._lock:
            row = self._exec(
                "SELECT data FROM receipts WHERE chat_id=? AND entry_id=?",
                (chat_id, int(entry_id)),
            ).fetchone()
            return row["data"] if row else None

    def delete_receipt(self, chat_id: int, entry_id: int):
        with self._transaction():
            self._exec(
                "DELETE FROM receipts WHERE chat_id=? AND entry_id=?",
                (chat_id, int(entry_id)),
            )

    def receipt_ids(self, chat_id: int) -> set:
        with self._lock:
            rows = self._exec(
                "SELECT entry_id FROM receipts WHERE chat_id=?", (chat_id,)
            ).fetchall()
            return {int(r["entry_id"]) for r in rows}

    def list_templates(self, chat_id: int, user_id: int):
        with self._lock:
            rows = self._exec(
                "SELECT * FROM expense_templates WHERE chat_id=? AND user_id=? "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, int(user_id), TEMPLATES_LIMIT),
            ).fetchall()
            return [dict(r) for r in rows]

    def add_template(self, chat_id: int, user_id: int, title: str,
                     amount_minor: int, currency: str, category: str) -> int:
        with self._transaction():
            existing = self._exec(
                "SELECT id FROM expense_templates WHERE chat_id=? AND user_id=? "
                "AND title=? AND amount_minor=? AND currency=?",
                (chat_id, int(user_id), title, int(amount_minor), currency),
            ).fetchone()
            if existing:
                return int(existing["id"])
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expense_templates(chat_id, user_id, title, amount_minor, "
                    "currency, category, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, int(user_id), title, int(amount_minor), currency,
                     category, int(time.time())),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expense_templates(chat_id, user_id, title, amount_minor, "
                    "currency, category, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, int(user_id), title, int(amount_minor), currency,
                     category, int(time.time())),
                )
            tid = int(cur.fetchone()["id"])
            return tid

    def delete_template(self, chat_id: int, user_id: int, template_id: int) -> bool:
        with self._transaction():
            row = self._exec(
                "SELECT id FROM expense_templates WHERE chat_id=? AND user_id=? AND id=?",
                (chat_id, int(user_id), int(template_id)),
            ).fetchone()
            if not row:
                return False
            self._exec("DELETE FROM expense_templates WHERE id=?", (int(template_id),))
            return True

    def list_recurring(self, chat_id: int):
        with self._lock:
            rows = self._exec(
                "SELECT * FROM recurring_expenses WHERE chat_id=? ORDER BY day_of_month, id",
                (chat_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def add_recurring(self, chat_id: int, title: str, amount_minor: int,
                      currency: str, category: str, payer: int,
                      day_of_month: int, created_by: int) -> int:
        with self._transaction():
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO recurring_expenses(chat_id, title, amount_minor, currency, "
                    "category, payer, day_of_month, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, title, int(amount_minor), currency, category, int(payer),
                     int(day_of_month), int(created_by), int(time.time())),
                )
            else:
                cur = self._exec(
                    "INSERT INTO recurring_expenses(chat_id, title, amount_minor, currency, "
                    "category, payer, day_of_month, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, title, int(amount_minor), currency, category, int(payer),
                     int(day_of_month), int(created_by), int(time.time())),
                )
            rid = int(cur.fetchone()["id"])
            return rid

    def delete_recurring(self, chat_id: int, recurring_id: int) -> bool:
        with self._transaction():
            row = self._exec(
                "SELECT id FROM recurring_expenses WHERE chat_id=? AND id=?",
                (chat_id, int(recurring_id)),
            ).fetchone()
            if not row:
                return False
            self._exec("DELETE FROM recurring_expenses WHERE chat_id=? AND id=?",
                       (chat_id, int(recurring_id)))
            return True

    def get_recurring(self, recurring_id: int):
        with self._lock:
            row = self._exec(
                "SELECT * FROM recurring_expenses WHERE id=?", (int(recurring_id),)
            ).fetchone()
            return dict(row) if row else None

    def set_recurring_last_run(self, recurring_id: int, ym: str):
        with self._transaction():
            self._exec(
                "UPDATE recurring_expenses SET last_run_ym=? WHERE id=?",
                (ym, int(recurring_id)),
            )

    def all_banks(self):
        with self._lock:
            rows = self._exec(
                "SELECT chat_id, title FROM banks ORDER BY chat_id"
            ).fetchall()
            return [{"chat_id": int(r["chat_id"]), "title": r["title"]} for r in rows]

    def get_meta(self, key: str):
        with self._lock:
            row = self._exec("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str):
        with self._transaction():
            if self._is_pg:
                self._exec(
                    "INSERT INTO app_meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )
            else:
                self._exec(
                    "INSERT INTO app_meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )

    def get_reminder_style(self, chat_id: int) -> str:
        value = self.get_meta(f"{META_REMINDER_STYLE_PREFIX}{int(chat_id)}")
        return value if value in REMINDER_STYLES else DEFAULT_REMINDER_STYLE

    def set_reminder_style(self, chat_id: int, style: str):
        self.set_meta(
            f"{META_REMINDER_STYLE_PREFIX}{int(chat_id)}",
            style if style in REMINDER_STYLES else DEFAULT_REMINDER_STYLE,
        )


def simplify_debts(balances: dict):
    """Greedy minimal transfers: [(debtor, creditor, cents), ...]."""
    creditors = {u: b for u, b in balances.items() if b > 0}
    debtors = {u: -b for u, b in balances.items() if b < 0}
    transfers = []
    while creditors and debtors:
        creditor = max(creditors, key=lambda u: creditors[u])
        debtor = max(debtors, key=lambda u: debtors[u])
        cents = min(creditors[creditor], debtors[debtor])
        if cents <= 0:
            break
        transfers.append((debtor, creditor, cents))
        creditors[creditor] -= cents
        debtors[debtor] -= cents
        if creditors[creditor] <= 0:
            del creditors[creditor]
        if debtors[debtor] <= 0:
            del debtors[debtor]
    return transfers


def combine_transfers(shared_transfers, personal_pairs):
    """Merge shared minimal transfers with directed personal debts.

    Between the same unordered pair, shared and personal obligations offset
    each other first; whatever remains is shown once. A personal debt is never
    netted against a third participant's debt.

    Returns sorted dicts: from_id, to_id, amount_base, shared_base,
    personal_base.
    """
    shared_net: dict[tuple[int, int], int] = {}
    personal_net: dict[tuple[int, int], int] = {}
    pairs = set()

    def add(bucket, debtor, creditor, cents):
        debtor, creditor, cents = int(debtor), int(creditor), int(cents)
        if not cents or debtor == creditor:
            return
        a, b = (debtor, creditor) if debtor < creditor else (creditor, debtor)
        pairs.add((a, b))
        key = (debtor, creditor)
        bucket[key] = bucket.get(key, 0) + cents

    for d, c, v in shared_transfers or ():
        add(shared_net, d, c, v)
    for d, c, v in (personal_pairs or ()):
        add(personal_net, d, c, v)

    out = []
    for a, b in pairs:
        s = shared_net.get((a, b), 0) - shared_net.get((b, a), 0)
        p = personal_net.get((a, b), 0) - personal_net.get((b, a), 0)
        if s and p and (s > 0) != (p > 0):
            if s > 0:
                cancel = min(s, -p)
                s -= cancel
                p += cancel
            else:
                cancel = min(-s, p)
                s += cancel
                p -= cancel
        total = s + p
        if total == 0:
            continue
        if total > 0:
            debtor, creditor = a, b
        else:
            debtor, creditor = b, a
            total = -total
        out.append({
            "from_id": debtor,
            "to_id": creditor,
            "amount_base": total,
            "shared_base": abs(s),
            "personal_base": abs(p),
        })
    out.sort(key=lambda r: (-r["amount_base"], r["from_id"], r["to_id"]))
    return out
