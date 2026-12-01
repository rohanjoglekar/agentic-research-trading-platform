"""A live trade has no IV rank, and the scan must not show one.

Audit 2026-11-26: live screener rows never carry iv_rank (no source ranks
implied volatility against its own history), and the options agent filled the
gap with 50. Every live trade showed "IV Rank 50" and the score's IV term was a
constant.
"""
import pandas as pd

from agents.options_agent import OptionsAgent
from agents.recommendation_agent import RecommendationAgent

_LIVE_ROW = pd.Series({"symbol": "AAA", "price": 30.0, "fundamental_score": 60.0,
                       "technical_score": 55.0, "days_to_earnings": 50, "hv_20": 0.45,
                       "rsi_14": 50.0, "drawdown_from_52w_high": -0.10,
                       "recent_30d_return_pct": 0.02, "sector": "Technology"})
_CHAIN = {"puts": pd.DataFrame([{"strike": 27.0, "bid": 0.60, "ask": 0.64,
                                 "openInterest": 500, "volume": 100,
                                 "delta": -0.20, "impliedVolatility": 0.50}]),
          "calls": pd.DataFrame()}


def _opps():
    return OptionsAgent(use_mock=False, csp_only=True)._extract_opportunities(
        "AAA", 30.0, _CHAIN, "2026-12-18", 30, 50.0, _LIVE_ROW)


def test_a_live_row_hands_on_no_iv_rank():
    opps = _opps()
    assert opps and opps[0]["iv_rank"] is None


def test_the_scan_output_has_no_iv_rank_column_or_claim():
    agent = RecommendationAgent(regime="calm")
    agent.use_llm = False
    df = agent.run(_opps())
    assert "IV Rank" not in df.columns
    assert "IV rank" not in df.iloc[0]["Explanation"]


def test_a_row_that_has_a_rank_keeps_it():
    row = _LIVE_ROW.copy()
    row["iv_rank"] = 72
    opps = OptionsAgent(use_mock=False, csp_only=True)._extract_opportunities(
        "AAA", 30.0, _CHAIN, "2026-12-18", 30, 50.0, row)
    assert opps[0]["iv_rank"] == 72
