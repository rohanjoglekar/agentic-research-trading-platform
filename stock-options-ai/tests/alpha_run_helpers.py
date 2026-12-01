"""Offline harness for driving trading.alpha_runner.run() end to end.

A fake Alpaca client stands in for the dedicated paper account: it serves the
account, positions, clock and quotes it is given and records every order call in
the order it was made. Nothing leaves the process. Tickers are invented.
"""
from __future__ import annotations

import datetime as dt
import json

import trading.alpaca_executor as alpaca_executor
from config.settings import ALPHA
from trading import alpha_runner as ar

SECTORS = ["Tech", "Health", "Energy", "Retail", "Media", "Industrials", "Utilities", "Materials"]
ETF_QUOTES = {"VOO": 500.0, "QQQ": 450.0, "BIL": 91.5, "SPY": 757.2}


def rows(n=30, last=100.0, over=None):
    """Research rows N00 … N{n-1}: strictly descending score, spread over sectors.
    `over` maps a symbol to the fields to replace on its row."""
    over = over or {}
    out = []
    for i in range(n):
        sym = f"N{i:02d}"
        r = {"symbol": sym, "score": 85.0 - i * 0.5, "sector": SECTORS[i % len(SECTORS)],
             "tier": "buy", "last": last, "confidence": 0.9}
        r.update(over.get(sym, {}))
        out.append(r)
    return out


def position(sym, mv, price=100.0, plpc=0.0):
    return {"symbol": sym, "market_value": str(mv), "current_price": str(price),
            "avg_entry_price": str(price / (1 + plpc)), "unrealized_plpc": str(plpc),
            "qty": str(mv / price), "asset_class": "us_equity"}


class Broker:
    """State shared by the fake client instances (get_account builds a new one)."""

    def __init__(self, equity, cash, positions, market_open=True, quotes=None,
                 fill=True):
        self.equity, self.cash = float(equity), float(cash)
        self.positions = list(positions)
        self.market_open = market_open
        self.quotes = dict(ETF_QUOTES if quotes is None else quotes)
        self.fill = fill                  # do orders change cash at once (instant fill)?
        self.calls: list[tuple] = []      # ("buy"|"sell"|"close", symbol, notional)
        self.account_reads = 0
        self.min_cash = self.cash         # lowest cash seen while orders went out

    def _spend(self, usd):
        if self.fill:
            self.cash -= usd
            self.min_cash = min(self.min_cash, self.cash)

    def _mv(self, sym):
        return sum(float(p["market_value"]) for p in self.positions if p["symbol"] == sym)

    def client(self):
        broker = self

        class FakeAlpaca:
            def __init__(self, **kw):
                self.base = kw.get("base_url", "")

            def account(self):
                broker.account_reads += 1
                return {"equity": str(broker.equity), "cash": str(broker.cash)}

            def list_positions(self):
                return broker.positions

            def clock(self):
                return {"is_open": broker.market_open}

            def latest_price(self, s):
                return broker.quotes.get(s)

            def submit_equity_notional(self, symbol, notional, side, time_in_force="day"):
                broker.calls.append((side, symbol, round(float(notional), 2)))
                broker._spend(-float(notional) if side == "sell" else float(notional))
                return {"id": f"o{len(broker.calls)}", "status": "accepted"}

            def close_position(self, symbol):
                mv = broker._mv(symbol)
                broker.calls.append(("close", symbol, round(mv, 2)))
                broker._spend(-mv)
                return {"id": f"o{len(broker.calls)}", "status": "accepted"}

        return FakeAlpaca


def install(tmp_path, monkeypatch, broker, research_rows, mode="full_execute", **cfg_over):
    """Point a copy of ALPHA at tmp files and the fake broker → the cfg for run()."""
    research = tmp_path / "research.json"
    research.write_text(json.dumps({
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "stocks": research_rows,
    }))
    cfg = {**ALPHA, "mode": mode, "research_path": str(research),
           "state_path": str(tmp_path / "alpha_state.json"),
           "positions_path": str(tmp_path / "alpha_positions.json"),
           "policy_path": str(tmp_path / "alpha_policy.json"), **cfg_over}
    # Test-only placeholders: the fake client never sends them anywhere.
    monkeypatch.setenv(cfg["alpaca_key_env"], "test-key")
    monkeypatch.setenv(cfg["alpaca_secret_env"], "test-secret")
    monkeypatch.delenv(cfg["alpaca_base_env"], raising=False)
    monkeypatch.setattr(alpaca_executor, "AlpacaTrader", broker.client())
    monkeypatch.setattr(ar.time, "sleep", lambda s: None)
    monkeypatch.setattr(ar, "_price_cache_last", lambda s: None)
    return cfg
