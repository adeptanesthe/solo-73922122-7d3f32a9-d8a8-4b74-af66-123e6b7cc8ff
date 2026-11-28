"""Reverse-split (并股) reconciliation math.

Pure functions only: no Flask, no SQLite, integer shares and integer cents.
A split notice says "``ratio_old`` old shares become 1 new share"; the
position is taken from the existing FIFO replay of every trade dated
*strictly before* the effective date.

Whole new shares are ``old_shares // ratio_old``.  The old-share remainder
does not make a whole new share; its fractional new-share entitlement is
paid in cash at ``compensation_price_cents`` per new share::

    cash = round_half_up(remainder_old * price_per_new_share / ratio_old)

Because the remainder is carved out of the newest surviving lots first, each
carved piece has a known FIFO cost; the rest of the cost belongs to the
whole-share position.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import fifo


def round_half_up(numerator: int, denominator: int) -> int:
    """Round a non-negative fraction to the nearest integer, halves upward."""
    if denominator <= 0:
        raise ValueError("分母必须为正整数")
    if numerator < 0:
        raise ValueError("分子不能为负数")
    return (2 * numerator + denominator) // (2 * denominator)


@dataclass(frozen=True)
class CarvedShare:
    """Old shares taken from one buy lot to make up the fractional remainder."""

    trade_no: str
    trade_date: str
    shares: int
    price_cents: int

    @property
    def cost_cents(self) -> int:
        return self.shares * self.price_cents


@dataclass(frozen=True)
class SplitProjection:
    effective_date: str
    ratio_old: int
    compensation_price_cents: int
    old_shares: int = 0
    whole_new_shares: int = 0
    remainder_old_shares: int = 0
    expected_cash_cents: int = 0
    lots: list[dict] = field(default_factory=list)
    carved: list[CarvedShare] = field(default_factory=list)
    oversell: fifo.Oversell | None = None

    @property
    def total_old_cost_cents(self) -> int:
        return sum(lot["shares_left"] * lot["price_cents"] for lot in self.lots)

    @property
    def carved_cost_cents(self) -> int:
        return sum(c.cost_cents for c in self.carved)

    @property
    def whole_cost_cents(self) -> int:
        """Cost of the old shares that turn into whole new shares."""
        return self.total_old_cost_cents - self.carved_cost_cents

    @property
    def expected_cash_numerator(self) -> int:
        """Unrounded cash numerator, useful for showing the calculation."""
        return self.remainder_old_shares * self.compensation_price_cents


def project(
    trades: list[fifo.Trade],
    effective_date: str,
    ratio_old: int,
    compensation_price_cents: int,
) -> SplitProjection:
    """Reconcile the pre-effective-day position against a split notice."""
    prior = [t for t in trades if t.trade_date < effective_date]
    replayed = fifo.replay(prior)
    lots = [dict(lot) for lot in replayed.open_lots]

    if replayed.oversell:
        # Imports and corrections reject oversells, so this should be
        # unreachable; keep the flag so the page can explain instead of
        # presenting a wrong expected figure.
        return SplitProjection(
            effective_date=effective_date,
            ratio_old=ratio_old,
            compensation_price_cents=compensation_price_cents,
            lots=lots,
            oversell=replayed.oversell,
        )

    old_shares = sum(lot["shares_left"] for lot in lots)
    whole_new_shares = old_shares // ratio_old
    remainder_old_shares = old_shares - whole_new_shares * ratio_old
    expected_cash_cents = round_half_up(
        remainder_old_shares * compensation_price_cents, ratio_old
    )

    # Carve the remainder out of the newest surviving lots first (LIFO walk
    # over the FIFO queue), so the cost leaving the book is explicit.
    carved: list[CarvedShare] = []
    need = remainder_old_shares
    for lot in reversed(lots):
        if need <= 0:
            break
        take = min(need, lot["shares_left"])
        carved.append(
            CarvedShare(
                trade_no=lot["trade_no"],
                trade_date=lot["trade_date"],
                shares=take,
                price_cents=lot["price_cents"],
            )
        )
        need -= take

    return SplitProjection(
        effective_date=effective_date,
        ratio_old=ratio_old,
        compensation_price_cents=compensation_price_cents,
        old_shares=old_shares,
        whole_new_shares=whole_new_shares,
        remainder_old_shares=remainder_old_shares,
        expected_cash_cents=expected_cash_cents,
        lots=lots,
        carved=carved,
    )
