"""Wall-Street analyst consensus → a wheel-ranking conviction signal.

The CSP wheel can be ASSIGNED the underlying, so the Street's Buy/Hold/Sell
view and the mean price target (implied upside) are conviction inputs, not
trivia. This module turns yfinance's ``recommendationKey`` + ``targetMeanPrice``
+ analyst count into:
  (a) a MULTIPLIER on the final composite_rank_score, and
  (b) a short summary + flags fed to the AI would-own analyst and the UI.

It is NOT a hard filter — a Hold name with strong trade metrics can still rank,
just not above comparable Buy names. Thresholds live in
``config.settings.ANALYST_CONSENSUS``. Every function degrades to a neutral
(multiplier 1.0) signal on missing/thin data and never raises.
"""
from __future__ import annotations

import threading
from typing import Optional

from loguru import logger

from config.settings import ANALYST_CONSENSUS as CFG

# yfinance can hang indefinitely (data/market_regime.py measured it on 0.2.40),
# so every consensus fetch runs under the same wall-clock bound.
_YF_TIMEOUT_SEC = 10.0

_LABELS = {
    "strong_buy": "Strong Buy", "buy": "Buy", "outperform": "Buy",
    "hold": "Hold", "neutral": "Hold",
    "underperform": "Underperform", "sell": "Sell", "strong_sell": "Strong Sell",
}
_BEARISH = {"underperform", "sell", "strong_sell"}


def _norm_key(rec: Optional[str]) -> str:
    return (rec or "").strip().lower().replace(" ", "_").replace("-", "_")


def _num(x) -> Optional[float]:
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return None


def _pct(x) -> Optional[float]:
    try:
        return round(float(x) * 100, 1)
    except (TypeError, ValueError):
        return None


def consensus_signal(recommendation, analyst_target, number_of_analysts, price) -> dict:
    """Build the consensus signal dict from raw fields. Pure + safe.

    Returns keys: recommendation (label), n_analysts, target, implied_upside_pct,
    multiplier, flags, summary.
    """
    key = _norm_key(recommendation)
    n = int(number_of_analysts or 0)
    label = _LABELS.get(key)

    upside = None
    try:
        if analyst_target and price and float(price) > 0:
            upside = (float(analyst_target) - float(price)) / float(price)
    except (TypeError, ValueError):
        upside = None

    base = {
        "recommendation": label or (recommendation or None),
        "n_analysts": n or None,
        "target": _num(analyst_target),
        "implied_upside_pct": _pct(upside),
        "multiplier": 1.0,
        "flags": [],
    }

    # Thin coverage, disabled, or unrecognized rating → report but don't weight.
    if not CFG.get("enabled", True) or n < CFG["min_analysts"] or key not in CFG["rating_mult"]:
        base["summary"] = _summary(label, n, analyst_target, upside,
                                   thin=(n < CFG["min_analysts"]))
        return base

    mult = CFG["rating_mult"][key]
    if upside is not None:
        for thr, m in CFG["upside_bands"]:
            if upside >= thr:
                mult *= m
                break
    mult = max(CFG["mult_floor"], min(CFG["mult_cap"], mult))

    flags = []
    if key in _BEARISH:
        flags.append(f"Street rates {label} ({n} analysts)")
    if upside is not None and upside < -0.05 and price and analyst_target:
        flags.append(f"${float(price):.0f} is above mean target ${float(analyst_target):.0f} "
                     f"({upside*100:+.0f}%) — limited upside")

    base.update(multiplier=round(mult, 3), flags=flags,
                summary=_summary(label, n, analyst_target, upside))
    return base


def _summary(label, n, target, upside, thin=False) -> str:
    if not label and not target:
        return "no analyst coverage"
    parts = []
    if label:
        parts.append(f"Street: {label}" + (f" ({n} analysts)" if n else ""))
    if target:
        if upside is not None:
            parts.append(f"{upside*100:+.0f}% to mean target ${float(target):.0f}")
        else:
            parts.append(f"mean target ${float(target):.0f}")
    s = " · ".join(parts) if parts else "no consensus"
    if thin and label:
        s += " — thin coverage, not weighted"
    return s


def _bounded_info(client, symbol: str):
    """``client.get_stock_info(symbol)`` under a hard wall-clock bound, or None
    if it did not return in time. A DAEMON thread, as in data/market_regime.py:
    an executor worker is joined at interpreter exit, so a fetch that never
    returns would hang the scan's exit instead of one consensus lookup."""
    box: dict = {}

    def run():
        try:
            box["info"] = client.get_stock_info(symbol)
        except Exception as e:          # handed back to the caller's handler
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(_YF_TIMEOUT_SEC)
    if t.is_alive():
        return None
    if "error" in box:
        raise box["error"]
    return box.get("info") or {}


def fetch(symbol: str, price: Optional[float], yf_client) -> dict:
    """Fetch consensus for ``symbol`` from yfinance and build the signal.

    ``yf_client`` is the scan's cached YFinanceClient: no other client the
    scan has carries the analyst fields. Returns a neutral signal on any
    error. A lookup that outlives _YF_TIMEOUT_SEC also returns a neutral
    signal, marked ``timed_out`` so the caller can stop asking.
    """
    try:
        info = _bounded_info(yf_client, symbol)
        if info is None:
            logger.warning(f"[analyst_consensus] {symbol}: yfinance hung "
                           f">{_YF_TIMEOUT_SEC:.0f}s — neutral")
            sig = consensus_signal(None, None, 0, price)
            sig["timed_out"] = True
            return sig
        return consensus_signal(
            recommendation=info.get("recommendation"),
            analyst_target=info.get("analyst_target"),
            number_of_analysts=info.get("number_of_analysts"),
            price=price if price is not None else info.get("price"),
        )
    except Exception as e:
        logger.warning(f"[analyst_consensus] fetch failed for {symbol}: {e}")
        return consensus_signal(None, None, 0, price)
