"""Main computation pipeline integrating all engines."""

import logging
from datetime import date
from typing import Any, Dict, List, Optional, TypedDict, Union

import polars as pl

from paycheck.config_models import AppConfig
from paycheck.contrib.optimizer import resolve_401k_optimal, resolve_espp_optimal
from paycheck.contrib.engine import ContributionEngine
from paycheck.espp.engine import ESPPEngine
from paycheck.money import cents
from paycheck.mappers.legacy import (
    RELOCATION_BENEFITS,
    gross_up,
    process_first_year_adjustments,
    process_supplemental_payment,
    supplemental_gross,
)
from paycheck.outputs.writers import OutputWriter
from paycheck.payroll.calendar import PayPeriodCalendar
from paycheck.payroll.group_term_life import imputed_income_per_period
from paycheck.prices.yahoo import YahooPriceFetcher
from paycheck.rsu.engine import RSUEngine
from paycheck.taxes.annual import FILING_STATUS, ReturnInputs, estimate_returns
from paycheck.taxes.withholding import TaxEvent, UnifiedTaxEngine

logger = logging.getLogger(__name__)


class Engines(TypedDict):
    price_fetcher: YahooPriceFetcher
    calendar: PayPeriodCalendar
    tax_engine: UnifiedTaxEngine
    contrib_engine: ContributionEngine
    espp_engine: ESPPEngine
    rsu_engine: RSUEngine
    output_writer: OutputWriter


class YearConfig:
    """Resolved configuration for a single year."""

    def __init__(self, config: AppConfig, year: int):
        self.salary_annual = config.payroll.salary_annual
        self.raises = []
        self.desired_contributions = config.payroll.desired_contributions
        self.contribution_schedule = config.payroll.contribution_schedule
        self.limits = config.limits
        self.tax_year = year  # Default to calendar year
        self.espp_annual_limit_usd = config.payroll.espp.annual_limit_usd
        self.extra_income_per_period = config.payroll.extra_income_per_period
        self.health_deductions_per_period = config.payroll.health_deductions_per_period
        self.group_term_life_per_period = config.payroll.group_term_life_per_period
        self.group_term_life = config.payroll.group_term_life
        self.min_take_home_per_period = config.payroll.min_take_home_per_period
        self.first_year_adjustments = config.payroll.first_year_adjustments
        self.supplemental_payments = []


def _carried_salary(config: AppConfig, year: int) -> float:
    """Salary in effect entering ``year``.

    Starts from the base salary and applies each earlier year's salary
    override, then its latest raise, so a raise keeps applying in later years
    without being restated.
    """
    salary = config.payroll.salary_annual
    per_year = config.per_year or {}
    for y in sorted(per_year):
        if y >= year:
            break
        overrides = per_year[y]
        if overrides.salary_annual is not None:
            salary = overrides.salary_annual
        if overrides.raises:
            salary = max(overrides.raises, key=lambda r: r.effective_date).salary_annual
    return salary


def resolve_year_config(config: AppConfig, year: int) -> YearConfig:
    """Merge base config with per-year overrides for the given year.

    The year's starting salary is its own ``salary_annual`` override if set,
    otherwise whatever salary the previous years' raises left in effect.

    Args:
        config: Application configuration object
        year: Calendar year being processed

    Returns:
        YearConfig with merged values
    """
    yc = YearConfig(config, year)
    yc.salary_annual = _carried_salary(config, year)

    if config.per_year and year in config.per_year:
        overrides = config.per_year[year]
        if overrides.salary_annual is not None:
            yc.salary_annual = overrides.salary_annual
        if overrides.raises is not None:
            yc.raises = sorted(overrides.raises, key=lambda r: r.effective_date)
        if overrides.desired_contributions is not None:
            # Merge only explicitly-set fields so unspecified fields
            # are preserved from base config.
            override_fields = {
                k: getattr(overrides.desired_contributions, k)
                for k in overrides.desired_contributions.model_fields_set
            }
            yc.desired_contributions = config.payroll.desired_contributions.model_copy(
                update=override_fields
            )
        if overrides.contribution_schedule is not None:
            yc.contribution_schedule = overrides.contribution_schedule
        if overrides.limits is not None:
            # Merge only explicitly-set fields so unspecified fields
            # (e.g. include_employer_in_415c) are preserved from base config.
            override_fields = {
                k: getattr(overrides.limits, k)
                for k in overrides.limits.model_fields_set
            }
            yc.limits = config.limits.model_copy(update=override_fields)
        if overrides.tax_year is not None:
            yc.tax_year = overrides.tax_year
        if overrides.espp_annual_limit_usd is not None:
            yc.espp_annual_limit_usd = overrides.espp_annual_limit_usd
        if overrides.extra_income_per_period is not None:
            yc.extra_income_per_period = overrides.extra_income_per_period
        if overrides.health_deductions_per_period is not None:
            yc.health_deductions_per_period = overrides.health_deductions_per_period
        if overrides.group_term_life_per_period is not None:
            # A stated amount wins over the coverage-based one for its year
            yc.group_term_life_per_period = overrides.group_term_life_per_period
            yc.group_term_life = None
        if overrides.min_take_home_per_period is not None:
            yc.min_take_home_per_period = overrides.min_take_home_per_period
        if overrides.first_year_adjustments is not None:
            yc.first_year_adjustments = overrides.first_year_adjustments
        if overrides.supplemental_payments is not None:
            yc.supplemental_payments = sorted(overrides.supplemental_payments, key=lambda p: p.pay_date)

    return yc


def _apply_year_config(engines: Dict[str, Any], year_config: YearConfig) -> None:
    """Push resolved year config to engines.

    Args:
        engines: Dictionary of engines
        year_config: Resolved config for the year
    """
    # Update contribution limits
    engines["contrib_engine"].update_limits(
        cap_402g=year_config.limits.irs_402g_employee_deferral,
        cap_415c=year_config.limits.irs_415c_annual_additions,
        include_employer=year_config.limits.include_employer_in_415c,
    )

    # Update tax year
    engines["tax_engine"].update_tax_year(year_config.tax_year)

    # Update ESPP annual limit and eligibility gate
    engines["espp_engine"].annual_limit = year_config.espp_annual_limit_usd
    engines["espp_engine"].eligibility_date = (
        year_config.first_year_adjustments.espp_eligibility_date
    )

