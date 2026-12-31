"""Per-year tax report: what the federal and CA returns will charge, against
what was withheld, and the steps that get there."""

from typing import Any, Dict, List

# The one source withheld on a graduated scale; every other source is withheld at flat rates
PAYCHECKS = "Paychecks"


def _usd(amount: float) -> str:
    return f"-${-amount:,.2f}" if amount < 0 else f"${amount:,.2f}"


def _pct(rate: float) -> str:
    return f"{rate * 100:.4g}%"


def _result(amount: float) -> str:
    if amount >= 0.005:
        return f"you get back {_usd(amount)}"
    if amount <= -0.005:
        return f"you owe {_usd(-amount)}"
    return "you're even"


def _share(part: float, whole: float) -> str:
    return f" ({part / whole:.1%})" if whole else ""


def _bracket_table(brackets: List[Dict[str, float]], tax: float, label: str) -> List[str]:
    lines = ["| Rate | Income taxed at this rate | Tax |", "|---|---:|---:|"]
    for b in brackets:
        lines.append(f"| {_pct(b['rate'])} | {_usd(b['income'])} (over {_usd(b['lower'])}) | {_usd(b['tax'])} |")
    lines.append(f"| | **{label}** | **{_usd(tax)}** |")
    if abs(sum(b["tax"] for b in brackets) - tax) >= 0.5:
        lines += ["", "The return rounds to whole dollars and uses the published tax table under "
                      "$100,000, so the total differs slightly from the sum of the brackets."]
    return lines


def _flat_rate_gap(est: Dict[str, Any], withheld_key: str, top_rate: float) -> List[str]:
    """How flat-rate withholding on non-paycheck pay compares with the top bracket."""
    notes = []
    for source, wages in est["wages_by_source"].items():
        withheld = est[withheld_key].get(source, 0.0)
        if source == PAYCHECKS or wages <= 0:
            continue
        rate = withheld / wages
        gap = (top_rate - rate) * wages
        if abs(gap) < 1:
            continue
        direction = "short" if gap > 0 else "over"
        notes.append(f"{source} ({_usd(wages)}) were withheld at {rate:.2%} against your "
                     f"{_pct(top_rate)} top bracket: about {_usd(abs(gap))} {direction}.")
    return notes


def _income_section(est: Dict[str, Any]) -> List[str]:
    lines = ["## Income and withholding", "",
             "| Source | W-2 wages | Federal withheld | CA withheld |", "|---|---:|---:|---:|"]
    for source, wages in est["wages_by_source"].items():
        fed = est["federal_withheld_by_source"].get(source, 0.0)
        ca = est["state_withheld_by_source"].get(source, 0.0)
        lines.append(f"| {source} | {_usd(wages)} | {_usd(fed)}{_share(fed, wages)} "
                     f"| {_usd(ca)}{_share(ca, wages)} |")
    lines.append(f"| **Total** | **{_usd(est['wages'])}** | **{_usd(est['fed_withheld'])}** "
                 f"| **{_usd(est['ca_withheld'])}** |")
    lines += ["", "W-2 wages are pay after pre-tax 401(k) and health deductions. Percentages are "
                  "the share of each source's wages that was withheld.", ""]
    return lines


def _federal_section(est: Dict[str, Any]) -> List[str]:
    agi, deduction, taxable = est["fed_agi"], est["fed_deduction"], est["fed_taxable_income"]
    standard, salt_paid, cap = est["fed_standard_deduction"], est["fed_salt_paid"], est["fed_salt_cap"]
    capped = f", capped at {_usd(cap)}" if salt_paid > cap else ""
    salt_detail = (f"CA income tax withheld {_usd(est['ca_withheld'])} plus VPDI {_usd(est['vpdi'])} "
                   f"= {_usd(salt_paid)}{capped}")

    lines = ["## Federal (Form 1040)", ""]
    refund = est["fed_taxable_state_refund"]
    if refund:
        lines.append(f"**1. Income: {_usd(agi)}.** W-2 wages {_usd(est['wages'])} plus {_usd(refund)} of "
                     f"last year's CA refund. That refund is taxable because last year's return "
                     f"itemized, which deducted the CA tax it refunds.")
    else:
        lines.append(f"**1. Income: {_usd(agi)}**, your W-2 wages.")
    lines.append("")
    if est["fed_deduction_type"] == "itemized":
        lines.append(f"**2. Deduction: itemized, {_usd(deduction)}.** State and local tax you paid "
                     f"({salt_detail}) is more than the {_usd(standard)} standard deduction.")
    else:
        lines.append(f"**2. Deduction: the standard deduction, {_usd(deduction)}.** It is more than "
                     f"itemizing the state and local tax you paid ({salt_detail}).")
    lines += ["", f"**3. Taxable income: {_usd(taxable)}** ({_usd(agi)} − {_usd(deduction)}).", "",
              f"**4. Income tax: {_usd(est['fed_income_tax'])}.**", ""]
    lines += _bracket_table(est["fed_brackets"], est["fed_income_tax"], "Income tax")
    lines.append("")

    step = 5
    paid = f"{_usd(est['fed_withheld'])} withheld"
    if est["fed_additional_medicare"] or est["fed_additional_medicare_withheld"]:
        lines.append(f"**{step}. Additional Medicare Tax: {_usd(est['fed_additional_medicare'])}.** 0.9% of "
                     f"Medicare wages ({_usd(est['medicare_wages'])}) over the threshold. Your employer "
                     f"withheld {_usd(est['fed_additional_medicare_withheld'])} for it, which counts as "
                     f"a payment.")
        lines.append("")
        paid += f" + {_usd(est['fed_additional_medicare_withheld'])} Additional Medicare withheld"
        step += 1
    lines.append(f"**{step}. Result: {_result(est['fed_refund_or_owed'])}.** Total tax "
                 f"{_usd(est['fed_total_tax'])} against {_usd(est['fed_payments'])} paid ({paid}).")
    lines += ["", f"Top bracket {_pct(est['fed_top_rate'])}; total tax is "
                  f"{est['fed_total_tax'] / agi:.1%} of income." if agi else "", ""]
    return lines


