"""An unknown value scores as neutral, however pandas delivers it.

Audit 2026-11-26: the screener frame is built from rows where only some names
carry a number, so pandas turns the gaps into NaN. NaN passed every
`is not None` test and then failed every threshold, landing in the worst
bucket: the same name with no fundamentals scored 5.0 beside a name that had
them and 50.0 alone, and an unknown earnings date scored as earnings tomorrow.
"""
import math

import pandas as pd

from agents.options_agent import OptionsAgent
from scoring.composite_score import composite_trade_score
from screener.stock_screener import StockScreener

_FULL = {"symbol": "AAA", "price": 40.0, "profit_margin": 0.15, "revenue_growth": 0.10,
         "debt_to_equity": 0.8, "current_ratio": 1.5, "recommendation": "buy",
         "above_ma50": True, "above_ma200": True, "rsi_14": 50.0,
         "drawdown_from_52w_high": -0.10, "hv_20": 0.45, "hv_60": 0.40,
         "short_float": 0.05, "days_to_earnings": 60}
_BARE = {"symbol": "BBB", "price": 30.0, "profit_margin": None, "revenue_growth": None,
         "debt_to_equity": None, "current_ratio": None, "recommendation": None,
         "above_ma50": True, "above_ma200": True, "rsi_14": None,
         "drawdown_from_52w_high": None, "hv_20": 0.45, "hv_60": 0.40,
         "short_float": None, "days_to_earnings": None}


def _scores(rows):
    df = StockScreener()._apply_soft_scores(pd.DataFrame(rows))
    return df.set_index("symbol")


def test_missing_fundamentals_score_the_same_in_any_company():
    alone = _scores([_BARE]).loc["BBB"]
    mixed = _scores([_FULL, _BARE]).loc["BBB"]
    assert alone["fundamental_score"] == 50.0
    assert mixed["fundamental_score"] == 50.0       # was 5.0
    assert mixed["technical_score"] == alone["technical_score"]   # NaN drawdown was -12
    assert mixed["risk_flags"] == alone["risk_flags"]


def test_unknown_earnings_date_is_neutral_not_imminent():
    common = dict(monthly_return_pct=2.2, pop_estimate=0.78, liquidity_score=70,
                  fundamental_score=60, technical_score=55, iv_rank=None,
                  risk_flags=[], downside_buffer_pct=8.0)
    unknown = composite_trade_score(days_to_earnings=None, **common)
    as_nan = composite_trade_score(days_to_earnings=float("nan"), **common)
    assert as_nan["final_score"] == unknown["final_score"]
    assert as_nan["component_scores"]["earnings_score"] == 80.0


def test_the_options_agent_hands_on_none_not_nan():
    frame = pd.DataFrame([_FULL, _BARE])
    row = frame.iloc[1]
    assert math.isnan(row["days_to_earnings"])                  # what pandas delivers
    chain = {"puts": pd.DataFrame([{"strike": 27.0, "bid": 0.60, "ask": 0.64,
                                    "openInterest": 500, "volume": 100,
                                    "delta": -0.20, "impliedVolatility": 0.50}]),
             "calls": pd.DataFrame()}
    opps = OptionsAgent(use_mock=False, csp_only=True)._extract_opportunities(
        "BBB", 30.0, chain, "2026-12-18", 30, 50.0, row)
    assert opps and opps[0]["days_to_earnings"] is None
    assert opps[0]["rsi_14"] is None and opps[0]["drawdown_from_52w_high"] is None


def test_none_if_missing_leaves_real_values_alone():
    from scoring.composite_score import none_if_missing
    assert none_if_missing(float("nan")) is None
    assert none_if_missing(pd.NA) is None
    assert none_if_missing(0) == 0 and none_if_missing(False) is False
    assert none_if_missing("Tech") == "Tech"
    assert none_if_missing(["a", "b"]) == ["a", "b"]
