"""The yfinance client is the consensus lookup and nothing more.

Audit 2026-11-26: only get_stock_info was still used, and as a screener or
options client the class was wrong in four ways (a past earnings date read as
"0 days", debtToEquity in percent against ratio thresholds, numpy booleans
failing `is True`, a NaN openInterest dropping a whole expiration).
"""
import types

import data.yfinance_client as yc
from agents.analyst_consensus import fetch

_INFO = {"currentPrice": 25.0, "recommendationKey": "buy", "targetMeanPrice": 30.0,
         "numberOfAnalystOpinions": 12, "debtToEquity": 145.0,
         "earningsTimestamp": 1_700_000_000}


def _fake_yf(monkeypatch):
    monkeypatch.setattr(yc.yf, "Ticker", lambda sym: types.SimpleNamespace(info=dict(_INFO)))


def test_only_the_consensus_lookup_is_left():
    public = {m for m in dir(yc.YFinanceClient) if not m.startswith("_")}
    assert public == {"get_stock_info"}


def test_it_returns_only_the_fields_the_lookup_reads(monkeypatch):
    _fake_yf(monkeypatch)
    info = yc.YFinanceClient().get_stock_info("AAA")
    assert set(info) == {"symbol", "price", "recommendation", "analyst_target",
                         "number_of_analysts"}


def test_the_consensus_signal_still_reads_it(monkeypatch):
    _fake_yf(monkeypatch)
    sig = fetch("AAA", None, yc.YFinanceClient())
    assert sig["recommendation"] == "Buy" and sig["n_analysts"] == 12
    assert sig["multiplier"] == round(1.04 * 1.03, 3)     # Buy, +20% to target
