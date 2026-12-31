"""Legacy compatibility adapters for sign-on bonus and relocation handling."""

from datetime import date
from typing import Dict, List, Tuple, Optional

from python_taxes.federal import medicare, social_security

from paycheck.contrib.engine import ContributionResult
from paycheck.taxes.withholding import TaxEvent, TaxResult, UnifiedTaxEngine
from paycheck.contrib.engine import ContributionEngine
from paycheck.config_models import AppConfig, FirstYearAdjustments, SupplementalPayment
import logging

logger = logging.getLogger(__name__)

RELOCATION_BENEFITS = ("relocation_itemized", "relocation_tax_advantaged")


def supplemental_rates(config: AppConfig, kind: str) -> Dict[str, float]:
    """Flat withholding rates for supplemental pay.

    Federal uses the supplemental rate; CA uses its bonus rate for bonuses
    and awards, and its lower rate for other supplemental pay (relocation).
    """
    rates = config.taxes.supplemental
    state_rate = rates.ca_bonus_withholding_rate if kind == "bonus" else rates.ca_other_withholding_rate
    return {"federal_rate": rates.bonus_withholding_rate, "state_rate": state_rate}


def gross_up(config: AppConfig, net: float, kind: str) -> float:
    """Gross pay that leaves ``net`` after supplemental withholding, FICA and VPDI."""
    rates = supplemental_rates(config, kind)
    withheld = (rates["federal_rate"] + rates["state_rate"]
                + float(social_security.STANDARD_TAX) + float(medicare.STANDARD_PERCENT)
                + config.taxes.ca.voluntary_pct)
    return round(net / (1.0 - withheld), 2)


def supplemental_gross(config: AppConfig, payment: SupplementalPayment) -> float:
    """Gross pay of a supplemental payment (grossed up when its amount is net)."""
    return gross_up(config, payment.amount, payment.kind) if payment.gross_up else payment.amount


def _supplemental_event(config: AppConfig, kind: str, gross: float, event_date: date,
                        pre_tax: float = 0.0, event_kind: str = "bonus") -> TaxEvent:
    """Tax event for pay withheld at flat supplemental rates."""
    return TaxEvent(
        kind=event_kind,
        gross_amount=gross,
        event_date=event_date,
        pre_tax_deductions=pre_tax,
        apply_fica=True,
        supplemental_withholding=supplemental_rates(config, kind),
    )


def process_supplemental_payment(config: AppConfig, tax_engine: UnifiedTaxEngine,
                                 payment: SupplementalPayment) -> TaxResult:
    """Withhold a one-off payment at flat supplemental rates."""
    gross = supplemental_gross(config, payment)
    result = tax_engine.process_event(_supplemental_event(config, payment.kind, gross, payment.pay_date))
    logger.info(f"Supplemental pay {payment.description} on {payment.pay_date}: gross=${gross:,.2f}, "
                f"tax=${result.total_tax_paid:,.2f}, net=${result.net_cash:,.2f}")
    return result


def estimate_sign_on_net_cash(config: AppConfig, tax_engine: UnifiedTaxEngine,
                              adjustments: FirstYearAdjustments) -> float:
    """Cash a sign-on bonus yields after withholding.

    Uses a scratch tax engine seeded from the live engine's YTD so the estimate
    reflects wage-base state without mutating the real engine.

    Args:
        config: Application configuration object
        tax_engine: The live tax engine, read for YTD seed values only
        adjustments: Resolved first-year adjustments

    Returns:
        Net cash from the bonus
    """
    pretax_pct = adjustments.sign_on_pretax_401k_pct
    # Before the optimizer runs this may still be "optimal"; a pre-tax deferral
    # only shifts the tax base slightly, so treat it as zero for the estimate.
    if not isinstance(pretax_pct, (int, float)):
        pretax_pct = 0.0

    probe = UnifiedTaxEngine(config)
    probe.update_tax_year(tax_engine.tax_year)
    probe.seed_ytd_from(tax_engine)

    return probe.process_event(_supplemental_event(
        config, "bonus", adjustments.sign_on_bonus, config.person.start_date,
        pre_tax=adjustments.sign_on_bonus * float(pretax_pct), event_kind="sign_on",
    )).net_cash


