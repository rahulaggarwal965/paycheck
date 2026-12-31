"""Optimal 401k and ESPP contribution schedule optimizer.

Computes balanced contribution rates that maximize per-period take-home pay
while hitting annual contribution targets, subject to 1% increment constraint.
"""

import math
import logging
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from paycheck.money import cents

logger = logging.getLogger(__name__)


# ── Shared Helpers ─────────────────────────────────────────────────────────


def _compute_annual_match(deferrals: float, config: Any) -> float:
    """Compute total annual employer match for a given deferral amount.

    Mirrors ContributionEngine._compute_total_match logic.
    """
    match_config = config.payroll.employer_match
    if match_config.mode == "none" or not match_config.tiers:
        return 0.0

    total_match = 0.0
    remaining = deferrals
    for tier in match_config.tiers:
        if remaining <= 0:
            break
        tier_amount = min(remaining, tier.up_to_usd)
        total_match += tier_amount * tier.match_rate
        remaining -= tier_amount
    return total_match


def _resolve_desired_dollar(
    desired_config, fallback_from_rates: float, limit: float
) -> float:
    """Resolve a desired_contributions field to a dollar target.

    Args:
        desired_config: None, "limit", or a dollar amount.
        fallback_from_rates: Derived target when desired_config is None.
        limit: Applicable cap (402g, 415c space, or ESPP limit).
    """
    if desired_config is None:
        return fallback_from_rates
    if desired_config == "limit":
        return limit
    return min(float(desired_config), limit)


def _assign_rates(
    remaining: float,
    gross_list: List[float],
    min_pct: float = 0.0,
    max_pct: float = 1.0,
    prefer_overshoot: bool = True,
) -> Tuple[List[float], float]:
    """Assign per-period rates in 1% increments to distribute remaining dollars.

    Uses base_pct for most periods and base_pct + 1% for some periods at the
    START. Front-loads higher rates.

    Args:
        remaining: Dollar amount to distribute.
        gross_list: Gross pay for each modifiable period.
        min_pct: Minimum allowed percentage (e.g. 0.01 for ESPP).
        max_pct: Maximum allowed percentage (e.g. 0.25 for ESPP).
        prefer_overshoot: If True (401k), ensure total >= remaining so cap
            enforcement handles the final adjustment. If False (ESPP),
            minimize |total - remaining| since there's no per-period cap
            enforcement and overflow is wasted.

    Returns:
        Tuple of (per-period rate list, total dollars assigned).
    """
    n = len(gross_list)
    if n == 0 or remaining <= 0:
        floor_rates = [min_pct] * n
        floor_total = sum(min_pct * g for g in gross_list)
        return floor_rates, floor_total

    total_gross = sum(gross_list)
    ideal_pct = remaining / total_gross
    base_pct = math.floor(ideal_pct * 100) / 100.0  # Round down to nearest 1%
    base_pct = max(min_pct, min(base_pct, max_pct))
    high_pct = base_pct + 0.01

    if high_pct > max_pct:
        # Can't go above max — use max for all periods
        return [max_pct] * n, sum(max_pct * g for g in gross_list)

    # Compute total at base rate
    total_at_base = sum(base_pct * g for g in gross_list)

    # How much shortfall do we need to fill with high_pct periods?
    shortfall = remaining - total_at_base

    # Guard against float rounding: if shortfall is negligible (< 1 cent),
    # base_pct alone is sufficient — no high periods needed.
    if shortfall < 0.01:
        return [base_pct] * n, total_at_base

    # Greedily assign high_pct to periods at the START (front-load).
    rates = [base_pct] * n
    assigned_extra = 0.0
    high_count = 0

    for i in range(n):
        if assigned_extra >= shortfall:
            break
        rates[i] = high_pct
        assigned_extra += 0.01 * gross_list[i]
        high_count = i + 1

    total_with_overshoot = total_at_base + assigned_extra

    if prefer_overshoot:
        # 401k mode: always overshoot, cap enforcement handles final period
        return rates, total_with_overshoot

    # ESPP mode: pick whichever of undershoot/overshoot is closer to target.
    if high_count > 0:
        undershoot_extra = assigned_extra - 0.01 * gross_list[high_count - 1]
        total_with_undershoot = total_at_base + undershoot_extra
        overshoot_gap = total_with_overshoot - remaining
        undershoot_gap = remaining - total_with_undershoot

        if undershoot_gap <= overshoot_gap:
            rates_under = [base_pct] * n
            for i in range(high_count - 1):
                rates_under[i] = high_pct
            return rates_under, total_with_undershoot

    return rates, total_with_overshoot