def run_paycheck_pipeline(config: AppConfig) -> None:
    """Run the complete paycheck calculation pipeline.

    Args:
        config: Application configuration object
    """
    logger.info("Starting paycheck calculation pipeline")

    # Initialize all engines
    engines = _initialize_engines(config)

    # Pre-resolve ESPP optimal rates across all years (if any)
    espp_rates = _pre_resolve_espp(config, engines)

    # Process each year
    total_comp: Dict[int, Dict[str, Any]] = {}
    tax_estimates: Dict[int, Optional[Dict[str, Any]]] = {}
    for year in config.calendar.years:
        logger.info(f"Processing year {year}")

        # Reset engines for new year if needed
        if year > min(config.calendar.years):
            _reset_engines_for_new_year(engines)

        # Resolve and apply per-year configuration (for every year, including first)
        year_config = resolve_year_config(config, year)
        _apply_year_config(engines, year_config)

        # Process the year
        year_results = _process_year(config, engines, year, year_config, espp_rates)
        if config.outputs.include_tax_liability_estimates:
            year_results["year_summary"]["tax_estimate"] = _estimate_year_taxes(
                config, engines, year_results, year, prior=tax_estimates.get(year - 1)
            )
        tax_estimates[year] = year_results["year_summary"].get("tax_estimate")
        engines["output_writer"].write_tax_report(year, tax_estimates[year])

        # Write outputs
        written_files = engines["output_writer"].write_all_outputs(
            year=year,
            periods_data=year_results["periods_data"],
            espp_purchases=year_results["espp_purchases"],
            rsu_vests=year_results["rsu_vests"],
            year_summary=year_results["year_summary"],
            first_year_adjustments=year_results.get("first_year_adjustments"),
            first_year_config=year_config.first_year_adjustments,
            start_date=config.person.start_date,
            ledger_events=year_results.get("ledger_events"),
        )

        # Log summary
        _log_year_summary(year, year_results, written_files)
        if "compensation" in year_results["year_summary"]:
            total_comp[year] = year_results["year_summary"]["compensation"]

    engines["output_writer"].write_total_comp(total_comp)
    _log_total_comp(total_comp)
    _log_tax_estimate(tax_estimates)

    logger.info("Paycheck calculation pipeline completed")


def _initialize_engines(config) -> Dict[str, Any]:
    """Initialize all computation engines.
    
    Args:
        config: Application configuration object
        
    Returns:
        Dictionary of initialized engines
    """
    logger.info("Initializing engines")
    
    # Price fetcher
    price_fetcher = YahooPriceFetcher(
        symbol=config.market_data.symbol,
        cache_dir=config.market_data.cache_dir,
        price_field=config.market_data.price_field
    )
    
    # Calendar
    calendar = PayPeriodCalendar(
        start_date=config.person.start_date,
        years=config.calendar.years,
        pay_frequency=config.calendar.pay_frequency
    )
    
    # Tax engine
    tax_engine = UnifiedTaxEngine(config)
    
    # Contribution engine
    contrib_engine = ContributionEngine(config)
    
    # ESPP engine
    espp_engine = ESPPEngine(config, price_fetcher)
    
    # RSU engine
    rsu_engine = RSUEngine(config, price_fetcher, tax_engine)
    
    # Output writer
    output_writer = OutputWriter(config)
    
    return {
        "price_fetcher": price_fetcher,
        "calendar": calendar,
        "tax_engine": tax_engine,
        "contrib_engine": contrib_engine,
        "espp_engine": espp_engine,
        "rsu_engine": rsu_engine,
        "output_writer": output_writer
    }


def _reset_engines_for_new_year(engines: Dict[str, Any]) -> None:
    """Reset engines for a new tax year.
    
    Args:
        engines: Dictionary of engines
    """
    logger.info("Resetting engines for new tax year")
    
    engines["tax_engine"].reset_ytd()
    engines["contrib_engine"].reset_ytd()
    engines["espp_engine"].reset_ytd()


