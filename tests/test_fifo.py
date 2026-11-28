"""Pure FIFO engine tests (no Flask, no SQLite)."""

import pytest

from app.fifo import Trade, replay


def t(no, date, side, shares, price, seq):
    return Trade(no, date, side, shares, price, seq)


def test_fifo_consumes_oldest_lot_first():
    result = replay(
        [
            t("B1", "2026-01-01", "BUY", 100, 1000, 1),
            t("B2", "2026-01-01", "BUY", 50, 1100, 2),
            t("S1", "2026-01-02", "SELL", 120, 1500, 3),
        ]
    )
    assert result.oversell is None
    sale = result.sales[0]
    assert sale.cost_cents == 100 * 1000 + 20 * 1100
    assert sale.pnl_cents == 120 * 1500 - sale.cost_cents
    assert result.open_lots == [
        {
            "trade_no": "B2",
            "trade_date": "2026-01-01",
            "seq": 2,
            "shares_left": 30,
            "price_cents": 1100,
        }
    ]


def test_same_day_order_follows_original_seq_not_trade_no():
    # Trade numbers deliberately sort opposite to insertion order.
    result = replay(
        [
            t("Z9", "2026-02-01", "BUY", 10, 500, 1),
            t("A1", "2026-02-01", "BUY", 10, 900, 2),
            t("M5", "2026-02-01", "SELL", 10, 1000, 3),
        ]
    )
    sale = result.sales[0]
    assert sale.lots_used == [
        {"buy_trade_no": "Z9", "buy_date": "2026-02-01", "shares": 10, "price_cents": 500}
    ]
    assert sale.pnl_cents == 10 * 1000 - 10 * 500


def test_dates_are_replayed_in_calendar_order():
    result = replay(
        [
            t("B1", "2026-03-02", "BUY", 10, 100, 1),
            t("B0", "2026-03-01", "BUY", 10, 900, 2),
            t("S1", "2026-03-03", "SELL", 10, 1000, 3),
        ]
    )
    assert result.sales[0].lots_used[0]["buy_trade_no"] == "B0"


def test_oversell_stops_replay_and_reports_first_offender():
    result = replay(
        [
            t("B1", "2026-01-01", "BUY", 10, 100, 1),
            t("S1", "2026-01-02", "SELL", 5, 200, 2),
            t("S2", "2026-01-03", "SELL", 8, 200, 3),  # only 5 left
            t("S3", "2026-01-04", "SELL", 100, 200, 4),
        ]
    )
    assert [s.trade_no for s in result.sales] == ["S1"]
    assert result.oversell.trade_no == "S2"
    assert result.oversell.required == 8
    assert result.oversell.available == 5
    # The offender itself produced no P&L.
    assert "2026-01-03" not in result.day_pnl


def test_exact_flat_position_is_not_oversell():
    result = replay(
        [
            t("B1", "2026-01-01", "BUY", 10, 100, 1),
            t("S1", "2026-01-02", "SELL", 10, 100, 2),
        ]
    )
    assert result.oversell is None
    assert result.open_lots == []
    assert result.sales[0].pnl_cents == 0


def test_sell_before_any_buy_is_oversell():
    result = replay([t("S1", "2026-01-01", "SELL", 1, 100, 1)])
    assert result.oversell.trade_no == "S1"
    assert result.oversell.available == 0
    assert result.sales == []


def test_empty_book():
    result = replay([])
    assert result.sales == []
    assert result.open_lots == []
    assert result.oversell is None
    assert result.total_pnl_cents == 0


def test_pnl_is_integer_cents():
    result = replay(
        [
            t("B1", "2026-01-01", "BUY", 3, 333, 1),
            t("S1", "2026-01-02", "SELL", 3, 334, 2),
        ]
    )
    assert isinstance(result.sales[0].pnl_cents, int)
    assert result.sales[0].pnl_cents == 3


@pytest.mark.parametrize("shares", [1, 7, 999999])
def test_arbitrary_quantity_splits(shares):
    result = replay(
        [
            t("B1", "2026-01-01", "BUY", shares * 2, 137, 1),
            t("S1", "2026-01-02", "SELL", shares, 200, 2),
        ]
    )
    assert result.sales[0].pnl_cents == shares * (200 - 137)
