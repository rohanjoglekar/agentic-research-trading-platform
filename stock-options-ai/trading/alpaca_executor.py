"""Thin Alpaca paper-trading wrapper used by the wheel runner.

Uses raw HTTP because the alpaca-py SDK's option-trading surface lags the
underlying REST API.
"""
import datetime
import math
import re
import time
from typing import Optional

import requests

from config.settings import ALPACA_API_KEY, ALPACA_SECRET_KEY


_TRADING_HOST_DEFAULT = "https://paper-api.alpaca.markets"


def build_occ(ticker: str, expiration: str, opt_type: str, strike: float) -> str:
    """Construct a 21-char OCC option symbol.

    Example: ``build_occ("F", "2026-06-18", "put", 11.0) → "F     260618P00011000"``,
    but with no padding spaces in the actual call format Alpaca accepts:
    ``F260618P00011000``.
    """
    yy = expiration[2:4]
    mm = expiration[5:7]
    dd = expiration[8:10]
    cp = "P" if opt_type.lower().startswith("p") else "C"
    strike_int = int(round(float(strike) * 1000))
    return f"{ticker.upper()}{yy}{mm}{dd}{cp}{strike_int:08d}"


# Scope of the deterministic client_order_id: the wheel run sets it to the
# run's start time, so the same order inside one run gets the same id (the
# broker refuses the repeat) while a later run may re-send it. Unset → the day.
_ORDER_TAG: Optional[str] = None


def set_order_tag(tag: Optional[str]) -> None:
    global _ORDER_TAG
    _ORDER_TAG = tag


def option_client_order_id(occ_symbol: str, side: str, qty: int, limit_price: float,
                           day: Optional[datetime.date] = None, prefix: str = "wheel") -> str:
    """Deterministic client_order_id for an option limit order: the same
    contract, side, size and limit in the same run (set_order_tag; else the
    same UTC day) gives the same id.

    Alpaca refuses a second order with an id it already has, so an order whose
    submit timed out after the broker accepted it cannot be placed twice by a
    re-submit in that run; and an order whose fate is unknown can be looked up
    by this id (GET /v2/orders:by_client_order_id). Scoping it to the run keeps
    a cancelled order re-sendable at the same price on a later tick."""
    if day is None and _ORDER_TAG:
        stamp = _ORDER_TAG
    else:
        stamp = f"{(day or datetime.datetime.utcnow().date()):%Y%m%d}"
    return (f"{prefix}-{stamp}-{(side or '?')[:1].lower()}-{(occ_symbol or '').upper()}"
            f"-{int(qty)}-{int(round(float(limit_price) * 100))}")


# ─── OCC symbols: the one parser (the inverse of build_occ) ──────────────────

# Root: a letter, then up to five letters/digits/dots (an adjusted contract's
# root carries a digit, e.g. "AAA1"); then YYMMDD, C|P and the strike × 1000.
_OCC_RE = re.compile(r"^([A-Z][A-Z0-9.]{0,5})(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")


class OCCParseError(ValueError):
    """A symbol that should be an OCC option symbol but is not one."""


def parse_occ(symbol: str) -> dict:
    """``"OWNA261218P00030000"`` → ``{"ticker": "OWNA", "expiration": "2026-12-18",
    "type": "P", "strike": 30.0}``. Raises OCCParseError when unparseable
    (including an impossible expiration date) — callers decide whether that
    blocks the run (collateral counting) or skips one record, loudly."""
    s = (symbol or "").strip().upper()
    m = _OCC_RE.match(s)
    if not m:
        raise OCCParseError(f"not an OCC option symbol: {symbol!r}")
    root, yy, mm, dd, cp, strike = m.groups()
    try:
        exp = datetime.date(2000 + int(yy), int(mm), int(dd))
    except ValueError as e:
        raise OCCParseError(f"bad expiration in option symbol {symbol!r}: {e}") from e
    return {"ticker": root, "expiration": exp.isoformat(), "type": cp,
            "strike": int(strike) / 1000.0}


