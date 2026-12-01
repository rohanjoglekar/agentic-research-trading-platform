"""The short-put POP has no dividend term until a source supplies one with
known units.

Audit 2026-11-26: neither data client returned a dividend yield, so the term
was 0 on every live row, and its normaliser guessed units: anything above 0.5
was read as a percent, so a 0.45% yield given in percent form was read as 45%
and clamped to 12%, cutting the POP of a stock that barely pays.
"""
import inspect
import math

from strategies.cash_secured_put import calculate_csp_metrics, scan_csps_for_stock


def _n(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2)))


def test_pop_is_plain_black_scholes():
    m = calculate_csp_metrics(stock_price=100.0, strike=90.0, bid=1.0, ask=1.1, dte=35,
                              open_interest=500, iv=0.40)
    T = 35 / 365
    d2 = (math.log(100 / 90) + (0.045 - 0.5 * 0.16) * T) / (0.40 * math.sqrt(T))
    assert m["pop_estimate"] == round(_n(d2), 3)


def test_a_yield_cannot_reach_the_pop():
    assert "dividend_yield" not in inspect.signature(calculate_csp_metrics).parameters
    assert "dividend_yield" not in inspect.signature(scan_csps_for_stock).parameters