def _process_year(config, engines: Dict[str, Any], year: int,
                  cfg: Optional[YearConfig] = None,
                  espp_rates: Optional[Dict[int, List[float]]] = None) -> Dict[str, Any]:
    """Process a single year of paycheck calculations.

    Args:
        config: Application configuration object
        engines: Dictionary of engines
        year: Year to process
        cfg: Resolved per-year configuration
        espp_rates: Pre-resolved ESPP rates from resolve_espp_optimal

    Returns:
        Dictionary with year results
    """
    if cfg is None:
        cfg = resolve_year_config(config, year)

    # Get pay periods for the year
    periods_df = engines["calendar"].generate_periods()
    year_periods = periods_df.filter(pl.col("year") == year)

    if year_periods.height == 0:
        logger.warning(f"No pay periods found for year {year}")
        return {
            "periods_data": [],
            "espp_purchases": [],
            "rsu_vests": [],
            "year_summary": {},
            "first_year_adjustments": None
        }

    # Resolve per-period salaries (handles mid-year raises)
    salary_per_period = _resolve_per_period_salaries(
        cfg.salary_annual, cfg.raises, year_periods
    )
    if cfg.group_term_life is not None and config.person.birth_year is None:
        logger.warning(f"person.birth_year is not set, so {year}'s group term life uses "
                       f"group_term_life_per_period instead of following salary")

    # Inject pre-resolved ESPP rates if available
    if espp_rates and year in espp_rates:
        cfg.contribution_schedule = cfg.contribution_schedule.model_copy(
            update={"espp_pct": espp_rates[year]}
        )

    num_periods = year_periods.height
    fya = cfg.first_year_adjustments

    # Resolve 401k "optimal" markers before anything consumes contribution
    # capacity. The optimizer models the sign-on bonus itself — both the dollars
    # a fixed sign-on rate spends and, for a rate tied to the first paycheck,
    # the bonus gross that rate is applied to.
    sign_on_pcts = {
        "pretax": fya.sign_on_pretax_401k_pct,
        "roth": fya.sign_on_roth_401k_pct,
        "aftertax": fya.sign_on_aftertax_401k_pct,
    }
    if _schedule_has_401k_optimal(cfg.contribution_schedule):
        cfg.contribution_schedule, sign_on_pcts = resolve_401k_optimal(
            year_config=cfg,
            config=config,
            year=year,
            salary_per_period=salary_per_period,
            pay_frequency=config.calendar.pay_frequency,
            net_cash_fn=_make_net_cash_estimator(
                config, cfg, engines, year, year_periods, num_periods
            ),
            min_take_home=cfg.min_take_home_per_period,
            sign_on_gross=fya.sign_on_bonus,
            sign_on_pcts=sign_on_pcts,
            sign_on_net_cash=_estimate_sign_on_net_cash(
                config, engines["tax_engine"], fya
            ) if fya.sign_on_bonus > 0 else None,
        )

    # Expand per-period schedules for the year (contributions + payroll amounts)
    contribution_pcts = _expand_per_period_schedules(
        cfg.contribution_schedule, cfg, num_periods
    )
    contribution_pcts["salary_annual"] = salary_per_period
    contribution_pcts["group_term_life"] = _group_term_life_amounts(config, cfg, year_periods, year)

    # Pin down any sign-on percentage still marked "optimal". The optimizer
    # resolves these when it runs; otherwise they simply track the first
    # paycheck's configured rate.
    cfg.first_year_adjustments = fya.model_copy(update={
        f"sign_on_{field}_401k_pct": (
            contribution_pcts[f"{field}_401k_pct"][0]
            if sign_on_pcts[field] == "optimal" else float(sign_on_pcts[field])
        )
        for field in ("pretax", "roth", "aftertax")
    })

    # Process first year adjustments
    first_year_adjustments = None
    fya = cfg.first_year_adjustments
    has_adjustments = (
        fya.sign_on_bonus > 0 or fya.relocation_taxed > 0
        or any(getattr(fya, field) > 0 for field in RELOCATION_BENEFITS)
    )
    if has_adjustments:
        first_year_adjustments = process_first_year_adjustments(
            config, engines["tax_engine"], engines["contrib_engine"],
            adjustments_override=cfg.first_year_adjustments,
            min_take_home=cfg.min_take_home_per_period,
        )

    # Process pay periods with interleaved RSU vests, one-off payments and ESPP purchases
    periods_data, espp_purchases, rsu_vests, supplemental = _process_periods_and_espp(
        config, engines, year_periods, contribution_pcts, year, cfg,
    )
    if supplemental:
        first_year_adjustments = (first_year_adjustments or []) + supplemental

    # Create money ledger events (single source of truth for summary)
    ledger_events = engines["output_writer"].create_money_ledger_events(
        periods_data, espp_purchases, rsu_vests, first_year_adjustments,
        first_year_config=cfg.first_year_adjustments,
        start_date=config.person.start_date,
    )

    # Generate year summary from ledger events
    dp = config.format.decimals
    year_summary = _generate_year_summary_from_ledger(
        ledger_events, espp_purchases, rsu_vests, engines, dp
    )

    return {
        "periods_data": periods_data,
        "espp_purchases": espp_purchases,
        "rsu_vests": rsu_vests,
        "year_summary": year_summary,
        "first_year_adjustments": first_year_adjustments,
        "ledger_events": ledger_events,
    }


def _resolve_per_period_salaries(
    base_salary: float, raises: list, year_periods: "pl.DataFrame"
) -> List[float]:
    """Resolve raises into a per-period salary list.

    For each period, picks the latest raise whose effective_date <= period_start.
    Falls back to base_salary for periods before any raise.

    Args:
        base_salary: Base annual salary for the year
        raises: Sorted list of Raise objects (by effective_date)
        year_periods: DataFrame of pay periods with period_start column

    Returns:
        List of per-period annual salary values
    """
    if not raises:
        return [base_salary] * year_periods.height

    salaries = []
    for row in year_periods.iter_rows(named=True):
        period_start = row["period_start"]
        salary = base_salary
        for r in raises:
            if r.effective_date <= period_start:
                salary = r.salary_annual
            else:
                break
        salaries.append(salary)
    return salaries


def _group_term_life_amounts(config: AppConfig, cfg: YearConfig,
                             year_periods: "pl.DataFrame", year: int) -> List[float]:
    """Each paycheck's group term life imputed income.

    With coverage configured and a birth year to price it, it follows each
    paycheck's salary and the employee's age on Dec 31 of ``year``;
    otherwise it is the fixed ``group_term_life_per_period``.
    """
    if cfg.group_term_life is None or config.person.birth_year is None:
        return _expand_amount(cfg.group_term_life_per_period, year_periods.height)
    periods_per_year = {"semimonthly": 24, "biweekly": 26, "monthly": 12}[config.calendar.pay_frequency]
    age = year - config.person.birth_year
    return [
        imputed_income_per_period(salary, cfg.group_term_life.coverage_multiple, age, periods_per_year)
        for salary in _resolve_per_period_salaries(cfg.salary_annual, cfg.raises, year_periods)
    ]


def _expand_amount(input_val: Union[float, List[float]], num_periods: int) -> List[float]:
    """Expand a scalar-or-list amount to one value per pay period.

    Lists shorter than num_periods are extended with their last value.
    """
    if isinstance(input_val, (int, float)):
        return [float(input_val)] * num_periods

    val_list = [float(v) for v in input_val]
    if len(val_list) < num_periods:
        val_list += [val_list[-1]] * (num_periods - len(val_list))
    return val_list[:num_periods]


