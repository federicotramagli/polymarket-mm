"""
ExecutionEngine: translates QuoteDecisions into actual Orders,
manages quote lifecycle (cancel/replace), and enforces quote age.

Responsibilities:
  - Keep at most 1 bid + 1 ask open per token
  - Cancel stale quotes (older than max_quote_age_ms)
  - Cancel and replace when price/size changes significantly
  - Do NOT place quotes with risk_state=HALT or KILL
"""

from __future__ import annotations

import time
import uuid
from typing import Optional

import structlog

from mm.core.events import EventBus, OrderSubmittedEvent
from mm.core.interfaces import IBroker
from mm.core.models import (
    Order,
    OrderStatus,
    Outcome,
    QuoteDecision,
    RiskState,
    Side,
)

log = structlog.get_logger(__name__)

_PRICE_CHANGE_THRESHOLD = 0.003   # cancel/replace if price moved > 0.3 cents
_SIZE_CHANGE_THRESHOLD = 0.15     # cancel/replace if size changed > 15%


class ExecutionEngine:
    """
    Stateful quote manager.  One instance per token is the easiest design,
    but here we manage all tokens in a single instance using a dict.
    """

    def __init__(
        self,
        broker: IBroker,
        max_quote_age_ms: float = 30_000,
        bus: Optional[EventBus] = None,
    ) -> None:
        self._broker = broker
        self._max_age_ms = max_quote_age_ms
        self._bus = bus

        # token_id → {Side → order_id}
        self._active_quotes: dict[str, dict[Side, str]] = {}

    async def execute_quote(self, decision: QuoteDecision) -> None:
        """
        Main entry point. Given a QuoteDecision, update the open quotes
        for this token accordingly.
        """
        if decision.risk_state in (RiskState.HALT, RiskState.KILL):
            # Cancel everything for this token and return
            await self._cancel_all_for_token(decision.token_id)
            return

        await self._update_side(decision, Side.BUY)
        await self._update_side(decision, Side.SELL)

    async def cancel_stale_quotes(self) -> int:
        """Cancel all quotes older than max_quote_age_ms. Returns count cancelled."""
        now_ms = time.time() * 1000
        cancelled = 0
        all_open = await self._broker.get_open_orders()

        for order in all_open:
            age_ms = now_ms - order.created_at * 1000
            if age_ms > self._max_age_ms:
                if await self._broker.cancel_order(order.order_id):
                    self._remove_from_active(order.token_id, order.side)
                    cancelled += 1

        if cancelled:
            log.info("executor.stale_quotes_cancelled", count=cancelled)
        return cancelled

    async def cancel_all_for_market(self, market_id: str) -> None:
        await self._broker.cancel_all_for_market(market_id)
        # Clear tracking for tokens in this market
        # We don't have a direct market→token map here, so rely on broker to do the cancellation
        # and clear our local state on next iteration
        self._active_quotes = {
            tid: sides
            for tid, sides in self._active_quotes.items()
            # We can't filter by market here without additional state — acceptable
        }

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _update_side(self, decision: QuoteDecision, side: Side) -> None:
        if side == Side.BUY:
            new_price = decision.bid_price
            new_size = decision.bid_size
        else:
            new_price = decision.ask_price
            new_size = decision.ask_size

        if new_size < 0.5:
            # Size effectively 0 — just cancel existing
            await self._cancel_side(decision.token_id, side)
            return

        existing_id = self._active_quotes.get(decision.token_id, {}).get(side)
        if existing_id:
            existing = await self._broker.get_order(existing_id)
            if existing and existing.is_active:
                if not self._needs_replace(existing, new_price, new_size):
                    return  # existing quote is still valid
                await self._broker.cancel_order(existing_id)
                self._remove_from_active(decision.token_id, side)

        # Place new order
        order = Order(
            order_id=str(uuid.uuid4()),
            market_id=decision.market_id,
            token_id=decision.token_id,
            outcome=decision.outcome,
            side=side,
            price=new_price,
            size=new_size,
            neg_risk=False,  # set by strategy if needed
        )
        placed = await self._broker.place_order(order)
        if placed.status not in (OrderStatus.REJECTED,):
            self._active_quotes.setdefault(decision.token_id, {})[side] = placed.order_id
            if self._bus:
                await self._bus.publish(OrderSubmittedEvent(order=placed))

    async def _cancel_side(self, token_id: str, side: Side) -> None:
        existing_id = self._active_quotes.get(token_id, {}).get(side)
        if existing_id:
            await self._broker.cancel_order(existing_id)
            self._remove_from_active(token_id, side)

    async def _cancel_all_for_token(self, token_id: str) -> None:
        await self._broker.cancel_all_for_token(token_id)
        self._active_quotes.pop(token_id, None)

    def _remove_from_active(self, token_id: str, side: Side) -> None:
        sides = self._active_quotes.get(token_id, {})
        sides.pop(side, None)
        if not sides:
            self._active_quotes.pop(token_id, None)

    @staticmethod
    def _needs_replace(existing: Order, new_price: float, new_size: float) -> bool:
        price_moved = abs(existing.price - new_price) > _PRICE_CHANGE_THRESHOLD
        size_moved = (
            abs(existing.remaining_size - new_size) / max(existing.remaining_size, 1e-9)
            > _SIZE_CHANGE_THRESHOLD
        )
        return price_moved or size_moved
