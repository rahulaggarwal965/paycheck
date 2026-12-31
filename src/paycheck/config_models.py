"""Pydantic v2 configuration models for the paycheck calculator."""

from datetime import date
from typing import List, Literal, Optional, Union, Dict, Any
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.types import PositiveFloat, PositiveInt


class PersonConfig(BaseModel):
    """Personal information configuration."""
    name: str
    state: str = Field(default="CA", description="State abbreviation")
    filing_status: Literal["single", "married_filing_jointly", "married_filing_separately", "head_of_household"] = "single"
    start_date: date = Field(description="Employment start date")
    birth_year: Optional[int] = Field(default=None, description="Birth year: IRS Table I prices group term life by age on Dec 31 of each year")


class CalendarConfig(BaseModel):
    """Calendar and pay frequency configuration."""
    years: List[int] = Field(description="Years to calculate")
    pay_frequency: Literal["semimonthly", "biweekly", "monthly"] = "semimonthly"
    trading_calendar: str = Field(default="XNYS", description="Trading calendar for market data")
    holidays: str = Field(default="US", description="Holiday calendar")

    @field_validator("years")
    @classmethod
    def validate_years(cls, v):
        if not v:
            raise ValueError("At least one year must be specified")
        return sorted(v)


class MarketDataConfig(BaseModel):
    """Market data provider configuration."""
    provider: Literal["yfinance"] = "yfinance"
    symbol: str = Field(default="", description="Stock symbol")
    price_field: str = Field(default="Adj Close", description="Price field to use")
    session_tz: str = Field(default="US/Eastern", description="Trading session timezone")
    cache_dir: str = Field(default=".cache/prices", description="Cache directory for price data")


class LimitsConfig(BaseModel):
    """IRS contribution limits configuration."""
    irs_402g_employee_deferral: PositiveInt = Field(default=23500, description="402(g) employee deferral limit")
    irs_415c_annual_additions: PositiveInt = Field(default=69000, description="415(c) annual additions limit")
    include_employer_in_415c: bool = Field(default=False, description="Include employer match in 415(c) limit")


class MatchTier(BaseModel):
    """Employer match tier configuration.

    ``up_to_usd`` is the *width* of the tier, not a cumulative threshold.
    Tiers of [1.00 up_to 6000, 0.50 up_to 11000] mean "100% of the first
    $6,000 deferred, then 50% of the next $11,000" — a maximum match of
    $11,500, reached once $17,000 has been deferred.
    """
    match_rate: float = Field(ge=0.0, le=2.0, description="Match rate (e.g., 1.0 for 100%)")
    up_to_usd: PositiveFloat = Field(description="Width of this tier in dollars of employee deferrals (not a cumulative threshold)")


class EmployerMatchConfig(BaseModel):
    """Employer match configuration."""
    mode: Literal["tiers", "none"] = "tiers"
    apply_only_to_employee_deferrals: bool = Field(default=True, description="Match only pretax+Roth deferrals (only True is implemented)")
    tiers: List[MatchTier] = Field(default_factory=list, description="Match tiers")

    @field_validator("apply_only_to_employee_deferrals")
    @classmethod
    def validate_match_base(cls, v):
        # The engine always computes the match from pretax + Roth deferrals.
        # Reject False rather than silently ignoring it.
        if not v:
            raise ValueError(
                "apply_only_to_employee_deferrals=false is not implemented: the "
                "employer match is always computed from pretax + Roth deferrals"
            )
        return v

    @field_validator("tiers")
    @classmethod
    def validate_tiers(cls, v, info):
        if info.data.get("mode") == "tiers" and not v:
            raise ValueError("Tiers must be specified when mode is 'tiers'")
        return v


class ESPPOfferingConfig(BaseModel):
    """ESPP offering configuration."""
    lookback_months: PositiveInt = Field(default=24, description="Lookback period in months")
    first_offer_date: Optional[date] = Field(default=None, description="First offering date")


class ESPPWithdrawal(BaseModel):
    """Withdrawing from the ESPP, and optionally re-enrolling in a later offering."""
    withdraw_date: date = Field(description="Withdraw on this day: paychecks after it deduct nothing, and the balance is refunded on the first paycheck whose payroll run sees the withdrawal")
    reenroll_date: Optional[date] = Field(default=None, description="Join the offering that starts this day (a purchase period's first day), at its first close; paychecks from then on deduct again")


