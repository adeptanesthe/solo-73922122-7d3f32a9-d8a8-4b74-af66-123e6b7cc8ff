"""Display helpers. All monetary values stay integer cents until render."""

from __future__ import annotations


def money(cents) -> str:
    if cents is None:
        return "—"
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    amount = abs(cents)
    return f"{sign}¥{amount // 100:,}.{amount % 100:02d}"


def signed_money(cents) -> str:
    if cents is None:
        return "—"
    cents = int(cents)
    if cents > 0:
        return f"+{money(cents)}"
    return money(cents)


def qty(value) -> str:
    if value is None:
        return "—"
    return f"{int(value):,}"


def stamp(value) -> str:
    if not value:
        return "—"
    return str(value).replace("T", " ").replace("+00:00", " UTC")
