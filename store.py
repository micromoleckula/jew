"""SQLite storage: banks (one per chat), members, expenses, settlements."""

from __future__ import annotations

import json
import sqlite3
import threading
import time

SCHEMA = """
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
"""


class BankFullError(Exception):
    pass


def _member(row):
    if row is None:
        return None
    keys = ("user_id", "username", "display_name", "currency", "link_payer", "joined_at")
    member = {k: row[k] for k in keys}
    member["chat_id"] = row["chat_id"]
    return member


class Store:
    def __init__(self, path: str, max_members: int = 5):
        self.max_members = max_members
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---- banks / panel -------------------------------------------------
    def ensure_bank(self, chat_id: int, title: str | None):
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO banks(chat_id, title, created_at) VALUES (?, ?, ?)",
                (chat_id, title, int(time.time())),
            )
            if title:
                self._conn.execute(
                    "UPDATE banks SET title=? WHERE chat_id=?", (title, chat_id)
                )
            self._conn.commit()

    def get_bank(self, chat_id: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM banks WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return dict(row) if row else None

    def set_panel_message_id(self, chat_id: int, message_id: int):
        with self._lock:
            self._conn.execute(
                "UPDATE banks SET panel_message_id=? WHERE chat_id=?",
                (message_id, chat_id),
            )
            self._conn.commit()

    # ---- members -------------------------------------------------------
    def list_members(self, chat_id: int):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM members WHERE chat_id=? ORDER BY joined_at, user_id",
                (chat_id,),
            ).fetchall()
            return [_member(r) for r in rows]

    def get_member(self, chat_id: int, user_id: int):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM members WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            ).fetchone()
            return _member(row)

    def join(self, chat_id: int, user_id: int, username, display_name):
        with self._lock:
            existing = self.get_member(chat_id, user_id)
            if existing:
                self._conn.execute(
                    "UPDATE members SET username=?, display_name=? "
                    "WHERE chat_id=? AND user_id=?",
                    (username, display_name, chat_id, user_id),
                )
                self._conn.commit()
                return self.get_member(chat_id, user_id), False
            count = len(self.list_members(chat_id))
            if count >= self.max_members:
                raise BankFullError(
                    "В банке уже %d человек. Кто-то должен выйти." % self.max_members
                )
            self._conn.execute(
                "INSERT INTO members(chat_id, user_id, username, display_name, "
                "currency, joined_at) VALUES (?, ?, ?, ?, 'USD', ?)",
                (chat_id, user_id, username, display_name, int(time.time())),
            )
            self._conn.commit()
            return self.get_member(chat_id, user_id), True

    def remove_member(self, chat_id: int, user_id: int):
        with self._lock:
            self._conn.execute(
                "DELETE FROM members WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            )
            self._conn.execute(
                "UPDATE members SET link_payer=NULL WHERE chat_id=? AND link_payer=?",
                (chat_id, user_id),
            )
            self._conn.commit()

    def set_currency(self, chat_id: int, user_id: int, code: str):
        with self._lock:
            self._conn.execute(
                "UPDATE members SET currency=? WHERE chat_id=? AND user_id=?",
                (code, chat_id, user_id),
            )
            self._conn.commit()

    def set_link(self, chat_id: int, member_id: int, payer_id):
        with self._lock:
            self._conn.execute(
                "UPDATE members SET link_payer=? WHERE chat_id=? AND user_id=?",
                (payer_id, chat_id, member_id),
            )
            self._conn.commit()

    # ---- rates cache ---------------------------------------------------
    def get_rates(self, max_age: int = 12 * 3600):
        with self._lock:
            row = self._conn.execute(
                "SELECT rates_json, fetched_at FROM rates_cache WHERE id=1"
            ).fetchone()
            if not row:
                return None
            if int(time.time()) - int(row["fetched_at"]) > max_age:
                return None
            return json.loads(row["rates_json"])

    def get_rates_any(self):
        with self._lock:
            row = self._conn.execute(
                "SELECT rates_json FROM rates_cache WHERE id=1"
            ).fetchone()
            return json.loads(row["rates_json"]) if row else None

    def set_rates(self, rates: dict):
        with self._lock:
            self._conn.execute(
                "INSERT INTO rates_cache(id, rates_json, fetched_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET rates_json=excluded.rates_json, "
                "fetched_at=excluded.fetched_at",
                (json.dumps(rates), int(time.time())),
            )
            self._conn.commit()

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
            cur = self._conn.execute(
                "INSERT INTO expenses(chat_id, kind, title, payer, added_by, "
                "amount_minor, currency, amount_base, created_at) "
                "VALUES (?, 'expense', ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, title, payer, added_by, amount_minor, currency,
                 amount_base, int(time.time())),
            )
            expense_id = cur.lastrowid
            self._conn.executemany(
                "INSERT INTO shares(expense_id, chat_id, debtor, cents) VALUES (?, ?, ?, ?)",
                [(expense_id, chat_id, d, c) for d, c in shares.items() if c],
            )
            self._conn.commit()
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
        remainders = []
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
            cur = self._conn.execute(
                "INSERT INTO expenses(chat_id, kind, title, payer, debtor, "
                "amount_minor, currency, amount_base, created_at) "
                "VALUES (?, 'settlement', ?, ?, ?, ?, 'USD', ?, ?)",
                (chat_id, "Закрытие долга", payer, debtor, amount_base,
                 amount_base, int(time.time())),
            )
            expense_id = cur.lastrowid
            self._conn.executemany(
                "INSERT INTO settlement_allocations(expense_id, chat_id, creditor, cents) "
                "VALUES (?, ?, ?, ?)",
                [(expense_id, chat_id, c, v) for c, v in allocations],
            )
            self._conn.commit()
            return expense_id

    def balances(self, chat_id: int) -> dict:
        """user_id -> USD cents. Positive: others owe him. Negative: he owes."""
        result: dict[int, int] = {m["user_id"]: 0 for m in self.list_members(chat_id)}
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, payer, debtor, amount_base, id FROM expenses "
                "WHERE chat_id=?",
                (chat_id,),
            ).fetchall()
            for row in rows:
                if row["kind"] == "expense":
                    result[row["payer"]] = result.get(row["payer"], 0) + row["amount_base"]
                elif row["kind"] == "settlement":
                    debtor = row["debtor"]
                    result[debtor] = result.get(debtor, 0) + row["amount_base"]
                    allocs = self._conn.execute(
                        "SELECT creditor, cents FROM settlement_allocations "
                        "WHERE expense_id=?",
                        (row["id"],),
                    ).fetchall()
                    for a in allocs:
                        result[a["creditor"]] = result.get(a["creditor"], 0) - a["cents"]
            shares = self._conn.execute(
                "SELECT debtor, SUM(cents) AS total FROM shares WHERE chat_id=? "
                "GROUP BY debtor",
                (chat_id,),
            ).fetchall()
            for s in shares:
                result[s["debtor"]] = result.get(s["debtor"], 0) - int(s["total"])
        return result

    def total_expenses_base(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(amount_base), 0) AS t FROM expenses "
                "WHERE chat_id=? AND kind='expense'",
                (chat_id,),
            ).fetchone()
            return int(row["t"])

    def history(self, chat_id: int, limit: int = 8, offset: int = 0):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM expenses WHERE chat_id=? ORDER BY id DESC "
                "LIMIT ? OFFSET ?",
                (chat_id, limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]

    def history_count(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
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