def _hold_rate_where_cap_binds(
    rates: List[float],
    slot_gross: List[float],
    opt_idx: set,
    target: float,
    already: float = 0.0,
) -> None:
    """Keep the previous rate on optimizer slots that reach the cap either way.

    Payroll stops contributing once the cap is hit, so from the paycheck that
    reaches it onward a lower rate changes no dollars. It only adds an
    election change, plus another to undo it next year. Call this only when
    ``target`` is the cap payroll actually enforces.

    Mutates ``rates`` in place.
    """
    contributed = already
    for i, rate in enumerate(rates):
        room = target - contributed
        if (
            i in opt_idx and i > 0 and rates[i - 1] > rate
            and rate * slot_gross[i] >= room - 0.005
        ):
            rate = rates[i] = rates[i - 1]
        contributed += rate * slot_gross[i]


def _floor_to_pct_increment(amount: float, gross: float) -> float:
    """Convert a dollar amount to a rate, rounded DOWN to a 1% increment.

    Rounding down guarantees the resulting contribution never exceeds the
    dollar amount it was derived from, so a take-home floor can't be breached
    by the rate quantisation itself.
    """
    if gross <= 0 or amount <= 0:
        return 0.0
    return max(0.0, min(1.0, math.floor(amount / gross * 100) / 100.0))


def _apply_take_home_floor(
    roth_rates: List[float],
    aftertax_rates: List[float],
    rate_caps: List[float],
    roth_opt_idx: set,
    aftertax_opt_idx: set,
) -> None:
    """Trim optimizer-assigned rates so each slot's combined rate fits its cap.

    ``rate_caps[i]`` is the largest fraction of gross that Roth + after-tax can
    take from slot ``i`` while leaving take-home at or above the floor.

    After-tax is trimmed first: it is the least tax-advantaged of the two and
    Roth capacity is bounded by the scarcer 402(g) cap. Only slots the optimizer
    chose are modified — explicitly configured rates are left alone.

    Mutates ``roth_rates`` and ``aftertax_rates`` in place.
    """
    for i, cap in enumerate(rate_caps):
        if roth_rates[i] + aftertax_rates[i] <= cap:
            continue

        if i in aftertax_opt_idx:
            aftertax_rates[i] = _floor_to_pct_increment(
                max(0.0, cap - roth_rates[i]), 1.0
            )

        if roth_rates[i] + aftertax_rates[i] > cap and i in roth_opt_idx:
            roth_rates[i] = _floor_to_pct_increment(
                max(0.0, cap - aftertax_rates[i]), 1.0
            )


def _redistribute_shortfall(
    rates: List[float],
    other_rates: List[float],
    slot_gross: List[float],
    rate_caps: List[float],
    target: float,
    opt_idx: set,
) -> None:
    """Push a target the floor could not fund into slots that still have room.

    Trimming one slot to protect its take-home shouldn't cost the whole annual
    target when later paychecks can absorb the difference. Adds 1% at a time to
    the eligible slot with the *lowest* current rate, which keeps the schedule
    close to uniform — topping up whichever slot yields the most dollars instead
    would dump everything on the largest paycheck and starve the rest.

    Mutates ``rates`` in place.
    """
    assigned = sum(rates[i] * slot_gross[i] for i in range(len(rates)))

    while assigned < target - 0.01:
        best, best_key = None, None
        for i in opt_idx:
            if rates[i] + other_rates[i] + 0.01 > rate_caps[i] + 1e-9:
                continue
            # Lowest rate first; break ties toward the bigger slot so the
            # remaining gap closes faster.
            key = (rates[i], -slot_gross[i])
            if best_key is None or key < best_key:
                best, best_key = i, key

        if best is None:
            return

        rates[best] += 0.01
        assigned += 0.01 * slot_gross[best]


