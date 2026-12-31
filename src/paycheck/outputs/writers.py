"""CSV writers for pay periods, ESPP, RSU, and money ledger outputs."""

import polars as pl
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import date
import logging

from paycheck.taxes.report import render_tax_report, tax_report_rows

logger = logging.getLogger(__name__)


def _val_or_empty(val):
    """Return val if not None, else empty string (for CSV output)."""
    return val if val is not None else ""


def _round(value, dp: int):
    """Round to dp decimal places, normalising -0.0 to 0.0.

    A value that lands a hair below zero — float error, or a paycheck exactly
    offset by contributions — otherwise renders as "-0.00".
    """
    if not isinstance(value, float):
        return value
    rounded = round(value, dp)
    return 0.0 if rounded == 0 else rounded


def _safe_sum(values):
    """Sum a list of values, treating None and empty strings as 0."""
    return sum(v for v in values if v is not None and v != "")


_FIRST_YEAR_RELOCATION = {
    "relocation_taxed": "Relocation (taxed)",
    "relocation_itemized": "Relocation itemized (grossed up)",
    "relocation_tax_advantaged": "Relocation tax-advantaged (grossed up)",
}


def _supplemental_meta(adjustment_type: str, payment, default_date):
    """(date, ledger category, description, in-kind amount) of a supplemental entry.

    First-year relocation entries carry no payment and land on the start date;
    one-off payments carry their own date, kind and label. A payment made to a
    vendor on your behalf is taxable, but its net amount never reaches you.
    """
    if adjustment_type == "supplemental":
        in_kind = payment.amount if payment.paid_to_vendor else 0.0
        return payment.pay_date, payment.kind, payment.description, in_kind
    return default_date, "relocation", _FIRST_YEAR_RELOCATION[adjustment_type], 0.0


