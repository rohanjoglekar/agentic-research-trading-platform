"""POP calibration: track predicted vs realized POP on closed trades.

Workflow:
  1. wheel_runner logs each opened position with its predicted_pop.
  2. reconcile_order_statuses keeps the open and buy-to-close orders' statuses
     current against Alpaca.
  3. Each open's outcome is read from those records:
       - the sell-to-open never traded (Alpaca "expired" is a day order that
         did not fill, likewise "canceled"/"rejected")     → not a trade
       - bought back (a filled buy-to-close on the same contract) for less
         than it was sold for                              → WON
       - bought back for as much or more (a stop, the kill switch, the
         close leg of a roll)                              → LOST
       - not yet expired and not bought back               → still open
       - expired and not bought back                       → UNKNOWN: it
         either expired worthless (won) or was assigned (lost), and the state
         file records neither event
  4. Bias multiplier = realized_winrate / predicted_winrate, clamped
     [0.7, 1.1], applied as pop_bias in composite_trade_score.

The bias is applied only when every matured trade has a known outcome. The
unknown ones are where the assignments are: leaving them out keeps the
profit-takes and drops the assignment losses, and counting them as wins (the
old rule, which put 92 of 92 trades in the win column and pinned the bias at
its ceiling) is worse. Until the trader records expiries and assignments, a
single unknown matured trade therefore holds the bias at 1.0.

Self-correcting feedback loop: if 70%-POP trades win 60% of the time,
all future POP scores get multiplied by ~0.86 to reflect reality.

Cache: JSON at pop_calibration.json with the last-computed bias + sample size.
No bias is applied until at least MIN_SAMPLE trades have closed, and a cache
written by an older classifier (no matching "method") is not applied.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = PROJECT_ROOT / "trader_state.json"
CALIB_PATH = PROJECT_ROOT / "pop_calibration.json"

MIN_SAMPLE = 10            # need ≥10 closed trades before applying bias
BIAS_FLOOR = 0.70
BIAS_CEILING = 1.10
METHOD = "buy-backs-v2"    # written into the cache; get_current_bias() trusts only this

WON, LOST, OPEN, UNKNOWN, NO_TRADE = "won", "lost", "open", "unknown", "no_trade"


def _price(rec: dict) -> Optional[float]:
    """Per-share price of an order record: the fill, else the limit."""
    for key in ("filled_avg_price", "limit_price"):
        try:
            v = float(rec.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v
    return None


def _traded(rec: dict) -> bool:
    """Did any of this order fill? A day order that partly filled before it
    expired still traded, so a fill price counts as much as the status."""
    if rec.get("error"):
        return False
    if (rec.get("status") or "").lower() in ("filled", "partially_filled"):
        return True
    try:
        return float(rec.get("filled_avg_price") or 0) > 0
    except (TypeError, ValueError):
        return False


def _buy_back(rec: dict, closes: list) -> Optional[dict]:
    """The first filled buy-to-close of this open's contract, submitted after it."""
    occ = rec.get("occ")
    if not occ:
        return None
    after = rec.get("submitted_at") or ""
    found = [c for c in closes
             if c.get("symbol") == occ and (c.get("side") or "buy") == "buy"
             and _traded(c) and (c.get("submitted_at") or "") >= after]
    return min(found, key=lambda c: c.get("submitted_at") or "") if found else None


def _classify_outcome(rec: dict, closes: list,
                      today: Optional[datetime.date] = None) -> str:
    """WON, LOST, OPEN, UNKNOWN or NO_TRADE for one sell-to-open record."""
    if not _traded(rec):
        return NO_TRADE
    close = _buy_back(rec, closes)
    if close is not None:
        sold, paid = _price(rec), _price(close)
        if sold is None or paid is None:
            return UNKNOWN
        return WON if paid < sold else LOST
    try:
        exp = datetime.date.fromisoformat(rec.get("expiration") or "")
    except ValueError:
        return UNKNOWN
    return UNKNOWN if exp < (today or datetime.date.today()) else OPEN


def _classify_all(today: Optional[datetime.date] = None) -> tuple[list[dict], int]:
    """(trades with a known outcome, each carrying "won"; matured trades whose
    outcome the records cannot tell)."""
    if not STATE_PATH.exists():
        return [], 0
    state = json.loads(STATE_PATH.read_text())
    closes = state.get("closes") or []
    out, unresolved = [], 0
    for o in state.get("orders") or []:
        if o.get("predicted_pop") is None:
            continue
        outcome = _classify_outcome(o, closes, today)
        if outcome == UNKNOWN:
            unresolved += 1
        elif outcome in (WON, LOST):
            o2 = dict(o)
            o2["won"] = outcome == WON
            out.append(o2)
    return out, unresolved


def load_closed_trades() -> list[dict]:
    """Return all CLOSED orders with a known outcome + predicted_pop."""
    return _classify_all()[0]


def compute_bias(write: bool = True) -> dict:
    """Compute current POP bias. Saves to CALIB_PATH (unless write=False)
    and returns the result."""
    closed, unresolved = _classify_all()
    n = len(closed)
    wins = sum(1 for c in closed if c["won"])
    result = {
        "bias": 1.0,
        "sample_size": n,
        "wins": wins,
        "losses": n - wins,
        "unresolved": unresolved,
        "method": METHOD,
        "computed_at": datetime.datetime.utcnow().isoformat() + "Z",
    }
    if unresolved:
        result["reason"] = (f"{unresolved} expired trade(s) with no buy-back: an assignment "
                            f"cannot be told from a worthless expiry, so no bias is applied")
    elif n < MIN_SAMPLE:
        result["reason"] = "insufficient data"
    else:
        realized_winrate = wins / n
        predicted_winrate = sum(c["predicted_pop"] for c in closed) / n
        bias = realized_winrate / predicted_winrate if predicted_winrate > 0 else 1.0
        result.update(
            bias=round(max(BIAS_FLOOR, min(BIAS_CEILING, bias)), 3),
            realized_winrate=round(realized_winrate, 3),
            avg_predicted_pop=round(predicted_winrate, 3),
        )
    if write:
        CALIB_PATH.write_text(json.dumps(result, indent=2))
    return result


def get_current_bias() -> float:
    """Read the cached bias multiplier. Lightweight — for scoring path."""
    if not CALIB_PATH.exists():
        return 1.0
    try:
        d = json.loads(CALIB_PATH.read_text())
        if d.get("method") != METHOD:
            return 1.0                     # written by the classifier that could not lose
        return float(d.get("bias", 1.0))
    except Exception:
        return 1.0