def _get_cycle_for_period(
    pay_date: date, purchase_months: List[int]
) -> Tuple[int, int]:
    """Map a pay period to its ESPP purchase cycle.

    Returns (purchase_year, purchase_month) for the next purchase that this
    period's contributions feed into.
    """
    month = pay_date.month
    for pm in purchase_months:
        if month <= pm:
            return (pay_date.year, pm)
    # Wraps to first purchase month of next year
    return (pay_date.year + 1, purchase_months[0])


def _compute_gross_per_period(
    salary_per_period: List[float], pay_frequency: str
) -> List[float]:
    """Compute gross pay per period from salary list and frequency, in whole cents as paid."""
    divisor = {"semimonthly": 24, "biweekly": 26, "monthly": 12}[pay_frequency]
    return [cents(s / divisor) for s in salary_per_period]


def _parse_schedule_field(val, num_periods: int) -> List[Optional[float]]:
    """Parse a schedule field into per-period values.

    Returns:
        List of length num_periods. None = optimal, float = fixed.
    """
    if val == "optimal":
        return [None] * num_periods
    if isinstance(val, (int, float)):
        return [float(val)] * num_periods
    # List — may contain interleaved "optimal" markers
    result: List[Optional[float]] = []
    for item in val:
        result.append(None if item == "optimal" else float(item))
    # Extend to num_periods: repeat last value (None stays None)
    if len(result) < num_periods:
        last = result[-1] if result else 0.0
        result += [last] * (num_periods - len(result))
    return result[:num_periods]


# ── ESPP Optimizer (Purchase-Year Grouping) ────────────────────────────────


def _assign_espp_rates(
    slots: List[Tuple[float, Optional[float], Any]],
    target: float,
    prev_rate: Optional[float],
    max_pct: float,
    hold_at_cap: bool,
) -> List[float]:
    """Resolve one purchase year's ESPP rates paycheck by paycheck.

    ``slots`` are ``(gross, fixed rate or None, purchase period)`` in pay-date
    order; ``prev_rate`` is the rate on the paycheck just before them. Each
    optimal slot takes the first rate of a fresh front-loaded plan for the
    slots left, but keeps the previous rate instead of lowering when:

    - the plan allows one decrease per purchase period and this period has
      already used it;
    - the plan would lower again later in this period, so lowering now would
      use up the one decrease early;
    - with ``hold_at_cap`` (the target is the plan limit, past which the
      plan stops withholding or refunds the excess on the next paycheck),
      this paycheck reaches the limit at either rate, so lowering changes
      nothing.

    Keeping a higher rate only adds dollars, so the target is still met; the
    re-plan on later slots absorbs the extra.

    Returns:
        Rates for every slot, fixed ones unchanged.
    """
    open_slots = [i for i, (_, rate, _) in enumerate(slots) if rate is None]
    fixed_ahead = sum(g * r for g, r, _ in slots if r is not None)
    contributed = 0.0
    lowered: set = set()
    rates: List[float] = []
    prev = prev_rate

    for i, (gross, fixed, period) in enumerate(slots):
        room = target - contributed
        if fixed is not None:
            rate = fixed
            fixed_ahead -= gross * fixed
        else:
            ahead = [j for j in open_slots if j >= i]
            plan, _ = _assign_rates(
                max(0.0, room - fixed_ahead), [slots[j][0] for j in ahead],
                min_pct=0.01, max_pct=max_pct, prefer_overshoot=True,
            )
            rate = plan[0]
            if prev is not None and rate < prev:
                lowers_again = any(
                    later < rate
                    for j, later in zip(ahead[1:], plan[1:])
                    if slots[j][2] == period
                )
                no_effect = hold_at_cap and rate * gross >= room - 0.005
                if period in lowered or lowers_again or no_effect:
                    rate = prev

        if prev is not None and rate < prev:
            lowered.add(period)
        contributed += gross * rate
        rates.append(rate)
        prev = rate

    return rates


