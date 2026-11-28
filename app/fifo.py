"""FIFO replay engine.

Everything here works on plain Python objects so it can be unit tested without
Flask or SQLite.  Money is always handled as integer cents; shares are integer
units.  No floats are used anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Trade:
    trade_no: str
    trade_date: str
    side: str  # 'BUY' | 'SELL'
    shares: int
    price_cents: int
    seq: int


@dataclass
class SaleResult:
    trade_no: str
    trade_date: str
    seq: int
    shares: int
    price_cents: int
    cost_cents: int
    pnl_cents: int
    lots_used: list[dict] = field(default_factory=list)


@dataclass
class Oversell:
    trade_no: str
    trade_date: str
    seq: int
    required: int
    available: int


@dataclass
class Replay:
    sales: list[SaleResult] = field(default_factory=list)
    open_lots: list[dict] = field(default_factory=list)
    oversell: Oversell | None = None
    day_pnl: dict[str, int] = field(default_factory=dict)

    @property
    def total_pnl_cents(self) -> int:
        return sum(self.day_pnl.values())

    def pnl_through(self, cutoff_date: str) -> int:
        return sum(v for day, v in self.day_pnl.items() if day <= cutoff_date)


def replay(trades: list[Trade]) -> Replay:
    """Replay trades in date order (ties by original insertion seq).

    FIFO: a SELL consumes the oldest surviving BUY lot.  If it needs more
    shares than are on hand, the replay stops at that sale and records the
    first oversell; no P&L is produced for it or any later trade.
    """
    ordered = sorted(trades, key=lambda t: (t.trade_date, t.seq))
    lots: list[dict] = []  # [{trade_no, trade_date, seq, shares_left, price_cents}]
    result = Replay()

    for t in ordered:
        if t.side == "BUY":
            lots.append(
                {
                    "trade_no": t.trade_no,
                    "trade_date": t.trade_date,
                    "seq": t.seq,
                    "shares_left": t.shares,
                    "price_cents": t.price_cents,
                }
            )
            continue

        available = sum(lot["shares_left"] for lot in lots)
        if t.shares > available:
            result.oversell = Oversell(
                trade_no=t.trade_no,
                trade_date=t.trade_date,
                seq=t.seq,
                required=t.shares,
                available=available,
            )
            result.open_lots = [dict(lot) for lot in lots if lot["shares_left"] > 0]
            return result

        need = t.shares
        cost = 0
        used: list[dict] = []
        while need > 0:
            lot = lots[0]
            take = min(need, lot["shares_left"])
            cost += take * lot["price_cents"]
            used.append(
                {
                    "buy_trade_no": lot["trade_no"],
                    "buy_date": lot["trade_date"],
                    "shares": take,
                    "price_cents": lot["price_cents"],
                }
            )
            lot["shares_left"] -= take
            need -= take
            if lot["shares_left"] == 0:
                lots.pop(0)

        proceeds = t.shares * t.price_cents
        pnl = proceeds - cost
        result.sales.append(
            SaleResult(
                trade_no=t.trade_no,
                trade_date=t.trade_date,
                seq=t.seq,
                shares=t.shares,
                price_cents=t.price_cents,
                cost_cents=cost,
                pnl_cents=pnl,
                lots_used=used,
            )
        )
        result.day_pnl[t.trade_date] = result.day_pnl.get(t.trade_date, 0) + pnl

    result.open_lots = [dict(lot) for lot in lots if lot["shares_left"] > 0]
    return result
