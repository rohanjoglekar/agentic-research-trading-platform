"""One contract speaks for each stock in the grouped scan.

Audit 2026-11-26: the stock header's rating and score came from the
best-scoring strike while the strike listed first (the one the trader sells)
was the highest-POP one, so the trader sized one contract by another's rating
and composite_rank_score multiplied one contract's score by another's POP. On
a tracked May scan the two differed for 14 of 20 stocks.
"""
import math
import sys
import types

import pandas as pd

import agents.per_stock_analyst as psa


def _scan() -> pd.DataFrame:
    rows = [
        # ticker, strike, expiration, POP, score, rating
        ("AAA", 10.0, "2026-12-18", "70.0%", 80.0, "A"),   # best score
        ("AAA", 9.0, "2026-12-04", "85.0%", 65.0, "B"),    # highest POP
        ("AAA", 9.5, "2026-12-18", "78.0%", 72.0, "B"),
        ("BBB", 20.0, "2026-12-18", "75.0%", 70.0, "B"),   # equal scores: the higher
        ("BBB", 19.0, "2026-12-18", "75.0%", 70.0, "B"),   # POP first, then the order
        ("BBB", 18.0, "2026-12-18", "82.0%", 70.0, "B"),   # the scan ranked them in
    ]
    return pd.DataFrame([{"Ticker": t, "Price": 11.0 if t == "AAA" else 22.0, "Strike": k,
                          "Expiration": e, "POP": p, "Final Score": s, "Rating": r}
                         for t, k, e, p, s, r in rows])


def test_header_rating_and_score_are_the_listed_strikes_own():
    grouped = psa.group_by_stock(_scan(), num_stocks=20, strikes_per_stock=5)
    for s in grouped:
        listed = s["strikes"][0]
        assert s["best_score"] == listed["Final Score"]
        assert s["best_rating"] == listed["Rating"]
    aaa = grouped[0]
    assert (aaa["symbol"], aaa["strikes"][0]["Strike"], aaa["best_rating"]) == ("AAA", 10.0, "A")
    assert [k["Strike"] for k in grouped[1]["strikes"]] == [18.0, 20.0, 19.0]


def test_rank_uses_one_contracts_score_and_pop(monkeypatch):
    monkeypatch.setattr(psa, "analyze_stock", lambda s, *a, **k: "")
    monkeypatch.setitem(sys.modules, "trading.thesis_store",
                        types.SimpleNamespace(upsert_from_scan=lambda *a, **k: None))
    import agents.analyst_consensus as ac
    monkeypatch.setattr(ac, "fetch", lambda *a, **k: {"multiplier": 1.0, "flags": []})
    import data.yfinance_client as yc
    monkeypatch.setattr(yc, "YFinanceClient", lambda *a, **k: None)

    grouped = psa.analyze_top_stocks(psa.group_by_stock(_scan()))
    for s in grouped:
        listed = s["strikes"][0]
        pop = float(listed["POP"].rstrip("%")) / 100
        assert s["pop_used"] == round(pop, 3)
        # would-own unknown ranks as a neutral 5/10
        assert math.isclose(s["composite_rank_score"], listed["Final Score"] * 0.5 * math.sqrt(pop))
