"""The stock-level risk flags reach the trade score, built one way for the live
scan and the replay.

Audit 2026-11-26: the screener's stock-level flags stayed on the candidate and
never joined the trade's flag list, so the earnings, revenue-declining and
below-200-day multipliers never fired live, while the replay built an earnings
flag of its own and applied a 0.75 haircut the live scan never did. The
bankruptcy and dilution multipliers had no producer anywhere.
"""
import math
import sys
from pathlib import Path

import pandas as pd

from agents.options_agent import OptionsAgent
from agents.recommendation_agent import RecommendationAgent
from config.settings import FLAG_MULTIPLIERS
from screener.stock_screener import StockScreener

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backtests" / "csp_universe"))

_ROW = {"symbol": "AAA", "price": 30.0, "profit_margin": 0.12, "revenue_growth": 0.06,
        "debt_to_equity": 0.9, "current_ratio": 1.6, "short_float": 0.05,
        "recommendation": None, "above_ma50": False, "above_ma200": False,
        "rsi_14": 50.0, "drawdown_from_52w_high": -0.20, "hv_20": 0.45, "hv_60": 0.40,
        "days_to_earnings": 20, "recent_30d_return_pct": 0.0}
_CHAIN = {"puts": pd.DataFrame([{"strike": 27.0, "bid": 0.60, "ask": 0.64,
                                 "openInterest": 500, "volume": 100,
                                 "delta": -0.20, "impliedVolatility": 0.50}]),
          "calls": pd.DataFrame()}


def _trade():
    cand = StockScreener()._apply_soft_scores(pd.DataFrame([_ROW])).iloc[0]
    opps = OptionsAgent(use_mock=False, csp_only=True)._extract_opportunities(
        "AAA", 30.0, _CHAIN, "2026-12-18", 30, 50.0, cand)
    assert len(opps) == 1
    return opps[0]


def test_stock_flags_join_the_trade_and_cut_its_score():
    trade = _trade()
    assert "Earnings in 20 days" in trade["flags"]
    assert "Below 200-day MA (downtrend)" in trade["flags"]
    scored = RecommendationAgent(regime="calm")._score_trade(trade)
    want = FLAG_MULTIPLIERS["earnings"] * FLAG_MULTIPLIERS["below_200ma"]
    assert math.isclose(scored["flag_multiplier"], round(want, 3))


def test_the_screener_and_the_replay_share_one_builder():
    import replay
    from scoring.composite_score import stock_risk_flags
    assert replay.stock_risk_flags is stock_risk_flags
    cand = StockScreener()._apply_soft_scores(pd.DataFrame([_ROW])).iloc[0]
    assert cand["risk_flags"] == stock_risk_flags(days_to_earnings=20, above_ma200=False,
                                                  rsi_14=50.0, short_float=0.05,
                                                  revenue_growth=0.06, debt_to_equity=0.9,
                                                  current_ratio=1.6, profit_margin=0.12)


def test_the_replay_knows_the_200_day_average():
    import replay
    days = [f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(260)]
    falling = [200.0 - i * 0.5 for i in range(260)]
    st = replay.Stock({"d": days, "c": falling, "ca": falling, "v": [2e6] * 260},
                      {d: i for i, d in enumerate(days)}, [], {})
    assert st.stats(150)[4] is None                 # fewer than 200 sessions
    assert st.stats(250)[4] is False                # below its 200-day average


def test_no_multiplier_without_a_producer():
    assert "bankruptcy" not in FLAG_MULTIPLIERS and "dilution" not in FLAG_MULTIPLIERS