class OutputWriter:
    """Handles writing all CSV outputs for the paycheck calculator."""

    def __init__(self, config):
        """Initialize the output writer.

        Args:
            config: Application configuration object
        """
        self.config = config
        self.output_dir = Path(config.outputs.directory)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        logger.info(f"Initialized OutputWriter: directory={self.output_dir}")

    def _discard_stale(self, filename: str) -> None:
        """Delete a leftover file from a previous run.

        When a run produces nothing for a given output (e.g. no ESPP purchases),
        an older file would otherwise survive in the directory and be mistaken
        for current results.
        """
        file_path = self.output_dir / filename
        if file_path.exists():
            file_path.unlink()
            logger.info(f"Removed stale output from a previous run: {file_path}")

    def write_pay_periods(self, periods_data: List[Dict[str, Any]], year: int,
                          first_year_adjustments: List = None,
                          first_year_config=None,
                          start_date: Optional[date] = None) -> Optional[Path]:
        """Write pay periods CSV with left-to-right money flow, YTD columns, and totals row.

        Includes first year adjustment rows (sign-on, relocation) merged with regular
        pay periods, sorted by date with adjustments before periods on the same date.

        Args:
            periods_data: List of pay period dictionaries
            year: Year for the data
            first_year_adjustments: List of (type, contrib_result, tax_result) tuples
            first_year_config: Resolved FirstYearAdjustments config (for untaxed amounts)
            start_date: Employment start date (for adjustment row dates)

        Returns:
            Path to written file, or None if not written
        """
        if not self.config.outputs.write.per_period or not periods_data:
            self._discard_stale(f"pay_periods_{year}.csv")
            return None

        date_fmt = self.config.format.date
        dp = self.config.format.decimals

        def _r(v):
            """Round a numeric value to configured decimal places."""
            return _round(v, dp)

        # Build unified list of (sort_date, sort_order, raw_dict) entries
        # sort_order: 0 = adjustments (before periods), 1 = periods
        raw_entries = []

        # Regular period entries
        for p in periods_data:
            raw_entries.append((p["pay_date"], 1, "period", p))

        # First year adjustment entries
        if first_year_adjustments and start_date:
            for adjustment_type, contrib_result, tax_result in first_year_adjustments:
                if adjustment_type == "sign_on_bonus":
                    gross = tax_result.federal_tax_base + (contrib_result.pretax_401k if contrib_result else 0)
                    pretax = contrib_result.pretax_401k if contrib_result else 0.0
                    employer = contrib_result.employer_match if contrib_result else 0.0
                    # Roth and after-tax are withheld from the bonus just like on a
                    # paycheck: they don't change the tax base, but they do come out
                    # of the cash the employee actually receives.
                    roth = contrib_result.roth_401k if contrib_result else 0.0
                    aftertax = contrib_result.aftertax_401k if contrib_result else 0.0
                    adj = {
                        "pay_date": start_date,
                        "gross_pay": gross,
                        "extra_income": 0.0,
                        "group_term_life": 0.0,
                        "health_deductions": 0.0,
                        "pretax_401k": pretax,
                        "pretax_401k_pct": (pretax / gross) if gross else 0.0,
                        "employer_match": employer,
                        "taxable_wages": gross - pretax,
                        "social_security": tax_result.social_security,
                        "medicare": tax_result.medicare,
                        "federal_withholding": tax_result.federal_withholding,
                        "state_withholding": tax_result.state_withholding,
                        "ca_voluntary_tax": tax_result.ca_voluntary_tax,
                        "total_tax_paid": tax_result.total_tax_paid,
                        "post_tax_pay": (gross - pretax) - tax_result.total_tax_paid,
                        "roth_401k": roth,
                        "roth_401k_pct": (roth / gross) if gross else 0.0,
                        "aftertax_401k": aftertax,
                        "aftertax_401k_pct": (aftertax / gross) if gross else 0.0,
                        "espp_contrib": 0.0,
                        "final_take_home": tax_result.net_cash - roth - aftertax,
                    }
                    raw_entries.append((start_date, 0, "sign_on", adj))

                else:
                    # Supplemental pay withheld at flat rates: relocation and one-off payments
                    pay_date, kind, _, in_kind = _supplemental_meta(
                        adjustment_type, contrib_result, start_date)
                    gross = tax_result.federal_tax_base
                    adj = {
                        "pay_date": pay_date,
                        "gross_pay": gross,
                        "extra_income": 0.0,
                        "group_term_life": 0.0,
                        "health_deductions": 0.0,
                        "pretax_401k": 0.0,
                        "employer_match": 0.0,
                        "taxable_wages": gross,
                        "social_security": tax_result.social_security,
                        "medicare": tax_result.medicare,
                        "federal_withholding": tax_result.federal_withholding,
                        "state_withholding": tax_result.state_withholding,
                        "ca_voluntary_tax": tax_result.ca_voluntary_tax,
                        "total_tax_paid": tax_result.total_tax_paid,
                        "post_tax_pay": gross - tax_result.total_tax_paid,
                        "roth_401k": 0.0,
                        "aftertax_401k": 0.0,
                        "espp_contrib": 0.0,
                        "final_take_home": tax_result.net_cash - in_kind,
                    }
                    raw_entries.append((pay_date, 0, kind, adj))

        # Sort: by date, then adjustments before periods
        raw_entries.sort(key=lambda e: (e[0], e[1]))

        # Columns that get YTD tracking
        ytd_columns = [
            "gross_pay", "extra_income", "group_term_life", "health_deductions",
            "earnings",
            "pretax_401k", "employer_match",
            "taxable_wages",
            "social_security", "medicare",
            "federal_withholding", "state_withholding", "ca_voluntary_tax",
            "total_tax_paid", "post_tax_pay",
            "roth_401k", "aftertax_401k",
            "espp_contrib", "rsu_tax_refund", "espp_refund", "final_take_home",
        ]

        ytd_accumulators = {col: 0.0 for col in ytd_columns}
        rows = []

        for sort_date, sort_order, kind, p in raw_entries:
            row: Dict[str, Any] = {
                "pay_date": p["pay_date"].strftime(date_fmt) if isinstance(p["pay_date"], date) else p["pay_date"],
                "kind": kind,
            }

            # Gross pay
            row["gross_pay"] = _r(p["gross_pay"])
            ytd_accumulators["gross_pay"] += p["gross_pay"]
            row["gross_pay_ytd"] = _r(ytd_accumulators["gross_pay"])

            # Extra income, group term life, health deductions
            row["extra_income"] = _r(p["extra_income"])
            ytd_accumulators["extra_income"] += p["extra_income"]
            row["extra_income_ytd"] = _r(ytd_accumulators["extra_income"])

            row["group_term_life"] = _r(p["group_term_life"])
            ytd_accumulators["group_term_life"] += p["group_term_life"]
            row["group_term_life_ytd"] = _r(ytd_accumulators["group_term_life"])

            row["health_deductions"] = _r(p["health_deductions"])
            ytd_accumulators["health_deductions"] += p["health_deductions"]
            row["health_deductions_ytd"] = _r(ytd_accumulators["health_deductions"])

            # Earnings = gross_pay + extra_income + group_term_life
            earnings = p["gross_pay"] + p["extra_income"] + p["group_term_life"]
            row["earnings"] = _r(earnings)
            ytd_accumulators["earnings"] += earnings
            row["earnings_ytd"] = _r(ytd_accumulators["earnings"])

            # Pretax 401k with percentage
            row["pretax_401k_pct"] = p.get("pretax_401k_pct", 0.0)
            row["pretax_401k"] = _r(p["pretax_401k"])
            ytd_accumulators["pretax_401k"] += p["pretax_401k"]
            row["pretax_401k_ytd"] = _r(ytd_accumulators["pretax_401k"])

            # Employer match (next to pretax — calculated on pretax deferrals)
            row["employer_match"] = _r(p["employer_match"])
            ytd_accumulators["employer_match"] += p["employer_match"]
            row["employer_match_ytd"] = _r(ytd_accumulators["employer_match"])

            # Taxable wages
            row["taxable_wages"] = _r(p.get("taxable_wages", p["gross_pay"] - p["pretax_401k"]))
            ytd_accumulators["taxable_wages"] += row["taxable_wages"]
            row["taxable_wages_ytd"] = _r(ytd_accumulators["taxable_wages"])

            # Tax items
            for tax_col in ["social_security", "medicare", "federal_withholding",
                            "state_withholding", "ca_voluntary_tax", "total_tax_paid"]:
                row[tax_col] = _r(p[tax_col])
                ytd_accumulators[tax_col] += p[tax_col]
                row[f"{tax_col}_ytd"] = _r(ytd_accumulators[tax_col])

            # Post-tax pay
            row["post_tax_pay"] = _r(p.get("post_tax_pay", row["taxable_wages"] - p["total_tax_paid"]))
            ytd_accumulators["post_tax_pay"] += row["post_tax_pay"]
            row["post_tax_pay_ytd"] = _r(ytd_accumulators["post_tax_pay"])

            # Roth 401k with percentage
            row["roth_401k_pct"] = p.get("roth_401k_pct", 0.0)
            row["roth_401k"] = _r(p["roth_401k"])
            ytd_accumulators["roth_401k"] += p["roth_401k"]
            row["roth_401k_ytd"] = _r(ytd_accumulators["roth_401k"])

            # After-tax 401k with percentage
            row["aftertax_401k_pct"] = p.get("aftertax_401k_pct", 0.0)
            row["aftertax_401k"] = _r(p["aftertax_401k"])
            ytd_accumulators["aftertax_401k"] += p["aftertax_401k"]
            row["aftertax_401k_ytd"] = _r(ytd_accumulators["aftertax_401k"])

            # ESPP with percentage
            row["espp_pct"] = p.get("espp_pct", 0.0)
            row["espp_contrib"] = _r(p["espp_contrib"])
            ytd_accumulators["espp_contrib"] += p["espp_contrib"]
            row["espp_contrib_ytd"] = _r(ytd_accumulators["espp_contrib"])

            # RSU tax refund (over-withholding from share rounding)
            rsu_tax_refund = p.get("rsu_tax_refund", 0.0)
            row["rsu_tax_refund"] = _r(rsu_tax_refund)
            ytd_accumulators["rsu_tax_refund"] = ytd_accumulators.get("rsu_tax_refund", 0.0) + rsu_tax_refund
            row["rsu_tax_refund_ytd"] = _r(ytd_accumulators["rsu_tax_refund"])

            # ESPP contributions the purchase limit left unspent
            espp_refund = p.get("espp_refund", 0.0)
            row["espp_refund"] = _r(espp_refund)
            ytd_accumulators["espp_refund"] = ytd_accumulators.get("espp_refund", 0.0) + espp_refund
            row["espp_refund_ytd"] = _r(ytd_accumulators["espp_refund"])

            # Final take-home
            row["final_take_home"] = _r(p["final_take_home"])
            ytd_accumulators["final_take_home"] += p["final_take_home"]
            row["final_take_home_ytd"] = _r(ytd_accumulators["final_take_home"])

            rows.append(row)

        # Add totals row (YTD accumulators are the totals)
        totals_row: Dict[str, Any] = {"pay_date": "TOTAL", "kind": None}
        for col in ytd_columns:
            totals_row[col] = _r(ytd_accumulators[col])
            totals_row[f"{col}_ytd"] = None
        # Pct columns blank for totals
        for pct_col in ["pretax_401k_pct", "roth_401k_pct", "aftertax_401k_pct", "espp_pct"]:
            totals_row[pct_col] = None
        rows.append(totals_row)

        df = pl.DataFrame(rows, strict=False)

        column_order = [
            "pay_date", "kind",
            "gross_pay", "gross_pay_ytd",
            "extra_income", "extra_income_ytd",
            "group_term_life", "group_term_life_ytd",
            "earnings", "earnings_ytd",
            "health_deductions", "health_deductions_ytd",
            "pretax_401k_pct", "pretax_401k", "pretax_401k_ytd",
            "employer_match", "employer_match_ytd",
            "taxable_wages", "taxable_wages_ytd",
            "social_security", "social_security_ytd",
            "medicare", "medicare_ytd",
            "federal_withholding", "federal_withholding_ytd",
            "state_withholding", "state_withholding_ytd",
            "ca_voluntary_tax", "ca_voluntary_tax_ytd",
            "total_tax_paid", "total_tax_paid_ytd",
            "post_tax_pay", "post_tax_pay_ytd",
            "roth_401k_pct", "roth_401k", "roth_401k_ytd",
            "aftertax_401k_pct", "aftertax_401k", "aftertax_401k_ytd",
            "espp_pct", "espp_contrib", "espp_contrib_ytd",
            "rsu_tax_refund", "rsu_tax_refund_ytd",
            "espp_refund", "espp_refund_ytd",
            "final_take_home", "final_take_home_ytd",
        ]
        available_columns = [col for col in column_order if col in df.columns]
        df = df.select(available_columns)

        file_path = self.output_dir / f"pay_periods_{year}.csv"
        df.write_csv(file_path, float_precision=self.config.format.decimals)

        num_adjustments = sum(1 for _, order, _, _ in raw_entries if order == 0)
        logger.info(f"Wrote pay periods CSV: {file_path} ({len(periods_data)} periods, {num_adjustments} adjustments)")
        return file_path

    def write_espp(self, purchases: List, year: int) -> Optional[Path]:
        """Write ESPP purchases CSV with totals row.

        Args:
            purchases: List of ESPPPurchase objects
            year: Year for the data

        Returns:
            Path to written file, or None if not written
        """
        if not self.config.outputs.write.espp or not purchases:
            self._discard_stale(f"espp_{year}.csv")
            return None

        date_fmt = self.config.format.date

        # `purchases` is already the list produced while processing this year, so
        # every entry belongs here — including a pending cycle that lands in a
        # later calendar year but is funded by this year's contributions.
        purchase_data = []
        for purchase in purchases:
            purchase_dict = {
                "cycle_id": purchase.cycle_id,
                "purchase_date": purchase.purchase_date.strftime(date_fmt) if purchase.purchase_date else "",
                "offering_start_date": purchase.offering_start_date.strftime(date_fmt),
                "offering_price": _val_or_empty(purchase.offering_price),
                "purchase_day_price": _val_or_empty(purchase.purchase_day_price),
                "purchase_price": _val_or_empty(purchase.purchase_price),
                "discount_applied": _val_or_empty(purchase.discount_applied),
                "carried_in": purchase.carried_in,
                "from_paychecks": purchase.from_paychecks,
                "shares_purchased": _val_or_empty(purchase.shares_purchased),
                "cost": _val_or_empty(purchase.cost),
                "carryforward": _val_or_empty(purchase.carryforward),
                "refund": purchase.refund,
                "limit_value": _val_or_empty(purchase.limit_value),
                "is_pending": purchase.is_pending,
            }
            purchase_data.append(purchase_dict)

        if not purchase_data:
            self._discard_stale(f"espp_{year}.csv")
            return None

        # Round all numeric values
        dp = self.config.format.decimals
        for d in purchase_data:
            for k, v in d.items():
                d[k] = _round(v, dp)

        # Totals over the priced purchases. Money flows through the year, so
        # carried_in is the first purchase's and carryforward the last's:
        # carried_in + from_paychecks = cost + carryforward + refund.
        priced = [d for d in purchase_data if d["shares_purchased"] != ""]

        def total(col):
            return _round(_safe_sum(d[col] for d in priced), dp) if priced else ""

        totals = {
            "cycle_id": "TOTAL",
            "purchase_date": "",
            "offering_start_date": "",
            "offering_price": "",
            "purchase_day_price": "",
            "purchase_price": "",
            "discount_applied": "",
            "carried_in": priced[0]["carried_in"] if priced else "",
            "from_paychecks": total("from_paychecks"),
            "shares_purchased": _safe_sum(d["shares_purchased"] for d in priced) if priced else "",
            "cost": total("cost"),
            "carryforward": priced[-1]["carryforward"] if priced else "",
            "refund": total("refund"),
            "limit_value": total("limit_value"),
            "is_pending": "",
        }
        purchase_data.append(totals)

        df = pl.DataFrame(purchase_data, strict=False)

        file_path = self.output_dir / f"espp_{year}.csv"
        df.write_csv(file_path, float_precision=self.config.format.decimals)

        logger.info(f"Wrote ESPP CSV: {file_path} ({len(purchase_data) - 1} purchases)")
        return file_path

    def write_rsu(self, vests: List, year: int) -> Optional[Path]:
        """Write RSU vests CSV with totals row.

        Args:
            vests: List of RSUVest objects
            year: Year for the data

        Returns:
            Path to written file, or None if not written
        """
        if not self.config.outputs.write.rsu or not vests:
            self._discard_stale(f"rsu_vests_{year}.csv")
            return None

        date_fmt = self.config.format.date

        vest_data = []
        for vest in vests:
            if vest.vest_date.year == year:
                vest_dict = {
                    "grant_id": vest.grant_id,
                    "vest_date": vest.vest_date.strftime(date_fmt),
                    "shares_vested": vest.shares_vested,
                    "fmv": _val_or_empty(vest.fmv),
                    "gross_amount": _val_or_empty(vest.gross_amount),
                    "federal_withholding": _val_or_empty(vest.federal_withholding),
                    "state_withholding": _val_or_empty(vest.state_withholding),
                    "social_security": _val_or_empty(vest.social_security),
                    "medicare": _val_or_empty(vest.medicare),
                    "ca_voluntary_tax": _val_or_empty(vest.ca_voluntary_tax),
                    "total_tax_paid": _val_or_empty(vest.total_tax_paid),
                    "withheld_shares": _val_or_empty(vest.withheld_shares),
                    "net_shares": _val_or_empty(vest.net_shares),
                    "net_cash_value": _val_or_empty(vest.net_cash_value),
                    "is_projected": vest.is_projected,
                }
                vest_data.append(vest_dict)

        if not vest_data:
            self._discard_stale(f"rsu_vests_{year}.csv")
            return None

        # Round all numeric values
        dp = self.config.format.decimals
        for d in vest_data:
            for k, v in d.items():
                d[k] = _round(v, dp)

        # Summable numeric columns
        sum_cols = ["shares_vested", "gross_amount", "federal_withholding",
                    "state_withholding", "social_security", "medicare",
                    "ca_voluntary_tax", "total_tax_paid", "withheld_shares",
                    "net_shares", "net_cash_value"]

        totals: Dict[str, Any] = {
            "grant_id": "TOTAL",
            "vest_date": "",
            "fmv": "",
            "is_projected": "",
        }
        for col in sum_cols:
            totals[col] = _safe_sum(d[col] for d in vest_data)
        vest_data.append(totals)

        df = pl.DataFrame(vest_data, strict=False)

        file_path = self.output_dir / f"rsu_vests_{year}.csv"
        df.write_csv(file_path, float_precision=self.config.format.decimals)

        logger.info(f"Wrote RSU CSV: {file_path} ({len(vest_data) - 1} vests)")
        return file_path

    def write_money_ledger(self, events: List[Dict[str, Any]], year: int) -> Optional[Path]:
        """Write unified money ledger CSV with structured columns and totals row.

        Args:
            events: List of money ledger event dictionaries
            year: Year for the data

        Returns:
            Path to written file, or None if not written
        """
        if not self.config.outputs.write.ledger or not events:
            self._discard_stale(f"money_ledger_{year}.csv")
            return None

        year_events = [e for e in events if e.get("date", date.min).year == year]

        if not year_events:
            self._discard_stale(f"money_ledger_{year}.csv")
            return None

        date_fmt = self.config.format.date

        # Format dates and sort
        for e in year_events:
            if isinstance(e["date"], date):
                e["sort_key"] = e["date"]
                e["date"] = e["date"].strftime(date_fmt)
            else:
                e["sort_key"] = date.min

        year_events.sort(key=lambda e: (e.pop("sort_key"), e.pop("_sort_order", 1)))

        # Round all numeric values to configured decimal places
        dp = self.config.format.decimals
        for e in year_events:
            for k, v in e.items():
                e[k] = _round(v, dp)

        # Summable columns for totals
        sum_cols = [
            "gross_amount", "pretax_401k", "employer_match",
            "taxable_wages",
            "social_security", "medicare",
            "federal_withholding", "state_withholding", "ca_voluntary_tax",
            "total_tax_paid", "post_tax_pay",
            "roth_401k", "aftertax_401k",
            "espp_contrib", "rsu_tax_refund", "espp_refund", "net_amount",
            "shares",
        ]

        # Build totals row
        totals: Dict[str, Any] = {"date": "TOTAL", "category": "", "description": ""}
        for col in sum_cols:
            totals[col] = _round(_safe_sum(e.get(col) for e in year_events), dp)
        for col in ["fmv", "is_projected", "is_pending"]:
            totals[col] = ""

        # Effective tax rate on TOTAL row
        total_gross = totals.get("gross_amount", 0) or 0
        total_tax = totals.get("total_tax_paid", 0) or 0
        totals["effective_tax_rate"] = _round(total_tax / total_gross, dp + 2) if total_gross > 0 else ""

        # Add empty effective_tax_rate to individual events so column exists
        for e in year_events:
            if "effective_tax_rate" not in e:
                e["effective_tax_rate"] = ""

        year_events.append(totals)

        df = pl.DataFrame(year_events, strict=False)

        column_order = [
            "date", "category", "description",
            "gross_amount",
            "pretax_401k", "employer_match",
            "taxable_wages",
            "social_security", "medicare",
            "federal_withholding", "state_withholding", "ca_voluntary_tax",
            "total_tax_paid",
            "effective_tax_rate",
            "post_tax_pay",
            "roth_401k", "aftertax_401k",
            "espp_contrib", "rsu_tax_refund", "espp_refund",
            "net_amount",
            "shares", "fmv",
            "is_projected", "is_pending",
        ]

        available_columns = [col for col in column_order if col in df.columns]
        df = df.select(available_columns)

        file_path = self.output_dir / f"money_ledger_{year}.csv"
        df.write_csv(file_path, float_precision=self.config.format.decimals)

        logger.info(f"Wrote money ledger CSV: {file_path} ({len(year_events) - 1} events)")
        return file_path

    def _write_yearly_csv(self, filename: str, rows: Dict[int, Optional[Dict[str, Any]]],
                          columns: List[str], enabled: bool) -> Optional[Path]:
        """Write one row per year (years with no row are skipped)."""
        rows = {year: row for year, row in rows.items() if row}
        if not enabled or not rows:
            self._discard_stale(filename)
            return None

        dp = self.config.format.decimals
        records = [
            {"year": year, **{col: _round(row.get(col), dp) for col in columns}}
            for year, row in sorted(rows.items())
        ]
        file_path = self.output_dir / filename
        pl.DataFrame(records, strict=False).write_csv(file_path, float_precision=dp)
        logger.info(f"Wrote {filename}: {file_path} ({len(records)} years)")
        return file_path

    def write_total_comp(self, rows: Dict[int, Dict[str, Any]]) -> Optional[Path]:
        """Write total compensation (paychecks + RSU vests), one row per year.

        Args:
            rows: Year -> compensation summary from ``summarize_compensation``

        Returns:
            Path to written file, or None if not written
        """
        return self._write_yearly_csv("total_comp.csv", rows, [
            "base_pay", "sign_on", "bonuses", "relocation",
            "rsu_vested", "rsu_projection_price", "rsu_projected_value",
            "total_comp", "employer_401k_match",
        ], self.config.outputs.write.total_comp)

    def write_tax_report(self, year: int,
                         estimate: Optional[Dict[str, Any]]) -> Dict[str, Optional[Path]]:
        """Write the year's tax report as Markdown (with the reasoning) and CSV
        (the numbers, federal and CA side by side).

        Args:
            year: Tax year
            estimate: Estimate from ``estimate_returns`` (None if skipped)

        Returns:
            Path of each written report ("md", "csv"), or None if not written
        """
        names = {"md": f"tax_report_{year}.md", "csv": f"tax_report_{year}.csv"}
        if not self.config.outputs.include_tax_liability_estimates or not estimate:
            for filename in names.values():
                self._discard_stale(filename)
            return {kind: None for kind in names}

        md_path = self.output_dir / names["md"]
        md_path.write_text(render_tax_report(year, estimate))

        dp = self.config.format.decimals
        rows = [{**r, "federal": _round(r["federal"], dp), "california": _round(r["california"], dp)}
                for r in tax_report_rows(estimate)]
        csv_path = self.output_dir / names["csv"]
        pl.DataFrame(rows, schema={"item": pl.Utf8, "federal": pl.Float64, "california": pl.Float64,
                                   "note": pl.Utf8}).write_csv(csv_path, float_precision=dp)
        logger.info(f"Wrote tax report: {md_path} and {csv_path}")
        return {"md": md_path, "csv": csv_path}

    def create_money_ledger_events(self, periods_data: List[Dict[str, Any]],
                                 espp_purchases: List, rsu_vests: List,
                                 first_year_adjustments: List = None,
                                 first_year_config=None,
                                 start_date: Optional[date] = None) -> List[Dict[str, Any]]:
        """Create money ledger events from all income sources with structured columns.

        Args:
            periods_data: Pay period data
            espp_purchases: ESPP purchase objects
            rsu_vests: RSU vest objects
            first_year_adjustments: First year adjustment data
            first_year_config: Resolved FirstYearAdjustments config (for untaxed amounts)
            start_date: Employment start date (for adjustment row dates)

        Returns:
            List of money ledger event dictionaries
        """
        events = []

        # Add pay period events — full column breakdown matching pay periods CSV
        for period in periods_data:
            taxable_wages = period.get("taxable_wages", period["gross_pay"] - period["pretax_401k"])
            post_tax_pay = period.get("post_tax_pay", taxable_wages - period["total_tax_paid"])

            event = {
                "date": period["pay_date"],
                "_sort_order": 1,
                "category": "wages",
                "description": f"Pay period {period['period_index']}",
                "gross_amount": period["gross_pay"],
                "pretax_401k": period.get("pretax_401k", 0.0),
                "employer_match": period.get("employer_match", 0.0),
                "taxable_wages": taxable_wages,
                "social_security": period.get("social_security", 0.0),
                "medicare": period.get("medicare", 0.0),
                "federal_withholding": period.get("federal_withholding", 0.0),
                "state_withholding": period.get("state_withholding", 0.0),
                "ca_voluntary_tax": period.get("ca_voluntary_tax", 0.0),
                "total_tax_paid": period.get("total_tax_paid", 0.0),
                "post_tax_pay": post_tax_pay,
                "roth_401k": period.get("roth_401k", 0.0),
                "aftertax_401k": period.get("aftertax_401k", 0.0),
                "espp_contrib": period.get("espp_contrib", 0.0),
                "rsu_tax_refund": period.get("rsu_tax_refund", 0.0),
                "espp_refund": period.get("espp_refund", 0.0),
                "net_amount": period.get("final_take_home", 0.0),
                "shares": None,
                "fmv": None,
            }
            events.append(event)

        # Add ESPP purchase events
        for purchase in espp_purchases:
            if purchase.is_pending:
                event = {
                    "date": purchase.offering_start_date,
                    "_sort_order": 2,
                    "category": "espp_pending",
                    "description": f"ESPP pending {purchase.cycle_id}",
                    "gross_amount": None,
                    "pretax_401k": None,
                    "employer_match": None,
                    "taxable_wages": None,
                    "social_security": None,
                    "medicare": None,
                    "federal_withholding": None,
                    "state_withholding": None,
                    "ca_voluntary_tax": None,
                    "total_tax_paid": None,
                    "post_tax_pay": None,
                    "roth_401k": None,
                    "aftertax_401k": None,
                    "espp_contrib": None,
                    "net_amount": None,
                    "shares": None,
                    "fmv": None,
                    "is_pending": True,
                }
            else:
                event = {
                    "date": purchase.purchase_date,
                    "_sort_order": 2,
                    "category": "espp_purchase",
                    "description": f"ESPP purchase {purchase.cycle_id}",
                    "gross_amount": None,
                    "pretax_401k": None,
                    "employer_match": None,
                    "taxable_wages": None,
                    "social_security": None,
                    "medicare": None,
                    "federal_withholding": None,
                    "state_withholding": None,
                    "ca_voluntary_tax": None,
                    "total_tax_paid": None,
                    "post_tax_pay": None,
                    "roth_401k": None,
                    "aftertax_401k": None,
                    "espp_contrib": None,
                    "net_amount": (purchase.shares_purchased * purchase.purchase_price
                                   if purchase.shares_purchased and purchase.purchase_price else None),
                    "shares": purchase.shares_purchased,
                    "fmv": purchase.purchase_day_price,
                }
            events.append(event)

        # Add RSU vest events
        for vest in rsu_vests:
            if vest.gross_amount is None:
                event = {
                    "date": vest.vest_date,
                    "_sort_order": 3,
                    "category": "rsu_projected",
                    "description": f"RSU projected {vest.grant_id}",
                    "gross_amount": None,
                    "pretax_401k": None,
                    "employer_match": None,
                    "taxable_wages": None,
                    "social_security": None,
                    "medicare": None,
                    "federal_withholding": None,
                    "state_withholding": None,
                    "ca_voluntary_tax": None,
                    "total_tax_paid": None,
                    "post_tax_pay": None,
                    "roth_401k": None,
                    "aftertax_401k": None,
                    "espp_contrib": None,
                    "net_amount": None,
                    "shares": vest.shares_vested,
                    "fmv": None,
                    "is_projected": True,
                }
            else:
                event = {
                    "date": vest.vest_date,
                    "_sort_order": 3,
                    "category": "rsu_projected" if vest.is_projected else "rsu_vest",
                    "description": f"RSU {'projected' if vest.is_projected else 'vest'} {vest.grant_id}",
                    "gross_amount": vest.gross_amount,
                    "pretax_401k": None,
                    "employer_match": None,
                    "taxable_wages": vest.gross_amount,
                    "social_security": vest.social_security,
                    "medicare": vest.medicare,
                    "federal_withholding": vest.federal_withholding,
                    "state_withholding": vest.state_withholding,
                    "ca_voluntary_tax": vest.ca_voluntary_tax,
                    "total_tax_paid": vest.total_tax_paid,
                    "post_tax_pay": vest.gross_amount - vest.total_tax_paid,
                    "roth_401k": None,
                    "aftertax_401k": None,
                    "espp_contrib": None,
                    "net_amount": vest.net_cash_value,
                    "shares": vest.net_shares,
                    "fmv": vest.fmv,
                    **({"is_projected": True} if vest.is_projected else {}),
                }
            events.append(event)

        # Add first year adjustments
        adj_date = start_date or self.config.person.start_date
        if first_year_adjustments:
            for adjustment_type, contrib_result, tax_result in first_year_adjustments:
                if adjustment_type == "sign_on_bonus":
                    gross = tax_result.federal_tax_base + (contrib_result.pretax_401k if contrib_result else 0)
                    pretax = contrib_result.pretax_401k if contrib_result else 0.0
                    employer = contrib_result.employer_match if contrib_result else 0.0
                    # Roth/after-tax withheld from the bonus reduce net cash and
                    # count toward the annual 401(k) totals.
                    roth = contrib_result.roth_401k if contrib_result else 0.0
                    aftertax = contrib_result.aftertax_401k if contrib_result else 0.0
                    event = {
                        "date": adj_date,
                        "_sort_order": 0,
                        "category": "sign_on",
                        "description": "Sign-on bonus",
                        "gross_amount": gross,
                        "pretax_401k": pretax,
                        "employer_match": employer,
                        "taxable_wages": gross - pretax,
                        "social_security": tax_result.social_security,
                        "medicare": tax_result.medicare,
                        "federal_withholding": tax_result.federal_withholding,
                        "state_withholding": tax_result.state_withholding,
                        "ca_voluntary_tax": tax_result.ca_voluntary_tax,
                        "total_tax_paid": tax_result.total_tax_paid,
                        "post_tax_pay": (gross - pretax) - tax_result.total_tax_paid,
                        "roth_401k": roth,
                        "aftertax_401k": aftertax,
                        "espp_contrib": None,
                        "net_amount": tax_result.net_cash - roth - aftertax,
                        "shares": None,
                        "fmv": None,
                    }
                    events.append(event)

                else:
                    # Supplemental pay withheld at flat rates: relocation and one-off payments
                    pay_date, kind, description, in_kind = _supplemental_meta(
                        adjustment_type, contrib_result, adj_date)
                    gross = tax_result.federal_tax_base
                    event = {
                        "date": pay_date,
                        "_sort_order": 0,
                        "category": kind,
                        "description": description,
                        "gross_amount": gross,
                        "pretax_401k": None,
                        "employer_match": None,
                        "taxable_wages": gross,
                        "social_security": tax_result.social_security,
                        "medicare": tax_result.medicare,
                        "federal_withholding": tax_result.federal_withholding,
                        "state_withholding": tax_result.state_withholding,
                        "ca_voluntary_tax": tax_result.ca_voluntary_tax,
                        "total_tax_paid": tax_result.total_tax_paid,
                        "post_tax_pay": gross - tax_result.total_tax_paid,
                        "roth_401k": None,
                        "aftertax_401k": None,
                        "espp_contrib": None,
                        "net_amount": tax_result.net_cash - in_kind,
                        "shares": None,
                        "fmv": None,
                    }
                    events.append(event)

        return events

    def _flatten_dict(self, d: Dict[str, Any], parent_key: str = '', sep: str = '_') -> Dict[str, Any]:
        """Flatten nested dictionary for CSV output."""
        items = []
        for k, v in d.items():
            new_key = f"{parent_key}{sep}{k}" if parent_key else k
            if isinstance(v, dict):
                items.extend(self._flatten_dict(v, new_key, sep=sep).items())
            elif isinstance(v, list):
                items.append((new_key, str(v)))
            else:
                items.append((new_key, v))
        return dict(items)

    def write_all_outputs(self, year: int, periods_data: List[Dict[str, Any]],
                         espp_purchases: List, rsu_vests: List,
                         year_summary: Dict[str, Any],
                         first_year_adjustments: List = None,
                         first_year_config=None,
                         start_date: Optional[date] = None,
                         ledger_events: List[Dict[str, Any]] = None) -> Dict[str, Optional[Path]]:
        """Write all configured outputs for a year.

        Args:
            year: Year for the data
            periods_data: Pay period data
            espp_purchases: ESPP purchase objects
            rsu_vests: RSU vest objects
            year_summary: Year summary data (no longer written to file)
            first_year_adjustments: First year adjustment data
            first_year_config: Resolved FirstYearAdjustments config (for untaxed amounts)
            start_date: Employment start date (for adjustment row dates)
            ledger_events: Pre-built money ledger events (if None, created here)

        Returns:
            Dictionary mapping output type to file path (or None if not written)
        """
        written_files = {}

        # Write pay periods
        written_files["pay_periods"] = self.write_pay_periods(
            periods_data, year,
            first_year_adjustments=first_year_adjustments,
            first_year_config=first_year_config,
            start_date=start_date,
        )

        # Write ESPP
        written_files["espp"] = self.write_espp(espp_purchases, year)

        # Write RSU
        written_files["rsu"] = self.write_rsu(rsu_vests, year)

        # Write money ledger
        if ledger_events is None:
            ledger_events = self.create_money_ledger_events(
                periods_data, espp_purchases, rsu_vests, first_year_adjustments,
                first_year_config=first_year_config,
                start_date=start_date,
            )
        written_files["money_ledger"] = self.write_money_ledger(ledger_events, year)

        return written_files