def _ca_section(est: Dict[str, Any]) -> List[str]:
    lines = ["## California (Form 540)", ""]
    note = (" CA doesn't tax its own refund, so last year's refund is left out."
            if est["fed_taxable_state_refund"] else "")
    lines += [f"**1. Income: {_usd(est['ca_agi'])}**, your W-2 wages.{note}", "",
              f"**2. Deduction: the standard deduction, {_usd(est['ca_deduction'])}.** CA doesn't let you deduct "
              f"state income tax, so with W-2 income alone there's nothing to itemize.", "",
              f"**3. Taxable income: {_usd(est['ca_taxable_income'])}.**", "",
              f"**4. Tax: {_usd(est['ca_tax_before_credits'])}.**", ""]
    lines += _bracket_table(est["ca_brackets"], est["ca_tax_before_credits"], "Tax")
    lines.append("")
    credit = est["ca_exemption_credit"]
    lines.append(f"**5. Exemption credit: −{_usd(credit)}.** The personal exemption credit, "
                 f"which phases out at high income.")
    lines.append("")
    step = 6
    if est["ca_behavioral_health_tax"]:
        lines += [f"**{step}. Behavioral Health Services Tax: {_usd(est['ca_behavioral_health_tax'])}** "
                  f"(1% of taxable income over $1,000,000).", ""]
        step += 1
    lines += [f"**{step}. Result: {_result(est['ca_refund_or_owed'])}.** Total tax "
              f"{_usd(est['ca_total_tax'])} against {_usd(est['ca_withheld'])} withheld.", "",
              f"Top bracket {_pct(est['ca_top_rate'])}; total tax is "
              f"{est['ca_total_tax'] / est['ca_agi']:.1%} of income." if est["ca_agi"] else "",
              "",
              f"VPDI ({_usd(est['vpdi'])}) is disability insurance, not income tax, so it isn't "
              f"part of the return.", ""]
    return lines


def _all_taxes_section(est: Dict[str, Any]) -> List[str]:
    gross = est["gross_pay"]
    taxes = [
        ("Federal income tax", est["fed_income_tax"]),
        ("Additional Medicare Tax", est["fed_additional_medicare"]),
        ("CA income tax", est["ca_total_tax"]),
        ("Social Security", est["social_security"]),
        ("Medicare", est["medicare"]),
        ("CA VPDI (disability insurance)", est["vpdi"]),
    ]
    lines = ["## All taxes", "", "| Tax | Amount | % of gross pay |", "|---|---:|---:|"]
    for name, amount in taxes:
        if amount:
            lines.append(f"| {name} | {_usd(amount)} | {amount / gross:.1%} |" if gross
                         else f"| {name} | {_usd(amount)} | |")
    lines.append(f"| **Total** | **{_usd(est['all_taxes'])}** | **{est['all_taxes_rate']:.1%}** |")
    refunds = est["fed_refund_or_owed"] + est["ca_refund_or_owed"]
    lines += ["", f"Gross pay ({_usd(gross)}) is everything you were paid, before pre-tax 401(k). "
                  f"This is what you pay after filing: {_usd(est['all_withheld'])} was withheld during "
                  f"the year, and filing {'returns' if refunds >= 0 else 'adds'} "
                  f"{_usd(abs(refunds))}.", ""]
    return lines


def _why_section(est: Dict[str, Any]) -> List[str]:
    lines = ["## Why", ""]
    notes = []
    fed_gap = _flat_rate_gap(est, "federal_withheld_by_source", est["fed_top_rate"])
    ca_gap = _flat_rate_gap(est, "state_withheld_by_source", est["ca_top_rate"])
    if fed_gap or ca_gap:
        notes.append("Pay outside your regular paychecks is withheld at flat rates, whatever your "
                     "bracket. Paychecks are withheld on a graduated scale, so they come out close.")
        notes += [f"Federal: {n}" for n in fed_gap] + [f"California: {n}" for n in ca_gap]
    benefit = est["fed_deduction"] - est["fed_standard_deduction"]
    if est["fed_deduction_type"] == "itemized" and est["ca_refund_or_owed"] > 0:
        notes.append(f"Itemizing deducts {_usd(benefit)} more than the standard deduction, but that "
                     f"edge comes from CA over-withholding: up to "
                     f"{_usd(min(benefit, est['ca_refund_or_owed']))} of the CA refund becomes "
                     f"taxable on next year's federal return, so it mostly moves tax a year later.")
    if not notes:
        return []
    lines += [f"- {n}" for n in notes]
    return lines + [""]