def _espp_spending_limit(config: Any, year_config: Any) -> float:
    """Most a year's ESPP contributions can spend under the plan's limit.

    With ``limit_mode: fmv_usd`` the limit is stock valued at the subscription
    price, and shares cost at most (1 - discount) of that, so $25,000 caps
    spending at $21,250 whatever the stock does.
    """
    limit = year_config.espp_annual_limit_usd
    if config.payroll.espp.limit_mode == "fmv_usd":
        return limit * (1 - config.payroll.espp.discount_pct)
    return limit


def resolve_espp_optimal(
    config: Any,
    year_configs: Dict[int, Any],
    salary_per_period: Dict[int, List[float]],
    pay_dates: Dict[int, List[date]],
) -> Dict[int, List[float]]:
    """Resolve ESPP 'optimal' rates across all years jointly.

    Groups periods by purchase year so cross-year and in-year periods
    sharing the same purchases get one spending cap.

    Args:
        config: Full AppConfig.
        year_configs: Pre-resolved YearConfig per year.
        salary_per_period: Per-year salary lists.
        pay_dates: Per-year pay date lists.

    Returns:
        Dict mapping calendar_year -> resolved espp_pct list.
        Only includes years that had "optimal" markers.
    """
    espp_config = config.payroll.espp
    if not espp_config.enabled:
        return {}

    purchase_months = sorted(espp_config.purchase_months)
    max_pct = espp_config.max_contribution_pct
    pay_frequency = config.calendar.pay_frequency
    periods_per_year = {"semimonthly": 24, "biweekly": 26, "monthly": 12}[pay_frequency]

    # Step 1: Parse schedules and build flat period list, in pay-date order
    # Each entry: (calendar_year, period_index, gross, rate_or_None,
    #              (purchase_year, purchase_month))
    all_periods: List[Tuple[int, int, float, Optional[float], Tuple[int, int]]] = []
    # Track which calendar years have any optimal markers
    years_with_optimal: set = set()
    # Store parsed schedules for building results
    parsed_schedules: Dict[int, List[Optional[float]]] = {}

    for cy in sorted(config.calendar.years):
        yc = year_configs[cy]
        gross_list = _compute_gross_per_period(salary_per_period[cy], pay_frequency)
        parsed = _parse_schedule_field(yc.contribution_schedule.espp_pct, len(gross_list))
        parsed_schedules[cy] = parsed

        has_optimal = any(v is None for v in parsed)
        if has_optimal:
            years_with_optimal.add(cy)

        for i, (gross, rate) in enumerate(zip(gross_list, parsed)):
            cycle = _get_cycle_for_period(pay_dates[cy][i], purchase_months)
            all_periods.append((cy, i, gross, rate, cycle))

    if not years_with_optimal:
        return {}

    # Step 2: Group by purchase year. Each group is a contiguous run of
    # paychecks, so sorted purchase years walk them in pay-date order.
    by_purchase_year: Dict[int, List[Tuple[int, int, float, Optional[float], Tuple[int, int]]]] = {}
    for entry in all_periods:
        by_purchase_year.setdefault(entry[4][0], []).append(entry)

    # Step 3: Resolve each purchase year
    # Track resolved rates: (cy, idx) -> rate
    resolved: Dict[Tuple[int, int], float] = {}
    last_resolved_spending = 0.0
    last_hold_at_cap = True
    # Rate on the paycheck before the current group: lowering from it counts
    # against the first purchase period's one allowed decrease.
    prev_rate: Optional[float] = None

    for py in sorted(by_purchase_year.keys()):
        periods = by_purchase_year[py]
        has_any_optimal = any(rate is None for _, _, _, rate, _ in periods)

        if not has_any_optimal:
            # All fixed — nothing to resolve, but track spending for proxy
            if py in year_configs:
                total_spending = sum(gross * rate for _, _, gross, rate, _ in periods)
                last_resolved_spending = min(
                    total_spending, _espp_spending_limit(config, year_configs[py])
                )
            prev_rate = periods[-1][3]
            continue

        if py in year_configs:
            # Purchase year is in config — use its spending cap
            py_yc = year_configs[py]
            dc_espp = py_yc.desired_contributions.espp
            annual_limit = _espp_spending_limit(config, py_yc)

            # Validate: optimal requires desired_contributions.espp
            if dc_espp is None:
                # Find which calendar year has the optimal marker for error message
                opt_years = set(cy for cy, _, _, rate, _ in periods if rate is None)
                raise ValueError(
                    f"ESPP schedule in year(s) {opt_years} uses 'optimal' for periods "
                    f"feeding purchase year {py}, but desired_contributions.espp is not "
                    f"set for year {py}. Set it to a dollar amount or 'limit'."
                )

            if dc_espp == "limit":
                spending_cap = annual_limit
            else:
                spending_cap = min(float(dc_espp), annual_limit)

            # Dollars past the plan limit buy nothing: the plan stops withholding
            # or refunds them on the next paycheck. Not so for a smaller target.
            hold_at_cap = spending_cap >= annual_limit - 0.01
            slots: List[Tuple[float, Optional[float], Any]] = [
                (gross, rate, cycle) for _, _, gross, rate, cycle in periods
            ]
            rates = _assign_espp_rates(slots, spending_cap, prev_rate, max_pct, hold_at_cap)

            fixed_total = sum(g * r for g, r, _ in slots if r is not None)
            assigned = sum(g * r for (g, fixed, _), r in zip(slots, rates) if fixed is None)
            last_resolved_spending = min(fixed_total + assigned, annual_limit)
            last_hold_at_cap = hold_at_cap

            logger.info(
                f"ESPP purchase year {py}: cap=${spending_cap:,.2f}, "
                f"fixed=${fixed_total:,.2f}, "
                f"remaining=${max(0.0, spending_cap - fixed_total):,.2f}, "
                f"assigned=${assigned:,.2f}"
            )

        else:
            # Purchase year beyond config — use annual proxy from latest resolved PY
            proxy_amount = last_resolved_spending if last_resolved_spending > 0 else 0.0

            opt_gross = [gross for _, _, gross, rate, _ in periods if rate is None]
            if proxy_amount <= 0:
                # Set to minimum
                rates = [0.01 if rate is None else rate for _, _, _, rate, _ in periods]
            else:
                # Spread the proxy over a full year of optimal paychecks at
                # their average gross; only the real ones are kept.
                avg_gross = sum(opt_gross) / len(opt_gross)
                padding = max(0, periods_per_year - len(opt_gross))
                slots = [
                    (avg_gross if rate is None else gross, rate, cycle)
                    for _, _, gross, rate, cycle in periods
                ]
                slots += [(avg_gross, None, None)] * padding
                fixed_total = sum(g * r for g, r, _ in slots if r is not None)
                rates = _assign_espp_rates(
                    slots, proxy_amount + fixed_total, prev_rate, max_pct, last_hold_at_cap,
                )[:len(periods)]

            logger.info(
                f"ESPP purchase year {py} (proxy): amount=${proxy_amount:,.2f}, "
                f"periods={len(opt_gross)}"
            )

        for (cy, idx, _, rate, _), new_rate in zip(periods, rates):
            if rate is None:
                resolved[(cy, idx)] = new_rate
        prev_rate = rates[len(periods) - 1]

    # Step 4: Build per-calendar-year rate lists
    result: Dict[int, List[float]] = {}
    for cy in sorted(years_with_optimal):
        parsed = parsed_schedules[cy]
        rates = []
        for i, rate in enumerate(parsed):
            if rate is not None:
                rates.append(rate)
            else:
                rates.append(resolved.get((cy, i), 0.01))
        result[cy] = rates

    return result


