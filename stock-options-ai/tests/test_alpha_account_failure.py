"""A failed account read must not be mistaken for an empty book.

When the dedicated keys are set but /v2/account (or /v2/positions) fails on every
attempt, get_account falls back to the virtual book: equity = start_capital and no
positions. The run used to carry on as if that were the real account:
  * alpha_positions.sync saw no holdings and deleted every name's first_seen, trim
    watermark and trim cap, and the emptied store was saved, so on the next run every
    holding was "new" again (locked for sell_min_hold_days, eligible to re-trim);
  * a point with equity exactly start_capital was appended to alpha_history.jsonl,
    which the governor's drawdown reads unfiltered.
On a failed read the run now leaves the store and the history alone and plans no
orders (there are no known positions to diff against).
"""
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import trading.alpaca_executor as alpaca_executor  # noqa: E402
from config.settings import ALPHA  # noqa: E402
from trading import alpha_runner as ar  # noqa: E402

SECTORS = ["Tech", "Health", "Energy", "Retail"]


def _iso(days_ago: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).isoformat()


def _setup(tmp_path, monkeypatch, trader_cls):
    stocks = [{"symbol": f"N{i:02d}", "score": 80.0 - i, "sector": SECTORS[i % 4],
               "tier": "buy", "last": 100.0, "confidence": 0.9} for i in range(20)]
    research = tmp_path / "research.json"
    research.write_text(json.dumps({"generated_at": _iso(0), "stocks": stocks}))
    cfg = {**ALPHA, "mode": "full_execute",
           "research_path": str(research),
           "state_path": str(tmp_path / "alpha_state.json"),
           "positions_path": str(tmp_path / "alpha_positions.json"),
           "policy_path": str(tmp_path / "alpha_policy.json")}
    # Test-only placeholders: the fake client below never sends them anywhere.
    monkeypatch.setenv(cfg["alpaca_key_env"], "test-key")
    monkeypatch.setenv(cfg["alpaca_secret_env"], "test-secret")
    monkeypatch.setattr(alpaca_executor, "AlpacaTrader", trader_cls)
    monkeypatch.setattr(ar.time, "sleep", lambda s: None)
    monkeypatch.setattr(ar, "_price_cache_last", lambda s: None)
    return cfg


STORE = {
    "N03": {"first_seen": _iso(12), "entry_price": 80.0, "entry_score": 77.0,
            "entry_dcf_upside": 40.0, "trim_watermark": 0.31,
            "trim_cap_usd": 25_000.0, "trim_cap_at": _iso(1)},
    "N07": {"first_seen": _iso(2), "entry_price": 101.0, "entry_score": 73.0,
            "entry_dcf_upside": 22.0},
    "_exits": {"N15": {"ts": _iso(1), "reason": "stop-loss -16%"}},
}
PRIOR_POINT = {"as_of": "2026-11-25T19:45:00Z", "equity": 1_043_210.55,
               "spy": 757.2, "mode": "full_execute"}


class AccountDown:
    """Keys are set, the client builds, every account read times out."""

    def __init__(self, **kw):
        self.base = kw.get("base_url", "")

    def account(self):
        raise TimeoutError("read timed out")


class PositionsDown(AccountDown):
    def account(self):
        return {"equity": "1043210.55", "cash": "20000"}

    def list_positions(self):
        raise RuntimeError("Alpaca 500 on GET /v2/positions")


def _seed(cfg):
    Path(cfg["positions_path"]).write_text(json.dumps(STORE))
    hist = Path(cfg["state_path"]).with_name("alpha_history.jsonl")
    hist.write_text(json.dumps(PRIOR_POINT) + "\n")
    return hist


def test_a_failed_account_read_leaves_the_position_store_alone(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, AccountDown)
    _seed(cfg)
    state = ar.run(cfg)
    assert state["mode"] == "advisory" and "alpaca client unavailable" in state["mode_note"]
    store = json.loads(Path(cfg["positions_path"]).read_text())
    assert store == STORE        # first_seen, trim watermark and trim cap all survive


def test_a_failed_account_read_appends_no_history_point(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, AccountDown)
    hist = _seed(cfg)
    ar.run(cfg)
    rows = [json.loads(ln) for ln in hist.read_text().splitlines() if ln.strip()]
    assert rows == [PRIOR_POINT]                  # no point at exactly start_capital


def test_a_failed_positions_read_is_treated_the_same(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, PositionsDown)
    hist = _seed(cfg)
    state = ar.run(cfg)
    assert json.loads(Path(cfg["positions_path"]).read_text()) == STORE
    assert len(hist.read_text().splitlines()) == 1
    assert state["orders"] == []                  # nothing to diff an unknown book against
    assert any("account unavailable" in n for n in state["notes"])


def test_a_good_read_still_syncs_and_records(tmp_path, monkeypatch):
    """The normal path is unchanged: closed names are forgotten, a point is appended."""

    class Up(AccountDown):
        def account(self):
            return {"equity": "1043210.55", "cash": "20000"}

        def list_positions(self):
            return [{"symbol": "N03", "market_value": "52000", "avg_entry_price": "80",
                     "current_price": "104", "unrealized_plpc": "0.30", "qty": "500"}]

        def clock(self):
            return {"is_open": False}

        def latest_price(self, s):
            return None

    cfg = _setup(tmp_path, monkeypatch, Up)
    hist = _seed(cfg)
    ar.run(cfg)
    store = json.loads(Path(cfg["positions_path"]).read_text())
    assert "N03" in store and "N07" not in store  # N07 is no longer held
    assert store["N03"]["first_seen"] == STORE["N03"]["first_seen"]
    rows = [json.loads(ln) for ln in hist.read_text().splitlines() if ln.strip()]
    assert len(rows) == 2 and rows[-1]["equity"] == 1_043_210.55
