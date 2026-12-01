"""Idle cash is swept into the names under target, not left to wait for the band.

The drift band (2% of equity) decides whether each line of the book trades. When
the reserve target drops, the T-bill sale clears the band, but the money it frees
is spread over every other line, each by much less than 2%, so no buy cleared it
and the proceeds sat in cash until those names drifted further (on 2026-12-01 a
$45.7k reserve sale was planned with no buys: cash 1% -> 5.4% of equity).

Cash is now treated as a line of the book too. When the cash left after the run's
orders is over its target by at least the drift band, it buys the names under
target, pro rata to how far each is under, never past a target and never into the
cash buffer. Sale proceeds count only once the re-read balance shows them, and a
run that could not price a holding does not sweep.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import ALPHA  # noqa: E402
from strategies.alpha_portfolio import TargetBook  # noqa: E402
from tests.alpha_run_helpers import ETF_QUOTES, Broker, install, position, rows  # noqa: E402
from trading import alpha_runner as ar  # noqa: E402

EQUITY = 1_000_000.0
SHORT = 0.07            # every name 7% under its target: each well inside the band
CFG = {"drift_band": 0.02, "min_trade_usd": 50.0, "cash_buffer": 0.01}
RESERVE = ALPHA["reserve_etf"]


def _targets(tmp_path, monkeypatch):
    """The target book for EQUITY on the standard research rows (no DCFs, so the
    reserve sits at its ceiling), from an advisory run on an empty account."""
    d = tmp_path / "plan"
    d.mkdir()
    broker = Broker(equity=EQUITY, cash=EQUITY, positions=[], market_open=False)
    state = ar.run(install(d, monkeypatch, broker, rows(), mode="advisory"))
    return {t["symbol"]: t["dollars"] for t in state["target"]}


def _held(targets, short=SHORT, reserve_over=0.0, extra=()):
    """Every name except the reserve `short` under its target, the reserve
    `reserve_over` dollars over its target; cash is what is left of EQUITY."""
    held = [position(s, round(t + reserve_over if s == RESERVE else t * (1 - short), 2),
                     price=ETF_QUOTES.get(s, 100.0))
            for s, t in targets.items()]
    held += list(extra)
    return held, EQUITY - sum(float(p["market_value"]) for p in held)


def _gap(targets, short=SHORT):
    return short * sum(t for s, t in targets.items() if s != RESERVE)


def _buys(broker):
    return {c[1]: c[2] for c in broker.calls if c[0] == "buy"}


# ── the runner ──────────────────────────────────────────────────────────────

def test_a_reserve_sale_is_reinvested_in_the_names_under_target(tmp_path, monkeypatch):
    targets = _targets(tmp_path, monkeypatch)
    gap = _gap(targets)                                        # ~$56.7k, 5.7% of equity
    held, cash = _held(targets, reserve_over=gap)              # cash is at its 1% target
    broker = Broker(equity=EQUITY, cash=cash, positions=held)
    state = ar.run(install(tmp_path, monkeypatch, broker, rows()))

    assert broker.calls[0] == ("sell", RESERVE, round(gap, 2))
    buys = _buys(broker)
    assert set(buys) == set(targets) - {RESERVE}               # was: none (each under 2%)
    for s, usd in buys.items():
        assert usd <= SHORT * targets[s] + 0.01                # never past a target
    assert sum(buys.values()) == pytest.approx(gap, abs=1.0)
    assert broker.min_cash >= 0.01 * EQUITY - 0.01             # never into the buffer
    assert broker.cash == pytest.approx(cash, abs=1.0)         # back at its target
    swept = [o for o in state["orders"] if o.get("sweep")]
    assert {o["symbol"] for o in swept} == set(buys)


def test_idle_cash_is_planned_into_the_names_under_target(tmp_path, monkeypatch):
    targets = _targets(tmp_path, monkeypatch)
    held, cash = _held(targets)                                # 5.7% of equity idle
    broker = Broker(equity=EQUITY, cash=cash, positions=held, market_open=False)
    state = ar.run(install(tmp_path, monkeypatch, broker, rows(), mode="advisory"))

    assert broker.calls == []
    planned = [o for o in state["orders"] if o["side"] == "buy"]
    assert planned and all(o.get("sweep") for o in planned)    # was: no orders at all
    assert sum(o["notional"] for o in planned) == pytest.approx(_gap(targets), abs=1.0)
    assert any(n.startswith("idle cash swept") for n in state["notes"])


def test_cash_inside_the_band_stays_put(tmp_path, monkeypatch):
    targets = _targets(tmp_path, monkeypatch)
    held, cash = _held(targets, short=0.015)                   # ~1.2% idle, under 2%
    broker = Broker(equity=EQUITY, cash=cash, positions=held)
    ar.run(install(tmp_path, monkeypatch, broker, rows()))
    assert broker.calls == []


def test_an_unfilled_reserve_sale_is_not_spent(tmp_path, monkeypatch):
    """The sale is accepted but the re-read cash does not show it yet: nothing is
    swept on the strength of it (the next run sweeps it once it has settled)."""
    targets = _targets(tmp_path, monkeypatch)
    gap = _gap(targets)
    held, cash = _held(targets, reserve_over=gap)
    broker = Broker(equity=EQUITY, cash=cash, positions=held, fill=False)
    ar.run(install(tmp_path, monkeypatch, broker, rows()))
    assert broker.calls == [("sell", RESERVE, round(gap, 2))]


def test_a_holding_the_run_cannot_price_stops_the_sweep(tmp_path, monkeypatch):
    targets = _targets(tmp_path, monkeypatch)
    blind = position("UNP1", 10_000.0)
    blind["current_price"] = None                              # no quote anywhere
    held, cash = _held(targets, extra=[blind])
    broker = Broker(equity=EQUITY, cash=cash, positions=held)
    ar.run(install(tmp_path, monkeypatch, broker, rows()))
    assert _buys(broker) == {}


# ── the arithmetic ──────────────────────────────────────────────────────────

def _book(dollars, cash_frac=0.01):
    return TargetBook(weights={s: d / EQUITY for s, d in dollars.items()},
                      dollars=dict(dollars), sleeves={"cash": cash_frac})


def test_the_sweep_stops_at_each_target_whatever_the_cash():
    book = _book({"WIN1": 100_000.0, "STB1": 50_000.0, "OLD1": 30_000.0})
    current = {"WIN1": 90_000.0, "STB1": 45_000.0, "OLD1": 31_000.0}   # OLD1 is over
    out = ar.sweep_idle_cash(book, current, [], cash_after=500_000.0,
                             budget_left=490_000.0, equity=EQUITY, cfg=CFG)
    assert {o["symbol"]: o["notional"] for o in out} == {"WIN1": 10_000.0, "STB1": 5_000.0}
    assert all(o["side"] == "buy" and o["sweep"] for o in out)


def test_the_sweep_fits_the_budget_pro_rata():
    book = _book({"WIN1": 100_000.0, "STB1": 50_000.0})
    current = {"WIN1": 70_000.0, "STB1": 35_000.0}                     # 45k under
    out = ar.sweep_idle_cash(book, current, [], cash_after=40_000.0,
                             budget_left=30_000.0, equity=EQUITY, cfg=CFG)
    assert {o["symbol"]: o["notional"] for o in out} == {"WIN1": 20_000.0, "STB1": 10_000.0}


def test_the_sweep_leaves_alone_names_that_already_have_an_order():
    book = _book({"WIN1": 100_000.0, "STB1": 50_000.0})
    current = {"WIN1": 70_000.0, "STB1": 35_000.0}
    ordered = [{"symbol": "WIN1", "side": "buy", "notional": 30_000.0}]
    out = ar.sweep_idle_cash(book, current, ordered, cash_after=60_000.0,
                             budget_left=50_000.0, equity=EQUITY, cfg=CFG)
    assert [o["symbol"] for o in out] == ["STB1"]


def test_cash_over_its_target_by_less_than_the_band_is_not_swept():
    book = _book({"WIN1": 100_000.0})
    out = ar.sweep_idle_cash(book, {"WIN1": 70_000.0}, [], cash_after=29_000.0,
                             budget_left=19_000.0, equity=EQUITY, cfg=CFG)
    assert out == []                                           # 1.9% over, band is 2%
