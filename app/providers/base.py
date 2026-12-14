"""Abstract protocol for market data providers so paid sources can hot-swap cleanly."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class MarketDataProvider(ABC):
    name: str = "base"

    @abstractmethod
    def get_quotes(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """Return latest real-time/intraday quote keyed by symbol (e.g. 'sh512800').

        Standard fields:
            symbol, name, price, prev_close, open, high, low, volume, amount,
            pct_chg, amp_pct, vwap_est, trade_date, ts, bid1, ask1, source
        """

    @abstractmethod
    def get_daily_bars(self, symbol: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
        """Return forward-adjusted (qfq) daily OHLCV bars sorted ascending by date."""

    @abstractmethod
    def get_intraday_1m(self, symbol: str) -> dict[str, Any]:
        """Return today's 1-minute curve with cumulative VWAP:
        {'symbol', 'trade_date', 'points': [{'t', 'price', 'vwap', 'vol', 'amount'}]}
        """

    @abstractmethod
    def get_min15_bars(self, symbol: str, count: int = 640) -> list[dict[str, Any]]:
        """Return recent 15-minute bars: [{'dt', 'open', 'high', 'low', 'close', 'volume'}]."""

    @abstractmethod
    def get_market_breadth_snapshot(self, quotes: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Return intraday market breadth estimate (%) and metadata."""
