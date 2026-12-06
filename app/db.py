"""SQLite access + schema. One short-lived connection per operation."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, keywords TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS finishes (id TEXT PRIMARY KEY, label TEXT NOT NULL, sort INTEGER NOT NULL);
-- A row exists only for a combination we can actually print. Absence == unsupported.
CREATE TABLE IF NOT EXISTS prices (
  product_id TEXT NOT NULL REFERENCES products(id),
  quantity   INTEGER NOT NULL,
  finish     TEXT NOT NULL REFERENCES finishes(id),
  price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
  PRIMARY KEY (product_id, quantity, finish)
);
CREATE TABLE IF NOT EXISTS delivery_options (
  id TEXT PRIMARY KEY, label TEXT NOT NULL, business_days INTEGER NOT NULL,
  price_cents INTEGER NOT NULL CHECK (price_cents >= 0), sort INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  mode TEXT NOT NULL,                       -- replay | live
  state TEXT NOT NULL DEFAULT 'draft',      -- draft | quoted | ordered
  draft TEXT,                               -- last VALID configuration (json)
  replay_cursor INTEGER NOT NULL DEFAULT 0,
  live_history TEXT NOT NULL DEFAULT '[]',  -- raw model messages (live mode only)
  created_at INTEGER NOT NULL
);
-- One ordered log per session: user msgs, assistant msgs and tool calls share the id space.
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  kind TEXT NOT NULL CHECK (kind IN ('user','assistant','tool_call')),
  payload TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS quotes (
  n INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT UNIQUE,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  product_id TEXT NOT NULL, quantity INTEGER NOT NULL, finish TEXT NOT NULL, delivery TEXT NOT NULL,
  subtotal_cents INTEGER NOT NULL, delivery_cents INTEGER NOT NULL, total_cents INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('active','superseded','expired','ordered')),
  status_reason TEXT,
  issued_after_event INTEGER NOT NULL,      -- confirmation must be a user msg with a larger id
  expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  n INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT UNIQUE,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  quote_id TEXT NOT NULL UNIQUE REFERENCES quotes(id),   -- backstop: one order per quote
  idempotency_key TEXT NOT NULL,
  confirmation_event_id INTEGER NOT NULL,
  total_cents INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'created',
  created_at INTEGER NOT NULL,
  UNIQUE (session_id, idempotency_key)
);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        conn.executescript(SCHEMA)
        conn.close()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)  # manual txns
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def tx(self):
        """BEGIN IMMEDIATE: takes the write lock up front, so check-then-insert is atomic."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))