def render_tax_report(year: int, est: Dict[str, Any]) -> str:
    """The year's estimated federal and CA returns as a Markdown report."""
    lines = [f"# {year} tax estimate", "",
             f"- **Federal: {_result(est['fed_refund_or_owed'])}**",
             f"- **California: {_result(est['ca_refund_or_owed'])}**",
             f"- Together: {_result(est['fed_refund_or_owed'] + est['ca_refund_or_owed'])}",
             f"- All taxes: {_usd(est['all_taxes'])}, {est['all_taxes_rate']:.1%} of your "
             f"{_usd(est['gross_pay'])} gross pay", ""]
    note = ("Covers W-2 income only: paychecks, bonuses, relocation and RSU vests. Interest, "
            "dividends and share sales aren't included.")
    stale = [f"{label} {est[key]} tables" for label, key in
             (("federal", "fed_tables_year"), ("CA", "ca_tables_year")) if est[key] != year]
    if stale:
        note += f" {year} figures aren't published yet, so this uses the " + " and ".join(stale) + "."
    lines += [note, ""]
    lines += (_income_section(est) + _federal_section(est) + _ca_section(est)
              + _all_taxes_section(est) + _why_section(est))
    return "\n".join(lines).rstrip() + "\n"


def tax_report_rows(est: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The year's estimate as rows: one step each, federal and CA side by side.

    The first row is the answer. Amounts are dollars; a blank means the step
    doesn't apply to that return.
    """
    def row(item, federal, california, note=""):
        return {"item": item, "federal": federal, "california": california, "note": note}

    wages = est["wages"]
    fed_type = est["fed_deduction_type"]
    deduction_note = (f"federal {fed_type}: SALT {_usd(min(est['fed_salt_paid'], est['fed_salt_cap']))} "
                      f"vs {_usd(est['fed_standard_deduction'])} standard; CA standard")
    rows = [
        row("Refund (+) or amount owed (-)", est["fed_refund_or_owed"], est["ca_refund_or_owed"],
            "positive: refund; negative: you owe"),
        *[row(f"Wages: {source}", amount, amount) for source, amount in est["wages_by_source"].items()],
        row("Wages (W-2)", wages, wages, "after pre-tax 401(k) and health deductions"),
        row("Taxable prior-year CA refund", est["fed_taxable_state_refund"], None,
            "federal only, after a year that itemized"),
        row("Adjusted gross income", est["fed_agi"], est["ca_agi"]),
        row("Deduction", est["fed_deduction"], est["ca_deduction"], deduction_note),
        row("Taxable income", est["fed_taxable_income"], est["ca_taxable_income"]),
        row("Income tax", est["fed_income_tax"], est["ca_tax_before_credits"],
            f"top bracket {_pct(est['fed_top_rate'])} federal, {_pct(est['ca_top_rate'])} CA"),
        row("Credits", 0.0, -est["ca_exemption_credit"], "CA personal exemption credit"),
        row("Other taxes", est["fed_additional_medicare"], est["ca_behavioral_health_tax"],
            "federal: Additional Medicare Tax; CA: Behavioral Health Services Tax"),
        row("Total income tax", est["fed_total_tax"], est["ca_total_tax"]),
    ]
    for source, amount in est["wages_by_source"].items():
        fed = est["federal_withheld_by_source"].get(source, 0.0)
        ca = est["state_withheld_by_source"].get(source, 0.0)
        rows.append(row(f"Withheld: {source}", fed, ca,
                        f"{fed / amount:.2%} federal, {ca / amount:.2%} CA" if amount else ""))
    rows += [
        row("Additional Medicare withheld", est["fed_additional_medicare_withheld"], None,
            "counts as a federal payment"),
        row("Total paid", est["fed_payments"], est["ca_withheld"]),
        row("Income tax as % of income", est["fed_total_tax"] / est["fed_agi"] * 100 if est["fed_agi"] else 0.0,
            est["ca_total_tax"] / est["ca_agi"] * 100 if est["ca_agi"] else 0.0),
        row("Social Security", est["social_security"], None, "6.2% up to the wage base; withheld exactly"),
        row("Medicare", est["medicare"], None, "1.45% of all wages; the 0.9% additional is under Other taxes"),
        row("CA VPDI", None, est["vpdi"], "CA disability insurance"),
        row("All taxes", est["fed_total_tax"] + est["social_security"] + est["medicare"],
            est["ca_total_tax"] + est["vpdi"],
            f"together {_usd(est['all_taxes'])}, {est['all_taxes_rate']:.1%} of "
            f"{_usd(est['gross_pay'])} gross pay"),
    ]
    return rows
