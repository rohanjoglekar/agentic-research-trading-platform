"""Long-only, no leverage: buys are funded by cash, and sells go out first.

The order loop placed orders alphabetically (BIL and the N-names before the sells
that fund them) and never read cash or buying power, so on a margin paper account
a rebalance could buy on margin first and sell afterwards, and buys could exceed
the cash the account holds. Now:
  * every sell is placed before any buy;
  * buys are scaled pro rata so they never spend more than the cash on hand plus
    what the placed sells have actually raised, less the cash_buffer floor
    (the cash is re-read after the sells; unfilled proceeds are not spent);
  * no cash figure from the account → no buys (sells still go out).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import trading.alpaca_executor as alpaca_executor  # noqa: E402
from tests.alpha_run_helpers import Broker, install, position, rows  # noqa: E402
from trading import alpha_runner as ar  # noqa: E402

EQUITY = 1_000_000.0
CFG = {"cash_buffer": 0.01, "min_trade_usd": 50.0}

# With no "extremely good buys" the reserve sits at its 18% ceiling and the core is
# 12% of the remaining 81%: BIL $180,000, VOO $58,320, QQQ $38,880. Held at exactly
# those values they need no order; OLD1 is not in research, so it is sold.
HELD = [position("BIL", 180_000.0, price=91.5), position("VOO", 58_320.0, price=500.0),
        position("QQQ", 38_880.0, price=450.0), position("OLD1", 60_000.0)]
CASH = EQUITY - sum(float(p["market_value"]) for p in HELD)          # 662,800
SATELLITE = 0.81 * 0.88 * EQUITY                                       # 712,800 to buy


def _buy(sym, usd):
    return {"symbol": sym, "side": "buy", "notional": usd, "target_usd": usd,
            "current_usd": 0.0, "drift_pct": usd / EQUITY * 100}


# ── the arithmetic ──────────────────────────────────────────────────────────

def test_buy_budget_is_cash_less_the_buffer():
    assert ar.buy_budget(100_000.0, EQUITY, CFG) == 90_000.0
    assert ar.buy_budget(5_000.0, EQUITY, CFG) == 0.0          # below the floor: no buys
    assert ar.buy_budget(-50_000.0, EQUITY, CFG) == 0.0        # already on margin
    assert ar.buy_budget(None, EQUITY, CFG) == 0.0             # unknown cash: fail closed


def test_buys_within_budget_are_untouched():
    buys = [_buy("N01", 30_000.0), _buy("N02", 20_000.0)]
    kept, dropped = ar.scale_buys(buys, 50_000.0, CFG)
    assert kept == buys and dropped == []


def test_buys_over_budget_are_scaled_pro_rata_and_never_exceed_it():
    buys = [_buy("N01", 30_000.0), _buy("N02", 20_000.0), _buy("N03", 100.0)]
    kept, dropped = ar.scale_buys(buys, 25_000.0, CFG)
    assert sum(o["notional"] for o in kept) <= 25_000.0
    assert [(o["symbol"], o["notional"], o["scaled_from"]) for o in kept] == \
        [("N01", 14_970.05, 30_000.0), ("N02", 9_980.03, 20_000.0)]
    assert dropped == ["N03"]                                  # $49.90 < min_trade_usd


# ── the runner ──────────────────────────────────────────────────────────────

def _run(tmp_path, monkeypatch, **broker_kw):
    kw = {"equity": EQUITY, "cash": CASH, "positions": list(HELD), "market_open": True}
    kw.update(broker_kw)
    broker = Broker(**kw)
    cfg = install(tmp_path, monkeypatch, broker, rows())
    return broker, ar.run(cfg)


def test_sells_are_placed_before_any_buy(tmp_path, monkeypatch):
    broker, state = _run(tmp_path, monkeypatch)
    sides = [c[0] for c in broker.calls]
    assert sides[0] == "close" and broker.calls[0][1] == "OLD1"
    assert "close" not in sides[1:] and "sell" not in sides[1:]
    assert [o["side"] for o in state["orders"]][:1] == ["sell"]


def test_buys_never_spend_more_than_cash_plus_filled_sells(tmp_path, monkeypatch):
    broker, _ = _run(tmp_path, monkeypatch)                   # the sell fills at once
    bought = sum(c[2] for c in broker.calls if c[0] == "buy")
    assert bought <= CASH + 60_000.0 - 0.01 * EQUITY + 0.01
    assert bought > 0.99 * SATELLITE                           # and the book is still built
    assert broker.min_cash >= 0.01 * EQUITY - 0.01             # never below the buffer, even
                                                               # between orders (no margin)


def test_unfilled_sell_proceeds_are_not_spent(tmp_path, monkeypatch):
    """The sell is accepted but has not filled when cash is re-read: only the cash
    already on hand funds buys (the rest waits for the next run)."""
    broker, state = _run(tmp_path, monkeypatch, fill=False)
    bought = sum(c[2] for c in broker.calls if c[0] == "buy")
    assert bought <= CASH - 0.01 * EQUITY + 0.01               # 652,800, not 712,800
    assert any("scaled" in n for n in state["notes"])


def test_no_cash_figure_means_no_buys(tmp_path, monkeypatch):
    broker = Broker(equity=EQUITY, cash=CASH, positions=list(HELD), market_open=True)
    client = broker.client()

    class NoCash(client):
        def account(self):
            return {"equity": str(EQUITY)}                     # cash missing

    cfg = install(tmp_path, monkeypatch, broker, rows())
    monkeypatch.setattr(alpaca_executor, "AlpacaTrader", NoCash)
    ar.run(cfg)
    assert [c[0] for c in broker.calls] == ["close"]           # the sell, and nothing else


def test_the_advisory_plan_shows_the_same_order_and_scale(tmp_path, monkeypatch):
    broker = Broker(equity=EQUITY, cash=CASH - 100_000.0, positions=list(HELD),
                    market_open=True)
    cfg = install(tmp_path, monkeypatch, broker, rows(), mode="advisory")
    state = ar.run(cfg)
    assert broker.calls == []
    sides = [o["side"] for o in state["orders"]]
    assert sides == sorted(sides, key=lambda s: s != "sell")  # every sell before any buy
    planned = sum(o["notional"] for o in state["orders"] if o["side"] == "buy")
    assert planned <= CASH - 100_000.0 + 60_000.0 - 0.01 * EQUITY + 0.01
    assert state["cash"] == CASH - 100_000.0
