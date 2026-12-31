"""Annual tax estimate: what the federal (1040) and CA (540) returns will
charge for a year of W-2 income, against what was withheld.

``estimate_returns`` gives the headline numbers plus the breakdowns a
report needs: income and withholding by source, and tax by bracket.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

from python_taxes.federal import medicare
from python_taxes.federal.income import annual as federal
from python_taxes.state.ca.income import annual as california

logger = logging.getLogger(__name__)

# Config filing status -> python-taxes annual filing status
FILING_STATUS = {
    "single": "single",
    "married_filing_jointly": "married",
    "head_of_household": "hoh",
}

@dataclass
class ReturnInputs:
    """A year's W-2 totals; the dicts break each one down by income source."""

    wages: Dict[str, float]             # box 1 (federal) == box 16 (CA)
    federal_withheld: Dict[str, float]  # box 2
    state_withheld: Dict[str, float]    # box 17
    medicare_wages: float               # box 5
    vpdi: float                         # CA VPDI, deductible as a state income tax
    social_security: float = 0.0        # box 4
    medicare_withheld: float = 0.0      # box 6, including Additional Medicare
    gross_pay: float = 0.0              # all pay before pre-tax 401(k) and health deductions


def _cents(value: float) -> Decimal:
    return Decimal(str(round(max(value, 0.0), 2)))


def _tables_year(probe: Callable[[int], Any], tax_year: int, label: str) -> int:
    """``tax_year`` if python-taxes has it, else the most recent earlier year."""
    for year in range(tax_year, tax_year - 4, -1):
        try:
            probe(year)
        except ValueError:
            continue
        if year != tax_year:
            logger.warning(
                f"python-taxes has no {label} {tax_year} annual tax data; estimating with {year}"
            )
        return year
    raise ValueError(f"python-taxes has no {label} annual tax data for {tax_year} or the 3 years before")


def _bracket_breakdown(brackets, taxable: float) -> List[Dict[str, float]]:
    """Income and tax in each bracket the taxable income reaches."""
    rows = []
    for i, bracket in enumerate(brackets):
        lower = float(bracket.over)
        upper = float(brackets[i + 1].over) if i + 1 < len(brackets) else float("inf")
        income = min(taxable, upper) - lower
        if income <= 0:
            break
        rate = float(bracket.rate)
        rows.append({"rate": rate, "lower": lower, "upper": upper, "income": income, "tax": income * rate})
    return rows


def _top_rate(brackets, taxable: float) -> float:
    return next((float(b.rate) for b in reversed(brackets) if taxable > float(b.over)), 0.0)


def _taxable_state_refund(prior: Optional[Dict[str, Any]]) -> float:
    """Last year's CA refund that is federal income this year (tax benefit rule).

    Only a year that itemized can make it taxable, and only up to what
    itemizing beat the standard deduction by. SALT paid above the cap
    absorbs the refund first.
    """
    if not prior or prior["fed_deduction_type"] != "itemized":
        return 0.0
    refund = max(0.0, prior["ca_refund_or_owed"])
    over_cap = max(0.0, prior["fed_salt_paid"] - prior["fed_deduction"])
    benefit = prior["fed_deduction"] - prior["fed_standard_deduction"]
    return round(max(0.0, min(refund - over_cap, benefit)), 2)


