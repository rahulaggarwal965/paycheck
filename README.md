# Paycheck Calculator

A multi-year paycheck projection tool with support for ESPP, RSU vesting, 401(k) contributions with employer matching, and tax withholding. Built with Hydra configuration management, Pydantic v2 models, and Polars DataFrames.

## Features

- **Multi-year payroll projection** with semimonthly, biweekly, and monthly pay frequencies
- **Per-period schedules** for contribution rates, extra income, health deductions, and group term life (scalar or per-period lists)
- **Per-year configuration overrides** for salary, contribution schedules, IRS limits, and more
- **ESPP (Employee Stock Purchase Plan)** with 24-month lookback, configurable discount, and purchase limits
- **RSU (Restricted Stock Unit)** vesting with multiple schedule types, target-value grants, whole-share rounding, and FMV at market open
- **401(k) contributions** with IRS limit enforcement (402(g) and 415(c)), configurable employer match tiers, and optional employer-match inclusion in 415(c)
- **Tax withholding** using python-taxes and tenforty for federal/state calculations, plus FICA and CA voluntary
- **First year adjustments and one-off pay** for sign-on bonus (with explicit 401k contribution rates), relocation (including grossed-up benefits) and awards, withheld at flat supplemental rates
- **Weekend pay date adjustment** (Saturday/Sunday rolls to preceding Friday)
- **Market data** via yfinance: actual (not dividend-adjusted) prices, cached locally, since employers value vests and ESPP purchases at real closing prices
- **Money ledger** with unified transaction log, stable sort ordering across event types, and effective tax rate
- **Year summary** derived directly from the money ledger TOTAL row, ensuring consistency between logged output and CSV

## Installation

### Prerequisites

- Python 3.12+
- uv package manager

### Setup

```bash
cd /path/to/paycheck
uv sync
uv run -m paycheck.main --help
```

## Quick Start

### 1. Create a configuration

```bash
cp examples/config_example.yaml conf/my_config.yaml
# Edit conf/my_config.yaml with your details
```

### 2. Run the calculator

```bash
# Run with a named config
uv run -m paycheck.main --config-name=my_config

# Override specific values via CLI
uv run -m paycheck.main --config-name=my_config payroll.salary_annual=300000 calendar.years=[2025,2026]
```

## Configuration

Hydra configuration with modular YAML files and CLI overrides.

### Directory Structure

```
conf/
├── config.yaml              # Base config (defaults + required fields)
├── market_data/
│   └── default.yaml         # Market data provider settings
├── calendar/
│   └── semimonthly.yaml     # Pay frequency settings
├── limits/
│   └── 2025.yaml            # IRS contribution limits
├── payroll/
│   └── default.yaml         # Salary, contributions, ESPP, employer match
├── taxes/
│   └── default.yaml         # Tax withholding settings
└── rsu/
    └── default.yaml         # RSU grant configurations
```

### Key Configuration Sections

#### Personal Information
```yaml
person:
  name: "Your Name"
  state: CA
  filing_status: single
  start_date: "2025-07-28"
  birth_year: 1990                      # Prices group term life by age on Dec 31
```

#### Payroll
```yaml
payroll:
  salary_annual: 170000
  extra_income_per_period: [50]         # Scalar or per-period list
  health_deductions_per_period: [0, 36, 3]  # Per-period list (last value repeats)
  group_term_life:                      # Imputed income on basic life insurance
    coverage_multiple: 2                # Coverage = 2x salary, rounded up to $1,000
  payroll_cutoff_days: 7                # Off-cycle checks paid closer to payday miss that run (default 0)

  contribution_schedule:
    pretax_401k_pct: [0.28, 0.19, 0.19, 0.20, 0.20, 0.26, 0.26, 0.15]
    roth_401k_pct: [0.00]
    aftertax_401k_pct: [0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.14]
    espp_pct: [0.25, 0.25, 0.25, 0.12]

  employer_match:
    mode: tiers
    tiers:
      - match_rate: 1.00
        up_to_usd: 6000
      - match_rate: 0.50
        up_to_usd: 11000

  espp:
    enabled: true
    discount_pct: 0.15
    annual_limit_usd: 25000             # Default: stock value per calendar year,
    limit_mode: fmv_usd                 # at each purchase's subscription price
    purchase_months: [2, 8]
    offering:
      lookback_months: 24
      first_offer_date: "2025-07-28"

  first_year_adjustments:
    sign_on_bonus: 25000
    sign_on_pretax_401k_pct: 0.28       # 401(k) contribution rates for sign-on
    sign_on_roth_401k_pct: 0.00
    sign_on_aftertax_401k_pct: 0.00
    relocation_taxed: 5000              # Gross lump sum
    relocation_itemized: 280            # Net benefits: grossed up so this much
    relocation_tax_advantaged: 3500     # is left after withholding
```