def _cap_sign_on_pcts(config: AppConfig, tax_engine: UnifiedTaxEngine,
                      adjustments: FirstYearAdjustments,
                      min_take_home: float) -> Tuple[float, float]:
    """Cap sign-on Roth/after-tax percentages to the cash the bonus yields.

    Roth and after-tax contributions come out of net pay, so they cannot exceed
    what is left after withholding. A bonus taxed at supplemental rates nets
    barely half its gross, which makes a high configured percentage physically
    impossible to withhold.

    Uses a scratch tax engine so the live engine's YTD state is untouched.

    Args:
        config: Application configuration object
        tax_engine: The live tax engine, read for YTD seed values only
        adjustments: Resolved first-year adjustments
        min_take_home: Floor the bonus payout must stay at or above

    Returns:
        Tuple of (roth_pct, aftertax_pct), scaled down if necessary
    """
    roth_pct = adjustments.sign_on_roth_401k_pct
    aftertax_pct = adjustments.sign_on_aftertax_401k_pct
    gross = adjustments.sign_on_bonus

    requested = gross * (roth_pct + aftertax_pct)
    if requested <= 0:
        return roth_pct, aftertax_pct

    net_cash = estimate_sign_on_net_cash(config, tax_engine, adjustments)
    available = max(0.0, net_cash - min_take_home)
    if requested <= available:
        return roth_pct, aftertax_pct

    scale = available / requested
    logger.warning(
        f"Sign-on 401(k) percentages reduced: "
        f"{(roth_pct + aftertax_pct):.0%} of ${gross:,.0f} is ${requested:,.2f}, "
        f"but the bonus only nets ${net_cash:,.2f} after withholding "
        f"(floor ${min_take_home:,.2f}). "
        f"Roth {roth_pct:.1%} -> {roth_pct * scale:.1%}, "
        f"after-tax {aftertax_pct:.1%} -> {aftertax_pct * scale:.1%}."
    )
    return roth_pct * scale, aftertax_pct * scale


