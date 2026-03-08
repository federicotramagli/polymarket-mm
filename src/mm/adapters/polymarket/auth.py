"""
PolymarketAuthProvider — stub for live authentication.

TODO (Phase 4):
  - Load PK from env
  - Derive L2 API key from PK via eth_account
  - Implement EIP-712 order signing for CLOB
  - Generate HMAC auth headers for REST endpoints
"""

from __future__ import annotations

import os
from typing import Optional


class PolymarketAuthProvider:
    """
    Handles authentication for the Polymarket CLOB.
    In paper mode this is never instantiated.
    """

    def __init__(self) -> None:
        self._private_key: Optional[str] = os.getenv("POLYMARKET_PRIVATE_KEY")
        self._api_key: Optional[str] = os.getenv("POLYMARKET_API_KEY")
        self._api_secret: Optional[str] = os.getenv("POLYMARKET_API_SECRET")
        self._api_passphrase: Optional[str] = os.getenv("POLYMARKET_API_PASSPHRASE")
        self._wallet: Optional[str] = os.getenv("POLYMARKET_WALLET_ADDRESS")

        if not self._private_key:
            raise RuntimeError(
                "POLYMARKET_PRIVATE_KEY not set. "
                "Only required in live/staging mode."
            )

    def get_auth_headers(self, method: str, path: str, body: str = "") -> dict[str, str]:
        """
        TODO: Generate HMAC-SHA256 auth headers for CLOB REST API.
        """
        raise NotImplementedError("Auth headers not yet implemented")

    def sign_order(self, order_hash: bytes) -> str:
        """
        TODO: Sign EIP-712 typed data using eth_account.
        """
        raise NotImplementedError("Order signing not yet implemented")

    @property
    def wallet_address(self) -> str:
        return self._wallet or ""