Bonuses, relocation and other one-off pay are withheld at flat supplemental rates, not the paycheck method:
- **Federal:** `taxes.supplemental.bonus_withholding_rate` (22%).
- **CA:** `ca_bonus_withholding_rate` (10.23%) for bonuses and awards, and `ca_other_withholding_rate` (6.6%) for relocation.
- **Plus:** FICA and VPDI.

A grossed-up benefit is paid at `net / (1 - total withholding rate)`, which is 37.25% with these defaults.

By default the ESPP limit is the IRC section 423 limit (`limit_mode: fmv_usd`, `annual_limit_usd: 25000`):
- **Deductions:** payroll always withholds the full election.
- **Purchases:** each buys what the contributions afford, but a calendar year's shares, valued at each purchase's subscription price, can total at most $25,000.
- **Leftover:** if the limit cut the purchase short, everything left is refunded on the next paycheck (`espp_refund`). Otherwise the remainder, less than one share, carries forward.
- **Offering reset:** a purchase period that opens at or below the subscription price starts a new offering at that price.
- **Future purchases:** priced at the latest close, like projected RSU vests.

Withdrawing from the ESPP refunds the whole balance on the first payroll run that sees it and stops deductions; re-enrolling joins the offering that starts that day, at its first close:
```yaml
payroll:
  espp:
    withdrawals:
      - withdraw_date: "2026-12-31"     # paychecks after this deduct nothing
        reenroll_date: "2027-03-01"     # optional: join the offering starting here
```
A scenario config can layer this onto a base config with `defaults: [your_config, _self_]` and its own `outputs.directory`.

`limit_mode: contribution_usd` instead caps contributions at `annual_limit_usd` and stops withholding there. The optimizer plans at most $21,250 a year either way: under `fmv_usd`, shares cost at most 85% of their subscription price.

Group term life is taxable coverage over $50,000, priced at the IRS Table I monthly cost per $1,000 (Publication 15-B) for your age on Dec 31. Payroll adds it to earnings and deducts it again, so it raises taxes but pays no cash. With `payroll.group_term_life` and `person.birth_year` set, each paycheck's amount follows its salary, so raises and birthdays update it. For example, 2x a $150,000 salary is $300,000 of coverage: $250,000 over the exclusion at the under-25 cost of $0.05 is $12.50 a month, or $6.25 a semimonthly paycheck. Without a birth year, the fixed `group_term_life_per_period` applies, as it does for a year that overrides it.

`payroll_cutoff_days` is how many days before payday a payroll run closes. An off-cycle check (an RSU vest or a bonus) paid after the cutoff isn't in that paycheck's run; it reaches the next paycheck:
- **Medicare and Social Security:** the paycheck that missed the check withholds as if it hadn't happened. The next paycheck catches up, withholding any Additional Medicare skipped and refunding any Social Security collected past the wage base.
- **RSU excess-tax refund:** paid on the next paycheck.

#### RSU Grants
```yaml
rsu_grants:
  - grant_id: "RSU-2025"
    symbol: AAPL
    target_value_usd: 140000
    grant_date_rule: sixth_business_day_following_month
    employment_start_date: "2025-07-28"
    share_calculation:                # shares = target value / avg close of the 30 days
      period_end_date: "2025-07-31"   # ending here (default: end of the start month)
      rounding: "down"                # up | down | nearest
    schedule:
      type: quarterly_wednesdays      # or per_year, per_quarter, custom_dates
      percentages: [6.25, 6.25, 6.25, 6.25, 6.25, 6.25, 6.25, 6.25,
                   6.25, 6.25, 6.25, 6.25, 6.25, 6.25, 6.25, 6.25]
      vest_day_rule: wednesdays
    withholding_method: shares
    tax:
      federal_withholding_rate: 0.22
      state_withholding_rate: 0.1025
      apply_fica: true
      apply_ca_voluntary: true
```

#### Per-Year Overrides

Override any payroll parameter for specific years. Per-year `limits` overrides are **merged** with the base config — only explicitly set fields are overridden, so unspecified fields (e.g., `include_employer_in_415c`) are preserved.

Salary carries across years: a year without its own `salary_annual` starts at whatever salary the previous years' overrides and `raises` left in effect, so a raise only needs to be listed once. An explicit `salary_annual` resets the salary for that year and every later year.