def _make_net_cash_estimator(config, cfg, engines: Dict[str, Any], year: int,
                             year_periods: "pl.DataFrame", num_periods: int):
    """Build ``fn(idx, gross, pretax_amount) -> net cash`` for a pay period.

    The optimizer needs to know how much cash a paycheck actually yields before
    it can decide how much of it can be diverted to Roth/after-tax. Uses a
    scratch tax engine seeded from the live engine's YTD state, so wage-base
    tracking stays accurate without mutating the real engine. Social Security
    and Medicare depend on YTD FICA wages, so the scratch engine also counts
    the sign-on bonus, taxed relocation, and RSU vests the year will pay, in
    the order _process_year pays them. Call it once per period, in order, as
    the optimizer does.

    Args:
        config: Application configuration object
        cfg: Resolved YearConfig (for per-period payroll amounts)
        engines: Dictionary of engines; the live tax engine is read for YTD
            seed values only
        year: Year being processed
        year_periods: DataFrame of pay periods for the year
        num_periods: Number of pay periods

    Returns:
        Callable taking (period index, gross pay, pre-tax deferral dollars)
    """
    tax_engine = engines["tax_engine"]
    rsu_engine = engines["rsu_engine"]
    # Only the payroll amounts are needed here — the contribution schedule may
    # still carry unresolved "optimal" markers at this point.
    amounts = {
        "extra_income": _expand_amount(cfg.extra_income_per_period, num_periods),
        "health_deductions": _expand_amount(cfg.health_deductions_per_period, num_periods),
        "group_term_life": _group_term_life_amounts(config, cfg, year_periods, year),
    }
    pay_dates = [row["pay_date"] for row in year_periods.iter_rows(named=True)]

    scratch = UnifiedTaxEngine(config)
    scratch.update_tax_year(tax_engine.tax_year)
    scratch.seed_ytd_from(tax_engine)

    # First-year adjustments are paid on the start date, before the first paycheck
    fya = cfg.first_year_adjustments
    first_year_fica = fya.sign_on_bonus + fya.relocation_taxed + sum(
        gross_up(config, getattr(fya, field), "relocation")
        for field in RELOCATION_BENEFITS if getattr(fya, field) > 0
    )
    if first_year_fica > 0:
        scratch.process_offcycle_fica(first_year_fica, config.person.start_date)

    # RSU vests and one-off payments land before the first paycheck on or after their date
    pending_vests = [(p.pay_date, supplemental_gross(config, p)) for p in cfg.supplemental_payments]
    for vest_date, grant, shares, _ in rsu_engine.scheduled_vests_for_year(year):
        fmv = rsu_engine.vest_fmv(vest_date) or rsu_engine.projection_fmv()
        if grant.tax.apply_fica and fmv is not None:
            pending_vests.append((vest_date, fmv * shares))
    pending_vests.sort(key=lambda v: v[0])

    def estimate(idx: int, gross: float, pretax_amount: float) -> float:
        while pending_vests and pending_vests[0][0] <= pay_dates[idx]:
            vest_date, vest_gross = pending_vests.pop(0)
            scratch.process_offcycle_fica(vest_gross, vest_date)

        event = TaxEvent(
            kind="wages",
            gross_amount=gross,
            event_date=pay_dates[idx],
            pre_tax_deductions=pretax_amount,
            health_deductions=amounts["health_deductions"][idx],
            group_term_life=amounts["group_term_life"][idx],
            extra_income=amounts["extra_income"][idx],
            apply_fica=True,
            method="inherit",
        )
        return scratch.process_event(event).net_cash

    return estimate


def _estimate_sign_on_net_cash(config, tax_engine, adjustments) -> float:
    """Cash a sign-on bonus yields after withholding.

    The optimizer needs this to cap a tied contribution rate: a bonus taxed at
    supplemental rates nets far less than a paycheck of the same gross.

    Args:
        config: Application configuration object
        tax_engine: The live tax engine, read for YTD seed values only
        adjustments: Resolved first-year adjustments

    Returns:
        Net cash from the bonus
    """
    from paycheck.mappers.legacy import estimate_sign_on_net_cash
    return estimate_sign_on_net_cash(config, tax_engine, adjustments)


def _next_purchase_cycle(after_month: int, year: int,
                         purchase_months: List[int]) -> tuple[int, int]:
    """Find the purchase cycle that follows a given month.

    Args:
        after_month: Month the last pay period fell in
        year: Calendar year of that month
        purchase_months: Sorted ESPP purchase months

    Returns:
        Tuple of (purchase_month, purchase_year)
    """
    for month in purchase_months:
        if month > after_month:
            return month, year
    return purchase_months[0], year + 1


def _schedule_has_401k_optimal(schedule) -> bool:
    """Check if any 401k field in the contribution schedule contains 'optimal'."""
    for field in ("pretax_401k_pct", "roth_401k_pct", "aftertax_401k_pct"):
        val = getattr(schedule, field)
        if val == "optimal":
            return True
        if isinstance(val, list) and any(v == "optimal" for v in val):
            return True
    return False


def _any_year_has_espp_optimal(config: AppConfig) -> bool:
    """Check if any year's ESPP schedule contains 'optimal'."""
    def _check_schedule(schedule) -> bool:
        val = schedule.espp_pct
        if val == "optimal":
            return True
        if isinstance(val, list) and any(v == "optimal" for v in val):
            return True
        return False

    # Check base schedule
    if _check_schedule(config.payroll.contribution_schedule):
        return True
    # Check per-year overrides
    if config.per_year:
        for overrides in config.per_year.values():
            if overrides.contribution_schedule is not None:
                if _check_schedule(overrides.contribution_schedule):
                    return True
    return False


def _pre_resolve_espp(config: AppConfig, engines: Dict[str, Any]) -> Dict[int, List[float]]:
    """Pre-resolve ESPP optimal rates across all years.

    Returns:
        Dict mapping year -> resolved espp_pct list.
        Empty dict if no ESPP optimal markers found.
    """
    if not _any_year_has_espp_optimal(config):
        return {}

    calendar = engines["calendar"]
    all_periods = calendar.generate_periods()

    year_configs = {}
    salary_lists = {}
    pay_date_lists = {}

    for year in config.calendar.years:
        yc = resolve_year_config(config, year)
        year_periods = all_periods.filter(pl.col("year") == year)
        salary_lists[year] = _resolve_per_period_salaries(
            yc.salary_annual, yc.raises, year_periods
        )
        pay_date_lists[year] = [
            row["pay_date"] for row in year_periods.iter_rows(named=True)
        ]
        year_configs[year] = yc

    return resolve_espp_optimal(config, year_configs, salary_lists, pay_date_lists)