class ESPPConfig(BaseModel):
    """Employee Stock Purchase Plan configuration."""
    enabled: bool = False
    discount_pct: float = Field(default=0.15, ge=0.0, le=0.5, description="Discount percentage")
    annual_limit_usd: PositiveFloat = Field(default=21250, description="Annual purchase limit, measured as limit_mode says")
    limit_mode: Literal["contribution_usd", "fmv_usd"] = Field(default="contribution_usd", description=(
        "contribution_usd: contributions per calendar year, and payroll stops withholding at the limit. "
        "fmv_usd (IRC section 423): shares bought per calendar year x their subscription price; payroll withholds "
        "the full election, and contributions the limit leaves unspent are refunded on the next paycheck"))
    max_contribution_pct: float = Field(default=0.25, ge=0.01, le=1.0, description="Maximum ESPP contribution percentage")
    allow_fractional_shares: bool = False
    purchase_months: List[int] = Field(default=[2, 8], description="Purchase months")
    purchase_day_rule: Literal["last_trading_day", "15th", "last_day"] = "last_trading_day"
    offering: ESPPOfferingConfig = Field(default_factory=ESPPOfferingConfig)
    withdrawals: List[ESPPWithdrawal] = Field(default_factory=list, description="Withdrawals, each with an optional re-enrollment")

    @field_validator("purchase_months")
    @classmethod
    def validate_purchase_months(cls, v):
        if not all(1 <= month <= 12 for month in v):
            raise ValueError("Purchase months must be between 1 and 12")
        return sorted(v)


# A sign-on 401(k) percentage: an explicit rate, or "optimal" to track whatever
# rate the first paycheck uses. The bonus and the first paycheck land at
# essentially the same time, so tying them keeps the deferral rate consistent
# and lets the optimizer count the bonus toward the annual contribution budget.
SignOnPct = Union[float, Literal["optimal"]]


class FirstYearAdjustments(BaseModel):
    """First year adjustments (sign-on bonus, relocation, etc.)."""
    sign_on_bonus: float = Field(default=0.0, ge=0.0, description="Sign-on bonus amount")
    sign_on_pretax_401k_pct: SignOnPct = Field(default=0.0, description="Pre-tax 401(k) pct for the sign-on bonus, or 'optimal' to match the first paycheck")
    sign_on_roth_401k_pct: SignOnPct = Field(default=0.0, description="Roth 401(k) pct for the sign-on bonus, or 'optimal' to match the first paycheck")
    sign_on_aftertax_401k_pct: SignOnPct = Field(default=0.0, description="After-tax 401(k) pct for the sign-on bonus, or 'optimal' to match the first paycheck")

    @field_validator(
        "sign_on_pretax_401k_pct", "sign_on_roth_401k_pct",
        "sign_on_aftertax_401k_pct", mode="before",
    )
    @classmethod
    def validate_sign_on_pct(cls, v):
        if isinstance(v, str):
            if v != "optimal":
                raise ValueError("String value must be 'optimal'")
            return v
        if not 0.0 <= float(v) <= 1.0:
            raise ValueError("Percentage must be between 0.0 and 1.0")
        return float(v)
    relocation_taxed: float = Field(default=0.0, ge=0.0, description="Taxed relocation amount")
    relocation_itemized: float = Field(default=0.0, ge=0.0, description="Net relocation benefit; the employer grosses it up and withholds at supplemental rates")
    relocation_tax_advantaged: float = Field(default=0.0, ge=0.0, description="Net relocation benefit; the employer grosses it up and withholds at supplemental rates")
    espp_eligibility_date: Optional[date] = Field(default=None, description="ESPP eligibility date")


class DesiredContributions(BaseModel):
    """Desired annual contribution targets for the optimizer.

    Each field can be:
    - None: derive target from config rates (current behavior)
    - A dollar amount: use that as the target (capped to applicable limit)
    - "limit": set to the applicable IRS/plan limit
    """
    pretax_401k: Optional[Union[float, Literal["limit"]]] = None
    roth_401k: Optional[Union[float, Literal["limit"]]] = None
    aftertax_401k: Optional[Union[float, Literal["limit"]]] = None
    espp: Optional[Union[float, Literal["limit"]]] = None


# Type for contribution schedule fields: a float, a list of floats
# with optional trailing "optimal", or bare "optimal".
ScheduleValue = Union[float, List[Union[float, str]], str]


