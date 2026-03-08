"""
LivePolymarketBroker — stub for production live trading.

TODO (Phase 4):
  - Implement PolymarketAuthProvider with private key signing
  - Implement CLOB order placement via httpx
  - Implement WebSocket user feed for fill notifications
  - Implement reconnect/heartbeat logic
  - Implement order state recovery on restart

This module is intentionally not active.
Set mode=prod in config to enable (requires credentials in .env).
"""

from __future__ import annotations

from typing import Optional

import structlog

from mm.core.interfaces import IBroker
from mm.core.models import Fill, Order, OrderStatus

log = structlog.get_logger(__name__)


class LivePolymarketBroker(IBroker):
    """
    Production broker for Polymarket CLOB.
    Currently a stub — all methods raise NotImplementedError.
    """

    def __init__(self) -> None:
        log.warning("live_broker.init", note="NOT YET IMPLEMENTED — use paper mode")

    async def place_order(self, order: Order) -> Order:
        raise NotImplementedError("LivePolymarketBroker.place_order not implemented")

    async def cancel_order(self, order_id: str) -> bool:
        raise NotImplementedError

    async def cancel_all_for_token(self, token_id: str) -> int:
        raise NotImplementedError

    async def cancel_all_for_market(self, market_id: str) -> int:
        raise NotImplementedError

    async def get_order(self, order_id: str) -> Optional[Order]:
        raise NotImplementedError

    async def get_open_orders(self, market_id: Optional[str] = None) -> list[Order]:
        raise NotImplementedError

    async def get_balance(self) -> float:
        raise NotImplementedError

    async def get_fills(self, market_id: Optional[str] = None) -> list[Fill]:
        raise NotImplementedError


# ─── Auth / Signing stubs ─────────────────────────────────────────────────────

class PolymarketAuthProvider:
    """
    TODO: Load private key from env, derive API key, sign order hashes.
    """

    def __init__(self, private_key: str, wallet_address: str) -> None:
        raise NotImplementedError("PolymarketAuthProvider not implemented")


class OrderSigner:
    """
    TODO: Sign EIP-712 typed data for CLOB order placement.
    """

    def sign_order(self, order_payload: dict) -> str:
        raise NotImplementedError


class LiveExecutionGateway:
    """
    TODO: Wrap httpx client with auth, retry logic, and rate limiting.
    """

    def __init__(self, auth: PolymarketAuthProvider) -> None:
        raise NotImplementedError