```yaml
per_year:
  2025:
    salary_annual: 170000
    first_year_adjustments:
      sign_on_bonus: 25000
      sign_on_pretax_401k_pct: 0.28
    contribution_schedule:
      pretax_401k_pct: [0.28, 0.19]
  2026:
    salary_annual: 170000
    health_deductions_per_period: [3]
    limits:
      irs_415c_annual_additions: 72000   # Only this field overridden; others inherited
    contribution_schedule:
      pretax_401k_pct: [0.15, 0.15, 0.15, 0.15, 0.15, 0.14, 0.14, 0.14, 0.14, 0.14, 0.14, 0.14]
```

#### Supplemental Payments

One-off payments in a year, such as awards, bonuses or relocation benefits, go under `per_year.<year>.supplemental_payments`. They are withheld at the flat supplemental rates and run before the first paycheck on or after their date.

```yaml
per_year:
  2025:
    supplemental_payments:
      - pay_date: "2025-06-20"
        amount: 1000
        description: Spot award        # kind: bonus (default) uses the CA bonus rate
      - pay_date: "2025-08-15"
        amount: 125
        description: Relocation benefit
        kind: relocation               # CA other-supplemental rate
        gross_up: true                 # amount is net; the employer pays the grossed-up gross
        paid_to_vendor: true           # taxable, but paid on your behalf: no cash to you
```

Bonuses show up as `bonuses` in `total_comp.csv`, and as "Bonuses & awards" wages on the tax returns.

#### Taxes
```yaml
taxes:
  tax_year: 2025
  federal:
    method: python_taxes
    filing_status: single
  state:
    code: CA
    method: tenforty_annualized
  fica:
    social_security: true
    medicare: true
  supplemental:
    rsu_withholding_rate: 0.37
    bonus_withholding_rate: 0.22
  ca:
    voluntary_pct: 0.01
```

### Per-Period Schedules

Contribution rates and per-period amounts (`extra_income_per_period`, `health_deductions_per_period`, `group_term_life_per_period`, `pretax_401k_pct`, etc.) accept either:

- **A scalar** (e.g., `50.0`) — applied to every period
- **A list** (e.g., `[0, 36, 3]`) — values applied in order; if the list is shorter than the number of periods, the last value repeats

## Outputs

All output files are written to the configured `outputs.directory` as CSVs, one set per year.

### Pay Periods (`pay_periods_YYYY.csv`)

Per-period breakdown with YTD tracking. Includes first-year adjustment rows (sign_on, relocation_taxed, relocation_itemized, relocation_tax_advantaged) merged into the timeline with a `kind` column.

Columns: `pay_date`, `kind`, `gross_pay`, `extra_income`, `group_term_life`, `earnings` (gross + extra + gtl), `health_deductions`, `pretax_401k_pct`, `pretax_401k`, `employer_match`, `taxable_wages`, all tax components, `post_tax_pay`, `roth_401k`, `aftertax_401k`, `espp_contrib`, `rsu_tax_refund`, `espp_refund`, `final_take_home` (plus `_ytd` variants).

### Money Ledger (`money_ledger_YYYY.csv`)

Unified transaction log for all income events in chronological order:
- Wages (pay periods)
- RSU vests (with FMV, shares, tax breakdown)
- ESPP purchases (with shares acquired — contribution amounts are tracked in wage events only, not duplicated on purchase rows)
- First-year adjustments (sign-on, relocation)

Events on the same date are stably ordered: adjustments first, then wages, then ESPP, then RSU.

The TOTAL row includes an `effective_tax_rate` column (total taxes / gross income). The logged year summary is derived directly from this TOTAL row.

### ESPP Purchases (`espp_YYYY.csv`)

ESPP purchases: purchase and offering dates, offering/purchase-day/purchase prices, and the discount. Each purchase's money balances: `carried_in` (left over from the previous purchase) plus `from_paychecks` (deductions since then) equals `cost` (shares × purchase price) plus `carryforward` (left for the next purchase) plus `refund` (returned on the next paycheck when the limit cut the purchase short). `limit_value` is what the shares count against the $25,000 limit (shares × subscription price).

The TOTAL row covers the priced purchases. Money flows through the year, so it shows the first purchase's `carried_in` and the last purchase's `carryforward`, with the other money columns summed. `from_paychecks` follows the purchase, not the calendar: a February purchase includes the previous Sep–Dec deductions. Future purchases are priced at the latest close and marked `is_pending=True`; one beyond the configured years shows only its paycheck money.

