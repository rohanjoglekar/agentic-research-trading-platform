"""jobs/alpha_backtest.py must not trade on the close that made the signal.

  * timing   — the ranking used the close of day i and the book traded at that same
               close, which no live run can do; trades now fill at the close of i+1;
  * caveat   — the universe is whatever has a price cache today (survivorship bias),
               which the printed note now says;
  * beta     — np.cov (ddof 1) over np.var (ddof 0) inflated beta by n/(n-1);
  * labels   — "core ~12%" and "core 55%" were printed whatever --core-weight said.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import ALPHA  # noqa: E402
from jobs import alpha_backtest as bt  # noqa: E402

CAP0 = 100_000.0


def _panel(days=40):
    idx = pd.bdate_range("2026-03-02", periods=days)
    cols = {"SPY": 1.004, "VOO": 1.004, "QQQ": 1.005}
    cols.update({f"N{k:02d}": 1.006 + 0.001 * k for k in range(12)})   # every name rises daily
    return pd.DataFrame({s: 100.0 * g ** np.arange(days) for s, g in cols.items()}, index=idx)


def _cfg(**over):
    cfg = dict(ALPHA, start_capital=CAP0, bt_mom_windows=[5, 2], bt_trend_sma=5,
               bt_vol_window=3, bt_warmup=6, bt_rebalance_days=10, satellite_min_score=0,
               thesis_exit_min_score=0, sell_min_hold_days=0)
    cfg["reserve_floor"] = cfg["reserve_ceiling"] = 0.02
    cfg.update(over)
    return cfg


def test_the_book_trades_the_session_after_its_signal():
    panel = _panel()
    res = bt.simulate(panel, {}, _cfg())
    start = 6
    assert res["rebal_dates"][0] == panel.index[start + 1]      # was panel.index[start]
    curve = res["strat"]
    assert curve.iloc[0] == CAP0                                # signal day: still all cash
    # Trade day: bought at that close, so no gain yet, only the costs (fees + slippage).
    assert CAP0 * (1 - 0.0005) < curve.iloc[1] < CAP0
    assert curve.iloc[2] > curve.iloc[1]                        # the gains start the day after


def test_both_sides_pay_fees_and_slippage():
    panel = _panel()
    free = bt.simulate(panel, {}, _cfg(transaction_cost_bps=0.0, slippage_bps=0.0))
    paid = bt.simulate(panel, {}, _cfg())
    assert paid["strat"].iloc[-1] < free["strat"].iloc[-1]


def test_a_core_etf_without_a_cache_is_carried_by_the_others(capsys):
    """A core ETF with no price cache is a data gap: the core ETFs that have one carry
    the whole core, rather than leaving the missing one's share in cash all along."""
    res = bt.simulate(_panel().drop(columns=["QQQ"]), {}, _cfg())
    core = 0.12 * (1 - 0.01 - 0.02)                             # core_weight × equity book
    assert abs(res["last_weights"]["VOO"] - core) < 1e-9
    assert res["core_missing"] == ["QQQ"] and res["reserve_priced"] is False
    bt.report(res)
    out = capsys.readouterr().out
    assert "no price cache for QQQ" in out and "reserve is held as cash" in out


def _res(core_weight, n=21, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2026-03-02", periods=n)
    spy = pd.Series(CAP0 * np.cumprod(1 + rng.normal(0, 0.01, n)), index=idx)
    return {"strat": spy.copy(), "spy": spy, "turnovers": [0.5], "rebal_dates": [idx[0]],
            "cap0": CAP0, "n_rebal": 1, "core_weight": core_weight, "reserve": 0.02}


def test_beta_of_a_series_against_itself_is_one(capsys):
    bt.report(_res(0.12))
    out = capsys.readouterr().out
    assert "beta 1.00" in out                                   # was 1.05 for 20 returns


def test_the_labels_follow_the_configured_weights(capsys):
    bt.report(_res(0.30), _res(0.55, seed=1))
    out = capsys.readouterr().out
    assert "core 30%" in out and "core 55%" in out
    assert "~12%" not in out


def test_the_note_names_the_survivorship_bias_and_the_timing(capsys):
    bt.report(_res(0.12))
    out = capsys.readouterr().out.lower()
    assert "survivorship" in out
    assert "next session" in out
