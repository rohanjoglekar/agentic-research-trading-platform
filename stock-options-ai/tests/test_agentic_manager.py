"""Logic tests for the agentic position manager.

Exercises the pure decision path (gray-zone gate, decision parsing, guardrails,
roll-target selection) with mock data — no live Anthropic/Alpaca calls.
"""
import datetime
import math

import pandas as pd

from trading import agentic_manager as am


def _future(days: int) -> str:
    return (datetime.date.today() + datetime.timedelta(days=days)).isoformat()


def _pos(avg, cur, dte=30, strike=50.0, qty=-2, ticker="SOFI"):
    occ = f"{ticker}{_future(dte)[2:].replace('-','')}P{int(strike*1000):08d}"
    return {"symbol": occ, "qty": qty, "avg_entry_price": avg,
            "current_price": cur, "unrealized_pl": (avg - cur) * abs(qty) * 100}


REGIME = {"regime": "calm", "vix": 15.0}


# ─── build_observation ───────────────────────────────────────────────────────

def test_build_observation_basic():
    obs = am.build_observation(_pos(avg=1.00, cur=0.40, dte=30), REGIME)
    assert obs is not None
    assert obs["ticker"] == "SOFI"
    assert abs(obs["captured_pct"] - 0.60) < 1e-6     # 1 - 0.4/1.0
    assert abs(obs["loss_mult"] - 0.40) < 1e-6
    assert obs["dte"] == 30


def test_build_observation_skips_long_and_calls():
    assert am.build_observation(_pos(avg=1.0, cur=0.4, qty=2), REGIME) is None  # long
    # a call OCC should be skipped (this manager handles puts)
    call = _pos(avg=1.0, cur=0.4)
    call["symbol"] = call["symbol"].replace("P", "C", 1)
    assert am.build_observation(call, REGIME) is None


# ─── deterministic baseline (the outline / fallback) ─────────────────────────

def test_deterministic_profit_take():
    obs = am.build_observation(_pos(avg=1.00, cur=0.15), REGIME)  # captured 85%
    assert am.deterministic_decision(obs)["action"] == "CLOSE"


def test_deterministic_loss_rides_wheel_candidate():
    obs = am.build_observation(_pos(avg=1.00, cur=3.00), REGIME)  # 3x loss
    obs["would_own_score"] = 8                                    # quality → ride
    assert am.deterministic_decision(obs)["action"] == "RIDE"


def test_deterministic_loss_cuts_non_candidate():
    obs = am.build_observation(_pos(avg=1.00, cur=3.00), REGIME)
    obs["quality_tag"] = "SPECULATIVE"                           # bad tag → cut
    assert am.deterministic_decision(obs)["action"] == "CLOSE"


# ─── gray-zone gate ──────────────────────────────────────────────────────────

def test_boring_position_not_gray():
    obs = am.build_observation(_pos(avg=1.00, cur=0.85, dte=40), REGIME)  # captured 15%
    obs["days_to_earnings"] = None
    gray, reasons = am.in_gray_zone(obs)
    assert gray is False and reasons == []


def test_near_profit_is_gray():
    obs = am.build_observation(_pos(avg=1.00, cur=0.30, dte=40), REGIME)  # captured 70%
    gray, reasons = am.in_gray_zone(obs)
    assert gray is True


def test_stress_and_short_dte_are_gray():
    assert am.in_gray_zone(am.build_observation(_pos(1.0, 2.0, dte=40), REGIME))[0]   # 2x loss
    assert am.in_gray_zone(am.build_observation(_pos(1.0, 0.9, dte=5), REGIME))[0]    # 5 DTE


# ─── decision parsing ────────────────────────────────────────────────────────

def test_parse_full_decision():
    d = am._parse_decision(
        "DECISION: ROLL\nCONFIDENCE: 0.82\nROLL_OTM_PCT: 0.08\n"
        "RATIONALE: Earnings beat, thesis intact, push strike lower for safety."
    )
    assert d["action"] == "ROLL" and d["confidence"] == 0.82 and d["roll_otm_pct"] == 0.08


def test_parse_na_roll_and_garbage():
    d = am._parse_decision("DECISION: HOLD\nCONFIDENCE: 0.7\nROLL_OTM_PCT: NA\nRATIONALE: fine.")
    assert d["action"] == "HOLD" and d["roll_otm_pct"] is None
    assert am._parse_decision("the model rambled with no schema") is None


# ─── guardrails ──────────────────────────────────────────────────────────────

def test_kill_switch_overrides_agent_hold():
    obs = am.build_observation(_pos(avg=1.00, cur=4.50), REGIME)  # 4.5x ≥ kill switch
    agent = {"action": "HOLD", "confidence": 0.99, "roll_otm_pct": None, "rationale": "ride it"}
    final = am.apply_guardrails(obs, agent, {"action": "RIDE", "reason": "x"}, opt_client=None)
    assert final["action"] == "CLOSE" and final["source"] == "kill_switch"


