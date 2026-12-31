"""Money rounding shared by the engines."""

from decimal import ROUND_HALF_UP, Decimal


def cents(value: float) -> float:
    """Round to whole cents, halves up, as payroll rounds each deduction."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
