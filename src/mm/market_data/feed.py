"""
Polymarket WebSocket market data feed.
Subscribes to token order books and dispatches BookUpdateEvent.
Handles reconnection automatically.
"""

from __future__ import annotations

import asyncio
import json
from typing import Callable, Optional

import structlog
import websockets
import websockets.exceptions

from mm.core.events import BookUpdateEvent, EventBus
from mm.market_data.book import BookStore

log = structlog.get_logger(__name__)

_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
_RECONNECT_DELAY = 5.0


class MarketDataFeed:
    """
    Subscribes to one or more token IDs on the Polymarket CLOB WS.
    Parses messages via BookStore and publishes BookUpdateEvent on the bus.
    Auto-reconnects on disconnection.
    """

    def __init__(
        self,
        book_store: BookStore,
        bus: EventBus,
        ws_url: str = _WS_URL,
    ) -> None:
        self._book_store = book_store
        self._bus = bus
        self._ws_url = ws_url
        self._subscribed_tokens: set[str] = set()
        self._running = False
        self._task: Optional[asyncio.Task] = None

    def subscribe(self, token_ids: list[str]) -> None:
        """Add tokens to subscription set. Will re-subscribe on next connect."""
        self._subscribed_tokens.update(token_ids)

    def unsubscribe(self, token_ids: list[str]) -> None:
        self._subscribed_tokens.difference_update(token_ids)

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="market_data_feed")
        log.info("market_data_feed.started")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        log.info("market_data_feed.stopped")

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await self._connect_and_consume()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("market_data_feed.reconnecting", error=str(exc))
                await asyncio.sleep(_RECONNECT_DELAY)

    async def _connect_and_consume(self) -> None:
        tokens = list(self._subscribed_tokens)
        if not tokens:
            await asyncio.sleep(1.0)
            return

        log.info("market_data_feed.connecting", tokens_count=len(tokens))
        async with websockets.connect(
            self._ws_url,
            ping_interval=10,
            ping_timeout=30,
            open_timeout=20,
        ) as ws:
            sub_msg = {"assets_ids": tokens, "type": "Market"}
            await ws.send(json.dumps(sub_msg))
            log.info("market_data_feed.subscribed", count=len(tokens))

            while self._running:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                except asyncio.TimeoutError:
                    # Send a keepalive ping
                    await ws.ping()
                    continue

                try:
                    messages = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                # WS sends either a single dict or a list
                if isinstance(messages, dict):
                    messages = [messages]

                for msg in messages:
                    updates = self._book_store.process_ws_message(msg)
                    for token_id, book in updates:
                        await self._bus.publish(BookUpdateEvent(token_id=token_id, book=book))

    @property
    def subscribed_tokens(self) -> set[str]:
        return set(self._subscribed_tokens)