def test_low_confidence_falls_back_to_baseline():
    obs = am.build_observation(_pos(avg=1.00, cur=0.30), REGIME)
    agent = {"action": "CLOSE", "confidence": 0.20, "roll_otm_pct": None, "rationale": "meh"}
    final = am.apply_guardrails(obs, agent, {"action": "HOLD", "reason": "baseline"}, opt_client=None)
    assert final["action"] == "HOLD" and final["source"] == "baseline_low_confidence"


def test_none_agent_falls_back():
    obs = am.build_observation(_pos(avg=1.00, cur=0.30), REGIME)
    final = am.apply_guardrails(obs, None, {"action": "HOLD", "reason": "baseline"}, opt_client=None)
    assert final["action"] == "HOLD" and final["source"] == "baseline_fallback"


# ─── roll-target selection ───────────────────────────────────────────────────

class _MockOptClient:
    """Returns a fixed chain so we can assert roll selection deterministically.
    ``close_quote`` is the (bid, ask) of the $50 put being rolled; the roll's
    credit is measured against its ask."""
    def __init__(self, price, close_quote=(0.40, 0.50), extra_rows=()):
        self._price = price
        self._close = close_quote
        self._extra = list(extra_rows)
    def get_current_price(self, t): return self._price
    def get_options_expirations(self, t): return [_future(7), _future(30), _future(90)]
    def get_options_chain(self, t, exp):
        # underlying 50; current strike 50. Further-OTM puts below 47.5 (5% bump).
        puts = pd.DataFrame([
            {"strike": 50.0, "bid": self._close[0], "ask": self._close[1], "openInterest": 1000},
            {"strike": 48.0, "bid": 1.20, "ask": 1.30, "openInterest": 800},  # not far enough OTM
            {"strike": 47.0, "bid": 0.95, "ask": 1.05, "openInterest": 900},  # qualifies, credit
            {"strike": 45.0, "bid": 0.55, "ask": 0.65, "openInterest": 700},  # further OTM, less credit
            {"strike": 44.0, "bid": 0.10, "ask": 0.20, "openInterest": 50},   # too thin OI
        ] + self._extra)
        return {"puts": puts, "calls": pd.DataFrame()}


def test_find_roll_target_picks_furthest_otm_with_credit():
    obs = am.build_observation(_pos(avg=1.00, cur=0.50, dte=30, strike=50.0), REGIME)
    obs["underlying_price"] = 50.0
    tgt = am.find_roll_target(obs, _MockOptClient(50.0))
    assert tgt is not None
    # 47 and 45 both clear the 5% OTM bump and net credit vs $0.50 close cost;
    # we prefer the furthest-OTM (safest) qualifying strike → 45.
    assert tgt["strike"] == 45.0
    assert tgt["credit_per_share"] > 0
    assert 21 <= tgt["dte"] <= 45   # picked the preferred-band expiration (~30d)


def test_roll_infeasible_falls_back():
    # current premium so high no roll pays a credit → guardrail degrades to baseline
    obs = am.build_observation(_pos(avg=1.00, cur=5.00, dte=30, strike=50.0), REGIME)
    obs["underlying_price"] = 50.0
    agent = {"action": "ROLL", "confidence": 0.9, "roll_otm_pct": 0.05, "rationale": "roll it"}
    # cur=5.0 also trips kill switch (5x), so kill-switch CLOSE wins — assert that path:
    final = am.apply_guardrails(obs, agent, {"action": "RIDE", "reason": "x"}, _MockOptClient(50.0))
    assert final["action"] == "CLOSE" and final["source"] == "kill_switch"


def test_roll_infeasible_below_killswitch_falls_back_to_baseline():
    obs = am.build_observation(_pos(avg=1.00, cur=3.00, dte=30, strike=50.0), REGIME)  # 3x, under kill
    obs["underlying_price"] = 50.0
    agent = {"action": "ROLL", "confidence": 0.9, "roll_otm_pct": 0.05, "rationale": "roll it"}
    # no put pays a $3.00+ credit → roll infeasible → baseline
    final = am.apply_guardrails(obs, agent, {"action": "RIDE", "reason": "wheel"},
                                _MockOptClient(50.0, close_quote=(2.95, 3.05)))
    assert final["source"] == "roll_infeasible" and final["action"] == "RIDE"


# ─── orchestration (manage_positions_agentic) — offline, no API/Alpaca ───────

class _FakeTrader:
    def __init__(self, positions): self._positions = positions
    def list_positions(self): return self._positions
    # The dedup ledger snapshots open orders twice before degrading; without
    # this the guard marks every closing submit as a duplicate and acted=[].
    def list_open_orders(self): return []
    def submit_option_limit(self, **kw): raise AssertionError("dry_run must not place orders")


