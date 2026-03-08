"""
Internal event bus types.
All cross-module communication passes through typed events.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from mm.core.models import (
    Fill,
    MarketInfo,
    Order,
    OrderBook,
    QuoteDecision,
    RiskState,
    SettlementEvent,
)


@dataclass
class BookUpdateEvent:
    token_id: str
    book: OrderBook
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class MarketDiscoveredEvent:
    market: MarketInfo
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class MarketExpiryEvent:
    market_id: str
    condition_id: str
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class MarketResolvedEvent:
    market: MarketInfo
    settlement: SettlementEvent
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class RolloverEvent:
    old_market_id: str
    new_market: MarketInfo
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class QuoteDecisionEvent:
    decision: QuoteDecision
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class OrderSubmittedEvent:
    order: Order
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class FillEvent:
    fill: Fill
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class OrderCancelledEvent:
    order_id: str
    market_id: str
    reason: str = ""
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class RiskBreachEvent:
    market_id: str
    state: RiskState
    reason: str
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class PortfolioSnapshotEvent:
    usdc_balance: float
    realized_pnl: float
    unrealized_pnl: float
    total_equity: float
    ts: float = field(default_factory=lambda: time.time())


# Simple typed event bus ──────────────────────────────────────────────────────

from typing import Callable, TypeVar
import asyncio

T = TypeVar("T")


class EventBus:
    """
    Minimal async publish/subscribe bus.
    Handlers are async coroutines. Fire-and-forget via asyncio.create_task.
    """

    def __init__(self) -> None:
        self._handlers: dict[type, list[Callable]] = {}

    def subscribe(self, event_type: type, handler: Callable) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    async def publish(self, event: Any) -> None:
        for handler in self._handlers.get(type(event), []):
            try:
                asyncio.create_task(handler(event))
            except Exception as exc:
                # Never let a bad handler crash the bus
                import structlog
                log = structlog.get_logger()
                log.error("event_bus.handler_error", event=type(event).__name__, error=str(exc))
