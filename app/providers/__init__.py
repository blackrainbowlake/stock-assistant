"""Pluggable market data providers (free public default + paid extension interface)."""

from __future__ import annotations

from app.providers.base import MarketDataProvider
from app.providers.free_public import FreePublicProvider
from app.providers.paid_stub import PaidProviderStub


def get_provider(name: str = "free_public") -> MarketDataProvider:
    if name == "paid_stub":
        return PaidProviderStub()
    return FreePublicProvider()
