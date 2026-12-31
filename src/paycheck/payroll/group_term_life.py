"""Imputed income from employer-paid group-term life insurance (IRC section 79).

Coverage over $50,000 is taxable at the IRS Table I cost (Publication 15-B),
priced per $1,000 of coverage per month by the employee's age on the last day
of the tax year. Payroll adds that cost to each paycheck's earnings as
"Group Term Life" and deducts it again, so it is taxed but never paid in cash.
"""

from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

EXCLUDED_COVERAGE = Decimal("50000")

# Coverage rounds up to the next $1,000
COVERAGE_ROUNDING = Decimal("1000")

# Publication 15-B, Table I: monthly cost per $1,000 of coverage, as
# (lowest age in the band, cost)
TABLE_I = (
    (0, Decimal("0.05")),
    (25, Decimal("0.06")),
    (30, Decimal("0.08")),
    (35, Decimal("0.09")),
    (40, Decimal("0.10")),
    (45, Decimal("0.15")),
    (50, Decimal("0.23")),
    (55, Decimal("0.43")),
    (60, Decimal("0.66")),
    (65, Decimal("1.27")),
    (70, Decimal("2.06")),
)


def monthly_cost_per_1000(age: int) -> Decimal:
    """Table I cost for an employee whose age on Dec 31 is ``age``."""
    return next(cost for lowest, cost in reversed(TABLE_I) if age >= lowest)


def imputed_income_per_period(salary_annual: float, coverage_multiple: float,
                              age: int, periods_per_year: int) -> float:
    """Taxable cost of a paycheck's group-term life coverage, in cents.

    Args:
        salary_annual: Base salary the coverage is a multiple of
        coverage_multiple: Coverage as a multiple of salary
        age: Employee's age on Dec 31 of the tax year
        periods_per_year: Paychecks per year

    Returns:
        Imputed income for one paycheck
    """
    coverage = Decimal(str(salary_annual)) * Decimal(str(coverage_multiple))
    coverage = (coverage / COVERAGE_ROUNDING).to_integral_value(ROUND_CEILING) * COVERAGE_ROUNDING
    taxable_thousands = max(Decimal(0), coverage - EXCLUDED_COVERAGE) / 1000
    per_period = taxable_thousands * monthly_cost_per_1000(age) * 12 / periods_per_year
    return float(per_period.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
