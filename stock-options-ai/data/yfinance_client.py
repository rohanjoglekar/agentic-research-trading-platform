"""
data/yfinance_client.py

The Wall-Street consensus fields for the per-stock analyst, from yfinance
(free, unofficial Yahoo Finance API): price, recommendation, mean price
target and analyst count. agents/analyst_consensus.py is the only reader and
bounds every call in time, because yfinance can hang.

This used to be a full screener and options client. As one it was wrong in
four ways (a past earnings date read as "0 days"; debtToEquity, a percent, was
compared against ratio thresholds; numpy booleans failed the screener's
`is True` tests; a NaN openInterest raised in the put scanner and dropped the
whole expiration). The scan's market data comes from AlpacaOptionsClient, so
only what the consensus lookup reads is left.
"""

import time

import yfinance as yf
from loguru import logger


class YFinanceClient:
    """Analyst-consensus fields per symbol, cached for ``cache_ttl_minutes``."""

    def __init__(self, cache_ttl_minutes: int = 60):
        self._cache: dict = {}
        self._cache_ttl = cache_ttl_minutes * 60  # seconds

    def _get(self, key: str):
        hit = self._cache.get(key)
        if hit is None or (time.time() - hit[0]) > self._cache_ttl:
            return None
        return hit[1]

    def get_stock_info(self, symbol: str) -> dict:
        """{"symbol", "price", "recommendation", "analyst_target",
        "number_of_analysts"}; any field may be None. On an error, the dict
        carries "error" and no fields."""
        key = f"info_{symbol}"
        cached = self._get(key)
        if cached:
            return cached
        try:
            info = yf.Ticker(symbol).info
            result = {
                "symbol": symbol,
                "price": info.get("currentPrice") or info.get("regularMarketPrice"),
                "recommendation": info.get("recommendationKey"),  # buy/hold/sell
                "analyst_target": info.get("targetMeanPrice"),
                "number_of_analysts": info.get("numberOfAnalystOpinions"),
            }
            self._cache[key] = (time.time(), result)
            return result
        except Exception as e:
            logger.warning(f"[yfinance] Error fetching info for {symbol}: {e}")
            return {"symbol": symbol, "error": str(e)}
