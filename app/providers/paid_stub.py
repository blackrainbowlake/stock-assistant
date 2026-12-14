"""Paid data provider extension stub (Tushare Pro / QMT / MiniQMT / MyQuant).

When ready to upgrade to a paid data feed:
1. Subclass `MarketDataProvider` and implement the 5 methods below.
2. Register the provider name in `app/providers/__init__.py`.
3. Select it in Settings -> Data Provider — zero changes needed in strategy or UI.
"""

from __future__ import annotations

from typing import Any

from app.providers.base import MarketDataProvider


class PaidProviderStub(MarketDataProvider):
    name = "paid_stub"

    def get_quotes(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        raise NotImplementedError("请在 app/providers/paid_stub.py 中接入您的收费行情 SDK（如 MiniQMT / Tushare Pro / 掘金）。")

    def get_daily_bars(self, symbol: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
        raise NotImplementedError("PaidProviderStub.get_daily_bars 尚未配置。")

    def get_intraday_1m(self, symbol: str) -> dict[str, Any]:
        raise NotImplementedError("PaidProviderStub.get_intraday_1m 尚未配置。")

    def get_min15_bars(self, symbol: str, count: int = 640) -> list[dict[str, Any]]:
        raise NotImplementedError("PaidProviderStub.get_min15_bars 尚未配置。")

    def get_market_breadth_snapshot(self, quotes: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        raise NotImplementedError("PaidProviderStub.get_market_breadth_snapshot 尚未配置。")
