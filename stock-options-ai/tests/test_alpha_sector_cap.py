"""The per-name (8%) and per-sector (30%) caps are hard caps of the whole book.

build_target capped names, then sectors, then ran the name cap a second time
through _cap_and_redistribute, which re-normalises to a sum of 1. Whenever the
sector cap could not be met by moving weight to other sectors (too few sectors),
that last pass undid the sector scaling. On the defaults (reserve at its 18%
ceiling, satellite = 71.28% of the book):
  * two sectors   → 35.6% each;
  * one "Unknown" → 56% in a single sector.
The final pass now never re-normalises: it re-checks both caps, re-offers excess
only to names with room under both, and anything left goes to the reserve.
"""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from strategies.alpha_portfolio import RankedName, build_target  # noqa: E402

CAPITAL = 1_000_000.0
NAME_CAP, SECTOR_CAP = 0.08, 0.30      # the ALPHA defaults


def _book(sectors, n=22, scores=None):
    names = [RankedName(symbol=f"N{i:02d}", sector=sectors[i % len(sectors)], tier="buy",
                        score=(scores[i] if scores else 85.0 - i * 0.5)) for i in range(n)]
    px = {x.symbol: 100.0 for x in names}
    px.update({"VOO": 500.0, "QQQ": 450.0, "BIL": 91.5})
    return names, build_target(names, px, CAPITAL, {})


def _by_sector(names, book):
    sec = {n.symbol: n.sector for n in names}
    out: dict = {}
    for sym, w in book.weights.items():
        if sym in sec:
            out[sec[sym]] = out.get(sec[sym], 0.0) + w
    return out


def _assert_caps(names, book):
    for sym, w in book.weights.items():
        if sym.startswith("N"):
            assert w <= NAME_CAP + 1e-9, (sym, w)
    for s, w in _by_sector(names, book).items():
        assert w <= SECTOR_CAP + 1e-9, (s, w)
    assert sum(book.weights.values()) <= 1.0 + 1e-9


def test_two_sectors_stay_at_the_sector_cap():
    names, book = _book(["Tech", "Health"])
    sec = _by_sector(names, book)
    assert set(sec) == {"Tech", "Health"}
    assert all(abs(w - SECTOR_CAP) < 1e-9 for w in sec.values()), sec   # was 35.6% each
    _assert_caps(names, book)


def test_a_single_unknown_sector_stays_at_the_sector_cap():
    names, book = _book(["Unknown"])
    assert abs(_by_sector(names, book)["Unknown"] - SECTOR_CAP) < 1e-9  # was 56%
    _assert_caps(names, book)


def test_what_the_caps_hold_back_goes_to_the_reserve():
    names, book = _book(["Tech", "Health"])
    assert abs(book.sleeves["satellite"] - 2 * SECTOR_CAP) < 1e-9
    held_back = 0.81 * 0.88 - 2 * SECTOR_CAP                       # 71.28% − 60%
    assert abs(book.weights["BIL"] - (0.18 + held_back)) < 1e-9
    assert abs(book.sleeves["cash"] - 0.01) < 1e-9                 # nothing leaks to cash
    assert any("underfilled" in n for n in book.notes)


def test_a_well_spread_book_is_fully_invested_as_before():
    sectors = ["Tech", "Health", "Energy", "Retail", "Media", "Industrials", "Utilities", "Materials"]
    names, book = _book(sectors)
    assert abs(book.sleeves["satellite"] - 0.81 * 0.88) < 1e-9
    assert abs(book.weights["BIL"] - 0.18) < 1e-9
    _assert_caps(names, book)


def test_the_caps_hold_for_any_mix_of_sectors_and_scores():
    rng = random.Random(20261126)
    for _ in range(300):
        k = rng.randint(1, 6)
        sectors = [f"S{j}" for j in range(k)]
        n = rng.randint(3, 40)
        scores = [rng.uniform(55, 95) for _ in range(n)]
        names = [RankedName(symbol=f"N{i:02d}", sector=rng.choice(sectors), tier="buy",
                            score=scores[i], dcf_trusted=rng.random() < 0.5,
                            dcf_upside=rng.uniform(10, 200)) for i in range(n)]
        px = {x.symbol: 100.0 for x in names}
        px.update({"VOO": 500.0, "QQQ": 450.0, "BIL": 91.5})
        book = build_target(names, px, CAPITAL, {})
        _assert_caps(names, book)
        assert abs(sum(book.weights.values()) + book.sleeves["cash"] - 1.0) < 1e-9