def test_manage_positions_agentic_dry_run_orchestration(monkeypatch, tmp_path):
    import trading.wheel_runner as wr
    import trading.thesis_store as ts
    import data.alpaca_options_client as aoc

    # Force the baseline path (no Anthropic) and stub network deps — all through
    # monkeypatch, so none of it leaks into later tests (it used to replace
    # wheel_runner._wheel_candidate_lookup and AlpacaOptionsClient for good).
    monkeypatch.setattr(am, "agent_decide", lambda obs, baseline: None)
    monkeypatch.setattr(wr, "_wheel_candidate_lookup",
                        lambda: {"SOFI": {"would_own": 8, "quality_tag": "QUALITY"}})
    monkeypatch.setattr(aoc, "AlpacaOptionsClient", lambda *a, **k: _MockOptClient(50.0))
    monkeypatch.setattr(ts, "THESIS_DIR", tmp_path / "thesis")

    positions = [
        _pos(avg=1.00, cur=0.02, dte=40, ticker="AAA"),   # captured 98% (above band) → deterministic CLOSE
        _pos(avg=1.00, cur=0.85, dte=40, ticker="BBB"),   # boring → HOLD, no record
        _pos(avg=1.00, cur=3.00, dte=40, ticker="SOFI"),  # 3x loss, gray → agent None → baseline RIDE (wheel candidate)
    ]
    state = {"last_regime": REGIME}
    acted = am.manage_positions_agentic(_FakeTrader(positions), state, dry_run=True, mode="full_execute")

    actions = {a["ticker"]: a["action"] for a in acted}
    assert actions.get("AAA") == "CLOSE"        # clear winner closed
    assert "BBB" not in actions                 # boring position untouched
    assert "SOFI" not in actions                # rode to assignment (wheel candidate), no order
    assert len(state["agent_decisions"]) == 3   # every position audited
    by_t = {d["ticker"]: d for d in state["agent_decisions"]}
    assert by_t["SOFI"]["executed"] == "RIDE"
    assert by_t["AAA"]["gray_zone"] is False     # 92% capture is above the gray band → deterministic


# ─── provider switch (gemini-first, Claude fallback, baseline last) ──────────
# agent_decide swaps ONLY the text generator: gemini_generate is tried first
# (default AGENT_LLM_PROVIDER=gemini), its text runs through the SAME strict
# _parse_decision, and any None/parse-failure falls back to the intact Claude
# call — then, if Claude also fails, apply_guardrails uses the rule baseline.
# All monkeypatching is offline (no Anthropic/Gemini network).

import agents.llm_gemini as _llm_gemini

_VALID_REPLY = (
    "DECISION: ROLL\nCONFIDENCE: 0.82\nROLL_OTM_PCT: 0.08\n"
    "THESIS_STATUS: INTACT\nTHESIS_CONVICTION: 8\n"
    "RATIONALE: Earnings beat, thesis intact, push strike lower for safety."
)
_GARBAGE_REPLY = "the model rambled with no schema and never emitted a DECISION line"


def _gray_obs():
    # 2x loss, ~30 DTE, quality name → gray zone, agent gets consulted.
    obs = am.build_observation(_pos(avg=1.00, cur=2.00, dte=30, strike=50.0), REGIME)
    obs["would_own_score"] = 8
    obs["underlying_price"] = 50.0
    return obs


def test_agent_decide_default_provider_is_gemini(monkeypatch=None):
    """(a) Default provider=gemini: gemini_generate is tried FIRST and, when it
    returns a parseable reply, Claude is NEVER called."""
    import os
    prev_env = os.environ.pop("AGENT_LLM_PROVIDER", None)  # exercise the default
    prev_gemini = _llm_gemini.gemini_generate
    prev_claude = am._claude_decide
    calls = {"gemini": 0, "claude": 0}
    try:
        def fake_gemini(prompt, **kw):
            calls["gemini"] += 1
            assert kw.get("use_search") is True   # web-search grounding stays ON
            return _VALID_REPLY
        def fake_claude(obs, baseline):
            calls["claude"] += 1
            return {"action": "HOLD", "confidence": 0.9, "roll_otm_pct": None,
                    "rationale": "claude", "thesis_status": None, "thesis_conviction": None}
        _llm_gemini.gemini_generate = fake_gemini
        am._claude_decide = fake_claude

        d = am.agent_decide(_gray_obs(), {"action": "HOLD", "reason": "baseline"})
        assert calls["gemini"] == 1 and calls["claude"] == 0   # gemini first, Claude untouched
        assert d is not None and d["action"] == "ROLL" and d["confidence"] == 0.82
        assert d["roll_otm_pct"] == 0.08 and d["thesis_conviction"] == 8
    finally:
        _llm_gemini.gemini_generate = prev_gemini
        am._claude_decide = prev_claude
        if prev_env is not None:
            os.environ["AGENT_LLM_PROVIDER"] = prev_env


