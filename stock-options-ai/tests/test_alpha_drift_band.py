"""The drift band is for rebalancing, not for decisions to own nothing.

Four ways the old band and pricing could leave the book holding, or selling, the
wrong thing:
  * stub     — a rotated-out holding under drift_band (2%) of equity was never sold,
               e.g. the half left after a take-profit trim once the name left the book;
  * trim     — a trim set the target to half the position unconditionally, so a +35%
               winner that had ALSO fallen out of the book was half-sold, not exited;
  * price    — only the anchor/reserve ETFs fell back to the held position's price, so
               a held satellite whose research row had no `last` dropped out of the
               book and was liquidated for want of a quote;
  * core     — with one core ETF unpriced the other took the whole core weight, buying
               on top of the unpriced ETF that the runner holds unchanged.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from strategies.alpha_portfolio import RankedName, TargetBook, build_target  # noqa: E402
from tests.alpha_run_helpers import Broker, install, position, rows  # noqa: E402
from trading import alpha_runner as ar  # noqa: E402

CFG = {"drift_band": 0.02, "min_trade_usd": 50.0}
EQUITY = 1_000_000.0


def _book(dollars):
    return TargetBook(weights={s: d / EQUITY for s, d in dollars.items()}, dollars=dict(dollars))


# ── stub ──────────────────────────────────────────────────────────────────────

def test_a_rotated_out_stub_under_the_band_is_sold():
    orders = ar.diff_orders(_book({}), {"STB1": 15_000.0}, EQUITY, CFG)     # 1.5% < 2%
    assert [(o["symbol"], o["side"], o["notional"], o["target_usd"]) for o in orders] == \
        [("STB1", "sell", 15_000.0, 0.0)]


def test_even_a_stub_below_the_minimum_trade_is_closed():
    orders = ar.diff_orders(_book({}), {"STB1": 30.0}, EQUITY, CFG)
    assert [(o["symbol"], o["side"]) for o in orders] == [("STB1", "sell")]


def test_an_unpriced_holding_is_still_held_not_sold():
    assert ar.diff_orders(_book({}), {"STB1": 15_000.0}, EQUITY, CFG, hold={"STB1"}) == []


def test_small_moves_toward_a_nonzero_target_still_respect_the_band():
    book = _book({"N01": 21_000.0, "N02": 20_000.0})
    current = {"N01": 15_000.0, "N02": 40.0}            # under by 0.6% and by 2.0%-ε
    assert ar.diff_orders(book, current, EQUITY, CFG) == []


# ── trim ──────────────────────────────────────────────────────────────────────

def _trim(mv=52_000.0, plpc=0.35):
    return {"action": "trim", "reason": f"take-profit +{plpc*100:.0f}% (trim 50%)",
            "target_usd": mv / 2, "plpc": plpc, "set_trim_watermark": plpc,
            "set_trim_cap_usd": mv / 2}


def test_a_winner_that_left_the_book_is_exited_not_half_sold():
    book = _book({"N01": 30_000.0})                     # WIN1 not in the rebuilt book
    sells = {"WIN1": _trim()}
    exited = ar.apply_sells(book, sells)
    assert book.dollars["WIN1"] == 0.0 and "WIN1" in exited
    assert sells["WIN1"]["action"] == "exit" and sells["WIN1"]["target_usd"] == 0.0
    assert "set_trim_watermark" not in sells["WIN1"]
    orders = ar.diff_orders(book, {"WIN1": 52_000.0, "N01": 30_000.0}, EQUITY, CFG,
                            force=set(sells))
    assert [(o["symbol"], o["side"], o["notional"]) for o in orders] == [("WIN1", "sell", 52_000.0)]


def test_a_trim_still_halves_a_name_the_book_keeps():
    book = _book({"WIN1": 60_000.0})
    sells = {"WIN1": _trim()}
    ar.apply_sells(book, sells)
    assert book.dollars["WIN1"] == 26_000.0 and sells["WIN1"]["action"] == "trim"


def test_a_trim_never_raises_a_target_the_book_already_cut():
    book = _book({"WIN1": 20_000.0})                    # rebuilt below the trim level
    sells = {"WIN1": _trim()}
    ar.apply_sells(book, sells)
    assert book.dollars["WIN1"] == 20_000.0 and sells["WIN1"]["target_usd"] == 20_000.0


# ── price ─────────────────────────────────────────────────────────────────────

def test_a_held_satellite_without_a_research_price_is_not_liquidated(tmp_path, monkeypatch):
    research = rows(over={"N05": {"last": None}})       # the row exists, `last` is missing
    broker = Broker(equity=1_000_000.0, cash=600_000.0, market_open=False,
                    positions=[position("N05", 40_000.0, price=100.0)])
    cfg = install(tmp_path, monkeypatch, broker, research, mode="advisory")
    state = ar.run(cfg)
    assert "N05" in state["selected"]
    assert not [o for o in state["orders"] if o["symbol"] == "N05" and o["side"] == "sell"]


def test_a_held_satellite_with_no_price_anywhere_gets_no_order(tmp_path, monkeypatch):
    research = rows(over={"N05": {"last": None}})
    held = position("N05", 40_000.0)
    held["current_price"] = None
    broker = Broker(equity=1_000_000.0, cash=600_000.0, market_open=False, positions=[held])
    cfg = install(tmp_path, monkeypatch, broker, research, mode="advisory")
    state = ar.run(cfg)
    assert not [o for o in state["orders"] if o["symbol"] == "N05"]
    assert any("N05" in n for n in state["notes"])


# ── core ──────────────────────────────────────────────────────────────────────

def test_one_unpriced_core_etf_does_not_hand_its_weight_to_the_other():
    names = [RankedName(symbol=f"N{i:02d}", score=80.0 - i, sector=f"S{i % 8}", tier="buy")
             for i in range(30)]
    px = {n.symbol: 100.0 for n in names}
    px.update({"VOO": 500.0, "QQQ": 450.0, "BIL": 91.5})
    both = build_target(names, px, EQUITY, {})
    px.pop("QQQ")
    one = build_target(names, px, EQUITY, {})
    assert abs(one.weights["VOO"] - both.weights["VOO"]) < 1e-12      # VOO keeps its 60%
    assert "QQQ" not in one.weights
    assert abs(one.sleeves["cash"] - (both.sleeves["cash"] + both.weights["QQQ"])) < 1e-9
    assert any("QQQ" in n for n in one.notes)
