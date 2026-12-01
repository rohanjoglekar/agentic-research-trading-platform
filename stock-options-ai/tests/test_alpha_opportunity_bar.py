"""An "extremely good buy" is judged against today's screen, not a fixed grade.

The reserve sizes off how many names pass the "extremely good buy" test. With a
fixed bar (grade >= opportunity_score_min AND trusted DCF upside >=
opportunity_dcf_min) the weekly review raised the grade bar from 72 to 80 while
the top grade on the screen was 78, so nothing could qualify and the T-bill
reserve sat at its 18% ceiling. Grades drift with the screen; their percentiles
do not (the 90th-percentile grade stayed at 64-66 from June to November 2026
while the top grade moved between 78 and 82).

Now a name qualifies when its grade is in the top (1 - opportunity_grade_pct) of
the screen AND its trusted DCF upside is in the top (1 - opportunity_dcf_pct) of
the trusted DCFs, but never below the fixed floors (grade 60, 20% upside), so a
weak screen still finds nothing.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import settings  # noqa: E402
from strategies.alpha_portfolio import RankedName, build_target  # noqa: E402

CAPITAL = 1_000_000.0
SECTORS = ["Tech", "Health", "Energy", "Retail", "Media", "Industrials", "Utilities", "Materials"]


def _screen(shift=0.0, dcf_scale=1.0):
    """100 names: grade 80 - 0.25 i (+ shift); every even name has a trusted DCF of
    (60 - i) * dcf_scale percent. Top 10% by grade = N00..N09 (bar 77.75 + shift);
    top 25% of the 50 trusted DCFs = the 13 best, so the DCF bar is 36% (scale 1)."""
    return [RankedName(symbol=f"N{i:02d}", score=80.0 - 0.25 * i + shift, tier="buy",
                       sector=SECTORS[i % len(SECTORS)], dcf_trusted=(i % 2 == 0),
                       dcf_upside=(60.0 - i) * dcf_scale if i % 2 == 0 else 0.0)
            for i in range(100)]


def _book(names, **cfg):
    px = {n.symbol: 100.0 for n in names}
    px.update({"VOO": 500.0, "QQQ": 450.0, "BIL": 91.5})
    return build_target(names, px, CAPITAL, cfg)


def test_the_bar_is_the_top_of_the_screen():
    book = _book(_screen())
    assert book.opportunity_bar == {"grade": 77.75, "dcf_upside_pct": 36.0}
    assert book.opportunity_count == 5               # N00, N02, N04, N06, N08


def test_a_screen_that_grades_lower_overall_finds_the_same_buys():
    """The whole screen grades 15 points lower (top grade 65). A fixed bar of 72
    finds nothing and pins the reserve at its ceiling; the relative bar does not."""
    base, lower = _book(_screen()), _book(_screen(shift=-15.0))
    assert lower.opportunity_count == base.opportunity_count == 5
    assert lower.opportunity_bar["grade"] == 62.75
    assert lower.reserve_frac == base.reserve_frac < 0.18


def test_a_weak_screen_still_finds_nothing():
    # Entry floors lowered so the satellite still fills: this measures only the
    # opportunity count, not the underfill that also lands in the reserve.
    fill = {"satellite_min_score": 0, "thesis_exit_min_score": 0}
    weak_grades = _book(_screen(shift=-30.0), **fill)    # top grade 50, under the 60 floor
    assert weak_grades.opportunity_bar["grade"] == 60.0
    assert weak_grades.opportunity_count == 0 and weak_grades.reserve_frac == 0.18
    thin_dcfs = _book(_screen(dcf_scale=0.25), **fill)   # best trusted upside 15%, under 20%
    assert thin_dcfs.opportunity_bar["dcf_upside_pct"] == 20.0
    assert thin_dcfs.opportunity_count == 0 and thin_dcfs.reserve_frac == 0.18


def test_an_untrusted_dcf_never_counts():
    names = [RankedName(symbol=n.symbol, score=n.score, sector=n.sector, tier=n.tier,
                        dcf_trusted=False, dcf_upside=200.0) for n in _screen()]
    book = _book(names)
    assert book.opportunity_count == 0 and book.opportunity_bar["dcf_upside_pct"] == 20.0


def test_names_tied_at_the_bar_all_count():
    names = _screen()
    names[10] = RankedName(symbol="N10", score=77.75, sector="Tech", tier="buy",
                           dcf_trusted=True, dcf_upside=50.0)    # ties N09's grade
    assert _book(names).opportunity_count == 6


def test_the_percentiles_are_the_governor_knobs_and_the_floors_are_not():
    clamps = settings.ALPHA_CLAMPS
    assert "opportunity_score_min" not in clamps and "opportunity_dcf_min" not in clamps
    assert "opportunity_score_min" not in settings.ALPHA and "opportunity_dcf_min" not in settings.ALPHA
    lo, hi = clamps["opportunity_grade_pct"]
    assert 0.5 < lo < hi < 1.0
    lo, hi = clamps["opportunity_dcf_pct"]
    assert 0.0 < lo < hi < 1.0
    assert "opportunity_score_floor" not in clamps and "opportunity_dcf_floor" not in clamps
    assert settings.ALPHA["opportunity_score_floor"] == 60
    assert settings.ALPHA["opportunity_dcf_floor"] == 20.0


def test_the_old_fixed_bar_in_a_policy_file_no_longer_pins_the_reserve(tmp_path):
    """The live alpha_policy.json carries opportunity_score_min: 80 from the weekly
    review. It is not a knob any more, so it cannot hold the reserve at its ceiling."""
    policy = tmp_path / "alpha_policy.json"
    policy.write_text(json.dumps({"knobs": {"opportunity_score_min": 80, "opportunity_dcf_min": 35.0}}))
    cfg = settings.load_alpha_policy({**settings.ALPHA, "policy_path": str(policy)})
    assert "opportunity_score_min" not in cfg
    names = _screen(shift=-2.0)                      # top grade 78, as on 2026-11-26
    book = _book(names, **cfg)
    assert book.opportunity_count == 5 and book.reserve_frac < 0.18


def test_the_state_file_says_which_bar_the_buys_had_to_clear(tmp_path, monkeypatch):
    from tests.alpha_run_helpers import Broker, install, rows
    from trading import alpha_runner as ar
    research = rows(over={f"N{i:02d}": {"dcf": {"available": True, "confidence": "MEDIUM",
                                                 "upside_pct": 40.0 - i}} for i in range(30)})
    broker = Broker(equity=CAPITAL, cash=CAPITAL, positions=[], market_open=False)
    state = ar.run(install(tmp_path, monkeypatch, broker, research, mode="advisory"))
    assert set(state["opportunity_bar"]) == {"grade", "dcf_upside_pct"}
    assert state["opportunity_count"] >= 1