def test_agent_decide_gemini_none_falls_back_to_claude(monkeypatch=None):
    """(b1) Gemini returns None (missing key / failure) → fall back to Claude,
    whose decision is returned with the SAME shape."""
    prev_gemini = _llm_gemini.gemini_generate
    prev_claude = am._claude_decide
    try:
        _llm_gemini.gemini_generate = lambda prompt, **kw: None
        claude_out = {"action": "CLOSE", "confidence": 0.7, "roll_otm_pct": None,
                      "rationale": "claude cut", "thesis_status": "broken",
                      "thesis_conviction": 3}
        am._claude_decide = lambda obs, baseline: dict(claude_out)

        d = am.agent_decide(_gray_obs(), {"action": "HOLD", "reason": "baseline"})
        assert d == claude_out   # Claude's decision, unchanged shape/keys
    finally:
        _llm_gemini.gemini_generate = prev_gemini
        am._claude_decide = prev_claude


def test_agent_decide_gemini_parsefail_falls_back_to_claude(monkeypatch=None):
    """(b2) Gemini returns GARBAGE (fails the strict DECISION parse) → fall back to
    Claude. A parse failure is a fallback, NEVER a default/garbled action."""
    prev_gemini = _llm_gemini.gemini_generate
    prev_claude = am._claude_decide
    try:
        _llm_gemini.gemini_generate = lambda prompt, **kw: _GARBAGE_REPLY
        assert am._parse_decision(_GARBAGE_REPLY) is None   # sanity: truly unparseable
        claude_out = {"action": "RIDE", "confidence": 0.8, "roll_otm_pct": None,
                      "rationale": "claude ride", "thesis_status": "intact",
                      "thesis_conviction": 8}
        am._claude_decide = lambda obs, baseline: dict(claude_out)

        d = am.agent_decide(_gray_obs(), {"action": "HOLD", "reason": "baseline"})
        assert d == claude_out
    finally:
        _llm_gemini.gemini_generate = prev_gemini
        am._claude_decide = prev_claude


def test_agent_decide_both_fail_returns_none_baseline_stands(monkeypatch=None):
    """(b3) Gemini garbles AND Claude fails → agent_decide is None, so
    apply_guardrails uses the deterministic rule baseline (never a garbled trade)."""
    prev_gemini = _llm_gemini.gemini_generate
    prev_claude = am._claude_decide
    try:
        _llm_gemini.gemini_generate = lambda prompt, **kw: _GARBAGE_REPLY
        am._claude_decide = lambda obs, baseline: None   # Claude also fails

        obs = _gray_obs()
        baseline = {"action": "RIDE", "reason": "wheel candidate"}
        d = am.agent_decide(obs, baseline)
        assert d is None   # no trustworthy agent decision

        final = am.apply_guardrails(obs, d, baseline, opt_client=None)
        assert final["action"] == "RIDE" and final["source"] == "baseline_fallback"
    finally:
        _llm_gemini.gemini_generate = prev_gemini
        am._claude_decide = prev_claude


def test_agent_decide_valid_gemini_matches_claude_structure(monkeypatch=None):
    """(c) A valid Gemini reply parses to the SAME decision structure the identical
    text would produce via the Claude path — proving only the text generator swapped,
    the shape/keys/contract downstream are byte-for-byte identical."""
    prev_gemini = _llm_gemini.gemini_generate
    prev_claude = am._claude_decide
    try:
        # Same raw text through both paths → identical parsed dicts.
        _llm_gemini.gemini_generate = lambda prompt, **kw: _VALID_REPLY
        am._claude_decide = lambda obs, baseline: am._parse_decision(_VALID_REPLY)

        import os
        prev_env = os.environ.get("AGENT_LLM_PROVIDER")
        try:
            os.environ["AGENT_LLM_PROVIDER"] = "gemini"
            via_gemini = am.agent_decide(_gray_obs(), {"action": "HOLD", "reason": "b"})
            os.environ["AGENT_LLM_PROVIDER"] = "anthropic"
            via_claude = am.agent_decide(_gray_obs(), {"action": "HOLD", "reason": "b"})
        finally:
            if prev_env is None:
                os.environ.pop("AGENT_LLM_PROVIDER", None)
            else:
                os.environ["AGENT_LLM_PROVIDER"] = prev_env

        assert via_gemini == via_claude       # same keys, same values, same contract
        assert set(via_gemini) == {"action", "confidence", "roll_otm_pct",
                                   "rationale", "thesis_status", "thesis_conviction", "raw"}
    finally:
        _llm_gemini.gemini_generate = prev_gemini
        am._claude_decide = prev_claude


if __name__ == "__main__":
    # Several tests take pytest fixtures (monkeypatch, tmp_path): run through pytest.
    import sys
    import pytest as _pytest
    sys.exit(_pytest.main([__file__, "-q"]))


# ─── parser hardening (armed-safety: prose can't trigger a trade) ─────────────

def test_parse_decision_rejects_prose_hijack():
    """A grounded PROSE reply that merely mentions DECISION:/CONFIDENCE: mid-
    sentence must NOT parse — else it could place a real buy-to-close."""
    prose = ("In summary, my DECISION: CLOSE is warranted — the FDA setback broke "
             "the thesis. CONFIDENCE: 0.9 given the catalyst.")
    assert am._parse_decision(prose) is None


