"""The policy governor's bookkeeping: what it writes and what it reads.

  * overrides — the first apply wrote all knobs, so a later edit to an ALPHA
    default in config/settings.py was silently overridden by the copy in
    alpha_policy.json. It now writes only knobs that differ from the defaults.
  * window    — the SPY return used only points that carry `spy`, the strategy
    return used every point; both now use the same points.
  * history   — `min_history_points: 4` is about one day of runs (the runner
    writes three or four points a day). It now needs N distinct trading days.
  * dead knob — `satellite_min_names` was tunable and shown to the model but read
    nowhere; it is gone.
"""
import datetime as dt
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import settings  # noqa: E402
from trading import alpha_governor as ag  # noqa: E402


def _weekdays(n, start=dt.date(2026, 9, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _history(days, per_day=3, spy=True):
    rows, eq, px = [], 1_000_000.0, 700.0
    for d in days:
        for h in range(per_day):
            eq *= 1.001
            px *= 1.0005
            rows.append({"as_of": f"{d.isoformat()}T{13 + 3 * h}:45:00Z",
                         "equity": round(eq, 2), "spy": (round(px, 2) if spy else None),
                         "mode": "full_execute"})
    return rows


@pytest.fixture
def gov(tmp_path, monkeypatch):
    """Point the governor at tmp files; returns (alpha, gcfg, write_history, llm_calls)."""
    alpha = {**settings.ALPHA, "state_path": str(tmp_path / "alpha_state.json"),
             "policy_path": str(tmp_path / "alpha_policy.json")}
    monkeypatch.setattr(ag, "ALPHA", alpha)
    gcfg = {**settings.ALPHA_GOVERNOR, "mode": "apply",
            "log_path": str(tmp_path / "alpha_governor_log.jsonl")}
    calls = []

    def fake_llm(system, user, cfg):
        calls.append(user)
        return json.dumps({"knobs": {"stop_loss_pct": 0.14}, "rationale": "tighter stops"})

    monkeypatch.setattr(ag, "_ollama_chat", fake_llm)

    def write_history(rows):
        (tmp_path / "alpha_history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    return alpha, gcfg, write_history, calls


# ── overrides ─────────────────────────────────────────────────────────────────

def test_apply_writes_only_the_knobs_that_differ_from_the_defaults(gov):
    alpha, gcfg, write_history, _ = gov
    write_history(_history(_weekdays(25)))
    rec = ag.run(gcfg)
    assert rec["applied"] is True
    knobs = json.loads(Path(alpha["policy_path"]).read_text())["knobs"]
    assert knobs == {"stop_loss_pct": 0.14}                  # was all of ALPHA_CLAMPS


def test_a_later_edit_to_a_default_still_takes_effect(gov):
    alpha, gcfg, write_history, _ = gov
    write_history(_history(_weekdays(25)))
    ag.run(gcfg)
    edited = {**alpha, "core_weight": 0.15}                  # owner edits settings.py later
    assert settings.load_alpha_policy(edited)["core_weight"] == 0.15
    assert settings.load_alpha_policy(edited)["stop_loss_pct"] == 0.14


def test_earlier_overrides_are_kept_and_defaults_are_dropped(gov):
    alpha, gcfg, write_history, _ = gov
    write_history(_history(_weekdays(25)))
    pinned = {k: settings.ALPHA[k] for k in settings.ALPHA_CLAMPS}   # an old full write
    pinned.update(core_weight=0.28, opportunity_score_min=80)
    Path(alpha["policy_path"]).write_text(json.dumps({"knobs": pinned}))
    ag.run(gcfg)
    knobs = json.loads(Path(alpha["policy_path"]).read_text())["knobs"]
    assert knobs == {"core_weight": 0.28, "opportunity_score_min": 80, "stop_loss_pct": 0.14}


# ── window ────────────────────────────────────────────────────────────────────

def test_strategy_and_spy_returns_share_one_window():
    hist = [{"as_of": "2026-09-01T13:45:00Z", "equity": 1_000_000.0, "spy": None},
            {"as_of": "2026-09-02T13:45:00Z", "equity": 1_100_000.0, "spy": 700.0},
            {"as_of": "2026-09-03T13:45:00Z", "equity": 1_210_000.0, "spy": 770.0}]
    perf = ag._perf_summary(hist)
    assert perf["strat_return_pct"] == 10.0                  # was 21.0 (from the spy-less point)
    assert perf["spy_return_pct"] == 10.0
    assert perf["active_return_pct"] == 0.0
    assert perf["since"] == "2026-09-02T13:45:00Z"


# ── history ───────────────────────────────────────────────────────────────────

def test_one_day_of_runs_is_not_a_track_record(gov):
    alpha, gcfg, write_history, calls = gov
    write_history(_history(_weekdays(1), per_day=4))         # 4 points, one day
    rec = ag.run(gcfg)
    assert rec["source"] == "insufficient_history" and calls == []
    assert not Path(alpha["policy_path"]).exists()


def test_the_bar_is_trading_days_not_points(gov):
    alpha, gcfg, write_history, calls = gov
    need = int(settings.ALPHA_GOVERNOR["min_history_days"])
    write_history(_history(_weekdays(need - 1), per_day=4))
    assert ag.run(gcfg)["source"] == "insufficient_history"
    write_history(_history(_weekdays(need), per_day=1))
    assert ag.run(gcfg)["source"] == "llm" and len(calls) == 1


def test_weekend_points_do_not_count_as_trading_days():
    sat_sun = [{"as_of": f"2026-09-{d:02d}T12:00:00Z", "equity": 1e6, "spy": 700.0}
               for d in (5, 6, 12, 13)]
    assert ag._perf_summary(sat_sun)["days"] == 0


# ── dead knob ─────────────────────────────────────────────────────────────────

def test_satellite_min_names_is_no_longer_a_knob(gov):
    alpha, gcfg, write_history, calls = gov
    assert "satellite_min_names" not in settings.ALPHA_CLAMPS
    assert "satellite_min_names" not in settings.ALPHA
    write_history(_history(_weekdays(25)))
    ag.run(gcfg)
    assert "satellite_min_names" not in calls[0]             # not shown to the model
    Path(alpha["policy_path"]).write_text(json.dumps({"knobs": {"satellite_min_names": 15}}))
    assert "satellite_min_names" not in settings.load_alpha_policy(alpha)
