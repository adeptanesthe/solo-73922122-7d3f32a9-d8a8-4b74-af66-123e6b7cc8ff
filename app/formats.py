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


def fraction(numerator, denominator, places: int = 4) -> str:
    """Exact fraction as a decimal string, truncated (no floats).

    Used only for showing intermediate cash division; the stored and
    reconciled amount is always the rounded integer cents.
    """
    numerator = int(numerator)
    denominator = int(denominator)
    if denominator == 0:
        return "—"
    sign = "-" if numerator < 0 else ""
    numerator = abs(numerator)
    scaled = numerator * 10**places
    whole, remainder = divmod(scaled, denominator)
    if places == 0:
        return f"{sign}{whole:,}"
    digits = str(whole).rjust(places + 1, "0")
    text = f"{sign}{digits[:-places]}.{digits[-places:]}"
    if remainder:
        text += "…"
    return text