def test_parse_decision_tolerates_markdown():
    """Gemini often outer-bolds the label; **DECISION:** CLOSE must still parse."""
    md = ("**DECISION:** CLOSE\n**CONFIDENCE:** 0.80\n**ROLL_OTM_PCT:** NA\n"
          "**THESIS_STATUS:** BROKEN\n**THESIS_CONVICTION:** 3\n**RATIONALE:** bad earnings")
    d = am._parse_decision(md)
    assert d and d["action"] == "CLOSE" and abs(d["confidence"] - 0.80) < 1e-9
    assert d["thesis_status"] == "broken" and d["thesis_conviction"] == 3


def test_parse_decision_takes_last_anchored_block():
    """A prose line before the real block resolves to the model's final answer."""
    mixed = ("Based on my research the DECISION: HOLD might seem right but...\n"
             "DECISION: CLOSE\nCONFIDENCE: 0.70\nTHESIS_STATUS: BROKEN")
    d = am._parse_decision(mixed)
    assert d and d["action"] == "CLOSE" and abs(d["confidence"] - 0.70) < 1e-9


# ─── 2026-11-26 audit fixes ──────────────────────────────────────────────────
# Orchestration helper: every stub goes through monkeypatch so nothing leaks
# into later tests, and the thesis store is redirected to a temp dir.

import pytest


@pytest.fixture
def orchestrate(monkeypatch, tmp_path):
    import trading.wheel_runner as wr
    import trading.thesis_store as ts
    import data.alpaca_options_client as aoc

    monkeypatch.setattr(ts, "THESIS_DIR", tmp_path / "thesis")

    def _run(positions, lookup, *, mode="full_execute", agent=None, dry_run=True,
             trader=None, opt_client=None):
        monkeypatch.setattr(wr, "_wheel_candidate_lookup", lambda: lookup)
        monkeypatch.setattr(aoc, "AlpacaOptionsClient",
                            lambda *a, **k: opt_client or _MockOptClient(50.0))
        seen = []

        def fake_agent(obs, baseline):
            seen.append({"baseline": dict(baseline),
                         "would_own": obs.get("would_own_score"),
                         "tag": obs.get("quality_tag")})
            return agent
        monkeypatch.setattr(am, "agent_decide", fake_agent)
        state = {"last_regime": REGIME}
        acted = am.manage_positions_agentic(trader or _FakeTrader(positions), state,
                                            dry_run=dry_run, mode=mode)
        return acted, state, seen
    return _run


@pytest.mark.parametrize("mode", ["full_execute", "advisory"])
def test_baseline_sees_candidate_fields_before_it_is_computed(orchestrate, mode):
    """Audit item 1: a SPECULATIVE would_own=2 name at 3x entry must be CUT by the
    baseline in both agentic modes (as in mode=off), and the agent must be shown
    that baseline — not RIDE "(would_own=?, tag=?)"."""
    lookup = {"OWNA": {"would_own": 2, "quality_tag": "SPECULATIVE"}}
    acted, state, seen = orchestrate([_pos(avg=1.00, cur=3.00, dte=40, ticker="OWNA")],
                                     lookup, mode=mode)

    audit = state["agent_decisions"][0]
    assert audit["baseline"]["action"] == "CLOSE", audit["baseline"]
    assert "SPECULATIVE" in audit["baseline"]["reason"]
    assert seen and seen[0]["baseline"]["action"] == "CLOSE"      # what the LLM saw
    assert [a["action"] for a in acted if a["ticker"] == "OWNA"] == ["CLOSE"]


@pytest.fixture
def ride_env(monkeypatch, tmp_path):
    """Kill-switch ride gates without disk/network: empty thesis store, and the
    covered-call thesis fallback reads the same lookup the test passes."""
    import trading.wheel_runner as wr
    import trading.thesis_store as ts
    monkeypatch.setattr(ts, "THESIS_DIR", tmp_path / "thesis")

    def _set(lookup):
        monkeypatch.setattr(wr, "_wheel_candidate_lookup", lambda: lookup)
        return lookup
    return _set


def _kill_switch_obs(ticker="OWNA", px=48.0):
    obs = am.build_observation(_pos(avg=1.00, cur=4.50, dte=30, strike=50.0, qty=-1,
                                    ticker=ticker), REGIME)   # 4.5x ≥ kill switch
    obs["underlying_price"] = px                              # 4% ITM, inside max_itm_pct
    return obs