def _expand_per_period_schedules(contribution_schedule, cfg, num_periods: int) -> Dict[str, List[float]]:
    """Expand per-period schedules (contributions and payroll amounts) to match number of periods.

    Each field can be a single float (applied to every period) or a list of floats
    (one per period). Lists shorter than num_periods are extended with the last value.

    Args:
        contribution_schedule: Contribution schedule configuration
        cfg: Resolved YearConfig with per-period amount fields
        num_periods: Number of pay periods

    Returns:
        Dictionary of expanded per-period lists
    """
    def expand_list(input_val: Union[float, List[float]]) -> List[float]:
        return _expand_amount(input_val, num_periods)

    return {
        "pretax_401k_pct": expand_list(contribution_schedule.pretax_401k_pct),
        "roth_401k_pct": expand_list(contribution_schedule.roth_401k_pct),
        "aftertax_401k_pct": expand_list(contribution_schedule.aftertax_401k_pct),
        "espp_pct": expand_list(contribution_schedule.espp_pct),
        "extra_income": expand_list(cfg.extra_income_per_period),
        "health_deductions": expand_list(cfg.health_deductions_per_period),
    }


def _process_periods_and_espp(config, engines: Dict[str, Any], year_periods: pl.DataFrame,
                              contribution_pcts: Dict[str, List[float]],
                              year: int,
                              cfg: YearConfig = None,
                              ) -> tuple[List[Dict[str, Any]], List, List, List]:
    """Process pay periods with RSU vests, one-off payments and ESPP purchases in date order.

    ESPP purchases trigger at month boundaries, so each uses only contributions
    accrued up to the purchase month. RSU vests run before the first paycheck on
    or after their vest date, so salary and RSU income share one YTD Social
    Security wage base in the order they're actually paid.

    Args:
        config: Application configuration object
        engines: Dictionary of engines
        year_periods: DataFrame of pay periods for the year
        contribution_pcts: Expanded contribution percentages
        year: Year being processed
        cfg: Resolved per-year configuration

    One-off supplemental payments run before the first paycheck on or after
    their date, for the same reason.

    Returns:
        Tuple of (periods_data, espp_purchases, rsu_vests, supplemental), where
        supplemental holds ("supplemental", payment, tax_result) entries
    """
    periods_data = []
    espp_purchases = []
    rsu_vests = []
    supplemental = []
    pending_payments = list(cfg.supplemental_payments) if cfg is not None else []

    def pay_supplemental(until: Optional[date] = None) -> None:
        while pending_payments and (until is None or pending_payments[0].pay_date <= until):
            payment = pending_payments.pop(0)
            tax = process_supplemental_payment(config, engines["tax_engine"], payment)
            supplemental.append(("supplemental", payment, tax))
    purchase_months = set(config.payroll.espp.purchase_months) if config.payroll.espp.enabled else set()
    prev_month = None
    pending_vests = engines["rsu_engine"].scheduled_vests_for_year(year)
    pending_refunds = []  # (vest date, excess tax to refund)

    for idx, period_row in enumerate(year_periods.iter_rows(named=True)):
        current_month = period_row["pay_date"].month

        # When crossing into a new month, trigger ESPP purchase for the previous month.
        # Contributions the purchase limit left unspent come back on this paycheck.
        espp_refund = 0.0
        if prev_month is not None and current_month != prev_month and prev_month in purchase_months:
            try:
                purchase = engines["espp_engine"].process_purchase(prev_month, year)
                if purchase:
                    espp_purchases.append(purchase)
                    espp_refund = purchase.refund
            except Exception as e:
                logger.error(f"Error processing ESPP purchase for {year}-{prev_month:02d}: {e}")

        # A withdrawal's balance comes back on the first payroll run that sees it
        espp = engines["espp_engine"]
        espp.withdraw_due(period_row["pay_date"])
        due = [r for r in espp.pending_refunds
               if engines["tax_engine"].payroll_run_includes(r[0], period_row["pay_date"])]
        espp.pending_refunds = [r for r in espp.pending_refunds if r not in due]
        espp_refund += sum(amount for _, amount in due)

        # Vest before this paycheck. Each vest's excess (from rounding up
        # withheld shares) is refunded in the first paycheck whose payroll
        # run sees the vest.
        while pending_vests and pending_vests[0][0] <= period_row["pay_date"]:
            vest = _process_rsu_vest(engines, pending_vests.pop(0))
            if vest is not None:
                rsu_vests.append(vest)
                pending_refunds.append((vest.vest_date, max(0.0, vest.over_withheld_value or 0.0)))
        due = [r for r in pending_refunds
               if engines["tax_engine"].payroll_run_includes(r[0], period_row["pay_date"])]
        pending_refunds = [r for r in pending_refunds if r not in due]
        rsu_refund = sum(amount for _, amount in due)

        pay_supplemental(until=period_row["pay_date"])
        period_data = _process_single_period(config, engines, period_row, contribution_pcts, idx, cfg,
                                             rsu_tax_refund=rsu_refund, espp_refund=espp_refund)
        periods_data.append(period_data)
        prev_month = current_month

    pay_supplemental()

    for vest_date, amount in pending_refunds:
        logger.warning(f"RSU excess-tax refund of ${amount:,.2f} from the {vest_date} vest misses "
                       f"{year}'s last payroll run and is left out of take-home")

    # Vests after the year's last paycheck have no paycheck to refund into
    for scheduled in pending_vests:
        vest = _process_rsu_vest(engines, scheduled)
        if vest is not None:
            rsu_vests.append(vest)

    # Handle purchase for the last month of the year
    if prev_month is not None and prev_month in purchase_months:
        try:
            purchase = engines["espp_engine"].process_purchase(prev_month, year)
            if purchase:
                espp_purchases.append(purchase)
                if purchase.refund:
                    logger.warning(f"ESPP refund of ${purchase.refund:,.2f} from the {purchase.cycle_id} "
                                   f"purchase falls after {year}'s last paycheck and is left out of take-home")
        except Exception as e:
            logger.error(f"Error processing ESPP purchase for {year}-{prev_month:02d}: {e}")

    # Contributions accrued after this year's final purchase fund the next
    # cycle. If that cycle's year isn't itself being projected, book it as
    # pending here — otherwise the money is deducted from take-home and then
    # disappears from every report.
    espp_engine = engines["espp_engine"]
    if (prev_month is not None and purchase_months
            and espp_engine.cycle_contributions > 0.01):
        next_month, next_year = _next_purchase_cycle(
            prev_month, year, sorted(purchase_months)
        )
        if next_year not in config.calendar.years:
            try:
                purchase = espp_engine.process_purchase(next_month, next_year, project=False)
                if purchase:
                    espp_purchases.append(purchase)
            except Exception as e:
                logger.error(
                    f"Error booking pending ESPP cycle "
                    f"{next_year}-{next_month:02d}: {e}"
                )

    return periods_data, espp_purchases, rsu_vests, supplemental


