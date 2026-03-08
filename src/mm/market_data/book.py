"""
In-memory order book store.
Receives raw WebSocket updates and maintains sorted bid/ask levels.
"""

from __future__ import annotations

import time
from collections import defaultdict
from typing import Optional

import structlog

from mm.core.models import OrderBook, PriceLevel

log = structlog.get_logger(__name__)


class BookStore:
    """
    Thread-safe (asyncio-safe) store for all order books.
    Keyed by token_id.
    """

    def __init__(self) -> None:
        self._books: dict[str, OrderBook] = {}

    def get_book(self, token_id: str) -> Optional[OrderBook]:
        return self._books.get(token_id)

    def get_or_create(self, token_id: str) -> OrderBook:
        if token_id not in self._books:
            self._books[token_id] = OrderBook(token_id=token_id)
        return self._books[token_id]

    def apply_snapshot(self, token_id: str, bids: dict[float, float], asks: dict[float, float]) -> OrderBook:
        """Replace the entire book from a snapshot message."""
        book = self.get_or_create(token_id)
        book.bids = sorted(
            [PriceLevel(price=p, size=s) for p, s in bids.items() if s > 0],
            key=lambda pl: -pl.price,
        )
        book.asks = sorted(
            [PriceLevel(price=p, size=s) for p, s in asks.items() if s > 0],
            key=lambda pl: pl.price,
        )
        book.last_update_ts = time.time()
        return book

    def apply_delta(
        self,
        token_id: str,
        side: str,          # "bid" or "ask"
        price: float,
        size: float,        # 0 = remove level
    ) -> OrderBook:
        """Apply a single level update (delta from WS)."""
        book = self.get_or_create(token_id)

        if side == "bid":
            levels = book.bids
            reverse = True
        else:
            levels = book.asks
            reverse = False

        # Find existing level
        idx = next((i for i, pl in enumerate(levels) if pl.price == price), None)

        if size == 0.0:
            if idx is not None:
                levels.pop(idx)
        else:
            if idx is not None:
                levels[idx].size = size
            else:
                levels.append(PriceLevel(price=price, size=size))
            levels.sort(key=lambda pl: -pl.price if reverse else pl.price)

        book.last_update_ts = time.time()
        return book

    def process_ws_message(self, msg: dict) -> list[tuple[str, OrderBook]]:
        """
        Parse a raw Polymarket CLOB WS message and update book(s).
        Returns list of (token_id, updated_book).

        Polymarket WS format (type="Market"):
          Snapshot: {"asset_id": "...", "bids": [...], "asks": [...], ...}
          Delta:    {"price_changes": [{"asset_id": "...", "side": "BUY"/"SELL",
                                        "price": "0.51", "size": "100", ...}, ...]}

        Legacy event_type format also supported for compatibility.
        """
        updated: list[tuple[str, OrderBook]] = []

        # ── Snapshot: top-level asset_id + bids/asks ──────────────────────────
        if "asset_id" in msg and ("bids" in msg or "asks" in msg):
            token_id = msg["asset_id"]
            raw_bids = {float(b["price"]): float(b["size"]) for b in msg.get("bids", [])}
            raw_asks = {float(a["price"]): float(a["size"]) for a in msg.get("asks", [])}
            book = self.apply_snapshot(token_id, raw_bids, raw_asks)
            updated.append((token_id, book))
            return updated

        # ── Delta: price_changes list ─────────────────────────────────────────
        if "price_changes" in msg:
            for change in msg["price_changes"]:
                token_id = change.get("asset_id", "")
                raw_side = change.get("side", "").upper()   # "BUY" or "SELL"
                side = "bid" if raw_side == "BUY" else "ask"
                price = float(change.get("price", 0))
                size = float(change.get("size", 0))
                if token_id and side:
                    book = self.apply_delta(token_id, side, price, size)
                    updated.append((token_id, book))
            return updated

        # ── Legacy event_type format ──────────────────────────────────────────
        event_type = msg.get("event_type", "")

        if event_type == "book":
            token_id = msg.get("asset_id", "")
            if not token_id:
                return []
            raw_bids = {float(b["price"]): float(b["size"]) for b in msg.get("bids", [])}
            raw_asks = {float(a["price"]): float(a["size"]) for a in msg.get("asks", [])}
            book = self.apply_snapshot(token_id, raw_bids, raw_asks)
            updated.append((token_id, book))

        elif event_type == "price_change":
            for change in msg.get("changes", []):
                token_id = change.get("asset_id", "")
                side = change.get("side", "").lower()
                price = float(change.get("price", 0))
                size = float(change.get("size", 0))
                if token_id and side:
                    book = self.apply_delta(token_id, side, price, size)
                    updated.append((token_id, book))

        return updated

    def all_books(self) -> dict[str, OrderBook]:
        return dict(self._books)