class ContributionSchedule(BaseModel):
    """Contribution schedule configuration.

    Each field can be a single float, a list of floats, or include the string
    "optimal" to let the optimizer compute balanced rates for those periods.
    "optimal" may be the entire value or the last element of a list.
    """
    pretax_401k_pct: ScheduleValue = Field(default=0.0, description="Pre-tax 401(k) percentages")
    roth_401k_pct: ScheduleValue = Field(default=0.0, description="Roth 401(k) percentages")
    aftertax_401k_pct: ScheduleValue = Field(default=0.0, description="After-tax 401(k) percentages")
    espp_pct: ScheduleValue = Field(default=0.0, description="ESPP percentages")

    @field_validator("pretax_401k_pct", "roth_401k_pct", "aftertax_401k_pct", "espp_pct", mode="before")
    @classmethod
    def validate_percentages(cls, v):
        if isinstance(v, str):
            if v != "optimal":
                raise ValueError("String value must be 'optimal'")
            return v
        if isinstance(v, (int, float)):
            if not 0.0 <= float(v) <= 1.0:
                raise ValueError("Percentage must be between 0.0 and 1.0")
            return float(v)
        if isinstance(v, list):
            for i, item in enumerate(v):
                if isinstance(item, str):
                    if item != "optimal":
                        raise ValueError(f"String value at index {i} must be 'optimal'")
                elif isinstance(item, (int, float)):
                    if not 0.0 <= float(item) <= 1.0:
                        raise ValueError(f"Percentage at index {i} must be between 0.0 and 1.0")
                else:
                    raise ValueError(f"Invalid type at index {i}: {type(item)}")
            return v
        raise ValueError("Must be a float, list, or 'optimal'")


class GroupTermLifeConfig(BaseModel):
    """Employer-paid basic life insurance; coverage over $50k is imputed income
    at the IRS Table I rate for person.birth_year's age on Dec 31."""
    coverage_multiple: PositiveFloat = Field(description="Coverage as a multiple of annual base salary (rounded up to the next $1,000)")


class PayrollConfig(BaseModel):
    """Payroll configuration."""
    salary_annual: PositiveFloat = Field(description="Annual salary")
    state: str = Field(default="CA", description="State for payroll taxes")
    extra_income_per_period: Union[float, List[float]] = Field(default=0.0, description="Extra income per pay period (scalar or per-period list)")
    health_deductions_per_period: Union[float, List[float]] = Field(default=0.0, description="Health insurance deductions per period (scalar or per-period list)")
    group_term_life_per_period: Union[float, List[float]] = Field(default=0.0, description="Group term life insurance per period (scalar or per-period list); ignored when group_term_life is set")
    group_term_life: Optional[GroupTermLifeConfig] = Field(default=None, description="Derive group term life imputed income from each paycheck's salary and person.birth_year, so raises and birthdays update it; null to use group_term_life_per_period")
    min_take_home_per_period: float = Field(default=0.0, description="Floor on per-period take-home pay; the optimizer will not assign contributions that push a paycheck below this")
    payroll_cutoff_days: int = Field(default=0, ge=0, description="Days before payday that a payroll run closes. An off-cycle check (RSU vest, bonus) paid after the cutoff reaches the next paycheck instead: its YTD FICA wages and its RSU excess-tax refund")
    desired_contributions: DesiredContributions = Field(default_factory=DesiredContributions)
    contribution_schedule: ContributionSchedule = Field(default_factory=ContributionSchedule)
    employer_match: EmployerMatchConfig = Field(default_factory=EmployerMatchConfig)
    espp: ESPPConfig = Field(default_factory=ESPPConfig)
    first_year_adjustments: FirstYearAdjustments = Field(default_factory=FirstYearAdjustments)


class FederalTaxConfig(BaseModel):
    """Federal tax configuration."""
    method: Literal["python_taxes", "withholding_flat"] = "python_taxes"
    filing_status: Literal["single", "married_filing_jointly", "married_filing_separately", "head_of_household"] = "single"
    extra_withholding_per_period: float = Field(default=0.0, ge=0.0, description="Extra withholding per period")


class StateTaxConfig(BaseModel):
    """State tax configuration."""
    code: str = Field(default="CA", description="State code")
    method: Literal["python_taxes", "tenforty_annualized", "withholding_flat"] = "python_taxes"


class FICATaxConfig(BaseModel):
    """FICA tax configuration."""
    social_security: bool = True
    medicare: bool = True


class SupplementalTaxConfig(BaseModel):
    """Supplemental tax rates configuration."""
    rsu_withholding_rate: float = Field(default=0.37, ge=0.0, le=1.0, description="RSU withholding rate")
    bonus_withholding_rate: float = Field(default=0.22, ge=0.0, le=1.0, description="Federal supplemental (bonus) withholding rate")
    ca_bonus_withholding_rate: float = Field(default=0.1023, ge=0.0, le=1.0, description="CA withholding rate on bonuses and awards")
    ca_other_withholding_rate: float = Field(default=0.066, ge=0.0, le=1.0, description="CA withholding rate on other supplemental pay (e.g. relocation)")