### Total Compensation (`total_comp.csv`)

One row per year: what you were actually paid, so paychecks (base pay, sign-on, relocation) plus RSU vests at their vest-date FMV. Vests with no price yet are booked at the latest close, with their withholding, as `rsu_projected` ledger rows; `rsu_projection_price` is that close. `employer_401k_match` is listed but not counted. The total reconciles with the money ledger's gross. Turn it off with `outputs.write.total_comp: false`.

This is not the "annual pay" some comp statements show, which adds the full grant-date value of a new stock grant to base pay even though the grant vests over years.

### Tax Report (`tax_report_YYYY.md`, `tax_report_YYYY.csv`)

One report per year, in two forms:
- **CSV:** the numbers. One row per step (income, deduction, taxable income, tax, credits, withholding by source, payroll taxes, all taxes), with federal and California side by side in columns `item, federal, california, note`. The first row is the refund (+) or amount owed (−).
- **Markdown:** the same numbers with the reasoning. It opens with what you'll owe or get back, then shows how it got there:

1. **Income and withholding:** W-2 wages and tax withheld for each source (paychecks, sign-on, bonuses, relocation, RSU vests), with the share of each that was withheld.
2. **Federal (Form 1040):** income; standard vs. itemized deduction (state tax withheld plus VPDI, up to the SALT cap); taxable income; tax bracket by bracket; Additional Medicare Tax; the result.
3. **California (Form 540):** income; standard deduction; tax bracket by bracket; exemption credit; Behavioral Health Services Tax; the result.
4. **All taxes:** income taxes plus Social Security, Medicare and CA VPDI, each as a share of gross pay (before pre-tax 401(k)). It reconciles with the money ledger: the tax withheld, less the refunds, equals what you pay.
5. **Why:** what drives the result. Mainly this is flat-rate withholding (22% federal, 10.23% CA) on pay outside regular paychecks, compared with your actual top brackets.

How the estimate is built:

- **Prior-year refund:** after a year that itemized, the next year's federal income includes that year's CA refund, up to what itemizing saved. CA doesn't tax its own refund.
- **Tax data:** brackets and credits come from the python-taxes fork's annual schedules. A year the IRS or FTB hasn't published yet uses the latest published year, and the report says so.
- **Not covered:** interest, dividends, capital gains, share sales, and itemized deductions other than SALT.
- **Turning it off:** set `outputs.include_tax_liability_estimates: false`.

### RSU Vests (`rsu_vests_YYYY.csv`)

RSU vesting events: vest dates, share counts (whole shares via cumulative floor rounding), FMV (market open price), tax withholding breakdown, net shares delivered. Future projected vests are marked with `is_projected=True`.

## Architecture

```
src/paycheck/
├── main.py                  # Hydra entry point
├── config_models.py         # Pydantic v2 configuration models
├── pipeline.py              # Main orchestrator (year processing, period calculation)
├── payroll/
│   ├── calendar.py          # Pay period generation, weekend adjustment
│   └── group_term_life.py   # Imputed income on group-term life (IRS Table I)
├── contrib/
│   └── engine.py            # 401(k) contribution engine (IRS limits)
├── taxes/
│   └── withholding.py       # Tax engine (python-taxes, tenforty, FICA)
├── espp/
│   └── engine.py            # ESPP engine (lookback, purchases)
├── rsu/
│   └── engine.py            # RSU engine (schedules, target-value grants)
├── prices/
│   └── yahoo.py             # yfinance price fetcher with multi-field caching
├── outputs/
│   └── writers.py           # CSV output (pay periods, money ledger, ESPP, RSU)
└── mappers/
    └── legacy.py            # First-year adjustment processing
```

## Notes

- Tax data comes from the python-taxes fork; a year without published tables falls back to the latest published year with a warning
- ESPP cycle contributions span years (not reset on YTD reset); the annual limit is enforced at purchase time
- RSU FMV is the prior trading day's actual close; shares are whole numbers via cumulative floor rounding. ESPP purchase prices round up to the cent
- Pay dates falling on weekends are rolled to the preceding Friday
- Payroll amounts are whole cents: salary per paycheck, each 401(k) and ESPP deduction, and VPDI, rounded half up
- 415(c) enforcement optionally includes employer match (`include_employer_in_415c: true`); per-year limits overrides merge with the base config, preserving unspecified fields
- Sign-on bonus 401(k) contributions use their own explicit rates (`sign_on_pretax_401k_pct`, etc.) rather than inheriting from the first pay period
