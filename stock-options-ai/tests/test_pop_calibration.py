"""The POP self-calibration must be able to fall.

Audit 2026-11-26: on the paper wheel's state file all 92 classified trades
were wins, although the same file held 46 buy-backs including 5 kill-switch
closes. A filled open past its expiration counted as a win whatever happened
to it, and an Alpaca "expired" status (a day order that never traded) counted
as a win too, so the bias could only rise.
"""
import datetime
import json

import pytest

import data.pop_calibration as pc


def _iso(days_from_today: int) -> str:
    return (datetime.date.today() + datetime.timedelta(days=days_from_today)).isoformat()


def _open(i: int, *, status="filled", exp_days=-10, sold=1.00, pop=0.75) -> dict:
    occ = f"XYZ{i:03d}P00010000"
    return {"submitted_at": f"2026-08-{1 + i % 27:02d}T14:00:00Z", "symbol": "XYZ",
            "occ": occ, "strike": 10.0, "expiration": _iso(exp_days), "qty": 1,
            "limit_price": sold, "filled_avg_price": str(sold) if status == "filled" else None,
            "predicted_pop": pop, "status": status, "alpaca_order_id": f"o{i}"}


def _close(order: dict, paid: float, reason: str = "profit-take") -> dict:
    return {"submitted_at": order["submitted_at"].replace("T14", "T18"),
            "symbol": order["occ"], "ticker": "XYZ", "side": "buy", "qty": 1,
            "limit_price": paid, "filled_avg_price": str(paid), "status": "filled",
            "reason": reason}


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "STATE_PATH", tmp_path / "trader_state.json")
    monkeypatch.setattr(pc, "CALIB_PATH", tmp_path / "pop_calibration.json")

    def write(orders, closes=()):
        pc.STATE_PATH.write_text(json.dumps({"orders": list(orders), "closes": list(closes)}))
    return write


def test_a_kill_switch_buy_back_is_a_loss(state_file):
    o = _open(1)
    state_file([o], [_close(o, 4.00, "KILL-SWITCH force-close (premium 4.0x entry)")])
    trades = pc.load_closed_trades()
    assert [t["won"] for t in trades] == [False]


def test_a_day_order_that_never_traded_is_not_a_trade(state_file):
    state_file([_open(1, status="expired")])
    assert pc.load_closed_trades() == []


def test_matured_without_a_record_switches_the_bias_off(state_file):
    # Past expiration, no buy-back: expired worthless or assigned, and the
    # state file records neither. Counting these as wins is what pinned the
    # live bias at its 1.10 ceiling.
    state_file([_open(i) for i in range(12)])
    got = pc.compute_bias()
    assert got["bias"] == 1.0
    assert got["unresolved"] == 12


def test_the_bias_falls_when_trades_lose(state_file):
    opens = [_open(i) for i in range(12)]
    closes = [_close(o, 0.20) for o in opens[:6]] + [_close(o, 2.50, "loss-cut") for o in opens[6:]]
    state_file(opens, closes)
    got = pc.compute_bias()
    assert (got["wins"], got["losses"], got["unresolved"]) == (6, 6, 0)
    assert got["bias"] == pc.BIAS_FLOOR            # 0.50 realized / 0.75 predicted, clamped
    assert pc.get_current_bias() == pc.BIAS_FLOOR


def test_open_positions_wait_for_their_outcome(state_file):
    opens = [_open(i) for i in range(12)] + [_open(99, exp_days=+20)]
    state_file(opens, [_close(o, 0.20) for o in opens[:12]])
    got = pc.compute_bias()
    assert (got["sample_size"], got["unresolved"]) == (12, 0)


def test_a_cache_from_the_old_classifier_is_not_applied(state_file):
    pc.CALIB_PATH.write_text(json.dumps({"bias": 1.1, "sample_size": 92, "wins": 92}))
    assert pc.get_current_bias() == 1.0
