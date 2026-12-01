"""The analyst-consensus lookup cannot hang the scan, and it has one path.

Audit 2026-11-26: the only caller passes a YFinanceClient whose `.info` call
had no time limit, although data/market_regime.py measured yfinance hanging
indefinitely; and the default path (no client) built an Alpaca client that
carries no analyst fields, so it always returned the neutral 1.0.
"""
import inspect
import sys
import threading
import time
import types

import pytest

import agents.analyst_consensus as ac


class _HungClient:
    def __init__(self):
        self.release = threading.Event()

    def get_stock_info(self, symbol):
        self.release.wait(30)            # yfinance not answering
        return {}


@pytest.fixture
def hung(monkeypatch):
    monkeypatch.setattr(ac, "_YF_TIMEOUT_SEC", 0.2)
    client = _HungClient()
    yield client
    client.release.set()


def test_a_hung_lookup_returns_neutral_in_bounded_time(hung):
    t0 = time.monotonic()
    sig = ac.fetch("AAA", 20.0, hung)
    assert time.monotonic() - t0 < 5
    assert sig["multiplier"] == 1.0 and sig["timed_out"] is True


def test_there_is_no_default_client_path():
    param = inspect.signature(ac.fetch).parameters["yf_client"]
    assert param.default is inspect.Parameter.empty


def test_the_scan_stops_asking_after_a_timeout(monkeypatch):
    import agents.per_stock_analyst as psa
    import data.yfinance_client as yc
    calls = []

    def timing_out(symbol, price, client):
        calls.append(symbol)
        return {"multiplier": 1.0, "flags": [], "timed_out": True}

    monkeypatch.setattr(ac, "fetch", timing_out)
    monkeypatch.setattr(yc, "YFinanceClient", lambda *a, **k: object())
    monkeypatch.setattr(psa, "analyze_stock", lambda s, *a, **k: "")
    monkeypatch.setitem(sys.modules, "trading.thesis_store",
                        types.SimpleNamespace(upsert_from_scan=lambda *a, **k: None))
    stocks = [{"symbol": s, "best_score": 70.0, "current_price": 20.0,
               "strikes": [{"POP": "80.0%"}]} for s in ("AAA", "BBB", "CCC")]
    psa.analyze_top_stocks(stocks)
    assert calls == ["AAA"]