def estimate_returns(inputs: ReturnInputs, filing_status: str, tax_year: int,
                     prior: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Estimate both returns for a year of W-2 income.

    ``filing_status`` is a python-taxes status ('single', 'married', 'hoh').
    ``prior`` is the previous year's estimate, which decides whether its CA
    refund is federal income this year. The ``*_refund_or_owed`` values are
    positive for a refund and negative for a balance due.
    """
    fed_year = _tables_year(lambda y: federal.standard_deduction(filing_status, y), tax_year, "federal")
    ca_year = _tables_year(lambda y: california.standard_deduction(filing_status, y), tax_year, "CA")
    wages = sum(inputs.wages.values())
    fed_withheld = sum(inputs.federal_withheld.values())
    ca_withheld = sum(inputs.state_withheld.values())

    # Federal: AGI includes last year's CA refund when that year itemized
    state_refund = _taxable_state_refund(prior)
    agi = wages + state_refund

    # Deduction: the larger of the standard deduction and SALT (CA tax + VPDI, capped)
    standard = float(federal.standard_deduction(filing_status, fed_year))
    salt_paid = ca_withheld + inputs.vpdi
    salt_cap = float(federal.salt_cap(_cents(agi), fed_year))
    salt = min(salt_paid, salt_cap)
    itemize = salt > standard
    fed_deduction = salt if itemize else standard
    fed_taxable = max(0.0, agi - fed_deduction)
    fed_brackets = federal.brackets[fed_year][filing_status]
    fed_income_tax = float(federal.income_tax(_cents(fed_taxable), filing_status, fed_year))

    # Form 8959: owed past the filing-status threshold; employers withhold past $200k
    rate = float(medicare.ADDITIONAL_PERCENT)
    owed_over = float(medicare.status_threshold[filing_status])
    withheld_over = float(medicare.DEFAULT_THRESHOLD)
    additional_medicare = round(max(0.0, inputs.medicare_wages - owed_over) * rate, 2)
    additional_withheld = round(max(0.0, inputs.medicare_wages - withheld_over) * rate, 2)
    fed_total = fed_income_tax + additional_medicare
    fed_payments = fed_withheld + additional_withheld
    fed_result = fed_payments - fed_total

    # CA: subtracts the state refund back out; the exemption credit phases out on federal AGI
    ca_agi = agi - state_refund
    ca_deduction = float(california.standard_deduction(filing_status, ca_year))
    ca_taxable = max(0.0, ca_agi - ca_deduction)
    ca_brackets = california.brackets[ca_year][filing_status]
    ca_tax = float(california.income_tax(_cents(ca_taxable), filing_status, ca_year))
    ca_credit = float(california.exemption_credit(_cents(agi), filing_status, ca_year))
    ca_bhst = float(california.behavioral_health_tax(_cents(ca_taxable)))
    ca_total = max(0.0, ca_tax - ca_credit) + ca_bhst
    ca_result = ca_withheld - ca_total

    deduction_type = "itemized" if itemize else "standard"

    # Payroll taxes: withheld exactly with one employer (Social Security stops at the wage base)
    medicare_base = inputs.medicare_withheld - additional_withheld
    all_taxes = fed_total + ca_total + inputs.social_security + medicare_base + inputs.vpdi
    all_withheld = (fed_withheld + ca_withheld + inputs.social_security
                    + inputs.medicare_withheld + inputs.vpdi)

    return {
        "tax_year": tax_year,
        "gross_pay": inputs.gross_pay,
        "social_security": inputs.social_security,
        "medicare": medicare_base,
        "all_taxes": all_taxes,
        "all_taxes_rate": all_taxes / inputs.gross_pay if inputs.gross_pay else 0.0,
        "all_withheld": all_withheld,
        "wages": wages,
        "wages_by_source": dict(inputs.wages),
        "federal_withheld_by_source": dict(inputs.federal_withheld),
        "state_withheld_by_source": dict(inputs.state_withheld),
        "medicare_wages": inputs.medicare_wages,
        "vpdi": inputs.vpdi,
        "fed_taxable_state_refund": state_refund,
        "fed_agi": agi,
        "fed_standard_deduction": standard,
        "fed_salt_paid": salt_paid,
        "fed_salt_cap": salt_cap,
        "fed_deduction_type": deduction_type,
        "fed_deduction": fed_deduction,
        "fed_taxable_income": fed_taxable,
        "fed_brackets": _bracket_breakdown(fed_brackets, fed_taxable),
        "fed_top_rate": _top_rate(fed_brackets, fed_taxable),
        "fed_income_tax": fed_income_tax,
        "fed_additional_medicare": additional_medicare,
        "fed_additional_medicare_withheld": additional_withheld,
        "fed_total_tax": fed_total,
        "fed_withheld": fed_withheld,
        "fed_payments": fed_payments,
        "fed_refund_or_owed": fed_result,
        "fed_tables_year": fed_year,
        "ca_agi": ca_agi,
        "ca_deduction": ca_deduction,
        "ca_taxable_income": ca_taxable,
        "ca_brackets": _bracket_breakdown(ca_brackets, ca_taxable),
        "ca_top_rate": _top_rate(ca_brackets, ca_taxable),
        "ca_tax_before_credits": ca_tax,
        "ca_exemption_credit": ca_credit,
        "ca_behavioral_health_tax": ca_bhst,
        "ca_total_tax": ca_total,
        "ca_withheld": ca_withheld,
        "ca_refund_or_owed": ca_result,
        "ca_tables_year": ca_year,
    }