@pytest.mark.parametrize("rec, rides", [
    (None, False),                                                                   # no data at all
    ({"would_own": 8, "quality_tag": "QUALITY", "would_own_fresh": True}, True),     # fresh + clean
    ({"would_own": 8, "quality_tag": "QUALITY", "would_own_fresh": False}, False),   # stale scan
    ({"would_own": 8, "quality_tag": None, "would_own_fresh": True}, False),         # no research memo
    ({"would_own": None, "quality_tag": "QUALITY", "would_own_fresh": False}, False),  # not in the scan
    ({"would_own": 5, "quality_tag": "QUALITY", "would_own_fresh": True}, False),    # below the floor
    ({"would_own": 9, "quality_tag": "DISTRESSED", "would_own_fresh": True}, False),  # bad tag
])
def test_kill_switch_ride_needs_a_fresh_complete_candidate(ride_env, rec, rides):
    """Audit item 2: the ride-through used the lenient candidate test, so a
    ticker with no data at all — or a day-old would_own — rode to assignment."""
    lookup = ride_env({"OWNA": rec} if rec else {})
    obs = am.attach_candidate_fields(_kill_switch_obs(), lookup)
    final = am.apply_guardrails(obs, None, {"action": "CLOSE", "reason": "x"}, opt_client=None,
                                ride_ctx={"equity": 1_000_000, "riding_exposure": 0.0})
    assert final["source"] == ("kill_switch_ride" if rides else "kill_switch"), final


# ─── roll target pricing (audit item 5) ──────────────────────────────────────

_NAN = float("nan")


def _roll_obs():
    obs = am.build_observation(_pos(avg=1.00, cur=0.50, dte=30, strike=50.0), REGIME)
    obs["underlying_price"] = 50.0
    return obs


def test_roll_target_skips_unquoted_rows():
    """A NaN bid/ask passed every <= test, so an unquoted far-OTM row became the
    roll target with premium NaN."""
    client = _MockOptClient(50.0, extra_rows=[
        {"strike": 30.0, "bid": _NAN, "ask": _NAN, "openInterest": 900},
        {"strike": 32.0, "bid": _NAN, "ask": 0.40, "openInterest": 900},
    ])
    tgt = am.find_roll_target(_roll_obs(), client)
    assert tgt is not None and tgt["strike"] == 45.0, tgt
    assert all(math.isfinite(tgt[k]) for k in ("premium", "bid", "credit_per_share"))


def test_roll_credit_is_new_bid_minus_old_ask():
    """Mid ($0.55) beats the mark ($0.50), but selling at the $0.45 bid and buying
    back at the $0.60 ask is a $0.15 debit: not a roll."""
    client = _MockOptClient(50.0, close_quote=(0.40, 0.60))
    client.get_options_chain = lambda t, exp: {"calls": pd.DataFrame(), "puts": pd.DataFrame([
        {"strike": 50.0, "bid": 0.40, "ask": 0.60, "openInterest": 1000},
        {"strike": 45.0, "bid": 0.45, "ask": 0.65, "openInterest": 900},
    ])}
    assert am.find_roll_target(_roll_obs(), client) is None


def test_roll_needs_a_live_quote_on_the_leg_being_closed():
    client = _MockOptClient(50.0, close_quote=(_NAN, _NAN))
    assert am.find_roll_target(_roll_obs(), client) is None


def test_roll_otm_pct_is_a_bounded_fraction():
    """ROLL_OTM_PCT: 8 was read as 800%."""
    reply = "DECISION: ROLL\nCONFIDENCE: 0.8\nROLL_OTM_PCT: {}\nRATIONALE: r"
    assert am._parse_decision(reply.format("8"))["roll_otm_pct"] == 0.08
    assert am._parse_decision(reply.format("0.08"))["roll_otm_pct"] == 0.08
    # an oversized bump (80% → strikes under $10) is capped at
    # AGENT["roll"]["max_otm_bump"] (25% → strikes up to $37.50)
    client = _MockOptClient(50.0, extra_rows=[
        {"strike": 37.5, "bid": 0.65, "ask": 0.75, "openInterest": 900},
    ])
    tgt = am.find_roll_target(_roll_obs(), client, extra_otm=0.80)
    assert tgt is not None and tgt["strike"] == 37.5, tgt


# ─── thesis write-back (audit item 7) ────────────────────────────────────────

@pytest.mark.parametrize("mode, dry_run, confidence, written", [
    ("full_execute", False, 0.30, False),   # below min_confidence — the read was rejected
    ("advisory", False, 0.90, False),       # advisory: the agent's read is not acted on
    ("full_execute", True, 0.90, False),    # a dry-run preview
    ("full_execute", False, 0.90, True),    # acted on → recorded
])
def test_agent_thesis_read_is_written_only_when_acted_on(orchestrate, mode, dry_run,
                                                          confidence, written):
    import trading.thesis_store as ts
    lookup = {"OWNA": {"would_own": 8, "quality_tag": "QUALITY", "would_own_fresh": True}}
    agent = {"action": "HOLD", "confidence": confidence, "roll_otm_pct": None,
             "rationale": "guidance cut", "thesis_status": "broken", "thesis_conviction": 2}
    # 2x entry: gray zone, under the loss threshold → HOLD either way, no order
    acted, state, _ = orchestrate([_pos(avg=1.00, cur=2.00, dte=40, ticker="OWNA")], lookup,
                                  mode=mode, agent=agent, dry_run=dry_run)
    assert acted == []
    assert (ts.load_thesis("OWNA") is not None) is written
    assert state["agent_decisions"][0]["thesis_written"] is written


# ─── roll abandon cancels its close order (audit item 8) ────────────────────