class CATaxConfig(BaseModel):
    """California-specific tax configuration."""
    voluntary_pct: float = Field(default=0.01, ge=0.0, le=0.1, description="Voluntary withholding percentage")


class TaxesConfig(BaseModel):
    """Tax configuration."""
    tax_year: int = Field(default=2025, description="Tax year")
    federal: FederalTaxConfig = Field(default_factory=FederalTaxConfig)
    state: StateTaxConfig = Field(default_factory=StateTaxConfig)
    fica: FICATaxConfig = Field(default_factory=FICATaxConfig)
    supplemental: SupplementalTaxConfig = Field(default_factory=SupplementalTaxConfig)
    ca: CATaxConfig = Field(default_factory=CATaxConfig)


class RSUSchedule(BaseModel):
    """RSU vesting schedule configuration."""
    type: Literal["per_year", "per_quarter", "quarterly_wednesdays", "custom_dates"] = "per_year"
    percentages: List[float] = Field(description="Vesting percentages")
    frequency: Literal["quarterly", "monthly"] = Field(default="quarterly", description="Vesting frequency within year")
    
    # For quarterly_wednesdays schedule type
    first_vest_delay_months: Optional[int] = Field(default=None, description="Months to delay first vest from grant date")
    vest_day_rule: Literal["wednesdays", "15th", "custom"] = Field(default="wednesdays", description="Vesting day rule")
    
    # For custom_dates type
    custom_vest_dates: Optional[List[date]] = Field(default=None, description="Custom vest dates")

    @field_validator("percentages")
    @classmethod
    def validate_percentages(cls, v):
        if not v:
            raise ValueError("At least one percentage must be specified")
        if not all(0.0 <= pct <= 100.0 for pct in v):
            raise ValueError("All percentages must be between 0.0 and 100.0")
        return v
    
    @field_validator("custom_vest_dates")
    @classmethod
    def validate_custom_dates(cls, v, info):
        if info.data.get("type") == "custom_dates" and not v:
            raise ValueError("custom_vest_dates required when type is 'custom_dates'")
        return v


class RSUTaxConfig(BaseModel):
    """RSU tax configuration (simplified flat rates)."""
    federal_withholding_rate: float = Field(default=0.22, ge=0.0, le=1.0, description="Federal withholding rate")
    state_withholding_rate: float = Field(default=0.10, ge=0.0, le=1.0, description="State withholding rate")
    apply_fica: bool = Field(default=True, description="Apply FICA taxes to RSU income")
    apply_ca_voluntary: bool = Field(default=True, description="Apply CA voluntary tax to RSU income")


class RSUGrant(BaseModel):
    """RSU grant configuration."""
    grant_id: str = Field(description="Unique grant identifier")
    symbol: str = Field(description="Stock symbol")
    
    # Grant specification - either target value OR total shares
    target_value_usd: Optional[PositiveFloat] = Field(default=None, description="Target grant value in USD")
    total_shares: Optional[PositiveFloat] = Field(default=None, description="Total shares granted (if not using target value)")
    
    # Grant date calculation
    grant_date: Optional[date] = Field(default=None, description="Explicit grant date")
    grant_date_rule: Literal["explicit", "sixth_business_day_following_month", "custom"] = Field(default="explicit", description="Grant date calculation rule")
    employment_start_date: Optional[date] = Field(default=None, description="Employment start date for grant date calculation")
    
    # Share calculation (for target value grants)
    share_calculation: Optional[Dict[str, Any]] = Field(default=None, description="Share calculation parameters")
    
    schedule: RSUSchedule = Field(description="Vesting schedule")
    withholding_method: Literal["shares", "cash"] = "shares"
    tax: RSUTaxConfig = Field(default_factory=RSUTaxConfig)
    
    @model_validator(mode="after")
    def validate_grant_specification(self):
        """Validate that either target_value_usd or total_shares is specified."""
        if self.target_value_usd is None and self.total_shares is None:
            raise ValueError("Either target_value_usd or total_shares must be specified")
        
        if self.target_value_usd is not None and self.total_shares is not None:
            raise ValueError("Cannot specify both target_value_usd and total_shares")
        
        if self.grant_date_rule != "explicit" and self.employment_start_date is None:
            raise ValueError("employment_start_date required for non-explicit grant date rules")
        
        if self.target_value_usd is not None and self.share_calculation is None:
            # Set default share calculation parameters
            self.share_calculation = {
                "method": "30_day_average",
                "price_field": "Close",
                "rounding": "down"
            }
        
        return self


