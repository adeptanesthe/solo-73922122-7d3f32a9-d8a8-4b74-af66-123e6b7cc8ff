"""SQLite plumbing for the reconciliation ledger."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import current_app, g

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_no              TEXT    NOT NULL UNIQUE,
    trade_date            TEXT    NOT NULL,
    side                  TEXT    NOT NULL CHECK (side IN ('BUY', 'SELL')),
    shares                INTEGER NOT NULL CHECK (shares > 0),
    price_cents           INTEGER NOT NULL CHECK (price_cents > 0),
    original_shares       INTEGER NOT NULL CHECK (original_shares > 0),
    original_price_cents  INTEGER NOT NULL CHECK (original_price_cents > 0),
    seq                   INTEGER NOT NULL UNIQUE,
    created_at            TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trades_date_seq ON trades (trade_date, seq);

CREATE TABLE IF NOT EXISTS closings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cutoff_date   TEXT    NOT NULL,
    note          TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL
);

-- A trading day is frozen exactly once: the first closing that included it wins.
CREATE TABLE IF NOT EXISTS closed_days (
    day              TEXT    PRIMARY KEY,
    closing_id       INTEGER NOT NULL REFERENCES closings(id),
    frozen_pnl_cents INTEGER NOT NULL,
    frozen_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS correction_batches (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    status                   TEXT    NOT NULL CHECK (status IN ('applied', 'rejected')),
    note                     TEXT    NOT NULL DEFAULT '',
    input_text               TEXT    NOT NULL DEFAULT '',
    created_at               TEXT    NOT NULL,
    first_oversell_trade_no  TEXT,
    first_oversell_date      TEXT,
    first_oversell_required  INTEGER,
    first_oversell_available INTEGER,
    reject_reason            TEXT,
    total_supplement_cents   INTEGER NOT NULL DEFAULT 0,
    closed_day_count         INTEGER NOT NULL DEFAULT 0,
    before_sales_json        TEXT    NOT NULL DEFAULT '[]',
    after_sales_json         TEXT    NOT NULL DEFAULT '[]',
    before_lots_json         TEXT    NOT NULL DEFAULT '[]',
    after_lots_json          TEXT    NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS correction_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         INTEGER NOT NULL REFERENCES correction_batches(id) ON DELETE CASCADE,
    trade_no         TEXT    NOT NULL,
    old_shares       INTEGER NOT NULL,
    old_price_cents  INTEGER NOT NULL,
    new_shares       INTEGER NOT NULL,
    new_price_cents  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_correction_items_batch ON correction_items (batch_id);

-- One row per day that was already closed when the batch was applied.
-- Zero-delta rows are deliberately kept: they show the full closed set at that time.
CREATE TABLE IF NOT EXISTS supplement_lines (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id          INTEGER NOT NULL REFERENCES correction_batches(id) ON DELETE CASCADE,
    day               TEXT    NOT NULL,
    before_pnl_cents  INTEGER NOT NULL,
    after_pnl_cents   INTEGER NOT NULL,
    delta_cents       INTEGER NOT NULL,
    UNIQUE (batch_id, day)
);

CREATE INDEX IF NOT EXISTS idx_supplement_lines_batch ON supplement_lines (batch_id);
CREATE INDEX IF NOT EXISTS idx_supplement_lines_day ON supplement_lines (day);

-- One row per reverse-split notice plus the broker receipt registered with it.
-- The receivable side is never stored: it is recomputed from current trades
-- every time, so a later correction before the effective date shows up.
CREATE TABLE IF NOT EXISTS split_notices (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    effective_date           TEXT    NOT NULL,
    ratio_old                INTEGER NOT NULL CHECK (ratio_old > 0),
    compensation_price_cents INTEGER NOT NULL CHECK (compensation_price_cents >= 0),
    receipt_shares           INTEGER NOT NULL CHECK (receipt_shares >= 0),
    receipt_cash_cents       INTEGER NOT NULL CHECK (receipt_cash_cents >= 0),
    note                     TEXT    NOT NULL DEFAULT '',
    created_at               TEXT    NOT NULL
);
"""


def _connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = _connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_app(app) -> None:
    app.teardown_appcontext(close_db)


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


@contextmanager
def immediate(db: sqlite3.Connection):
    """Explicit write transaction; the connection is in autocommit mode."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def get_meta(db: sqlite3.Connection, key: str, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
