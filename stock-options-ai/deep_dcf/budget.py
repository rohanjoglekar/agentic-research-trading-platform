"""Spend ledger, monthly ceiling and pacing — the "never exceed the ceiling" rule.

Three properties this module guarantees, independent of anything the model does:

1. A run is RESERVED at its full per-run cap before it starts and SETTLED at its
   real cost afterwards. A crash between the two leaves the reservation in
   place, so an interrupted run always counts at its worst case.
2. No run starts when `spent-this-cycle + per-run cap` would cross the monthly
   ceiling.
3. Spend is paced: by day d of the cycle at most `ceiling × (d + 7) / L`
   may have been spent (L = cycle length), so an early backlog cannot drain the
   month. Manual runs skip pacing but never the ceiling.

A ledger that cannot be parsed is an error, never "zero spent" (fail closed).
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
PACE_LOOKAHEAD = timedelta(days=7)
# How long after its reservation a run's cost can still be billed: a batch is
# processed within 24 hours of submission, an agentic run within its timeout.
BILLING_WINDOW = timedelta(hours=25)


class LedgerError(RuntimeError):
    """The ledger is unreadable. Spending must stop until a human looks."""


def _parse_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def cycle_bounds(now: datetime, cycle_day: int) -> tuple[datetime, datetime]:
    """[start, end) of the billing cycle containing `now` (cycle_day in 1..28)."""
    if not 1 <= cycle_day <= 28:
        raise ValueError("cycle_day must be 1..28")
    now = now.astimezone(UTC)
    start = datetime(now.year, now.month, cycle_day, tzinfo=UTC)
    if now < start:
        y, m = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
        start = datetime(y, m, cycle_day, tzinfo=UTC)
    ny, nm = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return start, datetime(ny, nm, cycle_day, tzinfo=UTC)


def load_ledger(path: Path) -> list[dict]:
    """Every entry, validated. Missing file = empty ledger; bad content raises."""
    if not path.exists():
        return []
    out: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise LedgerError(f"cannot read ledger {path}: {e}") from e
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
            if e.get("kind") not in ("reserve", "settle"):
                raise ValueError(f"unknown kind {e.get('kind')!r}")
            if not e.get("run_id"):
                raise ValueError("missing run_id")
            cost = float(e["cost_usd"])
            if not (cost >= 0.0) or cost != cost or cost == float("inf"):
                raise ValueError(f"bad cost_usd {e['cost_usd']!r}")
            _parse_ts(e["ts"])
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            raise LedgerError(f"ledger {path} line {n} is invalid: {err}") from err
        out.append(e)
    return out


def _finite(value) -> float | None:
    """`value` as a finite float, or None (NaN, ±Infinity, not a number)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _append(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # allow_nan=False: a NaN or Infinity written here would make load_ledger
    # refuse the whole file, and with it every later run. Raise instead.
    line = json.dumps(entry, separators=(",", ":"), sort_keys=True, allow_nan=False) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def reserve(path: Path, *, run_id: str, symbol: str, model: str, trigger: str,
            cap_usd: float, now: datetime, lane: str = "manual") -> None:
    """`lane` is which entry point started the run (window | fast | manual). The
    window and fast-lane caps count by lane, not by trigger: a sell-decision
    (T3) name is always first in the WEEKLY queue too, and counting by trigger
    let those runs escape the weekly cap."""
    cap = _finite(cap_usd)
    if cap is None or cap < 0:
        raise ValueError(f"refusing to reserve {run_id} at {cap_usd!r}")
    _append(path, {"kind": "reserve", "run_id": run_id, "symbol": symbol, "model": model,
                   "trigger": trigger, "lane": lane, "cost_usd": round(cap, 4),
                   "ts": now.astimezone(UTC).isoformat()})


def count_reservations(entries: list[dict], *, since: datetime, lane: str) -> int:
    """Runs started through `lane` at or after `since`. An entry written before
    lanes existed counts as manual."""
    return sum(1 for e in entries
               if e.get("kind") == "reserve" and (e.get("lane") or "manual") == lane
               and _parse_ts(e["ts"]) >= since)


def settle(path: Path, *, run_id: str, symbol: str, cost_usd: float, cost_source: str,
           status: str, now: datetime, duration_s: float | None = None,
           detail: str | None = None) -> None:
    """Record the real cost of a reserved run. `cost_source` is "reported" when
    the CLI told us, "assumed_cap" when it could not (timeout/crash).

    A cost that is not a finite number (NaN or Infinity from a CLI's JSON, a
    bug upstream) says nothing about what was spent, so the run is booked at
    what it reserved: its worst case, the same as a run that never reported."""
    cost = _finite(cost_usd)
    if cost is None:
        reserved = [e for e in load_ledger(path) if e["kind"] == "reserve" and e["run_id"] == run_id]
        if not reserved:
            raise ValueError(f"cost {cost_usd!r} for {run_id} is not a number and it has no reservation")
        cost, cost_source = float(reserved[-1]["cost_usd"]), "assumed_cap"
        detail = f"cost reported as {cost_usd!r}, booked at the reservation" + (f"; {detail}" if detail else "")
    entry = {"kind": "settle", "run_id": run_id, "symbol": symbol,
             "cost_usd": round(max(cost, 0.0), 4), "cost_source": cost_source,
             "status": status, "ts": now.astimezone(UTC).isoformat()}
    if _finite(duration_s) is not None:
        entry["duration_s"] = round(float(duration_s), 1)
    if detail:
        entry["detail"] = str(detail)[:300]
    _append(path, entry)


def _runs(entries: list[dict]) -> dict[str, dict]:
    runs: dict[str, dict] = {}
    for e in entries:
        runs.setdefault(e["run_id"], {})[e["kind"]] = e   # a later settle overwrites an earlier one
    return runs


def _billed_span(r: dict) -> tuple[datetime, datetime]:
    """When this run's cost can be billed → (earliest, latest).

    Settled: at the settle, which is when the work was done (capped at the end
    of the billing window, so a later re-settle by --recheck does not move it).
    Unsettled: any time from the reservation to the end of the window, so a
    batch reserved an hour before a cycle rollover and billed after it counts
    in the new cycle as well as the old one until it is settled."""
    res, st = r.get("reserve"), r.get("settle")
    if res is None:
        t = _parse_ts(st["ts"])
        return t, t
    t0 = _parse_ts(res["ts"])
    if st is None:
        return t0, t0 + BILLING_WINDOW
    t1 = max(min(_parse_ts(st["ts"]), t0 + BILLING_WINDOW), t0)
    return t1, t1


def _in_cycle(r: dict, start: datetime, end: datetime) -> bool:
    lo, hi = _billed_span(r)
    return lo < end and hi >= start


def spent_between(entries: list[dict], start: datetime, end: datetime) -> float:
    """Dollars attributable to [start, end): every run whose cost is or may be
    billed in it (see _billed_span), at its settled cost, or its full cap if
    unsettled."""
    total = 0.0
    for r in _runs(entries).values():
        if _in_cycle(r, start, end):
            total += float((r.get("settle") or r["reserve"])["cost_usd"])
    return round(total, 4)


def pace_allowance(now: datetime, start: datetime, end: datetime, ceiling: float) -> float:
    """Cumulative dollars that may have been spent by `now` (pace line + 7 days)."""
    span = (end - start).total_seconds()
    frac = ((now.astimezone(UTC) - start) + PACE_LOOKAHEAD).total_seconds() / span
    return round(ceiling * min(max(frac, 0.0), 1.0), 4)


def can_start(entries: list[dict], *, now: datetime, ceiling: float, cycle_day: int,
              run_cap: float, pace: bool = True) -> tuple[bool, str, dict]:
    """May a run with this per-run cap start now? → (ok, reason, numbers)."""
    start, end = cycle_bounds(now, cycle_day)
    spent = spent_between(entries, start, end)
    allowance = pace_allowance(now, start, end, ceiling)
    info = {"cycle_start": start.date().isoformat(), "cycle_end": end.date().isoformat(),
            "spent_usd": spent, "ceiling_usd": ceiling, "pace_allowance_usd": allowance,
            "run_cap_usd": run_cap}
    # Every test is written as "refuse unless provably inside the limit", so a
    # nan or inf anywhere (which makes `a > b` False) refuses instead of passing.
    if not all(math.isfinite(v) for v in (spent, ceiling, allowance, run_cap)):
        return False, "a budget number is not finite — refusing to spend", info
    if not run_cap > 0:
        return False, "per-run cap is not positive", info
    if not spent + run_cap <= ceiling + 1e-9:
        return False, (f"monthly ceiling: ${spent:.2f} spent + ${run_cap:.2f} cap "
                       f"> ${ceiling:.2f}"), info
    if pace and not spent + run_cap <= allowance + 1e-9:
        return False, (f"pacing: ${spent:.2f} spent + ${run_cap:.2f} cap "
                       f"> ${allowance:.2f} allowed by this point in the cycle"), info
    return True, "ok", info


def cycle_summary(entries: list[dict], *, now: datetime, ceiling: float, cycle_day: int) -> dict:
    start, end = cycle_bounds(now, cycle_day)
    runs = _runs(entries)
    in_cycle = [r for r in runs.values() if _in_cycle(r, start, end)]
    settled = [r["settle"] for r in in_cycle if "settle" in r]
    return {
        "cycle_start": start.date().isoformat(), "cycle_end": end.date().isoformat(),
        "spent_usd": spent_between(entries, start, end), "ceiling_usd": ceiling,
        "pace_allowance_usd": pace_allowance(now, start, end, ceiling),
        "runs": len(in_cycle),
        "accepted": sum(1 for s in settled if s.get("status") == "accepted"),
        "unsettled": sum(1 for r in in_cycle if "settle" not in r),
        "avg_cost_usd": round(sum(float(s["cost_usd"]) for s in settled) / len(settled), 2)
                        if settled else None,
    }