class _RollTrader:
    """Close leg rests until cancelled; ``after_cancel`` is what the order reads
    as once the cancel was sent (a race with a fill included)."""
    def __init__(self, after_cancel, cancel_raises=False):
        self.after_cancel = after_cancel
        self.cancel_raises = cancel_raises
        self.cancelled = []
        self.submitted = []

    def submit_option_limit(self, occ_symbol, qty, side, limit_price, time_in_force="day"):
        self.submitted.append({"occ": occ_symbol, "qty": qty, "side": side})
        return {"id": f"o{len(self.submitted)}", "status": "accepted"}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        if self.cancel_raises:
            raise RuntimeError("Alpaca 422 on DELETE /v2/orders/o1: order is not cancelable")

    def _get(self, path, params=None):
        if path == "/v2/orders/o1":
            return dict(self.after_cancel) if self.cancelled else {"status": "new",
                                                                   "filled_qty": "0"}
        return {"status": "accepted"}


def _roll_final():
    return {"action": "ROLL", "source": "agent", "rationale": "push the strike",
            "roll_target": {"expiration": _future(30), "strike": 45.0, "premium": 0.60,
                            "bid": 0.55, "credit_per_share": 0.05}}


@pytest.fixture
def quick_roll(monkeypatch):
    monkeypatch.setitem(am.AGENT["roll"], "fill_timeout_s", 0)
    monkeypatch.setitem(am.AGENT["roll"], "fill_poll_s", 0)


def _roll_position():
    return am.build_observation(_pos(avg=1.00, cur=0.50, dte=30, strike=50.0, qty=-2,
                                     ticker="OWNA"), REGIME)


def test_abandoned_roll_cancels_its_close_order(quick_roll):
    t = _RollTrader(after_cancel={"status": "canceled", "filled_qty": "0"})
    rec = am.execute_decision(_roll_final(), _roll_position(), t, dry_run=False)
    assert t.cancelled == ["o1"]
    assert [o["side"] for o in t.submitted] == ["buy"]          # no new leg
    assert rec["roll_open_status"] == "abandoned_close_cancelled"


def test_roll_finishes_when_the_close_filled_before_the_cancel(quick_roll):
    t = _RollTrader(after_cancel={"status": "filled", "filled_qty": "2",
                                  "filled_avg_price": "0.50"}, cancel_raises=True)
    rec = am.execute_decision(_roll_final(), _roll_position(), t, dry_run=False)
    assert [(o["side"], o["qty"]) for o in t.submitted] == [("buy", 2), ("sell", 2)]
    assert rec.get("roll_open_order_id") == "o2"


def test_partly_filled_close_rolls_the_part_bought_back(quick_roll):
    t = _RollTrader(after_cancel={"status": "canceled", "filled_qty": "1",
                                  "filled_avg_price": "0.50"})
    rec = am.execute_decision(_roll_final(), _roll_position(), t, dry_run=False)
    assert [(o["side"], o["qty"]) for o in t.submitted] == [("buy", 2), ("sell", 1)]
    assert rec["roll_open_qty"] == 1


def test_unconfirmed_cancel_is_reported(quick_roll):
    t = _RollTrader(after_cancel={"status": "pending_cancel", "filled_qty": "0"})
    rec = am.execute_decision(_roll_final(), _roll_position(), t, dry_run=False)
    assert rec["roll_open_status"] == "abandoned_cancel_unconfirmed"
    assert [o["side"] for o in t.submitted] == ["buy"]


def test_alpaca_cancel_order_raises_on_a_refused_cancel(monkeypatch):
    import trading.alpaca_executor as ax

    class _Resp:
        def __init__(self, code): self.status_code, self.text = code, "x"
    calls = []
    monkeypatch.setattr(ax.requests, "delete",
                        lambda url, **k: calls.append(url) or _Resp(204 if "ok" in url else 422))
    t = ax.AlpacaTrader(api_key="k", api_secret="s")
    t.cancel_order("ok-1")
    with pytest.raises(RuntimeError):
        t.cancel_order("filled-2")
    assert calls[0].endswith("/v2/orders/ok-1")


# ─── kill switch is decided before any LLM call (audit item 9) ──────────────

class _EquityTrader(_FakeTrader):
    def account(self): return {"equity": "1000000"}


def test_kill_switch_position_skips_the_agent_but_is_still_enriched(orchestrate, monkeypatch):
    monkeypatch.setitem(am.AGENT, "max_agent_calls_per_run", 0)   # cap already spent
    lookup = {"OWNA": {"would_own": 8, "quality_tag": "QUALITY", "would_own_fresh": True}}
    positions = [_pos(avg=1.00, cur=4.50, dte=30, strike=50.0, qty=-1, ticker="OWNA")]
    acted, state, seen = orchestrate(positions, lookup, trader=_EquityTrader(positions),
                                     agent={"action": "HOLD", "confidence": 0.9,
                                            "roll_otm_pct": None, "rationale": "x",
                                            "thesis_status": None, "thesis_conviction": None})
    audit = state["agent_decisions"][0]
    assert seen == [] and audit["agent"] is None                  # no LLM call at the switch
    assert audit["snapshot"]["underlying_price"] == 50.0           # enriched despite the cap
    assert audit["final"]["source"] == "kill_switch_ride"          # so the ride gate could run


