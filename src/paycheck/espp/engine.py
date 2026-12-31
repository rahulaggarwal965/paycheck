"""ESPP (Employee Stock Purchase Plan) accrual and purchase engine."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from datetime import date, timedelta
from typing import List, Optional, Dict, Any
import calendar
import logging

from paycheck.money import cents

logger = logging.getLogger(__name__)


@dataclass
class ESPPPurchase:
    """Represents an ESPP purchase transaction."""
    cycle_id: str
    offering_start_date: date
    contributions: float

    # Optional fields (None for pending/future purchases)
    purchase_date: Optional[date] = None
    offering_price: Optional[float] = None
    purchase_day_price: Optional[float] = None
    purchase_price: Optional[float] = None
    discount_applied: Optional[float] = None
    shares_purchased: Optional[float] = None

    # Additional metadata
    lookback_months: int = 0
    fractional_shares_allowed: bool = False
    is_pending: bool = False             # still ahead: priced at the latest close
    carryforward: Optional[float] = None
    refund: float = 0.0                  # paid back on the next paycheck
    carried_in: float = 0.0              # left over from the previous purchase

    @property
    def from_paychecks(self) -> float:
        """Paycheck deductions since the previous purchase."""
        return self.contributions - self.carried_in

    @property
    def cost(self) -> Optional[float]:
        """What the shares cost."""
        if self.shares_purchased is None or self.purchase_price is None:
            return None
        return self.shares_purchased * self.purchase_price

    @property
    def limit_value(self) -> Optional[float]:
        """What the shares count against the annual limit: subscription price x shares."""
        if self.shares_purchased is None or self.offering_price is None:
            return None
        return self.shares_purchased * self.offering_price


def _last_weekday(year: int, month: int) -> date:
    """Last Monday-Friday of a month: a future purchase date."""
    day = date(year, month, calendar.monthrange(year, month)[1])
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


class ESPPEngine:
    """Engine for ESPP contribution accrual and share purchases."""

    def __init__(self, config, price_fetcher):
        """Initialize the ESPP engine.

        Args:
            config: Application configuration object
            price_fetcher: Price fetcher for market data
        """
        self.config = config.payroll.espp
        self.price_fetcher = price_fetcher

        # Tracking
        self.ytd_contributions = 0.0
        self.cycle_contributions = 0.0
        self.carried_in = 0.0  # what the last purchase left for the next one
        self.pending_refunds: List[tuple] = []  # (withdrawal date, balance) not yet paid
        self._withdrawn: set = set()
        self._rejoined: set = set()
        self.ytd_purchase_amount = 0.0
        self.ytd_purchase_fmv = 0.0  # shares bought this year x their subscription price
        self.purchases = []
        self.current_cycle_start = None

        # Store annual limit as instance attribute so it can be updated per year
        self.annual_limit = self.config.annual_limit_usd

        # Track current offering/subscription state (for reset logic)
        self._offering_start_date = None
        self._offering_price = None

        # Plan eligibility date (from first_year_adjustments); contributions
        # cannot start before this even if the offering is already open.
        # Set per-year by the pipeline.
        self.eligibility_date = config.payroll.first_year_adjustments.espp_eligibility_date

        # Validation
        if self.config.enabled and not self.config.offering.first_offer_date:
            raise ValueError("ESPP enabled but no first_offer_date specified")

        logger.info(f"Initialized ESPP engine: enabled={self.config.enabled}, "
                   f"discount={self.config.discount_pct:.1%}, "
                   f"annual_limit=${self.annual_limit:,.0f}")

    def accrue_contribution(self, gross_pay: float, espp_pct: float,
                          period_date: date) -> float:
        """Accrue ESPP contribution for a pay period.

        With ``limit_mode: contribution_usd``, if there is still a purchase
        remaining in the current calendar year, contributions are capped so that
        cycle_contributions + ytd_purchase_amount never exceeds the annual
        limit. Once the limit is reached, withholding stops and the money stays
        in the paycheck. With ``fmv_usd``, payroll always withholds
        the full election; the limit applies at purchase.

        After the last purchase month of the year, contributions accrue freely
        because they belong to the *next* year's purchase cycle.

        Args:
            gross_pay: Gross pay for the period
            espp_pct: ESPP contribution percentage
            period_date: Date of the pay period

        Returns:
            Actual ESPP contribution amount (may be less than desired when
            the annual limit is reached)
        """
        if not self.config.enabled:
            return 0.0

        # Check if eligible: contributions start at the later of the offering
        # opening and the employee's own plan eligibility date.
        gates = [
            d for d in (self.config.offering.first_offer_date, self.eligibility_date)
            if d is not None
        ]
        if gates and period_date < max(gates):
            logger.debug(f"Period {period_date} before ESPP eligibility")
            return 0.0

        if any(w.withdraw_date < period_date and (w.reenroll_date is None or period_date < w.reenroll_date)
               for w in self.config.withdrawals):
            return 0.0

        desired_contribution = cents(gross_pay * espp_pct)

        if desired_contribution <= 0:
            return 0.0

        actual_contribution = desired_contribution

        # If there is a purchase still ahead in this calendar year, cap
        # contributions so the next purchase won't exceed the annual limit.
        # After the last purchase month, contributions flow freely into the
        # next year's cycle.
        has_remaining_purchase = any(
            m >= period_date.month for m in self.config.purchase_months
        )
        if has_remaining_purchase and self.config.limit_mode == "contribution_usd":
            remaining_limit = max(
                0, self.annual_limit - self.ytd_purchase_amount - self.cycle_contributions
            )
            actual_contribution = min(actual_contribution, remaining_limit)

        if actual_contribution <= 0:
            return 0.0

        # Track contributions
        self.ytd_contributions += actual_contribution
        self.cycle_contributions += actual_contribution

        logger.debug(f"ESPP contribution: desired=${desired_contribution:,.2f}, "
                    f"actual=${actual_contribution:,.2f}, "
                    f"YTD=${self.ytd_contributions:,.2f}")

        return actual_contribution

    def process_purchase(self, purchase_month: int, purchase_year: int,
                         project: bool = True) -> Optional[ESPPPurchase]:
        """Process ESPP purchase at end of offering period.

        A purchase still ahead is priced at the latest close and marked
        pending; with ``project=False`` it books the contributions only.

        With ``limit_mode: fmv_usd``, a calendar year's purchases may
        total at most ``annual_limit`` of stock valued at each purchase's
        subscription price. If that limit cuts a purchase short, all the
        contributions left are refunded on the next paycheck; otherwise the
        remainder (less than one share) carries forward to the next purchase.

        Args:
            purchase_month: Month of purchase (1-12)
            purchase_year: Year of purchase
            project: Price a future purchase at the latest close

        Returns:
            ESPPPurchase object if purchase occurred, None otherwise
        """
        if not self.config.enabled or purchase_month not in self.config.purchase_months:
            return None

        # A withdrawal before the purchase date takes the balance out first
        self.withdraw_due(_last_weekday(purchase_year, purchase_month))
        if self.cycle_contributions <= 0:
            return None

        if self.config.limit_mode == "contribution_usd":
            # Cap at annual purchase limit — contributions accrue freely (they may
            # be for next year's purchase), so this is where the IRS limit is enforced.
            usable_contributions = min(
                self.cycle_contributions,
                max(0, self.annual_limit - self.ytd_purchase_amount)
            )
        else:
            usable_contributions = self.cycle_contributions

        if usable_contributions <= 0:
            logger.debug(f"ESPP annual purchase limit reached for {purchase_year}")
            return None

        last_day = calendar.monthrange(purchase_year, purchase_month)[1]
        is_future = date.today() < date(purchase_year, purchase_month, last_day)
        projected_price = self.price_fetcher.get_price_on_or_before(date.today()) if is_future else None
        if is_future and (not project or projected_price is None):
            # Future purchase with no price to project at — book the contributions
            purchase = ESPPPurchase(
                cycle_id=f"{purchase_year}-{purchase_month:02d}",
                offering_start_date=self._offering_start_date or self.config.offering.first_offer_date or date(purchase_year, 1, 1),
                contributions=usable_contributions,
                lookback_months=self.config.offering.lookback_months,
                fractional_shares_allowed=self.config.allow_fractional_shares,
                is_pending=True,
                carried_in=self.carried_in,
            )

            self.purchases.append(purchase)
            self.ytd_purchase_amount += usable_contributions
            self.cycle_contributions = max(0, self.cycle_contributions - usable_contributions)
            self.carried_in = self.cycle_contributions

            logger.info(f"ESPP purchase pending: {purchase.cycle_id}, "
                       f"contributions=${usable_contributions:,.2f}")
            return purchase

        try:
            # Get purchase date and price
            if is_future:
                purchase_date = _last_weekday(purchase_year, purchase_month)
                purchase_day_price = projected_price
            else:
                purchase_date, purchase_day_price = self._get_purchase_date_and_price(
                    purchase_year, purchase_month
                )

            # Get offering start price
            offering_start_date, offering_price = self._get_offering_start_price(
                purchase_date
            )

            # Calculate purchase price with lookback and discount
            purchase_price = self._calculate_purchase_price(
                offering_price, purchase_day_price
            )

            # Calculate shares purchased using usable contributions
            shares_purchased = self._calculate_shares_purchased(purchase_price, usable_contributions)

            refund = 0.0
            if self.config.limit_mode == "fmv_usd":
                # Shares count against the limit at the subscription price
                room = max(0.0, self.annual_limit - self.ytd_purchase_fmv)
                allowed = self._calculate_shares_purchased(offering_price, room + 1e-6)
                if allowed < shares_purchased:
                    shares_purchased = allowed
                    refund = usable_contributions - shares_purchased * purchase_price
                self.ytd_purchase_fmv += shares_purchased * offering_price

            # Create purchase record
            purchase = ESPPPurchase(
                cycle_id=f"{purchase_year}-{purchase_month:02d}",
                offering_start_date=offering_start_date,
                contributions=usable_contributions,
                purchase_date=purchase_date,
                offering_price=offering_price,
                purchase_day_price=purchase_day_price,
                purchase_price=purchase_price,
                discount_applied=min(offering_price, purchase_day_price) - purchase_price,
                shares_purchased=shares_purchased,
                lookback_months=self.config.offering.lookback_months,
                fractional_shares_allowed=self.config.allow_fractional_shares,
                is_pending=is_future,
                refund=refund,
                carried_in=self.carried_in,
            )

            self.purchases.append(purchase)
            self.ytd_purchase_amount += usable_contributions - refund

            # Whole-share remainder carries forward to the next purchase period
            actual_cost = shares_purchased * purchase_price
            self.cycle_contributions = usable_contributions - actual_cost - refund
            purchase.carryforward = self.cycle_contributions
            self.carried_in = self.cycle_contributions

            logger.info(f"ESPP purchase{' (projected)' if is_future else ''}: "
                        f"{shares_purchased:.4f} shares @ ${purchase_price:.2f} on {purchase_date}"
                        + (f", refund ${refund:,.2f}" if refund else ""))

            # Check if the offering/subscription price should reset
            self._check_offering_reset(purchase_date)

            return purchase

        except Exception as e:
            logger.error(f"Error processing ESPP purchase for {purchase_year}-{purchase_month:02d}: {e}")
            return None

    def withdraw_due(self, pay_date: date) -> None:
        """Apply withdrawals and re-enrollments before a paycheck.

        A withdrawal dated before ``pay_date`` empties the balance into
        ``pending_refunds``; a re-enrollment on or before it joins the
        offering starting that day.
        """
        for i, w in enumerate(self.config.withdrawals):
            if i not in self._withdrawn and w.withdraw_date < pay_date:
                self._withdrawn.add(i)
                if self.cycle_contributions > 0:
                    self.pending_refunds.append((w.withdraw_date, self.cycle_contributions))
                    logger.info(f"ESPP withdrawal {w.withdraw_date}: ${self.cycle_contributions:,.2f} refunded")
                self.cycle_contributions = 0.0
                self.carried_in = 0.0
            if (i in self._withdrawn and i not in self._rejoined
                    and w.reenroll_date is not None and w.reenroll_date <= pay_date):
                self._rejoined.add(i)
                self._offering_start_date, self._offering_price = self._first_close_on_or_after(w.reenroll_date)
                logger.info(f"ESPP re-enrolled: offering {self._offering_start_date} "
                            f"at ${self._offering_price:.2f}")

    def _first_close_on_or_after(self, day: date) -> tuple[date, float]:
        """First trading day on or after ``day`` and its close; a day still
        ahead is priced at the latest close."""
        today = date.today()
        for i in range(10):
            check_date = day + timedelta(days=i)
            if check_date > today:
                if check_date.weekday() >= 5:
                    continue
                price = self.price_fetcher.get_price_on_or_before(today)
            else:
                price = self.price_fetcher.get_price(check_date)
            if price is not None:
                return check_date, price
        raise ValueError(f"No price on or after {day}")

    def _get_purchase_date_and_price(self, year: int, month: int) -> tuple[date, float]:
        """Get purchase date and price based on purchase day rule.

        Args:
            year: Purchase year
            month: Purchase month

        Returns:
            Tuple of (purchase_date, price)
        """
        if self.config.purchase_day_rule == "last_trading_day":
            return self.price_fetcher.get_last_trading_day_price(year, month)

        elif self.config.purchase_day_rule == "15th":
            purchase_date = date(year, month, 15)
            price = self.price_fetcher.get_price_on_or_before(purchase_date)
            if price is None:
                raise ValueError(f"No price available for {purchase_date}")
            return purchase_date, price

        elif self.config.purchase_day_rule == "last_day":
            import calendar
            last_day = calendar.monthrange(year, month)[1]
            purchase_date = date(year, month, last_day)
            price = self.price_fetcher.get_price_on_or_before(purchase_date)
            if price is None:
                raise ValueError(f"No price available for {purchase_date}")
            return purchase_date, price

        else:
            raise ValueError(f"Unknown purchase day rule: {self.config.purchase_day_rule}")

    def _get_offering_start_price(self, purchase_date: date) -> tuple[date, float]:
        """Get offering start date and price, accounting for resets.

        On the first resolved purchase the subscription price is initialized
        from the configured first_offer_date (or lookback).  After each
        purchase, _check_offering_reset may lower the subscription price if the
        stock opened the next period at a lower level.

        Args:
            purchase_date: Date of purchase

        Returns:
            Tuple of (offering_start_date, offering_price)
        """
        if self._offering_price is not None:
            return self._offering_start_date, self._offering_price

        # First resolved purchase — initialize from config
        if self.config.offering.first_offer_date:
            offering_start_date = self.config.offering.first_offer_date
        else:
            from dateutil.relativedelta import relativedelta
            offering_start_date = purchase_date - relativedelta(
                months=self.config.offering.lookback_months
            )

        offering_price = self.price_fetcher.get_price_on_or_before(offering_start_date)
        if offering_price is None:
            raise ValueError(f"No price available for offering start date {offering_start_date}")

        self._offering_start_date = offering_start_date
        self._offering_price = offering_price
        return offering_start_date, offering_price

    def _check_offering_reset(self, purchase_date: date) -> None:
        """Check if the subscription price should reset after a purchase.

        If the closing price on the first trading day after a purchase is at or
        below the current subscription price, the offering resets to that
        price (plan section 4(c)). A day still ahead is priced at the latest
        close.
        """
        try:
            check_date, price = self._first_close_on_or_after(purchase_date + timedelta(days=1))
        except ValueError:
            return
        if price <= self._offering_price:
            logger.info(
                f"ESPP offering reset: {check_date} price ${price:.2f} <= "
                f"subscription price ${self._offering_price:.2f}"
            )
            self._offering_start_date = check_date
            self._offering_price = price

    def _calculate_purchase_price(self, offering_price: float,
                                purchase_day_price: float) -> float:
        """Calculate purchase price with lookback and discount.

        Args:
            offering_price: Price at offering start
            purchase_day_price: Price on purchase day

        Returns:
            Purchase price after discount
        """
        # Lookback: use lower of offering price or purchase day price
        base_price = min(offering_price, purchase_day_price)

        # Apply discount; the plan rounds the price up to the cent (Form 3922 box 5)
        discounted = Decimal(str(round(base_price * (1 - self.config.discount_pct), 6)))
        purchase_price = float(discounted.quantize(Decimal("0.01"), rounding=ROUND_CEILING))

        logger.debug(f"Purchase price calculation: offering=${offering_price:.2f}, "
                    f"purchase_day=${purchase_day_price:.2f}, "
                    f"base=${base_price:.2f}, "
                    f"discount={self.config.discount_pct:.1%}, "
                    f"final=${purchase_price:.2f}")

        return purchase_price

    def _calculate_shares_purchased(self, purchase_price: float, contributions: float) -> float:
        """Calculate number of shares purchased.

        Args:
            purchase_price: Price per share
            contributions: Contribution amount to use for purchase

        Returns:
            Number of shares purchased
        """
        if purchase_price <= 0:
            return 0.0

        shares = contributions / purchase_price

        if not self.config.allow_fractional_shares:
            shares = int(shares)  # Truncate to whole shares

        return shares

    def get_cycle_status(self) -> Dict[str, Any]:
        """Get current cycle status.

        Returns:
            Dictionary with cycle information
        """
        return {
            "cycle_contributions": self.cycle_contributions,
            "ytd_contributions": self.ytd_contributions,
            "ytd_purchase_amount": self.ytd_purchase_amount,
            "remaining_annual_limit": max(0, self.annual_limit - self.ytd_purchase_amount),
            "annual_limit_reached": self.ytd_purchase_amount >= self.annual_limit,
            "next_purchase_months": [
                month for month in self.config.purchase_months
            ]
        }

    def get_purchases_for_year(self, year: int) -> List[ESPPPurchase]:
        """Get all purchases for a specific year.

        Uses cycle_id for year filtering (not purchase_date which may be None).

        Args:
            year: Year to get purchases for

        Returns:
            List of purchases in the specified year
        """
        return [p for p in self.purchases if p.cycle_id.startswith(f"{year}-")]

    def reset_ytd(self) -> None:
        """Reset year-to-date tracking (for new tax year).
        Note: cycle_contributions are NOT reset because ESPP purchase cycles
        span across calendar years (e.g., Aug 2025 contributions used for Feb 2026 purchase).
        """
        self.ytd_contributions = 0.0
        self.ytd_purchase_amount = 0.0
        self.ytd_purchase_fmv = 0.0

    def get_ytd_summary(self) -> Dict[str, Any]:
        """Get year-to-date summary.

        Returns:
            Dictionary with YTD totals and statistics
        """
        actual_purchases = [p for p in self.purchases if not p.is_pending]
        total_shares = sum(p.shares_purchased for p in actual_purchases if p.shares_purchased is not None)
        total_discount = sum(
            p.discount_applied * p.shares_purchased
            for p in actual_purchases
            if p.discount_applied is not None and p.shares_purchased is not None
        )

        return {
            "ytd_contributions": self.ytd_contributions,
            "cycle_contributions": self.cycle_contributions,
            "ytd_purchase_amount": self.ytd_purchase_amount,
            "total_purchases": len(actual_purchases),
            "total_shares_purchased": total_shares,
            "total_discount_value": total_discount,
            "remaining_annual_limit": max(0, self.annual_limit - self.ytd_purchase_amount),
            "annual_limit_reached": self.ytd_purchase_amount >= self.annual_limit
        }