def _process_single_period(config, engines: Dict[str, Any], period_row: Dict[str, Any],
                           contribution_pcts: Dict[str, List[float]], idx: int,
                           cfg: YearConfig = None,
                           rsu_tax_refund: float = 0.0,
                           espp_refund: float = 0.0) -> Dict[str, Any]:
    """Process a single pay period.

    Args:
        config: Application configuration object
        engines: Dictionary of engines
        period_row: Row from the pay periods DataFrame
        contribution_pcts: Expanded contribution percentages
        idx: Index into the contribution percentages lists
        cfg: Resolved per-year configuration
        rsu_tax_refund: Over-withholding refund from RSU share rounding (added to take-home)
        espp_refund: ESPP contributions the purchase limit left unspent (added to take-home)

    Returns:
        Pay period result dictionary
    """
    # Use per-period salary (already resolved from raises in _process_year)
    salary_annual = contribution_pcts["salary_annual"][idx]

    # Calculate gross pay (salary portion only)
    if config.calendar.pay_frequency == "semimonthly":
        base_gross_pay = salary_annual / 24
    elif config.calendar.pay_frequency == "biweekly":
        base_gross_pay = salary_annual / 26
    elif config.calendar.pay_frequency == "monthly":
        base_gross_pay = salary_annual / 12
    else:
        raise ValueError(f"Unsupported pay frequency: {config.calendar.pay_frequency}")

    fractional_multiplier = period_row.get("fractional_multiplier", 1.0)
    gross_pay = cents(base_gross_pay * fractional_multiplier)  # payroll pays whole cents

    # Additional income and deduction components (from expanded per-period schedules)
    extra_income = contribution_pcts["extra_income"][idx]
    health_deductions = contribution_pcts["health_deductions"][idx]
    group_term_life = contribution_pcts["group_term_life"][idx]

    # Contributions (calculated on salary, i.e. gross_pay)
    contrib_result = engines["contrib_engine"].process_period(
        gross_pay=gross_pay,
        pretax_pct=contribution_pcts["pretax_401k_pct"][idx],
        roth_pct=contribution_pcts["roth_401k_pct"][idx],
        aftertax_pct=contribution_pcts["aftertax_401k_pct"][idx],
        espp_pct=contribution_pcts["espp_pct"][idx]
    )

    # ESPP accrual
    espp_contrib = engines["espp_engine"].accrue_contribution(
        gross_pay=gross_pay,
        espp_pct=contribution_pcts["espp_pct"][idx],
        period_date=period_row["pay_date"]
    )

    # Taxes
    tax_event = TaxEvent(
        kind="wages",
        gross_amount=gross_pay,
        event_date=period_row["pay_date"],
        pre_tax_deductions=contrib_result.pretax_401k,
        health_deductions=health_deductions,
        group_term_life=group_term_life,
        extra_income=extra_income,
        apply_fica=True,
        method="inherit"
    )
    tax_result = engines["tax_engine"].process_event(tax_event)

    # Report the base the tax engine actually taxed: salary + extra income +
    # imputed group term life, less pre-tax 401(k) and health deductions.
    # Deriving it from gross_pay alone understates it whenever extra income or
    # health deductions are configured, and makes post_tax_pay disagree with
    # the engine's net_cash.
    taxable_wages = tax_result.federal_tax_base
    post_tax_pay = taxable_wages - tax_result.total_tax_paid

    # final_take_home: post-tax cash minus post-tax deductions (Roth, AT, ESPP) plus RSU and ESPP refunds
    final_take_home = (tax_result.net_cash - contrib_result.roth_401k - contrib_result.aftertax_401k
                       - espp_contrib + rsu_tax_refund + espp_refund)

    period_data = {
        "period_index": period_row["period_index"],
        "period_start": period_row["period_start"],
        "period_end": period_row["period_end"],
        "pay_date": period_row["pay_date"],
        "year": period_row["year"],
        "gross_pay": gross_pay,
        "extra_income": extra_income,
        "group_term_life": group_term_life,
        "health_deductions": health_deductions,
        "total_earnings": gross_pay + extra_income + group_term_life,
        "fractional_multiplier": fractional_multiplier,
        "pretax_401k_pct": contribution_pcts["pretax_401k_pct"][idx],
        "pretax_401k": contrib_result.pretax_401k,
        "roth_401k_pct": contribution_pcts["roth_401k_pct"][idx],
        "roth_401k": contrib_result.roth_401k,
        "aftertax_401k_pct": contribution_pcts["aftertax_401k_pct"][idx],
        "aftertax_401k": contrib_result.aftertax_401k,
        "espp_pct": contribution_pcts["espp_pct"][idx],
        "employer_match": contrib_result.employer_match,
        "espp_contrib": espp_contrib,
        "rsu_tax_refund": rsu_tax_refund,
        "espp_refund": espp_refund,
        "taxable_wages": taxable_wages,
        "federal_withholding": tax_result.federal_withholding,
        "state_withholding": tax_result.state_withholding,
        "social_security": tax_result.social_security,
        "medicare": tax_result.medicare,
        "ca_voluntary_tax": tax_result.ca_voluntary_tax,
        "total_tax_paid": tax_result.total_tax_paid,
        "post_tax_pay": post_tax_pay,
        "net_cash": tax_result.net_cash,
        "final_take_home": final_take_home,
        "ytd_gross": tax_result.ytd_wages,
        "ytd_401k": contrib_result.ytd_employee_deferrals,
        "ytd_federal_withheld": tax_result.ytd_federal_withheld,
        "ytd_state_withheld": tax_result.ytd_state_withheld,
        "cap_402g_reached": contrib_result.cap_402g_reached,
        "cap_415c_reached": contrib_result.cap_415c_reached
    }

    logger.debug(f"Processed period {period_row['period_index']}: "
                f"gross=${gross_pay:,.2f}, take_home=${final_take_home:,.2f}")

    return period_data