class Raise(BaseModel):
    """Mid-year salary raise."""
    effective_date: date = Field(description="Date the raise takes effect")
    salary_annual: PositiveFloat = Field(description="New annual salary")


class SupplementalPayment(BaseModel):
    """A one-off payment withheld at flat supplemental rates (award, bonus, relocation benefit)."""
    pay_date: date = Field(description="Date paid")
    amount: float = Field(gt=0.0, description="Gross pay, or the net amount when gross_up is set")
    description: str = Field(default="Supplemental pay", description="Label in the outputs")
    kind: Literal["bonus", "relocation"] = Field(
        default="bonus",
        description="bonus: CA bonus withholding rate; relocation: CA other-supplemental rate",
    )
    gross_up: bool = Field(default=False, description="amount is what's left after withholding; the employer pays the grossed-up gross")
    paid_to_vendor: bool = Field(default=False, description="Paid on your behalf (imputed income): taxable, but the net amount isn't paid to you")


class PerYearOverrides(BaseModel):
    """Per-year configuration overrides for multi-year projections."""
    salary_annual: Optional[PositiveFloat] = Field(default=None, description="Override annual salary")
    raises: Optional[List["Raise"]] = Field(default=None, description="Mid-year salary raises with effective dates")
    desired_contributions: Optional[DesiredContributions] = Field(default=None, description="Override desired contribution targets")
    contribution_schedule: Optional[ContributionSchedule] = Field(default=None, description="Override contribution schedule")
    limits: Optional[LimitsConfig] = Field(default=None, description="Override IRS limits")
    tax_year: Optional[int] = Field(default=None, description="Override tax year (defaults to calendar year)")
    espp_annual_limit_usd: Optional[PositiveFloat] = Field(default=None, description="Override ESPP annual limit")
    extra_income_per_period: Optional[Union[float, List[float]]] = Field(default=None, description="Override extra income per period (scalar or per-period list)")
    health_deductions_per_period: Optional[Union[float, List[float]]] = Field(default=None, description="Override health deductions per period (scalar or per-period list)")
    group_term_life_per_period: Optional[Union[float, List[float]]] = Field(default=None, description="Override group term life per period (scalar or per-period list)")
    min_take_home_per_period: Optional[float] = Field(default=None, description="Override the per-period take-home floor")
    first_year_adjustments: Optional[FirstYearAdjustments] = Field(default=None, description="Override first year adjustments")
    supplemental_payments: Optional[List[SupplementalPayment]] = Field(default=None, description="One-off payments this year (awards, bonuses, relocation benefits)")


class OutputWriteConfig(BaseModel):
    """Output write configuration."""
    ledger: bool = True
    per_period: bool = True
    per_year: bool = True
    espp: bool = True
    rsu: bool = True
    total_comp: bool = True


class OutputsConfig(BaseModel):
    """Output configuration."""
    directory: str = Field(default="out", description="Output directory")
    write: OutputWriteConfig = Field(default_factory=OutputWriteConfig)
    include_tax_liability_estimates: bool = Field(default=True, description="Include tax liability estimates")


class FormatConfig(BaseModel):
    """Format configuration."""
    date: str = Field(default="%b %-d, %Y", description="Date format string")
    decimals: int = Field(default=2, ge=0, le=10, description="Decimal places")


class AppConfig(BaseModel):
    """Main application configuration."""
    version: int = Field(default=2, description="Configuration version")
    person: PersonConfig = Field(description="Personal information")
    calendar: CalendarConfig = Field(description="Calendar configuration")
    market_data: MarketDataConfig = Field(default_factory=MarketDataConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    payroll: PayrollConfig = Field(description="Payroll configuration")
    taxes: TaxesConfig = Field(default_factory=TaxesConfig)
    rsu_grants: List[RSUGrant] = Field(default_factory=list, description="RSU grants")
    per_year: Optional[Dict[int, PerYearOverrides]] = Field(default=None, description="Per-year configuration overrides")
    outputs: OutputsConfig = Field(default_factory=OutputsConfig)
    format: FormatConfig = Field(default_factory=FormatConfig)

    @model_validator(mode="after")
    def validate_config(self):
        """Cross-field validation."""
        # Ensure filing status is consistent
        if self.person.filing_status != self.taxes.federal.filing_status:
            raise ValueError("Person filing status must match federal tax filing status")
        
        # Ensure state is consistent
        if self.person.state != self.payroll.state:
            raise ValueError("Person state must match payroll state")
        
        return self