# ─── a roll's new leg is recorded as an order (audit item 17) ────────────────

class _FillingTrader(_FakeTrader):
    """The close leg (o1) fills at once; the new leg (o2) is accepted."""
    def __init__(self, positions):
        super().__init__(positions)
        self.submitted = []
    def account(self): return {"equity": "1000000"}
    def submit_option_limit(self, occ_symbol, qty, side, limit_price, time_in_force="day"):
        self.submitted.append({"occ": occ_symbol, "qty": qty, "side": side})
        return {"id": f"o{len(self.submitted)}", "status": "accepted"}
    def _get(self, path, params=None):
        return {"status": "filled", "filled_qty": "2", "filled_avg_price": "0.50"}


def test_a_roll_records_its_new_short_put_as_an_order(orchestrate):
    lookup = {"OWNA": {"would_own": 8, "quality_tag": "QUALITY", "would_own_fresh": True}}
    positions = [_pos(avg=1.00, cur=0.50, dte=8, strike=50.0, qty=-2, ticker="OWNA")]  # 8 DTE → gray
    agent = {"action": "ROLL", "confidence": 0.9, "roll_otm_pct": None, "rationale": "push it",
             "thesis_status": "intact", "thesis_conviction": 8}
    acted, state, _ = orchestrate(positions, lookup, agent=agent, dry_run=False,
                                  trader=_FillingTrader(positions))
    assert [a["action"] for a in acted] == ["ROLL"]
    roll = state["closes"][0]
    assert roll["roll_open_order_id"] == "o2" and "roll_open_order" not in roll
    leg = [o for o in state["orders"] if o.get("source") == "roll"]
    assert len(leg) == 1, state.get("orders")
    assert leg[0]["symbol"] == "OWNA" and leg[0]["occ"] == roll["roll_to_occ"]
    assert leg[0]["alpaca_order_id"] == "o2" and leg[0]["qty"] == 2
    assert leg[0]["rolled_from"] == roll["symbol"]



def test_agent_close_that_timed_out_is_kept_for_reconcile():
    class _Slow(_RollTrader):
        def submit_option_limit(self, **kw):
            raise TimeoutError("read timed out")
    obs = am.build_observation(_pos(avg=1.00, cur=0.10, dte=30, qty=-2, ticker="OWNA"), REGIME)
    rec = am.execute_decision({"action": "CLOSE", "source": "agent", "rationale": "take it"},
                              obs, _Slow(after_cancel={}), dry_run=False)
    assert rec["status"] == "submit_unknown" and "error" not in rec
    assert rec["client_order_id"] and rec["qty"] == 2


# ─── review follow-ups to items 8 and 17: what a roll's close leg banked ─────

def test_a_partly_filled_roll_close_banks_its_debit(quick_roll):
    import trading.covered_call_runner as cc
    t = _RollTrader(after_cancel={"status": "canceled", "filled_qty": "1",
                                  "filled_avg_price": "0.50"})
    rec = am.execute_decision(_roll_final(), _roll_position(), t, dry_run=False)
    assert rec["status"] == "canceled" and rec["filled_qty"] == "1"
    assert cc._banked_premium(rec) == 50.0          # 1 contract bought back at $0.50


def test_a_filled_roll_close_keeps_its_debit_when_the_new_leg_fails(quick_roll):
    import trading.covered_call_runner as cc

    class _OpenFails(_RollTrader):
        def submit_option_limit(self, occ_symbol, qty, side, limit_price, time_in_force="day"):
            if side == "sell":
                raise RuntimeError("Alpaca 403 on POST /v2/orders: options buying power")
            return super().submit_option_limit(occ_symbol, qty, side, limit_price)
    t = _OpenFails(after_cancel={"status": "filled", "filled_qty": "2",
                                 "filled_avg_price": "0.48"}, cancel_raises=True)
    rec = am.execute_decision(_roll_final(), _roll_position(), t, dry_run=False)
    assert "error" not in rec and "open leg" in rec["roll_open_error"]
    assert rec["filled_avg_price"] == "0.48"
    assert cc._banked_premium(rec) == 96.0          # 2 × $0.48 × 100, the fill not the limit


def test_an_abandoned_roll_releases_its_close_for_the_rest_of_the_run(quick_roll):
    import trading.wheel_runner as wr
    t = _RollTrader(after_cancel={"status": "canceled", "filled_qty": "0"})
    t.list_open_orders = lambda: []
    pending = wr.PendingLedger(t)
    obs = _roll_position()
    rec = am.execute_decision(_roll_final(), obs, t, dry_run=False, pending=pending)
    assert rec["roll_open_status"] == "abandoned_close_cancelled"
    assert not pending.has(obs["occ"], "buy")      # the VIX sweep may still close it
