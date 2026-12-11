"""Valuation references from disclosed EPS and actual cash dividends."""

from math import isfinite
from statistics import median


def calculate_references(*, year, announced_month, cumulative_eps, dividend_year,
                         annual_eps, cash_dividend, year_end_pe):
    """Use cumulative basic EPS and cash dividends matched to their earnings year."""
    if not 1 <= announced_month <= 12 or not isfinite(cumulative_eps):
        raise ValueError("累計 EPS 的公告期間或數值無效")
    annualized_eps = cumulative_eps * 12 / announced_month
    payout = None
    if (dividend_year is not None and dividend_year < year
            and annual_eps is not None and isfinite(annual_eps) and annual_eps > 0
            and cash_dividend is not None and isfinite(cash_dividend) and cash_dividend >= 0):
        payout = cash_dividend / annual_eps
    pe_samples = {
        fiscal_year: pe for fiscal_year, pe in sorted(year_end_pe.items())
        if year - 5 <= fiscal_year < year and isfinite(pe) and pe > 0
    }
    reference_pe = median(pe_samples.values()) if len(pe_samples) == 5 else None
    projected_dividend = annualized_eps * payout if payout is not None and annualized_eps > 0 else None
    return {
        "eps_year": year, "announced_month": announced_month,
        "cumulative_eps": cumulative_eps, "annualized_eps": annualized_eps,
        "dividend_year": dividend_year, "annual_eps": annual_eps,
        "actual_cash_dividend": cash_dividend, "actual_payout_rate": payout,
        "projected_cash_dividend": projected_dividend, "yield_target": 0.05,
        "yield_reference_price": projected_dividend / 0.05 if projected_dividend is not None else None,
        "pe_samples": pe_samples, "five_year_median_pe": reference_pe,
        "pe_reference_price": annualized_eps * reference_pe if reference_pe is not None and annualized_eps > 0 else None,
    }
