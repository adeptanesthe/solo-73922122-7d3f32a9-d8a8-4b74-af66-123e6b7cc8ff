"""Demo dataset: a single-symbol book that starts from a flat position."""

from __future__ import annotations

from . import ledger
from .db import get_meta, immediate, set_meta

DEMO_KEY = "demo_seed"

# date, trade_no, side, shares, price_cents  (original order matters on a day)
DEMO_ROWS = [
    ("2026-10-08", "T20261008001", "BUY", 1000, 1250),
    ("2026-10-08", "T20261008002", "BUY", 500, 1240),
    ("2026-10-09", "T20261009003", "SELL", 800, 1300),
    ("2026-10-12", "T20261012004", "BUY", 600, 1180),
    ("2026-10-12", "T20261012005", "SELL", 700, 1270),
    ("2026-10-15", "T20261015006", "SELL", 300, 1310),
]

DEMO_CSV = "\n".join(
    ["date,trade_no,side,shares,price_cents"]
    + [f"{d},{n},{s},{q},{p}" for d, n, s, q, p in DEMO_ROWS]
)

DEMO_CORRECTION = "T20261008001,850,\nT20261009003,800,1295"
DEMO_REJECTION = "T20261008001,100,"


def maybe_seed_demo(db) -> None:
    """Seed once, only into an empty book.  Never touches an existing ledger."""
    if get_meta(db, DEMO_KEY):
        return
    with immediate(db):
        if db.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]:
            set_meta(db, DEMO_KEY, "skipped")
            return
        parsed = ledger.parse_import(DEMO_CSV)
        ledger.insert_parsed_trades(db, parsed)
        set_meta(db, DEMO_KEY, "seeded")