# ── 401k Optimizer (Per-Year) ──────────────────────────────────────────────


def resolve_401k_optimal(
    year_config: Any,
    config: Any,
    year: int,
    salary_per_period: List[float],
    pay_frequency: str,
    net_cash_fn: Optional[Any] = None,
    min_take_home: float = 0.0,
    sign_on_gross: float = 0.0,
    sign_on_pcts: Optional[Dict[str, Any]] = None,
    sign_on_net_cash: Optional[float] = None,
) -> Any:
    """Resolve "optimal" markers in 401k contribution schedule fields.

    Called per-year before the pipeline processes periods. ESPP is expected
    to be already resolved (by resolve_espp_optimal) or all-fixed.

    Args:
        net_cash_fn: ``fn(idx, gross, pretax_amount) -> net cash`` for a period.
            Required to enforce ``min_take_home``; when omitted the floor is
            skipped.
        min_take_home: Floor on per-period take-home pay.
        sign_on_gross: Sign-on bonus amount, if one is paid this year.
        sign_on_pcts: Sign-on percentages keyed ``pretax``/``roth``/``aftertax``.
            A float is a fixed rate whose dollars are deducted from the annual
            target up front; ``"optimal"`` ties the bonus to the first
            paycheck's rate, folding the bonus into the contribution budget.
        sign_on_net_cash: Cash the bonus yields after withholding, used to cap
            a tied rate so the bonus payout also respects the floor.

    Returns:
        Tuple of (ContributionSchedule with "optimal" replaced by floats,
        dict of resolved sign-on percentages).
    """
    from paycheck.config_models import ContributionSchedule

    schedule = year_config.contribution_schedule
    dc = year_config.desired_contributions
    limits = year_config.limits
    num_periods = len(salary_per_period)
    gross_list = _compute_gross_per_period(salary_per_period, pay_frequency)

    cap_402g = float(limits.irs_402g_employee_deferral)
    cap_415c = limits.irs_415c_annual_additions
    include_employer = limits.include_employer_in_415c

    # A sign-on percentage set to "optimal" tracks the first paycheck's rate, so
    # the bonus is funded at that same rate. Modelling it as extra gross behind
    # slot 0 makes one rate cover both, and folds the bonus into the budget.
    pcts = sign_on_pcts or {}
    has_bonus = sign_on_gross > 0 and num_periods > 0
    tied = {
        field: has_bonus and pcts.get(field) == "optimal"
        for field in ("pretax", "roth", "aftertax")
    }
    fixed_sign_on = {
        field: (
            sign_on_gross * float(pcts.get(field) or 0.0)
            if has_bonus and pcts.get(field) != "optimal" else 0.0
        )
        for field in ("pretax", "roth", "aftertax")
    }

    def _slot_gross(field: str) -> List[float]:
        """Gross backing each rate slot, with the bonus folded into slot 0 when tied."""
        slots = list(gross_list)
        if tied[field]:
            slots[0] += sign_on_gross
        return slots

    # Parse each 401k field
    pretax_parsed = _parse_schedule_field(schedule.pretax_401k_pct, num_periods)
    roth_parsed = _parse_schedule_field(schedule.roth_401k_pct, num_periods)
    aftertax_parsed = _parse_schedule_field(schedule.aftertax_401k_pct, num_periods)

    # Validate: "optimal" requires corresponding desired_contributions field
    for parsed, sched_name, dc_val, dc_name in [
        (pretax_parsed, "pretax_401k_pct", dc.pretax_401k, "pretax_401k"),
        (roth_parsed, "roth_401k_pct", dc.roth_401k, "roth_401k"),
        (aftertax_parsed, "aftertax_401k_pct", dc.aftertax_401k, "aftertax_401k"),
    ]:
        if any(v is None for v in parsed) and dc_val is None:
            raise ValueError(
                f"contribution_schedule.{sched_name} uses 'optimal' but "
                f"desired_contributions.{dc_name} is not set. "
                f"Set it to a dollar amount or 'limit'."
            )

    # Compute rate-derived fallbacks (extrapolate last fixed rate for optimal periods)
    def _rate_derived_total(parsed: List[Optional[float]]) -> float:
        last_fixed = 0.0
        total = 0.0
        for i, rate in enumerate(parsed):
            if rate is not None:
                total += gross_list[i] * rate
                last_fixed = rate
            else:
                total += gross_list[i] * last_fixed
        return total

    fallback_pretax = _rate_derived_total(pretax_parsed)
    fallback_roth = _rate_derived_total(roth_parsed)
    fallback_aftertax = _rate_derived_total(aftertax_parsed)

    # Resolve dollar targets
    raw_pretax = _resolve_desired_dollar(dc.pretax_401k, fallback_pretax, cap_402g)
    raw_roth = _resolve_desired_dollar(dc.roth_401k, fallback_roth, cap_402g)

    # Cap to 402(g)
    total_deferral = raw_pretax + raw_roth
    if total_deferral > cap_402g:
        ratio = cap_402g / total_deferral
        target_pretax = raw_pretax * ratio
        target_roth = raw_roth * ratio
    else:
        target_pretax = raw_pretax
        target_roth = raw_roth

    # The targets are annual totals covering payroll *and* the bonus, so the
    # match follows from them directly.
    projected_match = _compute_annual_match(target_pretax + target_roth, config)

    if include_employer:
        available_415c = cap_415c - target_pretax - target_roth - projected_match
    else:
        available_415c = cap_415c - target_pretax - target_roth

    raw_aftertax = _resolve_desired_dollar(
        dc.aftertax_401k, fallback_aftertax, max(0, available_415c)
    )
    target_aftertax = min(raw_aftertax, max(0, available_415c))

    # Payroll enforces 402(g) on pre-tax + Roth together and 415(c) on the
    # total, so a field can keep its rate past its target only when that
    # target is the whole cap — not a smaller dollar amount, and not one side
    # of a pre-tax/Roth split.
    at_cap = {
        "pretax": target_roth == 0 and abs(target_pretax - cap_402g) < 0.01,
        "roth": target_pretax == 0 and abs(target_roth - cap_402g) < 0.01,
        "aftertax": available_415c > 0 and abs(target_aftertax - available_415c) < 0.01,
    }

    # Resolve each field: fixed contributions + optimal assignment
    def _resolve_field(parsed: List[Optional[float]], target: float,
                       field: str) -> List[float]:
        has_optimal = any(v is None for v in parsed)
        if not has_optimal:
            return [v for v in parsed]  # type: ignore

        slots = _slot_gross(field)
        # A fixed sign-on rate spends part of the target before payroll does.
        fixed_contrib = fixed_sign_on[field] + sum(
            slots[i] * parsed[i] for i in range(num_periods) if parsed[i] is not None
        )
        remaining = max(0.0, target - fixed_contrib)
        opt_indices = [i for i in range(num_periods) if parsed[i] is None]
        opt_gross = [slots[i] for i in opt_indices]
        rates, _ = _assign_rates(remaining, opt_gross, prefer_overshoot=True)

        result = [0.0 if rate is None else rate for rate in parsed]
        for idx, rate in zip(opt_indices, rates):
            result[idx] = rate
        if at_cap[field]:
            _hold_rate_where_cap_binds(
                result, slots, set(opt_indices), target, fixed_sign_on[field]
            )
        return result

    full_pretax = _resolve_field(pretax_parsed, target_pretax, "pretax")
    full_roth = _resolve_field(roth_parsed, target_roth, "roth")
    full_aftertax = _resolve_field(aftertax_parsed, target_aftertax, "aftertax")

    # ESPP: pass through unchanged (already resolved or all-fixed)
    espp_val = schedule.espp_pct

    logger.info(
        f"Resolved 401k 'optimal' for {year}: pretax target=${target_pretax:,.0f}, "
        f"roth target=${target_roth:,.0f}, aftertax target=${target_aftertax:,.0f}"
    )

    # Enforce the take-home floor. Hitting a dollar target is worthless if the
    # resulting paycheck is negative, so contributions get trimmed to fit the
    # cash that is actually available after withholding.
    if net_cash_fn is not None:
        espp_parsed = _parse_schedule_field(espp_val, num_periods)

        # Largest fraction of gross Roth + after-tax can take from each slot
        # while leaving take-home at the floor.
        rate_caps = []
        for i in range(num_periods):
            espp_amt = gross_list[i] * (espp_parsed[i] or 0.0)
            net_cash = net_cash_fn(i, gross_list[i], gross_list[i] * full_pretax[i])
            cap = (net_cash - min_take_home - espp_amt) / gross_list[i]
            rate_caps.append(max(0.0, cap))

        # A tied slot funds the bonus at the same rate, and a bonus taxed at
        # supplemental rates nets far less than a paycheck — so the bonus is
        # usually the binding constraint on that shared rate.
        if sign_on_net_cash is not None and (tied["roth"] or tied["aftertax"]):
            bonus_cap = max(0.0, (sign_on_net_cash - min_take_home) / sign_on_gross)
            rate_caps[0] = min(rate_caps[0], bonus_cap)

        roth_slots = _slot_gross("roth")
        at_slots = _slot_gross("aftertax")
        roth_opt = {i for i in range(num_periods) if roth_parsed[i] is None}
        at_opt = {i for i in range(num_periods) if aftertax_parsed[i] is None}

        planned_roth = sum(roth_slots[i] * full_roth[i] for i in range(num_periods))
        planned_aftertax = sum(
            at_slots[i] * full_aftertax[i] for i in range(num_periods)
        )

        _apply_take_home_floor(
            full_roth, full_aftertax, rate_caps,
            roth_opt_idx=roth_opt, aftertax_opt_idx=at_opt,
        )

        # Recover what the trim cost by moving it to slots with headroom. Roth
        # goes first: its 402(g) room is scarcer and it is the better dollar.
        _redistribute_shortfall(
            full_roth, full_aftertax, roth_slots, rate_caps,
            target_roth - fixed_sign_on["roth"], roth_opt,
        )
        _redistribute_shortfall(
            full_aftertax, full_roth, at_slots, rate_caps,
            target_aftertax - fixed_sign_on["aftertax"], at_opt,
        )

        final_roth = sum(roth_slots[i] * full_roth[i] for i in range(num_periods))
        final_aftertax = sum(
            at_slots[i] * full_aftertax[i] for i in range(num_periods)
        )

        if final_roth < planned_roth - 0.01 or final_aftertax < planned_aftertax - 0.01:
            logger.warning(
                f"{year}: contribution targets trimmed to keep take-home >= "
                f"${min_take_home:,.2f}/period. "
                f"Roth ${planned_roth:,.0f} -> ${final_roth:,.0f}, "
                f"after-tax ${planned_aftertax:,.0f} -> ${final_aftertax:,.0f}. "
                f"Shortfall vs target: "
                f"${(planned_roth - final_roth) + (planned_aftertax - final_aftertax):,.0f}. "
                f"There is not enough take-home pay to fund the requested amounts."
            )

    # Tied sign-on percentages take the first paycheck's resolved rate.
    resolved_sign_on = {
        "pretax": full_pretax[0] if tied["pretax"] else pcts.get("pretax", 0.0),
        "roth": full_roth[0] if tied["roth"] else pcts.get("roth", 0.0),
        "aftertax": full_aftertax[0] if tied["aftertax"] else pcts.get("aftertax", 0.0),
    }
    if any(tied.values()):
        logger.info(
            f"Sign-on 401(k) matched to first paycheck for {year}: "
            f"pretax={resolved_sign_on['pretax']:.1%}, "
            f"roth={resolved_sign_on['roth']:.1%}, "
            f"aftertax={resolved_sign_on['aftertax']:.1%}"
        )

    return ContributionSchedule(
        pretax_401k_pct=full_pretax,
        roth_401k_pct=full_roth,
        aftertax_401k_pct=full_aftertax,
        espp_pct=espp_val,
    ), resolved_sign_on