def is_occ(symbol: str) -> bool:
    try:
        parse_occ(symbol)
        return True
    except OCCParseError:
        return False


def looks_like_option(record: dict) -> bool:
    """Is this broker position/order an option? Alpaca's asset_class says so;
    without it, anything longer than an equity ticker is taken as one (so a
    malformed option symbol is parsed — and raises — rather than skipped)."""
    ac = (record.get("asset_class") or "").lower()
    if ac:
        return ac == "us_option"
    return len((record.get("symbol") or "").strip()) > 9


class AlpacaTrader:
    def __init__(self, api_key: Optional[str] = None, api_secret: Optional[str] = None,
                 base_url: str = _TRADING_HOST_DEFAULT, timeout: int = 15,
                 allow_env_fallback: bool = True):
        # allow_env_fallback=False → explicit credentials are REQUIRED; never fall back
        # to the wheel's ALPACA_API_KEY/SECRET env keys (used by the alpha runner so a
        # missing dedicated key can never silently trade the wheel's account).
        if not allow_env_fallback and not (api_key and api_secret):
            raise ValueError("dedicated credentials required (allow_env_fallback=False)")
        self.key = api_key or ALPACA_API_KEY
        self.secret = api_secret or ALPACA_SECRET_KEY
        self.base = base_url.rstrip("/")
        self.data_base = "https://data.alpaca.markets"   # market-data host (free IEX feed on paper)
        self.timeout = timeout
        if not self.key or not self.secret:
            raise RuntimeError("ALPACA_API_KEY / ALPACA_SECRET_KEY missing")
        self.headers = {
            "APCA-API-KEY-ID": self.key,
            "APCA-API-SECRET-KEY": self.secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    # A GET is safe to repeat: a timeout, a connection error, a 429 or a 5xx
    # is retried (GET_RETRIES more times, backoff doubling from GET_BACKOFF_S).
    GET_RETRIES = 2
    GET_BACKOFF_S = 0.5

    def _get(self, path: str, params: dict = None) -> dict | list:
        for attempt in range(self.GET_RETRIES + 1):
            last = attempt == self.GET_RETRIES
            try:
                r = requests.get(f"{self.base}{path}", headers=self.headers,
                                 params=params or {}, timeout=self.timeout)
            except (requests.Timeout, requests.ConnectionError):
                if last:
                    raise
            else:
                if r.status_code < 400:
                    return r.json()
                if last or not (r.status_code == 429 or r.status_code >= 500):
                    raise RuntimeError(f"Alpaca {r.status_code} on GET {path}: {r.text[:200]}")
            time.sleep(self.GET_BACKOFF_S * (2 ** attempt))
        raise RuntimeError(f"Alpaca GET {path}: retries exhausted")   # not reached

    def _post(self, path: str, body: dict) -> dict:
        r = requests.post(f"{self.base}{path}", headers=self.headers, json=body, timeout=self.timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"Alpaca {r.status_code} on POST {path}: {r.text[:300]}")
        return r.json()

    def latest_price(self, symbol: str) -> Optional[float]:
        """Latest trade price for an equity/ETF via the market-data API (free IEX feed
        on paper). Returns None on any failure so callers can fall back gracefully —
        used by the alpha runner to price the anchor (VOO/QQQ) and reserve (BIL) ETFs
        without a yfinance/price-cache dependency."""
        try:
            r = requests.get(f"{self.data_base}/v2/stocks/{symbol.upper()}/trades/latest",
                             headers=self.headers, params={"feed": "iex"}, timeout=self.timeout)
            if r.status_code >= 400:
                return None
            px = float((r.json().get("trade") or {}).get("p") or 0)
            return px or None
        except Exception:
            return None

    def option_quote(self, occ_symbol: str) -> Optional[dict]:
        """Live {'bid', 'ask'} for one option contract from the market-data
        snapshot (GET /v1beta1/options/snapshots?symbols=OCC). A side that is
        missing, zero or not finite is None; any failure returns None."""
        try:
            r = requests.get(f"{self.data_base}/v1beta1/options/snapshots",
                             headers=self.headers, params={"symbols": occ_symbol},
                             timeout=self.timeout)
            if r.status_code >= 400:
                return None
            snap = ((r.json() or {}).get("snapshots") or {}).get(occ_symbol) or {}
            q = snap.get("latestQuote") or {}

            def _px(v):
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    return None
                return f if math.isfinite(f) and f > 0 else None
            return {"bid": _px(q.get("bp")), "ask": _px(q.get("ap"))}
        except Exception:
            return None

    # ─── Account / state ────────────────────────────────────────────────────

    def account(self) -> dict:
        return self._get("/v2/account")

    def clock(self) -> dict:
        """Market clock (GET /v2/clock): {'is_open': bool, 'next_open': …, 'next_close': …}."""
        return self._get("/v2/clock")

    def list_positions(self) -> list:
        return self._get("/v2/positions")

    def list_open_orders(self) -> list:
        return self._get("/v2/orders", params={"status": "open", "limit": 200})

    def list_recent_orders(self, status: str = "all", limit: int = 100) -> list:
        return self._get("/v2/orders", params={"status": status, "limit": limit, "direction": "desc"})

    # ─── Orders ─────────────────────────────────────────────────────────────

    def submit_option_limit(self, occ_symbol: str, qty: int, side: str, limit_price: float,
                            time_in_force: str = "day",
                            client_order_id: Optional[str] = None) -> dict:
        """POST a limit order. client_order_id defaults to the deterministic
        option_client_order_id(...) of the same arguments."""
        body = {
            "symbol": occ_symbol,
            "qty": str(qty),
            "side": side,
            "type": "limit",
            "time_in_force": time_in_force,
            "limit_price": f"{limit_price:.2f}",
            "client_order_id": client_order_id or option_client_order_id(
                occ_symbol, side, qty, limit_price),
        }
        return self._post("/v2/orders", body)

    def get_order_by_client_id(self, client_order_id: str) -> dict:
        return self._get("/v2/orders:by_client_order_id",
                         params={"client_order_id": client_order_id})

    def get_order(self, order_id: str) -> dict:
        return self._get(f"/v2/orders/{order_id}")

    def cancel_order(self, order_id: str) -> None:
        """Ask Alpaca to cancel a working order (DELETE /v2/orders/{id}).

        Raises on a 4xx/5xx — e.g. 422 when the order has already filled or is
        no longer cancelable — so the caller re-reads the order before acting.
        A 2xx only means the cancel was accepted; poll for "canceled"."""
        r = requests.delete(f"{self.base}/v2/orders/{order_id}",
                            headers=self.headers, timeout=self.timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"Alpaca {r.status_code} on DELETE /v2/orders/{order_id}: "
                               f"{r.text[:200]}")

    # ─── Equity orders (used by the alpha portfolio runner) ──────────────────

    def submit_equity_notional(self, symbol: str, notional: float, side: str,
                               time_in_force: str = "day") -> dict:
        """Market order for a dollar amount (fractional shares). side: buy|sell."""
        body = {
            "symbol": symbol.upper(),
            "notional": f"{abs(notional):.2f}",
            "side": side,
            "type": "market",
            "time_in_force": time_in_force,
        }
        return self._post("/v2/orders", body)

    def submit_equity_qty(self, symbol: str, qty: float, side: str,
                          time_in_force: str = "day") -> dict:
        """Market order for a share quantity (supports fractional). side: buy|sell."""
        body = {
            "symbol": symbol.upper(),
            "qty": f"{abs(qty)}",
            "side": side,
            "type": "market",
            "time_in_force": time_in_force,
        }
        return self._post("/v2/orders", body)

    def close_position(self, symbol: str) -> dict:
        """Liquidate an entire equity position."""
        r = requests.delete(f"{self.base}/v2/positions/{symbol.upper()}",
                            headers=self.headers, timeout=self.timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"Alpaca {r.status_code} on DELETE position {symbol}: {r.text[:200]}")
        return r.json()
