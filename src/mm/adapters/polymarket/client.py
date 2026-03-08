"""
PolymarketClient: thin HTTP wrapper around the public Gamma + CLOB APIs.
Used only for data fetching (no auth needed for public endpoints).

For live order placement, see live_broker.py.
"""

from __future__ import annotations

from typing import Optional

import httpx
import structlog

log = structlog.get_logger(__name__)

_GAMMA_BASE = "https://gamma-api.polymarket.com"
_CLOB_BASE = "https://clob.polymarket.com"
_TIMEOUT = 15.0


class PolymarketClient:
    """
    Async HTTP client for Polymarket public APIs.
    """

    def __init__(
        self,
        gamma_base: str = _GAMMA_BASE,
        clob_base: str = _CLOB_BASE,
        timeout: float = _TIMEOUT,
    ) -> None:
        self._gamma = gamma_base
        self._clob = clob_base
        self._timeout = timeout

    async def get_active_markets(
        self,
        tag: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict]:
        """Fetch active markets from Gamma API."""
        params: dict = {"active": "true", "closed": "false", "limit": limit}
        if tag:
            params["tag"] = tag

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.get(f"{self._gamma}/markets", params=params)
            resp.raise_for_status()
            data = resp.json()

        if isinstance(data, list):
            return data
        return data.get("markets", data.get("data", []))

    async def get_market(self, condition_id: str) -> Optional[dict]:
        """Fetch a single market by condition ID from CLOB."""
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                resp = await client.get(f"{self._clob}/markets/{condition_id}")
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError:
                return None

    async def get_orderbook(self, token_id: str) -> Optional[dict]:
        """Fetch current order book snapshot for a token."""
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                resp = await client.get(f"{self._clob}/book", params={"token_id": token_id})
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError:
                return None

    async def get_market_resolution(self, condition_id: str) -> tuple[bool, Optional[str]]:
        """
        Check if a market has resolved and which outcome won.
        Returns (resolved, outcome_str_or_None).
        """
        data = await self.get_market(condition_id)
        if not data:
            return False, None

        resolved = data.get("resolved", False) or data.get("closed", False)
        if not resolved:
            return False, None

        tokens = data.get("tokens", [])
        for t in tokens:
            price = float(t.get("price", 0))
            if price >= 0.99:
                return True, t.get("outcome", "").upper()

        return True, None