def process_first_year_adjustments(config: AppConfig, tax_engine: UnifiedTaxEngine, contrib_engine: ContributionEngine,
                                   adjustments_override: Optional[FirstYearAdjustments] = None,
                                   min_take_home: float = 0.0) -> List[Tuple[str, Optional[ContributionResult], TaxResult]]:
    """Process sign-on bonus and relocation per legacy behavior.

    This function replicates the behavior of the original take-home-pay script
    for handling first-year adjustments:
    - Sign-on bonus: allows 401k contributions, no ESPP
    - Relocation taxed: taxed like wages, no 401k/ESPP contributions
    - Relocation itemized/tax-advantaged: net benefits grossed up at supplemental rates

    Args:
        config: Application configuration object
        tax_engine: Unified tax engine
        contrib_engine: Contribution engine
        adjustments_override: Optional override for first year adjustments (from per-year config)
        min_take_home: Floor the sign-on payout must stay at or above

    Returns:
        List of tuples: (adjustment_type, contrib_result, tax_result)
    """
    results = []
    adjustments = adjustments_override if adjustments_override is not None else config.payroll.first_year_adjustments

    # Process sign-on bonus
    if adjustments.sign_on_bonus > 0:
        logger.info(f"Processing sign-on bonus: ${adjustments.sign_on_bonus:,.2f}")

        roth_pct, aftertax_pct = _cap_sign_on_pcts(
            config, tax_engine, adjustments, min_take_home
        )

        # Sign-on bonus allows 401k contributions but no ESPP
        contrib_result = contrib_engine.process_period(
            gross_pay=adjustments.sign_on_bonus,
            pretax_pct=adjustments.sign_on_pretax_401k_pct,
            roth_pct=roth_pct,
            aftertax_pct=aftertax_pct,
            espp_pct=0.0  # No ESPP on sign-on bonus
        )

        # Bonus: withheld at flat supplemental rates
        tax_event = _supplemental_event(
            config, "bonus", adjustments.sign_on_bonus, config.person.start_date,
            pre_tax=contrib_result.pretax_401k, event_kind="sign_on",
        )
        
        tax_result = tax_engine.process_event(tax_event)
        results.append(("sign_on_bonus", contrib_result, tax_result))
        
        logger.info(f"Sign-on bonus processed: gross=${adjustments.sign_on_bonus:,.2f}, "
                   f"401k=${contrib_result.pretax_401k:,.2f}, "
                   f"tax=${tax_result.total_tax_paid:,.2f}, "
                   f"net=${tax_result.net_cash:,.2f}")
    
    # Process relocation (taxed portion)
    if adjustments.relocation_taxed > 0:
        logger.info(f"Processing taxed relocation: ${adjustments.relocation_taxed:,.2f}")
        
        # Supplemental pay: flat rates, no 401k or ESPP contributions
        tax_event = _supplemental_event(
            config, "relocation", adjustments.relocation_taxed, config.person.start_date,
            event_kind="relocation_taxed",
        )
        
        tax_result = tax_engine.process_event(tax_event)
        results.append(("relocation_taxed", None, tax_result))
        
        logger.info(f"Taxed relocation processed: gross=${adjustments.relocation_taxed:,.2f}, "
                   f"tax=${tax_result.total_tax_paid:,.2f}, "
                   f"net=${tax_result.net_cash:,.2f}")
    
    # Net relocation benefits: the employer grosses each up so the net survives withholding
    for field in RELOCATION_BENEFITS:
        net = getattr(adjustments, field)
        if net > 0:
            gross = gross_up(config, net, "relocation")
            tax_result = tax_engine.process_event(_supplemental_event(
                config, "relocation", gross, config.person.start_date, event_kind="relocation_taxed",
            ))
            results.append((field, None, tax_result))
            logger.info(f"{field} ${net:,.2f} grossed up to ${gross:,.2f}, "
                        f"tax=${tax_result.total_tax_paid:,.2f}, net=${tax_result.net_cash:,.2f}")
    
    for r in results:
        logger.info(f"Result: {r}")
    return results


def validate_legacy_compatibility(config, year_results: dict) -> dict:
    """Validate that results match legacy take-home-pay script expectations.
    
    This function performs validation checks to ensure the new implementation
    produces results consistent with the original take-home-pay script.
    
    Args:
        config: Application configuration object
        year_results: Year results from the new implementation
        
    Returns:
        Dictionary with validation results
    """
    validation_results = {
        "compatible": True,
        "warnings": [],
        "errors": []
    }
    
    # Check that CA voluntary tax is applied when state is CA
    if config.taxes.state.code.upper() == "CA":
        ca_voluntary_expected = config.taxes.ca.voluntary_pct > 0
        ca_voluntary_found = any(
            p.get("ca_voluntary_tax", 0) > 0 
            for p in year_results.get("periods_data", [])
        )
        
        if ca_voluntary_expected and not ca_voluntary_found:
            validation_results["errors"].append(
                "CA voluntary tax expected but not found in results"
            )
            validation_results["compatible"] = False
    
    # Check that employer match is calculated
    if config.payroll.employer_match.mode == "tiers":
        match_found = any(
            p.get("employer_match", 0) > 0 
            for p in year_results.get("periods_data", [])
        )
        
        if not match_found:
            validation_results["warnings"].append(
                "Employer match configured but no match found in results"
            )
    
    # Check 402(g) cap enforcement
    total_deferrals = sum(
        p.get("pretax_401k", 0) + p.get("roth_401k", 0)
        for p in year_results.get("periods_data", [])
    )
    
    if total_deferrals > config.limits.irs_402g_employee_deferral + 100:  # Allow small rounding
        validation_results["errors"].append(
            f"402(g) cap exceeded: ${total_deferrals:,.2f} > "
            f"${config.limits.irs_402g_employee_deferral:,.2f}"
        )
        validation_results["compatible"] = False
    
    # Check that ESPP purchases only occur in configured months
    if config.payroll.espp.enabled:
        espp_purchases = year_results.get("espp_purchases", [])
        for purchase in espp_purchases:
            if purchase.purchase_date.month not in config.payroll.espp.purchase_months:
                validation_results["errors"].append(
                    f"ESPP purchase in unexpected month: {purchase.purchase_date.month}"
                )
                validation_results["compatible"] = False
    
    # Log validation results
    if validation_results["compatible"]:
        logger.info("Legacy compatibility validation passed")
    else:
        logger.error("Legacy compatibility validation failed")
        for error in validation_results["errors"]:
            logger.error(f"  Error: {error}")
    
    for warning in validation_results["warnings"]:
        logger.warning(f"  Warning: {warning}")
    
    return validation_results