def _process_rsu_vest(engines: Dict[str, Any], scheduled: tuple) -> Optional[Any]:
    """Process one scheduled RSU vest, logging and skipping it on error.

    Args:
        engines: Dictionary of engines
        scheduled: (vest_date, grant, shares, percentage) from scheduled_vests_for_year

    Returns:
        RSUVest, or None if processing failed
    """
    vest_date, grant, shares, percentage = scheduled
    try:
        return engines["rsu_engine"].process_vest(grant, vest_date, shares, percentage)
    except Exception as e:
        logger.error(f"Error processing vest for {grant.grant_id} on {vest_date}: {e}")
        return None


def summarize_compensation(ledger_events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Total compensation for a year: every paycheck dollar plus RSU vests.

    Pay is base pay, sign-on, bonuses and awards, and relocation as booked in
    the ledger.
    Vests count at FMV on the vest date. Vests with no price yet count at the
    latest close the ledger booked them at (``rsu_projection_price``), and a
    projected vest without any market data has no value. The employer 401(k)
    match is reported alongside but not counted in ``total_comp``.
    """
    def total(category: str) -> float:
        return sum(e.get("gross_amount") or 0.0 for e in ledger_events if e.get("category") == category)

    projected = [e for e in ledger_events
                 if e.get("category") == "rsu_projected" and e.get("gross_amount") is not None]
    comp = {
        "base_pay": total("wages"),
        "sign_on": total("sign_on"),
        "bonuses": total("bonus"),
        "relocation": total("relocation"),
        "rsu_vested": total("rsu_vest"),
        "rsu_projected_value": total("rsu_projected") if projected else None,
        "rsu_projection_price": projected[0].get("fmv") if projected else None,
    }
    comp["total_comp"] = (
        comp["base_pay"] + comp["sign_on"] + comp["bonuses"] + comp["relocation"]
        + comp["rsu_vested"] + (comp["rsu_projected_value"] or 0.0)
    )
    comp["employer_401k_match"] = sum(e.get("employer_match") or 0.0 for e in ledger_events)
    return comp


# Ledger category -> income source label in the tax returns
TAX_SOURCES = {
    "wages": "Paychecks",
    "sign_on": "Sign-on bonus",
    "bonus": "Bonuses & awards",
    "relocation": "Relocation",
    "rsu_vest": "RSU vests",
    "rsu_projected": "RSU vests (projected)",
}


def _estimate_year_taxes(config: AppConfig, engines: Dict[str, Any], year_results: Dict[str, Any],
                         year: int, prior: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Estimate the year's federal and CA returns from its ledger.

    ``prior`` is last year's estimate (its CA refund can be federal income
    this year). Returns None (with a warning) when the filing status or state
    isn't supported, or python-taxes has no annual data near ``year``.
    """
    status = FILING_STATUS.get(config.taxes.federal.filing_status)
    if status is None or config.taxes.state.code.upper() != "CA":
        logger.warning(
            f"Tax estimate skipped: needs a CA return filed single, jointly or as head of "
            f"household (got {config.taxes.federal.filing_status}, {config.taxes.state.code})"
        )
        return None

    def by_source(col: str) -> Dict[str, float]:
        """Column totals per income source, in cents per row like the ledger TOTAL."""
        totals = {}
        for category, source in TAX_SOURCES.items():
            amounts = [round(e.get(col) or 0.0, 2) for e in year_results["ledger_events"]
                       if e.get("category") == category]
            if amounts:
                totals[source] = round(sum(amounts), 2)
        return totals

    inputs = ReturnInputs(
        wages=by_source("taxable_wages"),
        federal_withheld=by_source("federal_withholding"),
        state_withheld=by_source("state_withholding"),
        medicare_wages=engines["tax_engine"].ytd_medicare_wages,
        vpdi=year_results["year_summary"]["taxes"]["total_ca_voluntary"],
        social_security=year_results["year_summary"]["taxes"]["total_social_security"],
        medicare_withheld=year_results["year_summary"]["taxes"]["total_medicare"],
        gross_pay=year_results["year_summary"]["payroll"]["total_gross_pay"],
    )
    try:
        return estimate_returns(inputs, status, year, prior=prior)
    except ValueError as e:
        logger.warning(f"Tax estimate skipped for {year}: {e}")
        return None


def _generate_year_summary_from_ledger(
    ledger_events: List[Dict[str, Any]],
    espp_purchases: List,
    rsu_vests: List,
    engines: Dict[str, Any],
    dp: int = 2,
) -> Dict[str, Any]:
    """Generate year summary derived from money ledger events (single source of truth).

    Args:
        ledger_events: Money ledger events (the canonical data)
        espp_purchases: ESPP purchases (for metadata)
        rsu_vests: RSU vests (for metadata)
        engines: Dictionary of engines (for engine summaries)
        dp: Decimal places for rounding (must match write_money_ledger)

    Returns:
        Year summary dictionary
    """
    def _safe_sum(values):
        """Sum values, rounding each to dp first (matches write_money_ledger TOTAL logic)."""
        total = round(sum(round(v, dp) for v in values if v is not None and v != ""), dp)
        return 0.0 if total == 0 else total  # avoid -0.0

    # Sum ledger event columns (same logic as write_money_ledger TOTAL row)
    sum_cols = [
        "gross_amount", "pretax_401k", "employer_match",
        "taxable_wages", "social_security", "medicare",
        "federal_withholding", "state_withholding", "ca_voluntary_tax",
        "total_tax_paid", "post_tax_pay",
        "roth_401k", "aftertax_401k", "espp_contrib", "rsu_tax_refund", "espp_refund", "net_amount",
    ]
    totals = {col: _safe_sum(e.get(col) for e in ledger_events) for col in sum_cols}

    total_income = totals["gross_amount"]
    total_taxes = totals["total_tax_paid"]
    total_net = totals["net_amount"]
    effective_tax_rate = total_taxes / total_income if total_income > 0 else 0.0

    # RSU metadata
    actual_rsu = [v for v in rsu_vests if not v.is_projected]
    projected_rsu = [v for v in rsu_vests if v.is_projected]

    # ESPP metadata
    actual_espp = [p for p in espp_purchases if not p.is_pending]
    pending_espp = [p for p in espp_purchases if p.is_pending]

    # Engine summaries
    contrib_summary = engines["contrib_engine"].get_ytd_summary()
    tax_summary = engines["tax_engine"].get_ytd_summary()
    espp_summary = engines["espp_engine"].get_ytd_summary()

    return {
        "payroll": {
            "total_gross_pay": totals["gross_amount"],
            "total_taxable_wages": totals["taxable_wages"],
            "total_pretax_401k": totals["pretax_401k"],
            "total_roth_401k": totals["roth_401k"],
            "total_aftertax_401k": totals["aftertax_401k"],
            "total_employer_match": totals["employer_match"],
            "total_espp_contrib": totals["espp_contrib"],
            "total_net_cash": totals["post_tax_pay"],
            "total_final_take_home": totals["net_amount"],
        },
        "taxes": {
            "total_federal": totals["federal_withholding"],
            "total_state": totals["state_withholding"],
            "total_social_security": totals["social_security"],
            "total_medicare": totals["medicare"],
            "total_ca_voluntary": totals["ca_voluntary_tax"],
            "total_tax_paid": totals["total_tax_paid"],
        },
        "rsu": {
            "total_gross_value": sum(v.gross_amount for v in actual_rsu if v.gross_amount),
            "total_tax_paid": sum(v.total_tax_paid for v in actual_rsu if v.total_tax_paid),
            "total_net_value": sum(v.net_cash_value for v in actual_rsu if v.net_cash_value),
            "vests_count": len(actual_rsu),
            "projected_vests_count": len(projected_rsu),
            "projected_shares": sum(v.shares_vested for v in projected_rsu),
        },
        "espp": {
            "total_contributions": sum(p.contributions for p in actual_espp),
            "total_shares": sum(p.shares_purchased for p in actual_espp if p.shares_purchased is not None),
            "total_discount_value": sum(
                p.discount_applied * p.shares_purchased
                for p in actual_espp
                if p.discount_applied is not None and p.shares_purchased is not None
            ),
            "purchases_count": len(actual_espp),
            "pending_purchases_count": len(pending_espp),
            "pending_contributions": sum(p.contributions for p in pending_espp),
        },
        "compensation": summarize_compensation(ledger_events),
        "totals": {
            "total_income": total_income,
            "total_taxes": total_taxes,
            "total_net": total_net,
            "effective_tax_rate": effective_tax_rate,
        },
        "engine_summaries": {
            "contributions": contrib_summary,
            "taxes": tax_summary,
            "espp": espp_summary,
        },
    }


def _log_year_summary(year: int, year_results: Dict[str, Any], 
                     written_files: Dict[str, Any]) -> None:
    """Log year summary information.
    
    Args:
        year: Year processed
        year_results: Year results dictionary
        written_files: Dictionary of written file paths
    """
    summary = year_results["year_summary"]
    
    logger.info(f"Year {year} Summary:")
    logger.info(f"  Total Income: ${summary['totals']['total_income']:,.2f}")
    logger.info(f"  Total Taxes: ${summary['totals']['total_taxes']:,.2f}")
    logger.info(f"  Total Net: ${summary['totals']['total_net']:,.2f}")
    logger.info(f"  Effective Tax Rate: {summary['totals']['effective_tax_rate']:.1%}")
    logger.info(f"  Pay Periods: {len(year_results['periods_data'])}")
    logger.info(f"  RSU Vests: {len(year_results['rsu_vests'])}")
    logger.info(f"  ESPP Purchases: {len(year_results['espp_purchases'])}")
    
    # Log written files
    files_written = [f for f in written_files.values() if f is not None]
    logger.info(f"  Files Written: {len(files_written)}")
    for file_path in files_written:
        logger.info(f"    {file_path}")


def _log_total_comp(total_comp: Dict[int, Dict[str, Any]]) -> None:
    """Log total compensation (paychecks + RSU vests) for each year."""
    if not total_comp:
        return
    logger.info("Total Compensation (paychecks + RSU vests at vest-date FMV):")
    for year, comp in sorted(total_comp.items()):
        rsu = comp["rsu_vested"] + (comp["rsu_projected_value"] or 0.0)
        line = (
            f"  {year}: ${comp['total_comp']:,.2f} = base ${comp['base_pay']:,.2f}"
            f" + sign-on ${comp['sign_on']:,.2f} + bonuses ${comp['bonuses']:,.2f}"
            f" + relocation ${comp['relocation']:,.2f}"
            f" + RSU ${rsu:,.2f}"
        )
        if comp["rsu_projected_value"] is not None:
            line += (f" (${comp['rsu_projected_value']:,.2f} projected at"
                     f" ${comp['rsu_projection_price']:,.2f} latest close)")
        logger.info(line + f"; 401k match ${comp['employer_401k_match']:,.2f} not included")


def _refund_or_owe(amount: float) -> str:
    return f"refund ${amount:,.2f}" if amount >= 0 else f"owe ${-amount:,.2f}"


def _log_tax_estimate(estimates: Dict[int, Optional[Dict[str, Any]]]) -> None:
    """Log each year's estimated refund or balance due (W-2 income only)."""
    rows = {year: est for year, est in estimates.items() if est}
    if not rows:
        return
    logger.info("Tax estimate (W-2 income only):")
    for year, est in sorted(rows.items()):
        logger.info(
            f"  {year}: federal {_refund_or_owe(est['fed_refund_or_owed'])}"
            f" (tax ${est['fed_total_tax']:,.0f} vs ${est['fed_payments']:,.0f} paid,"
            f" {est['fed_deduction_type']} deduction); CA {_refund_or_owe(est['ca_refund_or_owed'])}"
            f" (tax ${est['ca_total_tax']:,.0f} vs ${est['ca_withheld']:,.0f} withheld)"
        )


if __name__ == "__main__":
    # This allows the pipeline to be run directly for testing
    from .main import main
    main()
