"""The alpha book's buy/sell proximity meters mirror the runner's decide_sells."""
from __future__ import annotations

import json

from adapters import alpha_trader

POLICY = {"take_profit_pct": 0.30, "stop_loss_pct": 0.15, "sell_min_hold_days": 5}


def _pos(plpc_pct, **kw):
    return {"symbol": "ACME", "unrealized_plpc": plpc_pct, "holding_days": 30, "reserved": False,
            "score": 70, "tier": "buy", **kw}


def test_a_trimmed_winner_is_measured_from_its_last_trim():
    """decide_sells re-arms a trim only at watermark + take_profit_pct. The meter
    ignored the watermark, so a winner trimmed at +32% and now at +35% showed
    sell proximity 1.0 (a trim due) when the next trim is at +62%."""
    fresh = alpha_trader._proximity(_pos(35.0), POLICY)
    assert (fresh["sell_proximity"], fresh["sell_rule"]) == (1.0, "take-profit")
    trimmed = alpha_trader._proximity(_pos(35.0, trim_watermark=0.32), POLICY)
    assert trimmed["sell_proximity"] == 0.1 and "+62%" in trimmed["sell_label"]
    assert alpha_trader._proximity(_pos(62.0, trim_watermark=0.32), POLICY)["sell_proximity"] == 1.0


def test_the_watermark_is_read_from_the_runners_position_store(tmp_path, monkeypatch):
    store = tmp_path / "alpha_positions.json"
    store.write_text(json.dumps({"ACME": {"first_seen": "2026-09-01", "trim_watermark": 0.32}}))
    monkeypatch.setattr(alpha_trader.config, "ALPHA_POSITIONS_PATH", store)
    rows = alpha_trader._enrich_positions({"policy": POLICY, "positions": [_pos(35.0)]}, {})
    assert rows[0]["trim_watermark"] == 0.32 and rows[0]["proximity"]["sell_proximity"] == 0.1
    monkeypatch.setattr(alpha_trader.config, "ALPHA_POSITIONS_PATH", tmp_path / "missing.json")
    rows = alpha_trader._enrich_positions({"policy": POLICY, "positions": [_pos(35.0)]}, {})
    assert rows[0]["proximity"]["sell_proximity"] == 1.0          # no store: no trim yet