def convert_legacy_csv_to_config(csv_path: str) -> dict:
    """Convert legacy take-home-pay CSV output to new configuration format.
    
    This function can be used to migrate existing CSV outputs to the new
    configuration format for comparison or continued processing.
    
    Args:
        csv_path: Path to legacy CSV file
        
    Returns:
        Dictionary with configuration parameters
    """
    # This is a placeholder for CSV conversion functionality
    # Implementation would depend on the specific format of legacy CSV files
    
    logger.warning("Legacy CSV conversion not yet implemented")
    return {}


def generate_legacy_comparison_report(new_results: dict, legacy_results: dict = None) -> dict:
    """Generate a comparison report between new and legacy results.
    
    Args:
        new_results: Results from new implementation
        legacy_results: Results from legacy implementation (if available)
        
    Returns:
        Dictionary with comparison report
    """
    report = {
        "timestamp": str(pd.Timestamp.now()),
        "new_implementation": {
            "total_income": new_results.get("year_summary", {}).get("totals", {}).get("total_income", 0),
            "total_taxes": new_results.get("year_summary", {}).get("totals", {}).get("total_taxes", 0),
            "total_net": new_results.get("year_summary", {}).get("totals", {}).get("total_net", 0),
            "pay_periods": len(new_results.get("periods_data", [])),
            "rsu_vests": len(new_results.get("rsu_vests", [])),
            "espp_purchases": len(new_results.get("espp_purchases", []))
        }
    }
    
    if legacy_results:
        report["legacy_implementation"] = legacy_results
        
        # Calculate differences
        new_totals = report["new_implementation"]
        legacy_totals = legacy_results
        
        report["differences"] = {
            "income_diff": new_totals["total_income"] - legacy_totals.get("total_income", 0),
            "tax_diff": new_totals["total_taxes"] - legacy_totals.get("total_taxes", 0),
            "net_diff": new_totals["total_net"] - legacy_totals.get("total_net", 0)
        }
        
        # Flag significant differences (>$1)
        report["significant_differences"] = any(
            abs(diff) > 1.0 for diff in report["differences"].values()
        )
    
    return report


# Legacy constants and mappings for compatibility
LEGACY_PAY_PERIODS_SEMIMONTHLY = 24
LEGACY_PAY_PERIODS_BIWEEKLY = 26
LEGACY_PAY_PERIODS_MONTHLY = 12

LEGACY_CA_VOLUNTARY_RATE = 0.01  # 1% CA voluntary withholding

# Legacy employer match configuration (example from original script)
LEGACY_EMPLOYER_MATCH_TIERS = [
    {"match_rate": 1.00, "up_to_usd": 6000},   # 100% of first $6,000
    {"match_rate": 0.50, "up_to_usd": 11000}   # 50% of next $11,000
]

LEGACY_401K_CAP_2025 = 23500  # 402(g) limit
LEGACY_415C_CAP_2025 = 69000  # 415(c) limit
