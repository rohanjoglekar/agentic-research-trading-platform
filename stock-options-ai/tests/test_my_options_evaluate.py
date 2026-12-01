"""The tracked-positions evaluator (daily digest, My Options page).

Audit 2026-11-26: a deep in-the-money short put with 4 to 7 days left came
back HOLD; a premium of 0 raised UnboundLocalError; a position opened today
with 45 days left showed -22.5% captured (the time value assumed a 30-day
life); and _fetch_quote documented an option mid it never returned.
"""
import datetime
import types

import pytest

import data.my_options as mo


def _pos(*, strike=50.0, premium=1.00, dte=30, opened_days_ago=0, typ="SHORT_PUT"):
    today = datetime.date.today()
    return {"id": "t", "symbol": "AAA", "option_type": typ, "contracts": 1,
            "strike": strike, "premium": premium,
            "expiration": (today + datetime.timedelta(days=dte)).isoformat(),
            "opened_at": (today - datetime.timedelta(days=opened_days_ago)).isoformat() + "T15:00:00Z"}


@pytest.fixture
def price(monkeypatch):
    import data.alpaca_options_client as aoc
    box = {"p": 55.0}
    monkeypatch.setattr(aoc, "AlpacaOptionsClient",
                        lambda: types.SimpleNamespace(get_current_price=lambda sym: box["p"]))
    return box


@pytest.mark.parametrize("dte", [4, 5, 7])
def test_deep_itm_short_put_close_to_expiry_is_at_risk(price, dte):
    price["p"] = 40.0                                 # $10 in the money on a $1 premium
    assert mo.evaluate(_pos(dte=dte))["action"] == "AT_RISK"


def test_a_zero_premium_does_not_crash(price):
    for typ in ("SHORT_PUT", "LONG_CALL"):
        got = mo.evaluate(_pos(premium=0.0, typ=typ))
        assert got["captured_pct_est"] is None
        assert got["action"] in ("HOLD", "CLOSE", "ROLL", "CONSIDER_CLOSE", "AT_RISK")


def test_a_fresh_45_day_position_has_captured_nothing(price):
    assert mo.evaluate(_pos(dte=45))["captured_pct_est"] == 0.0


def test_half_its_life_gone_captures_some(price):
    got = mo.evaluate(_pos(dte=15, opened_days_ago=30))   # OTM, a third of 45 days left
    assert 0 < got["captured_pct_est"] < 50


def test_fetch_quote_returns_the_underlying_price(price):
    price["p"] = 12.5
    assert mo._fetch_quote("AAA") == 12.5
