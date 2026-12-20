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
from datetime import datetime

SQLITE_SCHEMA = """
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
    currency TEXT DEFAULT 'USD',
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
    """
    CREATE TABLE IF NOT EXISTS members (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        username TEXT,
        display_name TEXT,
        currency TEXT NOT NULL DEFAULT 'USD',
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

    def __init__(self, path: str | None = None, max_members: int = 5,
                 database_url: str | None = None):
        self.max_members = max_members
        self._lock = threading.RLock()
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
                self._conn.commit()
            else:
                self._conn = sqlite3.connect(path or "jewish.db", check_same_thread=False)
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.executescript(SQLITE_SCHEMA)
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

    def _exec(self, sql, params=()):
        if self._is_pg:
            sql = sql.replace("?", "%s")
            import psycopg

            if self._conn.closed:
                self._pg_reconnect()
            try:
                return self._conn.execute(sql, params)
            except psycopg.OperationalError:
                # Neon pooler may drop idle serverless connections; retry once.
                self._pg_reconnect()
                return self._conn.execute(sql, params)
        return self._conn.execute(sql, params)

    def _execmany(self, sql, seq):
        if self._is_pg:
            sql = sql.replace("?", "%s")
            import psycopg

            if self._conn.closed:
                self._pg_reconnect()
            try:
                return self._conn.cursor().executemany(sql, seq)
            except psycopg.OperationalError:
                self._pg_reconnect()
                return self._conn.cursor().executemany(sql, seq)
        return self._conn.executemany(sql, seq)

    def _commit(self):
        if self._is_pg and self._conn.closed:
            self._pg_reconnect()
            return
        self._conn.commit()

    # ---- banks / panel -------------------------------------------------
    def ensure_bank(self, chat_id: int, title: str | None):
        with self._lock:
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
            self._commit()

    def get_bank(self, chat_id: int):
        with self._lock:
            row = self._exec(
                "SELECT * FROM banks WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return dict(row) if row else None

    def set_panel_message_id(self, chat_id: int, message_id: int):
        with self._lock:
            self._exec(
                "UPDATE banks SET panel_message_id=? WHERE chat_id=?",
                (message_id, chat_id),
            )
            self._commit()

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
        with self._lock:
            existing = self.get_member(chat_id, user_id)
            if existing:
                self._exec(
                    "UPDATE members SET username=?, display_name=? "
                    "WHERE chat_id=? AND user_id=?",
                    (username, display_name, chat_id, user_id),
                )
                self._commit()
                return self.get_member(chat_id, user_id), False
            count = len(self.list_members(chat_id))
            if count >= self.max_members:
                raise BankFullError(
                    "В банке уже %d человек. Кто-то должен выйти." % self.max_members
                )
            if self._is_pg:
                self._exec(
                    "INSERT INTO members(chat_id, user_id, username, display_name, currency) "
                    "VALUES (?, ?, ?, ?, 'USD')",
                    (chat_id, user_id, username, display_name),
                )
            else:
                self._exec(
                    "INSERT INTO members(chat_id, user_id, username, display_name, "
                    "currency, joined_at) VALUES (?, ?, ?, ?, 'USD', ?)",
                    (chat_id, user_id, username, display_name, int(time.time())),
                )
            self._commit()
            return self.get_member(chat_id, user_id), True

    def remove_member(self, chat_id: int, user_id: int):
        with self._lock:
            self._exec(
                "DELETE FROM members WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            )
            self._exec(
                "UPDATE members SET link_payer=NULL WHERE chat_id=? AND link_payer=?",
                (chat_id, user_id),
            )
            self._commit()

    def set_currency(self, chat_id: int, user_id: int, code: str):
        with self._lock:
            self._exec(
                "UPDATE members SET currency=? WHERE chat_id=? AND user_id=?",
                (code, chat_id, user_id),
            )
            self._commit()

    def set_link(self, chat_id: int, member_id: int, payer_id):
        with self._lock:
            self._exec(
                "UPDATE members SET link_payer=? WHERE chat_id=? AND user_id=?",
                (payer_id, chat_id, member_id),
            )
            self._commit()

    # ---- rates cache ---------------------------------------------------
    def get_rates(self, max_age: int = 12 * 3600):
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

    def set_rates(self, rates: dict):
        with self._lock:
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
            self._commit()

    # ---- bot drafts (serverless-safe FSM) ------------------------------
    def set_draft(self, chat_id: int, user_id: int, kind: str, payload: dict):
        with self._lock:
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
            self._commit()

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
        with self._lock:
            self._exec(
                "DELETE FROM bot_drafts WHERE chat_id=? AND user_id=? AND kind=?",
                (chat_id, user_id, kind),
            )
            self._commit()

    # ---- expenses / balances -------------------------------------------
    def add_expense(self, chat_id, payer, added_by, title, amount_minor,
                    currency, amount_base) -> int:
        """Split equally among current members. A member with a link-payer
        redirects his share to that payer (pays for two)."""
        members = self.list_members(chat_id)
        if not members:
            raise ValueError("no members")
        member_ids = {m["user_id"] for m in members}
        n = len(members)
        base_share = amount_base // n
        remainder = amount_base - base_share * n
        shares: dict[int, int] = {}
        for i, m in enumerate(members):
            effective = m["user_id"]
            link = m.get("link_payer")
            if link and link != m["user_id"] and link in member_ids:
                effective = link
            cents = base_share + (1 if i < remainder else 0)
            shares[effective] = shares.get(effective, 0) + cents
        with self._lock:
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "amount_minor, currency, amount_base) "
                    "VALUES (?, 'expense', ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, title, payer, added_by, amount_minor, currency,
                     amount_base),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "amount_minor, currency, amount_base, created_at) "
                    "VALUES (?, 'expense', ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, title, payer, added_by, amount_minor, currency,
                     amount_base, int(time.time())),
                )
            expense_id = int(cur.fetchone()["id"])
            self._execmany(
                "INSERT INTO shares(expense_id, chat_id, debtor, cents) VALUES (?, ?, ?, ?)",
                [(expense_id, chat_id, d, c) for d, c in shares.items() if c],
            )
            self._commit()
            return expense_id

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

    def add_settlement(self, chat_id, payer, debtor, amount_base) -> int:
        """Close `amount_base` of debtor's debt as a gift paid by `payer`:
        debtor balance += amount, creditors' balances -= allocations."""
        balances = self.balances(chat_id)
        debt = -balances.get(debtor, 0)
        if debt <= 0:
            raise ValueError("У этого участника нет долга")
        amount_base = min(int(amount_base), debt)
        allocations = self.compute_allocations(balances, amount_base)
        with self._lock:
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, debtor, "
                    "amount_minor, currency, amount_base) "
                    "VALUES (?, 'settlement', ?, ?, ?, ?, 'USD', ?) RETURNING id",
                    (chat_id, "Закрытие долга", payer, debtor, amount_base,
                     amount_base),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, debtor, "
                    "amount_minor, currency, amount_base, created_at) "
                    "VALUES (?, 'settlement', ?, ?, ?, ?, 'USD', ?, ?) RETURNING id",
                    (chat_id, "Закрытие долга", payer, debtor, amount_base,
                     amount_base, int(time.time())),
                )
            expense_id = int(cur.fetchone()["id"])
            self._execmany(
                "INSERT INTO settlement_allocations(expense_id, chat_id, creditor, cents) "
                "VALUES (?, ?, ?, ?)",
                [(expense_id, chat_id, c, v) for c, v in allocations],
            )
            self._commit()
            return expense_id

    def add_debt(self, chat_id, creditor, debtor, added_by, title,
                 amount_minor, currency, amount_base) -> int:
        """Hang a personal debt on one member: debtor owes creditor only."""
        if int(creditor) == int(debtor):
            raise ValueError("creditor and debtor must differ")
        title = (title or "").strip() or "Долг"
        with self._lock:
            if self._is_pg:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "debtor, amount_minor, currency, amount_base) "
                    "VALUES (?, 'debt', ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, title, creditor, added_by, debtor, amount_minor,
                     currency, amount_base),
                )
            else:
                cur = self._exec(
                    "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                    "debtor, amount_minor, currency, amount_base, created_at) "
                    "VALUES (?, 'debt', ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (chat_id, title, creditor, added_by, debtor, amount_minor,
                     currency, amount_base, int(time.time())),
                )
            expense_id = int(cur.fetchone()["id"])
            self._commit()
            return expense_id

    def get_entry(self, chat_id: int, entry_id: int):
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
            return d

    def delete_entry(self, chat_id: int, entry_id: int) -> bool:
        """Remove a history entry and its shares/allocations; balances
        recompute from the remaining rows."""
        entry_id = int(entry_id)
        with self._lock:
            row = self._exec(
                "SELECT id FROM expenses WHERE chat_id=? AND id=?",
                (chat_id, entry_id),
            ).fetchone()
            if not row:
                return False
            self._exec(
                "DELETE FROM shares WHERE chat_id=? AND expense_id=?",
                (chat_id, entry_id),
            )
            self._exec(
                "DELETE FROM settlement_allocations WHERE chat_id=? AND expense_id=?",
                (chat_id, entry_id),
            )
            self._exec(
                "DELETE FROM expenses WHERE chat_id=? AND id=?",
                (chat_id, entry_id),
            )
            self._commit()
            return True

    def balances(self, chat_id: int) -> dict:
        """user_id -> USD cents. Positive: others owe him. Negative: he owes."""
        result: dict[int, int] = {m["user_id"]: 0 for m in self.list_members(chat_id)}
        with self._lock:
            rows = self._exec(
                "SELECT kind, payer, debtor, amount_base, id FROM expenses "
                "WHERE chat_id=?",
                (chat_id,),
            ).fetchall()
            for row in rows:
                if row["kind"] == "expense":
                    payer = int(row["payer"])
                    result[payer] = result.get(payer, 0) + int(row["amount_base"])
                elif row["kind"] == "settlement":
                    debtor = int(row["debtor"])
                    result[debtor] = result.get(debtor, 0) + int(row["amount_base"])
                    allocs = self._exec(
                        "SELECT creditor, cents FROM settlement_allocations "
                        "WHERE expense_id=?",
                        (row["id"],),
                    ).fetchall()
                    for a in allocs:
                        creditor = int(a["creditor"])
                        result[creditor] = result.get(creditor, 0) - int(a["cents"])
                elif row["kind"] == "debt":
                    # Manual debt hung on one specific person: creditor is
                    # owed (positive), debtor owes (negative).
                    creditor = int(row["payer"])
                    debtor = int(row["debtor"])
                    result[creditor] = result.get(creditor, 0) + int(row["amount_base"])
                    result[debtor] = result.get(debtor, 0) - int(row["amount_base"])
            shares = self._exec(
                "SELECT debtor, SUM(cents) AS total FROM shares WHERE chat_id=? "
                "GROUP BY debtor",
                (chat_id,),
            ).fetchall()
            for s in shares:
                debtor = int(s["debtor"])
                result[debtor] = result.get(debtor, 0) - int(s["total"])
        return result

    def total_expenses_base(self, chat_id: int) -> int:
        with self._lock:
            row = self._exec(
                "SELECT COALESCE(SUM(amount_base), 0) AS t FROM expenses "
                "WHERE chat_id=? AND kind='expense'",
                (chat_id,),
            ).fetchone()
            return int(row["t"])

    def history(self, chat_id: int, limit: int = 8, offset: int = 0):
        with self._lock:
            rows = self._exec(
                "SELECT * FROM expenses WHERE chat_id=? ORDER BY id DESC "
                "LIMIT ? OFFSET ?",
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
                "SELECT COUNT(*) AS c FROM expenses WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return int(row["c"])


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
