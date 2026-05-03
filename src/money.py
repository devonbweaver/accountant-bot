"""Money math helpers — integer cents only, never floats for amounts.

GST math:
  When you charge a CAD client $1,000 + 5% GST, the gross hitting your bank
  is $1,050. Of that, $50 is the CRA's, not yours.

  Given a GROSS amount and gst_rate r:
    pre_tax = gross / (1 + r)
    gst     = gross - pre_tax

  For expenses where you paid GST as an input tax credit, the same split
  applies — GST you paid can be reclaimed against GST you collected.

Currency:
  - Internally everything stored as CAD cents.
  - Foreign-currency entries store original amount_cents + currency + rate
    + amount_cad_cents (the snapshot at receipt date).
"""
from __future__ import annotations
from decimal import Decimal, ROUND_HALF_UP


def to_cents(amount: float | str | Decimal) -> int:
    """Convert dollar amount (string, float, or Decimal) to integer cents."""
    if isinstance(amount, str):
        amount = Decimal(amount.strip().lstrip("$").replace(",", ""))
    elif not isinstance(amount, Decimal):
        amount = Decimal(str(amount))
    cents = (amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


def fmt_cents(cents: int, currency: str = "CAD") -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(int(cents))
    return f"{sign}${cents // 100:,}.{cents % 100:02d} {currency}"


def split_gst(gross_cents: int, gst_rate: float) -> tuple[int, int]:
    """Given a gross (GST-inclusive) amount, return (pre_tax_cents, gst_cents).

    pre_tax = gross / (1 + r)
    gst     = gross - pre_tax

    Uses Decimal for precision; rounds to integer cents.
    """
    if gst_rate <= 0 or gross_cents == 0:
        return gross_cents, 0
    gross_d = Decimal(gross_cents)
    rate_d = Decimal(str(gst_rate))
    pre_tax_d = (gross_d / (Decimal("1") + rate_d)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    pre_tax = int(pre_tax_d)
    gst = gross_cents - pre_tax
    return pre_tax, gst


def apply_rate(foreign_cents: int, rate: float) -> int:
    """Convert foreign currency cents to CAD cents at the given rate."""
    if rate <= 0:
        return foreign_cents
    cad_d = (Decimal(foreign_cents) * Decimal(str(rate))).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(cad_d)


def pct_of(cents: int, pct: float) -> int:
    """Take pct% of a cent amount, integer-rounded."""
    if pct == 0 or cents == 0:
        return 0
    out_d = (Decimal(cents) * Decimal(str(pct)) / Decimal("100")).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(out_d)
