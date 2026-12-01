"""Unit tests for the two BLOCK-ONLY safety gates on the wheel runner.

Gates under test (trading/wheel_runner.py, added 2026-07-07):
  1. BUYING-POWER PREFLIGHT — before each CSP open, required collateral
     (strike×100×qty) must fit inside the broker's OPTIONS buying power minus a
     small buffer. Over-budget orders are SKIPPED and counted `risk_blocked` —
     never submitted. A running BP tally decrements as orders place so multiple
     orders in one run can't oversubscribe.
  2. FRESHNESS GATE — if a REQUIRED feed (grouped scan / research cache) is
     stale, the OPEN step DEGRADES to compute-but-don't-place (dry_run path) and
     `freshness_blocked` is set to the stale feed name. Closes/rolls are NEVER
     freshness-blocked.

Both gates are FAIL-SAFE: a gate that raises blocks the order (skip / degrade)
and records `gate_error` — it never crashes the run or falls through to placing.

No network, no real Alpaca — everything is monkeypatched. Run:

    PYTHONPATH=. .venv/bin/python -m pytest tests/test_wheel_safety_gates.py -x -q
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import trading.wheel_runner as w


@pytest.fixture(autouse=True)
def _isolate_run_summary(tmp_path, monkeypatch):
    """Redirect the run-summary JSONL to a tmp file so tests never pollute the
    real data/wheel_run_summary.jsonl the forge auditor reads — and the state
    file (and its lock) likewise."""
    monkeypatch.setenv("WHEEL_RUN_SUMMARY_PATH",
                       str(tmp_path / "wheel_run_summary.jsonl"))
    monkeypatch.setattr(w, "STATE_PATH", tmp_path / "trader_state.json")


# ─── Fakes ───────────────────────────────────────────────────────────────────

class FakeTrader:
    """Stands in for AlpacaTrader — no network. Records every submit."""

    def __init__(self, account=None, positions=None, open_orders=None,
                 reject_on=None, raise_on=None, prices=None, quotes=None):
        self._account = account or {
            "equity": "100000", "cash": "100000",
            "options_buying_power": "100000", "buying_power": "100000",
        }
        self._positions = positions or []
        self._open_orders = open_orders or []
        self._prices = prices or {}      # live underlying, default $100
        self._quotes = quotes or {}      # live option quote by OCC, default 1.45 / 1.55
        self.submitted = []               # every submit_option_limit call
        self._reject_on = reject_on or set()   # OCC symbols the broker 4xx-rejects
        self._raise_on = raise_on or set()     # OCC symbols that raise a non-broker error

    # account / clock / positions
    def account(self):
        return dict(self._account)

    def clock(self):
        return {"is_open": True}

    def list_positions(self):
        return list(self._positions)

    def list_open_orders(self):
        return list(self._open_orders)

    def list_recent_orders(self, status="all", limit=100):
        return []

    def _get(self, path, params=None):
        return {}

    def latest_price(self, symbol):
        return self._prices.get(symbol, 100.0)

    def option_quote(self, occ):
        return self._quotes.get(occ, {"bid": 1.45, "ask": 1.55})

    # orders
    def submit_option_limit(self, occ_symbol, qty, side, limit_price,
                            time_in_force="day"):
        self.submitted.append({"occ": occ_symbol, "qty": qty, "side": side,
                               "limit_price": limit_price})
        if occ_symbol in self._raise_on:
            raise TimeoutError("connection timed out")     # unexpected error
        if occ_symbol in self._reject_on:
            raise RuntimeError(
                f"Alpaca 403 on POST /v2/orders: insufficient options buying power")
        return {"id": f"ord-{len(self.submitted)}", "status": "accepted"}


def _calm_regime():
    return {"regime": "calm", "reason": "test", "vix": 15.0,
            "allow_new_opens": True, "force_close_speculative": False,
            "qty_multiplier": 1.0}


def _install_common(monkeypatch, trader, grouped, freshness=(False, None)):
    """Wire the module so run_wheel uses our fakes and never touches disk/net."""
    monkeypatch.setattr(w, "AlpacaTrader", lambda *a, **k: trader)
    monkeypatch.setattr(w, "classify_regime", _calm_regime)
    monkeypatch.setattr(w, "load_state", lambda: {"orders": [], "closes": []})
    monkeypatch.setattr(w, "save_state", lambda *a, **k: None)
    monkeypatch.setattr(w, "reconcile_order_statuses", lambda *a, **k: {"changed": 0, "total": 0})
    monkeypatch.setattr(w, "notify_discord", lambda *a, **k: None)
    monkeypatch.setattr(w, "_notify_summary", lambda *a, **k: None)
    monkeypatch.setattr(w, "manage_open_positions", lambda *a, **k: [])
    # No covered-call leg noise (mode "off" skips run_covered_calls entirely).
    monkeypatch.setitem(w.COVERED_CALLS, "enabled", False)
    monkeypatch.setitem(w.COVERED_CALLS, "mode", "off")
    # GROUPED_PATH must "exist"; feed the grouped scan directly.
    class _FakePath:
        def exists(self_):
            return True

        def stat(self_):
            import types
            return types.SimpleNamespace(st_mtime=__import__("time").time())

        def __fspath__(self_):
            return "/tmp/fake_grouped.json"
    monkeypatch.setattr(w, "GROUPED_PATH", _FakePath())
    # Freshness gate → deterministic result for the test.
    monkeypatch.setattr(w, "_check_required_feed_freshness", lambda: freshness)
    # `open(GROUPED_PATH)` reads our grouped list.
    import json as _json
    real_open = open

    def _fake_open(path, *a, **k):
        import io
        return io.StringIO(_json.dumps(grouped))
    monkeypatch.setattr("builtins.open", _fake_open)
    # POP calibration import must be a no-op.
    monkeypatch.setitem(sys.modules, "data.pop_calibration",
                        type(sys)("data.pop_calibration"))
    sys.modules["data.pop_calibration"].compute_bias = lambda: {}


def _stock(sym, strike, rating="A", premium=1.50, sector="Tech"):
    exp = "2026-08-21"
    return {
        "symbol": sym, "best_rating": rating, "best_score": 80, "sector": sector,
        "strikes": [{"Strike": strike, "Expiration": exp, "Premium": premium,
                     "POP": 0.75}],
    }


# ─── (a) BP gate skips an over-collateral order → risk_blocked, not submitted ──

def test_bp_gate_blocks_over_collateral_order(monkeypatch):
    # Options BP is tiny ($558, audit's PYPL case). A $70 strike needs
    # $70×100=$7,000 collateral — must be blocked pre-submit.
    trader = FakeTrader(account={
        "equity": "100000", "cash": "100000",
        "options_buying_power": "558", "buying_power": "100000",
    })
    grouped = [_stock("PYPL", 70.0, rating="C")]   # C → 1 contract
    _install_common(monkeypatch, trader, grouped)

    res = w.run_wheel(dry_run=False)

    assert res["risk_blocked"] == 1, res
    assert res["placed"] == 0
    assert res["broker_rejected"] == 0
    assert res["unexpected_errors"] == 0
    # The order must NOT have been submitted to the broker.
    assert trader.submitted == [], "BP-blocked order must never POST"


# ─── (b) BP tally decrements across orders — 2nd blocked after 1st consumes BP ─

def test_bp_tally_decrements_across_orders(monkeypatch):
    # BP = $8,000 (buffer $50 → $7,950 usable). Two $70 strikes each need $7,000.
    # First fits (7000 ≤ 7950); after it places, 950 remains → second is blocked.
    trader = FakeTrader(account={
        "equity": "100000", "cash": "100000",
        "options_buying_power": "8000", "buying_power": "100000",
    })
    grouped = [_stock("AAA", 70.0, rating="C"), _stock("BBB", 70.0, rating="C")]
    _install_common(monkeypatch, trader, grouped)

    res = w.run_wheel(dry_run=False)

    assert res["placed"] == 1, res
    assert res["risk_blocked"] == 1, res
    # Exactly one order reached the broker (the first); the second was pre-blocked.
    assert len(trader.submitted) == 1
    assert trader.submitted[0]["occ"].startswith("AAA")


# ─── (c) stale required feed degrades OPEN to no-submit, freshness_blocked set ─

def test_stale_feed_degrades_open_to_no_submit(monkeypatch):
    trader = FakeTrader()   # plenty of BP
    grouped = [_stock("AAA", 20.0, rating="A")]
    # Freshness gate reports the scan feed as stale.
    _install_common(monkeypatch, trader, grouped,
                    freshness=(True, "scan (30.0h > 20h)"))

    res = w.run_wheel(dry_run=False)

    assert res["freshness_blocked"] == "scan (30.0h > 20h)", res
    assert res["placed"] == 0, "stale feed must block all opens"
    # OPEN degraded to compute-but-don't-place → nothing POSTed.
    assert trader.submitted == []


def test_fresh_feed_allows_opens(monkeypatch):
    # Control: with fresh feeds and ample BP the same order DOES place, proving
    # the gates are block-only (they don't suppress legitimate opens).
    trader = FakeTrader()
    grouped = [_stock("AAA", 20.0, rating="A")]
    _install_common(monkeypatch, trader, grouped, freshness=(False, None))

    res = w.run_wheel(dry_run=False)

    assert res["freshness_blocked"] in (None, False), res
    assert res["placed"] >= 1, res
    assert len(trader.submitted) >= 1


# ─── (d) a gate that raises is caught → blocks (fail-safe), gate_error set ─────

def test_freshness_gate_exception_blocks_fail_safe(monkeypatch):
    trader = FakeTrader()
    grouped = [_stock("AAA", 20.0, rating="A")]
    _install_common(monkeypatch, trader, grouped)

    def _boom():
        raise ValueError("simulated freshness gate failure")
    monkeypatch.setattr(w, "_check_required_feed_freshness", _boom)

    res = w.run_wheel(dry_run=False)   # must NOT crash

    assert res["gate_error"] is not None and "freshness_gate" in res["gate_error"], res
    assert res["placed"] == 0, "gate error must block opens (fail-safe)"
    assert trader.submitted == []


def test_bp_gate_exception_blocks_fail_safe(monkeypatch):
    # If reading options BP raises, available BP → 0, all opens blocked, gate_error set.
    trader = FakeTrader()
    grouped = [_stock("AAA", 20.0, rating="A")]
    _install_common(monkeypatch, trader, grouped)

    def _boom(account, equity):
        raise KeyError("simulated BP read failure")
    monkeypatch.setattr(w, "_available_options_bp", _boom)

    res = w.run_wheel(dry_run=False)   # must NOT crash

    assert res["gate_error"] is not None and "bp_gate" in res["gate_error"], res
    assert res["placed"] == 0, "BP gate error must block opens (fail-safe)"
    assert trader.submitted == []


# ─── (e) closes/rolls are NOT freshness-blocked ───────────────────────────────

def test_closes_not_freshness_blocked(monkeypatch):
    # A stale feed blocks OPENS but management (closes) must still run.
    trader = FakeTrader()
    grouped = [_stock("AAA", 20.0, rating="A")]
    _install_common(monkeypatch, trader, grouped,
                    freshness=(True, "research_cache (60.0h > 48h)"))

    # manage_open_positions returns a close regardless of feed freshness.
    close_rec = {"symbol": "ZZZ260821P00020000", "ticker": "ZZZ", "qty": 1,
                 "side": "buy", "reason": "profit-take", "alpaca_order_id": "c1"}
    monkeypatch.setattr(w, "manage_open_positions", lambda *a, **k: [close_rec])

    res = w.run_wheel(dry_run=False)

    # Freshness only gates OPENS.
    assert res["freshness_blocked"] == "research_cache (60.0h > 48h)", res
    assert res["placed"] == 0
    # The close was NOT suppressed by the freshness gate.
    assert res["closed"] == 1, "management/closes must run despite a stale feed"


# ─── broker_rejected vs unexpected_errors accounting ──────────────────────────

def test_broker_rejection_vs_unexpected_error_accounting(monkeypatch):
    # Two fresh, well-budgeted orders: one the broker 4xx-rejects, one that
    # raises a non-broker (timeout) error. They must be counted separately and
    # NOT counted as risk_blocked.
    trader = FakeTrader()
    aaa_occ = w.build_occ("AAA", "2026-08-21", "put", 20.0)
    bbb_occ = w.build_occ("BBB", "2026-08-21", "put", 20.0)
    trader._reject_on = {aaa_occ}
    trader._raise_on = {bbb_occ}
    grouped = [_stock("AAA", 20.0, rating="C"), _stock("BBB", 20.0, rating="C")]
    _install_common(monkeypatch, trader, grouped)

    res = w.run_wheel(dry_run=False)

    assert res["broker_rejected"] == 1, res
    assert res["unexpected_errors"] == 1, res
    assert res["risk_blocked"] == 0, res
    assert res["placed"] == 0, res
    # Both were actually POSTed (they failed at the broker, not pre-submit).
    assert len(trader.submitted) == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-x", "-q"]))


# ─── committed collateral: the reserve is measured against FREE cash ─────────
# Broker `cash` still contains the money promised to open short puts, so a floor
# measured against raw cash counted it as free. On 2026-11-20 the wheel held
# $68,850 of puts against $50,702 of cash (4x margin) while logging $36,000
# "deployable"; the options-BP preflight then blocked 4-14 orders a day.

def _put(sym, strike, qty, yymmdd="261218"):
    return {"symbol": f"{sym}{yymmdd}P{int(strike * 1000):08d}", "qty": str(qty),
            "market_value": "-100", "current_price": "1.00"}


def test_committed_collateral_counts_short_puts_and_resting_put_sells():
    positions = [
        _put("AAA", 50.0, -2),                                    # $10,000
        {"symbol": "AAA261218C00060000", "qty": "-1"},            # short call: shares cover it
        _put("LNG", 40.0, 1),                                     # long put: not collateral
        {"symbol": "AAA", "qty": "100", "market_value": "5000"},  # assigned shares: cash already spent
    ]
    orders = [
        {"symbol": "BBB261218P00020000", "side": "sell", "qty": "3", "filled_qty": "1"},   # 2 left → $4,000
        {"symbol": "CCC261218P00030000", "side": "buy", "qty": "1"},                       # buy-to-close
        {"symbol": "DDD261218P00030000", "side": "sell", "qty": "1",
         "position_intent": "sell_to_close"},
        {"symbol": "EEE261218C00030000", "side": "sell", "qty": "1"},                      # covered call
    ]
    assert w.committed_put_collateral(positions, orders) == 14_000.0
    assert w.committed_put_collateral([], []) == 0.0


def test_an_unreadable_record_is_not_counted_as_zero():
    with pytest.raises((TypeError, ValueError)):
        w.committed_put_collateral([_put("AAA", 50.0, "garbage")], [])


def test_no_new_puts_when_open_puts_already_use_the_cash(monkeypatch):
    # $100K cash, $90K already promised to puts → $10K free, under the 18% floor.
    # The broker (margin) would still allow it; the reserve must not.
    trader = FakeTrader(account={"equity": "100000", "cash": "100000",
                                 "options_buying_power": "100000", "buying_power": "200000"},
                        positions=[_put("AAA", 90.0, -10)])
    _install_common(monkeypatch, trader, [_stock("CCC", 70.0, rating="C")])

    res = w.run_wheel(dry_run=False)

    assert res["placed"] == 0 and res["risk_blocked"] == 0, res
    assert trader.submitted == []


def test_free_cash_above_the_floor_still_opens(monkeypatch):
    # $20K promised → $80K free, comfortably above the floor: opens as before.
    trader = FakeTrader(account={"equity": "100000", "cash": "100000",
                                 "options_buying_power": "100000", "buying_power": "200000"},
                        positions=[_put("AAA", 20.0, -10)])
    _install_common(monkeypatch, trader, [_stock("CCC", 70.0, rating="C")])

    res = w.run_wheel(dry_run=False)

    assert res["placed"] == 1, res
    assert trader.submitted[0]["occ"].startswith("CCC")


def test_resting_put_orders_count_against_free_cash(monkeypatch):
    # No positions yet, but $85K of sell-put orders are resting → $15K free < floor.
    trader = FakeTrader(account={"equity": "100000", "cash": "100000",
                                 "options_buying_power": "100000", "buying_power": "200000"},
                        open_orders=[{"symbol": "AAA261218P00085000", "side": "sell",
                                      "qty": "10", "filled_qty": "0"}])
    _install_common(monkeypatch, trader, [_stock("CCC", 70.0, rating="C")])

    assert w.run_wheel(dry_run=False)["placed"] == 0
    assert trader.submitted == []


def test_collateral_count_failure_blocks_opens_fail_safe(monkeypatch):
    trader = FakeTrader(positions=[_put("AAA", 50.0, "garbage")])
    _install_common(monkeypatch, trader, [_stock("CCC", 70.0, rating="C")])

    res = w.run_wheel(dry_run=False)

    assert res["placed"] == 0 and trader.submitted == []
    assert "collateral" in (res.get("gate_error") or ""), res


# ─── would_own freshness (audit item 2) ──────────────────────────────────────

def test_candidate_lookup_marks_would_own_by_scan_age(monkeypatch, tmp_path):
    import json
    import os
    import time
    g = tmp_path / "grouped.json"
    g.write_text(json.dumps([{"symbol": "OWNA", "would_own_score": 8},
                             {"symbol": "ACME", "would_own_score": None}]))
    monkeypatch.setattr(w, "GROUPED_PATH", g)
    monkeypatch.setattr(w, "RESEARCH_DIR", tmp_path / "no_research")

    fresh = w._wheel_candidate_lookup()
    assert fresh["OWNA"]["would_own_fresh"] is True
    assert fresh["ACME"]["would_own_fresh"] is False      # no score → nothing in date

    old = time.time() - (float(w.RISK["max_scan_age_hours"]) + 1) * 3600
    os.utime(g, (old, old))
    assert w._wheel_candidate_lookup()["OWNA"]["would_own_fresh"] is False


# ─── sector cap sees held names outside today's scan (audit item 3) ──────────

def _held_tech_put_and_tech_candidate(monkeypatch, state):
    # $30,000 of puts on OWNA (not in today's scan) = the whole 30% Tech cap
    # on $100K equity; today's scan offers another Tech name.
    trader = FakeTrader(positions=[_put("OWNA", 30.0, -10)])
    _install_common(monkeypatch, trader, [_stock("AAA", 20.0, rating="C", sector="Tech")])
    monkeypatch.setattr(w, "load_state", lambda: state)
    return trader


def test_sector_cap_counts_held_name_by_its_entry_sector(monkeypatch):
    state = {"orders": [{"symbol": "OWNA", "sector": "Tech", "status": "filled"}],
             "closes": []}
    trader = _held_tech_put_and_tech_candidate(monkeypatch, state)

    res = w.run_wheel(dry_run=False)

    assert res["placed"] == 0 and trader.submitted == [], res
    assert any("concentration cap" in s["reason"] for s in res["details"]["skipped"]), res


def test_sector_cap_falls_back_to_the_thesis_store(monkeypatch, tmp_path):
    import trading.thesis_store as ts
    monkeypatch.setattr(ts, "THESIS_DIR", tmp_path / "thesis")
    ts.upsert_from_scan("OWNA", would_own=7, sector="Tech")
    trader = _held_tech_put_and_tech_candidate(monkeypatch, {"orders": [], "closes": []})

    res = w.run_wheel(dry_run=False)

    assert res["placed"] == 0 and trader.submitted == [], res


def test_sector_cap_still_opens_other_sectors(monkeypatch):
    state = {"orders": [{"symbol": "OWNA", "sector": "Energy", "status": "filled"}],
             "closes": []}
    trader = _held_tech_put_and_tech_candidate(monkeypatch, state)

    assert w.run_wheel(dry_run=False)["placed"] == 1
    assert trader.submitted[0]["occ"].startswith("AAA")


# ─── VIX-extreme sweep (audit item 4) ────────────────────────────────────────

def test_vix_sweep_buys_back_short_puts_only(monkeypatch):
    monkeypatch.setattr(w, "_wheel_candidate_lookup", lambda: {
        "OWNA": {"would_own": 8, "quality_tag": "SPECULATIVE"},   # long put, bad tag
        "ACME": {"would_own": 8, "quality_tag": "SPECULATIVE"},   # short put, bad tag
        "AAA": {"would_own": 3, "quality_tag": None},             # short put, would_own < floor
        "BBB": {"would_own": None, "quality_tag": None},          # short put, no signal
    })
    trader = FakeTrader(positions=[_put("OWNA", 30.0, 1), _put("ACME", 30.0, -2),
                                   _put("AAA", 30.0, -1), _put("BBB", 30.0, -1)])
    state = {"orders": [], "closes": []}

    closed = w._close_speculative_positions(trader, state, dry_run=False,
                                            pending=w.PendingLedger(trader))

    bought = {o["occ"][:4].rstrip("0123456789"): o for o in trader.submitted}
    assert set(bought) == {"ACME", "AAA"}, trader.submitted   # never OWNA (long), not BBB
    assert all(o["side"] == "buy" for o in trader.submitted)
    assert bought["ACME"]["qty"] == 2
    assert len(closed) == 2


# ─── buy-to-close pricing and stale-close repricing (audit item 9) ───────────

_OWNA_PUT = "OWNA261218P00030000"


def _short_put_pos(cur=0.15, qty=-2):
    # sold at $1.00, now $0.15 → 85% captured → profit-take close
    return {"symbol": _OWNA_PUT, "qty": str(qty), "avg_entry_price": "1.00",
            "current_price": str(cur), "market_value": "-30"}


class _CloseTrader(FakeTrader):
    """Like the broker, the position reflects the stale order's fills once the
    order is final: ``positions_after_cancel`` (default: unchanged)."""
    def __init__(self, ask=None, after_cancel=None, positions_after_cancel=None, **k):
        super().__init__(**k)
        self._ask = ask
        self._after_cancel = after_cancel or {"status": "canceled", "filled_qty": "0"}
        self._positions_after = positions_after_cancel
        self.cancelled = []

    def list_positions(self):
        if self.cancelled and self._positions_after is not None:
            return list(self._positions_after)
        return super().list_positions()

    def option_quote(self, occ):
        return {"bid": None, "ask": self._ask}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)

    def _get(self, path, params=None):
        return dict(self._after_cancel) if self.cancelled else {"status": "new"}


def _resting_close(limit, filled="0"):
    return [{"id": "r1", "symbol": _OWNA_PUT, "side": "buy", "qty": "2",
             "filled_qty": filled, "limit_price": str(limit), "status": "new"}]


def _manage(monkeypatch, trader):
    monkeypatch.setitem(w.AGENT, "mode", "off")
    monkeypatch.setitem(w.AGENT["roll"], "fill_timeout_s", 0)
    monkeypatch.setitem(w.AGENT["roll"], "fill_poll_s", 0)
    monkeypatch.setattr(w, "_wheel_candidate_lookup", lambda: {})
    state = {"orders": [], "closes": []}
    closed = w.manage_open_positions(trader, state, pending=w.PendingLedger(trader))
    return closed, state


def test_close_is_priced_off_the_live_ask(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()])
    closed, _ = _manage(monkeypatch, t)
    assert [(o["side"], o["qty"], o["limit_price"]) for o in t.submitted] == [("buy", 2, 0.32)]
    assert closed[0]["limit_basis"] == "ask"


def test_close_falls_back_to_the_mark_without_a_quote(monkeypatch):
    t = _CloseTrader(ask=None, positions=[_short_put_pos()])
    _manage(monkeypatch, t)
    assert t.submitted[0]["limit_price"] == 0.17          # 0.15 × 1.05 + 0.01


def test_a_stale_resting_close_is_cancelled_and_repriced(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()], open_orders=_resting_close(0.17))
    closed, state = _manage(monkeypatch, t)
    assert t.cancelled == ["r1"]
    assert [(o["side"], o["qty"], o["limit_price"]) for o in t.submitted] == [("buy", 2, 0.32)]
    assert state["closes"][0]["replaced_stale_close"] is True


def test_a_competitive_resting_close_is_left_alone(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()], open_orders=_resting_close(0.40))
    closed, _ = _manage(monkeypatch, t)
    assert t.cancelled == [] and t.submitted == [] and closed == []


def test_a_partial_fill_during_the_cancel_resends_only_the_rest(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()], open_orders=_resting_close(0.17),
                     after_cancel={"status": "canceled", "filled_qty": "1"},
                     positions_after_cancel=[_short_put_pos(qty=-1)])
    _manage(monkeypatch, t)
    assert [(o["side"], o["qty"]) for o in t.submitted] == [("buy", 1)]


def test_an_unconfirmed_cancel_never_stacks_a_second_close(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()], open_orders=_resting_close(0.17),
                     after_cancel={"status": "pending_cancel", "filled_qty": "0"})
    _manage(monkeypatch, t)
    assert t.cancelled == ["r1"] and t.submitted == []


def test_alpaca_option_quote_reads_the_snapshot(monkeypatch):
    import trading.alpaca_executor as ax

    class _Resp:
        status_code = 200

        def json(self):
            return {"snapshots": {_OWNA_PUT: {"latestQuote": {"bp": 0.25, "ap": 0.3}}}}
    seen = {}
    monkeypatch.setattr(ax.requests, "get",
                        lambda url, **k: seen.update(url=url, params=k.get("params")) or _Resp())
    q = ax.AlpacaTrader(api_key="k", api_secret="s").option_quote(_OWNA_PUT)
    assert q == {"bid": 0.25, "ask": 0.3}
    assert seen["url"].endswith("/v1beta1/options/snapshots")
    assert seen["params"] == {"symbols": _OWNA_PUT}



# ─── state file: atomic, guarded, locked; a failed run still saves (item 11) ─

def test_a_crash_mid_save_leaves_the_last_good_state(monkeypatch):
    w.save_state({"orders": [{"symbol": "AAA"}], "closes": []})

    def torn_dump(obj, f, **k):
        f.write('{"orders": [{"sym')          # half a file, then the process dies
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(w.json, "dump", torn_dump)
        with pytest.raises(OSError):
            w.save_state({"orders": [], "closes": []})
    assert w.load_state()["orders"] == [{"symbol": "AAA"}]
    assert not list(w.STATE_PATH.parent.glob("*.tmp")), "temp file cleaned up"


def test_an_unreadable_state_file_does_not_crash_the_run(tmp_path):
    w.save_state({"orders": [{"symbol": "AAA"}], "closes": []})
    w.save_state({"orders": [{"symbol": "AAA"}, {"symbol": "BBB"}], "closes": []})
    w.STATE_PATH.write_text('{"orders": [{"sym')          # torn by an old writer
    state = w.load_state()
    assert [o["symbol"] for o in state["orders"]] == ["AAA"]   # the backup
    assert list(tmp_path.glob("trader_state.json.corrupt-*")), "corrupt file kept aside"
    w.STATE_PATH.write_text("not json")
    w._backup_path().write_text("also not json")
    assert w.load_state()["orders"] == []


def test_a_failed_run_still_saves_its_closes_and_heartbeat(monkeypatch, tmp_path):
    trader = FakeTrader()
    _install_common(monkeypatch, trader, [_stock("AAA", 20.0)])
    saved = []
    monkeypatch.setattr(w, "save_state", lambda st: saved.append(json.loads(json.dumps(st))))
    close_rec = {"symbol": "ZZZ260821P00020000", "ticker": "ZZZ", "qty": 1, "side": "buy",
                 "reason": "kill switch", "alpaca_order_id": "c1"}

    def manage(trader_, state, **k):
        state["closes"].append(close_rec)
        return [close_rec]
    monkeypatch.setattr(w, "manage_open_positions", manage)
    monkeypatch.setattr(w, "_retry", lambda fn, what, **k: (_ for _ in ()).throw(
        RuntimeError("Alpaca 503 on GET /v2/account")))

    with pytest.raises(RuntimeError):
        w.run_wheel(dry_run=False)

    assert saved and saved[-1]["closes"] == [close_rec]
    beats = (tmp_path / "wheel_run_summary.jsonl").read_text().splitlines()
    assert json.loads(beats[-1])["skipped_reason"] == "error"


def test_a_second_run_waits_for_the_lock_then_skips(monkeypatch):
    trader = FakeTrader()
    _install_common(monkeypatch, trader, [_stock("AAA", 20.0)])
    monkeypatch.setattr(w, "STATE_LOCK_TIMEOUT_S", 0)
    import fcntl
    import os as _os
    fd = _os.open(str(w.STATE_PATH) + ".lock", _os.O_RDWR | _os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with w.state_lock(timeout_s=0) as held:
            assert held is False                      # a second holder is refused
        res = w.run_wheel(dry_run=False)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        _os.close(fd)
    assert res["skipped_reason"] == "state_locked" and trader.submitted == []


def test_dashboard_reconcile_skips_while_a_run_holds_the_lock(monkeypatch):
    w.save_state({"orders": [{"symbol": "AAA", "alpaca_order_id": "o1", "status": "new"}],
                  "closes": []})
    built = []
    monkeypatch.setattr(w, "AlpacaTrader", lambda *a, **k: built.append(1) or FakeTrader())
    with w.state_lock(timeout_s=0) as held:
        assert held
        assert w.reconcile_order_statuses()["skipped"] == "locked"
    assert built == []
    assert w.reconcile_order_statuses()["total"] == 1          # free again → runs


def test_alpaca_gets_are_retried(monkeypatch):
    import trading.alpaca_executor as ax

    class _Resp:
        def __init__(self, code): self.status_code, self.text = code, "x"
        def json(self): return {"equity": "1"}
    replies = [ax.requests.ConnectionError("reset"), _Resp(503), _Resp(200)]

    def fake_get(url, **k):
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(ax.requests, "get", fake_get)
    monkeypatch.setattr(ax.AlpacaTrader, "GET_BACKOFF_S", 0)
    assert ax.AlpacaTrader(api_key="k", api_secret="s").account() == {"equity": "1"}
    replies[:] = [_Resp(404)]
    monkeypatch.setattr(ax.requests, "get", fake_get)
    with pytest.raises(RuntimeError):                          # a 4xx is not retried
        ax.AlpacaTrader(api_key="k", api_secret="s").account()


# ─── a timed-out submit may have been placed (audit item 12) ─────────────────

def test_a_timed_out_open_counts_against_cash_and_bp(monkeypatch):
    # BP for one $70 put ($7,000 of $7,950 usable). The first submit times out —
    # it may have been accepted, so the second must not be sent against the
    # same buying power.
    trader = FakeTrader(account={"equity": "100000", "cash": "100000",
                                 "options_buying_power": "8000", "buying_power": "100000"})
    aaa = w.build_occ("AAA", "2026-08-21", "put", 70.0)
    trader._raise_on = {aaa}
    _install_common(monkeypatch, trader, [_stock("AAA", 70.0, rating="C"),
                                          _stock("BBB", 70.0, rating="C")])
    state = {"orders": [], "closes": []}
    monkeypatch.setattr(w, "load_state", lambda: state)

    res = w.run_wheel(dry_run=False)

    assert [o["occ"][:3] for o in trader.submitted] == ["AAA"], trader.submitted
    assert res["unexpected_errors"] == 1 and res["risk_blocked"] == 1, res
    rec = state["orders"][0]
    assert rec["status"] == "submit_unknown"
    assert rec["client_order_id"].startswith("wheel-")
    assert rec["client_order_id"].endswith(f"-s-{aaa}-1-150")


def test_a_broker_rejected_open_is_not_counted(monkeypatch):
    trader = FakeTrader(account={"equity": "100000", "cash": "100000",
                                 "options_buying_power": "8000", "buying_power": "100000"})
    trader._reject_on = {w.build_occ("AAA", "2026-08-21", "put", 70.0)}
    _install_common(monkeypatch, trader, [_stock("AAA", 70.0, rating="C"),
                                          _stock("BBB", 70.0, rating="C")])
    res = w.run_wheel(dry_run=False)
    assert res["broker_rejected"] == 1 and res["placed"] == 1, res     # BBB still opens


def test_orders_carry_a_deterministic_client_order_id(monkeypatch):
    import datetime as _dt
    import trading.alpaca_executor as ax
    bodies = []

    class _Resp:
        status_code = 200
        def json(self): return {"id": "x", "status": "accepted"}
    monkeypatch.setattr(ax.requests, "post", lambda url, json=None, **k: bodies.append(json) or _Resp())
    t = ax.AlpacaTrader(api_key="k", api_secret="s")
    t.submit_option_limit("OWNA261218P00030000", 2, "sell", 1.25)
    t.submit_option_limit("OWNA261218P00030000", 2, "sell", 1.25)
    assert bodies[0]["client_order_id"] == bodies[1]["client_order_id"]
    day = _dt.datetime.utcnow().date()
    assert bodies[0]["client_order_id"] == f"wheel-{day:%Y%m%d}-s-OWNA261218P00030000-2-125"
    assert len(bodies[0]["client_order_id"]) <= 128


def test_reconcile_resolves_a_submit_unknown_by_client_id(monkeypatch):
    class _T(FakeTrader):
        def _get(self, path, params=None):
            cid = (params or {}).get("client_order_id")
            if cid == "got-it":
                return {"id": "o9", "status": "filled", "filled_avg_price": "1.40"}
            raise RuntimeError("Alpaca 404 on GET /v2/orders:by_client_order_id: not found")
    monkeypatch.setattr(w, "AlpacaTrader", lambda *a, **k: _T())
    state = {"orders": [{"status": "submit_unknown", "client_order_id": "got-it"},
                        {"status": "submit_unknown", "client_order_id": "never-arrived"}],
             "closes": []}
    w.reconcile_order_statuses(state, save=False)
    assert state["orders"][0]["alpaca_order_id"] == "o9"
    assert state["orders"][0]["status"] == "filled"
    assert state["orders"][1]["status"] == "not_placed"


def test_a_timed_out_close_blocks_a_second_close_this_run(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()])
    t._raise_on = {_OWNA_PUT}
    pending = w.PendingLedger(t)
    with pytest.raises(TimeoutError):
        w.submit_close(t, pending, _OWNA_PUT, 2, 0.32)
    order, outcome, _ = w.submit_close(t, pending, _OWNA_PUT, 2, 0.40)   # e.g. the VIX sweep
    assert outcome == "duplicate" and len(t.submitted) == 1



# ─── only orders that reached the broker are counted (audit item 13) ─────────

def test_failed_closes_and_abandoned_rolls_are_not_counted(monkeypatch, tmp_path):
    trader = FakeTrader()
    _install_common(monkeypatch, trader, [])
    recs = [
        {"ticker": "AAA", "action": "CLOSE", "alpaca_order_id": "c1", "qty": 1,
         "limit_price": 0.5, "reason": "profit-take"},
        {"ticker": "BBB", "action": "CLOSE", "error": "Alpaca 403 on POST /v2/orders: no",
         "qty": 1, "limit_price": 0.5, "reason": "kill switch"},
        {"ticker": "CCC", "action": "ROLL", "alpaca_order_id": "c3",
         "roll_open_status": "abandoned_close_cancelled", "qty": 1, "limit_price": 0.5,
         "reason": "roll"},
        {"ticker": "DDD", "action": "ROLL", "alpaca_order_id": "c4", "roll_open_order_id": "o4",
         "roll_open_status": "accepted", "qty": 1, "limit_price": 0.5, "reason": "roll"},
    ]
    monkeypatch.setattr(w, "manage_open_positions", lambda *a, **k: list(recs))

    res = w.run_wheel(dry_run=False)

    assert res["closed"] == 2, res                     # AAA's close + DDD's roll
    assert any(e.startswith("BBB: close not placed") for e in res["errors"]), res["errors"]
    beat = json.loads((tmp_path / "wheel_run_summary.jsonl").read_text().splitlines()[-1])
    assert (beat["closed"], beat["rolled"]) == (2, 1)
    assert beat["errors"] >= 1


# ─── a dry run persists nothing (audit item 14) ──────────────────────────────

def test_dry_run_saves_no_state_and_no_history(monkeypatch, tmp_path):
    trader = FakeTrader()
    _install_common(monkeypatch, trader, [_stock("AAA", 20.0)])
    saved = []
    monkeypatch.setattr(w, "save_state", lambda st: saved.append(1))
    state = {"orders": [], "closes": [], "cash_floor_pct": 0.20}
    monkeypatch.setattr(w, "load_state", lambda: state)

    for _ in range(3):
        res = w.run_wheel(dry_run=True)
    assert res["placed"] == 1 and trader.submitted == []
    assert saved == [], "a preview must not write trader_state.json"
    assert not (tmp_path / "wheel_run_summary.jsonl").exists()

    w.run_wheel(dry_run=False)                       # a real run releases one step
    assert saved and state["cash_floor_pct"] == 0.18



# ─── opens are re-checked against the live market (audit item 18) ────────────

_AAA70 = w.build_occ("AAA", "2026-08-21", "put", 70.0)


def _open_one(monkeypatch, **trader_kw):
    trader = FakeTrader(**trader_kw)
    _install_common(monkeypatch, trader, [_stock("AAA", 70.0, rating="C", premium=1.50)])
    return trader, w.run_wheel(dry_run=False)


def test_open_is_priced_at_the_live_mid(monkeypatch):
    trader, res = _open_one(monkeypatch, quotes={_AAA70: {"bid": 1.10, "ask": 1.20}})
    assert res["placed"] == 1 and trader.submitted[0]["limit_price"] == 1.15, trader.submitted
    entry = res["details"]["placed"][0]
    assert entry["scan_premium"] == 1.5 and entry["live_underlying"] == 100.0


@pytest.mark.parametrize("kw, why", [
    ({"prices": {"AAA": 70.9}}, "OTM"),                              # stock fell to the strike
    ({"prices": {"AAA": None}}, "no live underlying"),
    ({"quotes": {_AAA70: {"bid": None, "ask": 1.55}}}, "two-sided"),
    ({"quotes": {_AAA70: {"bid": 0.80, "ask": 1.60}}}, "spread"),    # 67% wide
    ({"quotes": {_AAA70: {"bid": 0.03, "ask": 0.035}}}, "minimum"),
])
def test_open_is_skipped_when_the_live_market_fails_the_scan_limits(monkeypatch, kw, why):
    trader, res = _open_one(monkeypatch, **kw)
    assert res["placed"] == 0 and trader.submitted == [], res
    assert any(why in s["reason"] for s in res["details"]["skipped"]), res["details"]["skipped"]


# ─── one OCC parser, and it raises (audit item 19) ───────────────────────────

def test_parse_occ_is_the_inverse_of_build_occ():
    occ = w.build_occ("OWNA", "2026-12-18", "put", 30.5)
    assert w.parse_occ(occ) == {"ticker": "OWNA", "expiration": "2026-12-18", "type": "P",
                                "strike": 30.5}
    assert w.parse_occ("AAA1261218C00012500")["ticker"] == "AAA1"   # adjusted-contract root
    for bad in ("AAA", "OWNA26121XP00030000", "OWNA261318P00030000", "1AA261218P00030000"):
        with pytest.raises(w.OCCParseError):
            w.parse_occ(bad)


def test_every_module_reads_an_adjusted_root_the_same_way():
    import trading.agentic_manager as am
    import trading.covered_call_runner as cc
    occ = "AAA1261218P00030000"
    # the wheel's regex was [A-Z.] — this short put's collateral was silently 0
    assert w.committed_put_collateral([{"symbol": occ, "qty": "-1"}], []) == 3000.0
    assert cc._occ_parse(occ)["ticker"] == "AAA1" == w.occ_parse(occ)["ticker"]
    obs = am.build_observation({"symbol": occ, "qty": -1, "avg_entry_price": 1.0,
                                "current_price": 0.5}, {"regime": "calm"})
    assert obs and obs["ticker"] == "AAA1" and obs["strike"] == 30.0


def test_an_unparseable_option_blocks_opens_instead_of_being_skipped(monkeypatch):
    bad = {"symbol": "OWNA26121XP00030000", "qty": "-5", "asset_class": "us_option"}
    with pytest.raises(w.OCCParseError):
        w.committed_put_collateral([bad], [])
    trader = FakeTrader(positions=[bad])
    _install_common(monkeypatch, trader, [_stock("CCC", 70.0, rating="C")])
    res = w.run_wheel(dry_run=False)
    assert res["placed"] == 0 and trader.submitted == []
    assert "collateral" in (res.get("gate_error") or ""), res



# ─── smaller items (audit item 20) ───────────────────────────────────────────

def test_no_earlier_test_left_the_trader_patched():
    """tests/test_agentic_manager.py replaced these for the rest of the session."""
    import data.alpaca_options_client as aoc
    assert w._wheel_candidate_lookup.__name__ == "_wheel_candidate_lookup"
    assert isinstance(aoc.AlpacaOptionsClient, type)


def test_the_position_cap_binds_from_the_first_contract(monkeypatch):
    # $100K equity → 10% = $10,000 a name; one $120 put needs $12,000.
    trader = FakeTrader(prices={"AAA": 150.0})
    _install_common(monkeypatch, trader, [_stock("AAA", 120.0, rating="C")])
    res = w.run_wheel(dry_run=False)
    assert res["placed"] == 0 and trader.submitted == [], res
    assert any("per-position cap" in s["reason"] for s in res["details"]["skipped"]), res


def test_caution_sizing_rounds_half_up():
    assert [w._sized_qty(r, 0.5) for r in ("A", "B", "C", "D")] == [2, 1, 1, 0]
    assert [w._sized_qty(r, 1.0) for r in ("A", "B", "C")] == [3, 2, 1]


# ─── review follow-ups to item 11 ────────────────────────────────────────────

def test_a_restored_backup_is_written_back_for_the_next_reader():
    w.save_state({"orders": [{"symbol": "AAA"}], "closes": []})
    w.save_state({"orders": [{"symbol": "AAA"}], "closes": []})     # .bak = good copy
    w.STATE_PATH.write_text('{"orders": [{"sym')                    # torn
    assert w.load_state()["orders"] == [{"symbol": "AAA"}]           # a reader that never saves
    assert w.load_state()["orders"] == [{"symbol": "AAA"}]           # the next run still has it
    w.STATE_PATH.unlink()                                            # missing, backup beside it
    assert w.load_state()["orders"] == [{"symbol": "AAA"}]


def test_a_dry_run_takes_no_lock(monkeypatch):
    trader = FakeTrader()
    _install_common(monkeypatch, trader, [_stock("AAA", 20.0)])
    monkeypatch.setattr(w, "STATE_LOCK_TIMEOUT_S", 0)
    with w.state_lock(timeout_s=0) as held:            # a live run holds the lock
        assert held
        res = w.run_wheel(dry_run=True)                # the preview still runs …
        assert res["skipped_reason"] != "state_locked"
    with w.state_lock(timeout_s=0) as held:            # … and never held it itself
        assert held



# ─── review follow-ups to item 12 ────────────────────────────────────────────

def test_client_order_ids_are_scoped_to_one_run():
    import trading.alpaca_executor as ax
    try:
        ax.set_order_tag("261130143500")
        a1 = ax.option_client_order_id(_OWNA_PUT, "buy", 2, 0.32)
        assert a1 == ax.option_client_order_id(_OWNA_PUT, "buy", 2, 0.32)   # same run: same id
        ax.set_order_tag("261130173000")
        assert ax.option_client_order_id(_OWNA_PUT, "buy", 2, 0.32) != a1   # next run may re-send
    finally:
        ax.set_order_tag(None)


def test_run_wheel_scopes_and_then_clears_the_order_tag(monkeypatch):
    import trading.alpaca_executor as ax
    seen = []
    trader = FakeTrader()
    _install_common(monkeypatch, trader, [_stock("AAA", 20.0)])
    monkeypatch.setattr(w, "manage_open_positions",
                        lambda *a, **k: seen.append(ax._ORDER_TAG) or [])
    w.run_wheel(dry_run=False)
    assert seen and seen[0] and ax._ORDER_TAG is None


def test_a_timed_out_close_is_kept_for_reconcile(monkeypatch):
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos()])
    t._raise_on = {_OWNA_PUT}
    closed, state = _manage(monkeypatch, t)
    rec = state["closes"][0]
    assert rec["status"] == "submit_unknown" and "error" not in rec
    assert rec["client_order_id"].endswith(f"-b-{_OWNA_PUT}-2-32")
    done, failures = w._tally_closes(closed)
    assert done == [] and "outcome unknown" in failures[0]


# ─── review follow-ups to item 9 ─────────────────────────────────────────────

def test_a_repriced_close_is_sized_from_the_position_after_the_cancel(monkeypatch):
    # The ledger snapshot saw the stale close unfilled; one contract filled
    # before management read the position (-1 left) and none after.
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos(qty=-1)],
                     open_orders=_resting_close(0.17),
                     after_cancel={"status": "canceled", "filled_qty": "1"})
    _manage(monkeypatch, t)
    assert [(o["side"], o["qty"]) for o in t.submitted] == [("buy", 1)]   # was: nothing sent


def test_a_repriced_close_never_exceeds_what_management_saw():
    t = _CloseTrader(ask=0.30, positions=[_short_put_pos(qty=-2)],
                     open_orders=_resting_close(0.17),
                     positions_after_cancel=[_short_put_pos(qty=-5)])   # a confused read
    pending = w.PendingLedger(t)
    _, outcome, sent = w.submit_close(t, pending, _OWNA_PUT, 2, 0.32)
    assert outcome == "replaced" and sent == 2
