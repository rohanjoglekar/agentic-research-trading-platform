"""The research screen's own scoring and universe (rh_research), on synthetic inputs."""
from __future__ import annotations

import pytest

from adapters import rh_research


def _drawdown_points(dd):
    stats = {"ret_3m_pct": 5.0, "ret_1m_pct": 1.0, "trend": "above 50d & 200d", "sharpe_1y": 1.0,
             "rsi_14": 55.0, "max_dd_1y_pct": dd}
    _, comps, _, _ = rh_research._score(stats)
    return next(c["points"] for c in comps if c["name"] == "Drawdown resilience")


@pytest.mark.parametrize("dd, pts", [(0.0, 15), (-10.0, 15), (-35.0, 8), (-60.0, 0), (None, 0)])
def test_drawdown_resilience_reads_a_zero_drawdown_as_the_best_case(dd, pts):
    """A stock at its high all year has a 0.0 drawdown; `abs(dd or 60)` scored it
    as a 60% drawdown, 0 of 15 points."""
    assert _drawdown_points(dd) == pts


def test_every_inline_universe_row_uses_one_sector_vocabulary_and_no_symbol_twice():
    """"Consumer Staples" next to "Consumer Defensive" (and RKLB listed twice)
    split a sector's medians in two."""
    for rows in (rh_research._FALLBACK_UNIVERSE, rh_research._EXTRA_UNIVERSE):
        syms = [s for s, _, _ in rows]
        assert len(syms) == len(set(syms)), sorted({s for s in syms if syms.count(s) > 1})
        assert {sec for _, _, sec in rows} <= rh_research.SECTORS


def test_a_stocks_file_with_gics_names_is_read_in_the_same_vocabulary(tmp_path, monkeypatch):
    import json

    path = tmp_path / "stocks.json"
    path.write_text(json.dumps({"stocks": [
        {"symbol": "AAA", "name": "Aaa Bank", "sector": "Financials"},
        {"symbol": "BBB", "name": "Bbb Mining", "sector": "Materials"},
        {"symbol": "CCC", "name": "Ccc Foods", "sector": "Consumer Staples"},
        {"symbol": "DDD", "name": "Ddd Corp", "sector": ""}]}))
    monkeypatch.setattr(rh_research.config, "UNIVERSE_STOCKS_PATH", path)
    sectors = {s: sec for s, _, sec in rh_research._load_universe()}
    assert (sectors["AAA"], sectors["BBB"], sectors["CCC"], sectors["DDD"]) == (
        "Financial Services", "Basic Materials", "Consumer Defensive", "Unknown")
    assert set(sectors.values()) <= rh_research.SECTORS | {"Unknown"}


def test_build_universe_writes_the_same_vocabulary():
    import build_universe as bu

    assert set(bu.GICS_MAP.values()) <= rh_research.SECTORS
    assert {sec for _, sec in bu.NDX_EXTRA.values()} <= rh_research.SECTORS
    assert {sec for _, _, cat, sec in bu.ETFS if cat == "sector"} <= rh_research.SECTORS


def test_build_universe_verifies_tls_and_leaves_warnings_alone(monkeypatch):
    """It fetched with verify=False and silenced every warning in the process,
    which also hid the InsecureRequestWarning that would have said so."""
    import importlib
    import warnings

    import build_universe as bu

    before = list(warnings.filters)
    importlib.reload(bu)
    assert warnings.filters == before
    seen = {}

    class Resp:
        text = "Symbol,Security,GICS Sector\nAAA,Aaa Corp,Financials\n"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(bu.requests, "get", lambda url, **kw: seen.update(kw) or Resp())
    assert bu.fetch_sp500()["AAA"]["sector"] == "Financial Services"
    assert seen.get("verify", True) is True
    assert "committed" not in bu.__doc__


def test_code_with_no_caller_is_gone():
    """Removed after checking every caller: the ad-hoc single-symbol screen (no
    endpoint calls it), an unused rounding helper, two config paths nothing reads,
    and a second FCF >> NI test that the SBC-netted test before it already implies."""
    import inspect

    import appconfig
    from adapters import rh_archetype, rh_factors

    assert not hasattr(rh_research, "research_symbol")
    assert not hasattr(rh_factors, "_pct")
    assert not hasattr(appconfig, "RESEARCH_CACHE_DIR") and not hasattr(appconfig, "UNIVERSE_ETFS_PATH")
    assert inspect.getsource(rh_archetype.cashflow_is_balance_sheet).count("1.5 * mn") == 1


@pytest.mark.parametrize("sbc, fires", [(0.0, True), (9e9, False)])
def test_the_float_breaker_still_fires_on_float_and_spares_stock_comp(sbc, fires):
    from adapters import rh_archetype

    f = {"fcf_3y": [15.7e9, 8.7e9, 4.5e9], "net_income_3y": [4.4e9, 3.4e9, 2.8e9], "sbc": sbc}
    assert rh_archetype.cashflow_is_balance_sheet(f) is fires

