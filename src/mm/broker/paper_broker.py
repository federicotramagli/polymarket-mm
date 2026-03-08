"""
PaperBroker — full simulation of the Polymarket CLOB in paper trading mode.

Simulates:
  - Limit order placement and cancellation
  - Order book crossing for fills (passive fill simulation)
  - Partial fills
  - USDC balance management (collateral for buys)
  - Inventory tracking via InventoryEngine
  - Market resolution and token redemption (winning leg = 1.0 USDC)
  - Capital release after settlement

NOT simulated:
  - Network latency (intentional: separate from execution logic)
  - Gas fees (no gas on Polymarket CLOB)
  - Real slippage (we fill at posted price — conservative)
"""

from __future__ import annotations

import time
import uuid
from typing import Optional

import structlog

from mm.core.events import EventBus, FillEvent, OrderCancelledEvent, OrderSubmittedEvent
from mm.core.interfaces import IBroker
from mm.core.models import (
    Fill,
    MarketInfo,
    Order,
    OrderBook,
    OrderStatus,
    Outcome,
    Side,
)
from mm.inventory_engine.inventory import InventoryEngine
from mm.market_data.book import BookStore

log = structlog.get_logger(__name__)

_MAKER_FEE = 0.0   # Polymarket maker fee (currently 0%)
_TAKER_FEE = 0.0   # Polymarket taker fee (currently 0%)


class PaperBroker(IBroker):
    """
    Paper trading broker.  Plugs in exactly where LivePolymarketBroker will go.
    """

    def __init__(
        self,
        starting_balance: float,
        book_store: BookStore,
        inventory_engine: InventoryEngine,
        bus: EventBus,
    ) -> None:
        self._balance = starting_balance
        self._reserved: float = 0.0    # USDC locked in open buy orders
        self._book_store = book_store
        self._inventory = inventory_engine
        self._bus = bus

        # order_id → Order
        self._orders: dict[str, Order] = {}
        # fill history
        self._fills: list[Fill] = []

    # ── IBroker ───────────────────────────────────────────────────────────────

    async def place_order(self, order: Order) -> Order:
        if order.order_id in self._orders:
            return order

        # Reserve collateral for buy orders
        if order.side == Side.BUY:
            cost = order.price * order.size
            if cost > self._available_balance():
                order.status = OrderStatus.REJECTED
                log.warning(
                    "paper.order_rejected",
                    reason="insufficient_balance",
                    cost=cost,
                    available=self._available_balance(),
                )
                return order
            self._reserved += cost

        order.status = OrderStatus.OPEN
        order.created_at = time.time()
        order.updated_at = time.time()
        self._orders[order.order_id] = order

        await self._bus.publish(OrderSubmittedEvent(order=order))
        log.info(
            "paper.order_placed",
            order_id=order.order_id[:8],
            side=order.side.value,
            price=order.price,
            size=order.size,
            token=order.token_id[:12],
        )

        # Attempt immediate fill against current book
        await self._try_fill(order)
        return order

    async def cancel_order(self, order_id: str) -> bool:
        order = self._orders.get(order_id)
        if not order or not order.is_active:
            return False

        self._release_collateral(order)
        order.status = OrderStatus.CANCELLED
        order.updated_at = time.time()
        await self._bus.publish(OrderCancelledEvent(order_id=order_id, market_id=order.market_id))
        log.info("paper.order_cancelled", order_id=order_id[:8])
        return True

    async def cancel_all_for_token(self, token_id: str) -> int:
        ids = [oid for oid, o in self._orders.items() if o.token_id == token_id and o.is_active]
        for oid in ids:
            await self.cancel_order(oid)
        return len(ids)

    async def cancel_all_for_market(self, market_id: str) -> int:
        ids = [oid for oid, o in self._orders.items() if o.market_id == market_id and o.is_active]
        for oid in ids:
            await self.cancel_order(oid)
        return len(ids)

    async def get_order(self, order_id: str) -> Optional[Order]:
        return self._orders.get(order_id)

    async def get_open_orders(self, market_id: Optional[str] = None) -> list[Order]:
        orders = [o for o in self._orders.values() if o.is_active]
        if market_id:
            orders = [o for o in orders if o.market_id == market_id]
        return orders

    async def get_balance(self) -> float:
        return self._available_balance()

    async def get_fills(self, market_id: Optional[str] = None) -> list[Fill]:
        if market_id:
            return [f for f in self._fills if f.market_id == market_id]
        return list(self._fills)

    # ── Paper-specific: process book update ───────────────────────────────────

    async def on_book_update(self, token_id: str, book: OrderBook) -> None:
        """
        Called when the book changes for a token.
        Try to fill any resting orders that now cross.
        """
        open_for_token = [
            o for o in self._orders.values()
            if o.token_id == token_id and o.is_active
        ]
        for order in open_for_token:
            await self._try_fill(order)

    # ── Paper-specific: settlement ────────────────────────────────────────────

    async def settle_market(
        self,
        market: MarketInfo,
        winning_outcome: Outcome,
    ) -> float:
        """
        Simulate market resolution.
        - Winning tokens: redeemed at 1.0 USDC each
        - Losing tokens: expire worthless
        - Returns total USDC received from redemption
        """
        # Cancel all open orders for this market first
        cancelled = await self.cancel_all_for_market(market.condition_id)
        if cancelled:
            log.info("paper.settlement.cancelled_orders", count=cancelled, market=market.condition_id[:8])

        winning_token = market.token_for_outcome(winning_outcome)
        losing_token = market.token_for_outcome(
            Outcome.NO if winning_outcome == Outcome.YES else Outcome.YES
        )

        win_qty = self._inventory.get_inventory(winning_token.token_id)
        lose_qty = self._inventory.get_inventory(losing_token.token_id)

        usdc_received = win_qty * 1.0  # winning tokens pay 1.0 each

        if win_qty > 0:
            log.info(
                "paper.settlement.redeem",
                token=winning_token.token_id[:12],
                qty=round(win_qty, 4),
                usdc=round(usdc_received, 4),
            )
        if lose_qty > 0:
            log.info(
                "paper.settlement.expire",
                token=losing_token.token_id[:12],
                qty=round(lose_qty, 4),
            )

        # Credit winnings to balance
        self._balance += usdc_received

        # Clear inventory for this market
        self._inventory.reset_market(market.condition_id)

        return usdc_received

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _try_fill(self, order: Order) -> None:
        """Check if an order crosses the current book and generate fills."""
        book = self._book_store.get_book(order.token_id)
        if book is None:
            return

        if order.side == Side.BUY:
            # Fill if our bid >= best ask
            if book.best_ask is not None and order.price >= book.best_ask:
                fill_price = book.best_ask   # conservative: we pay the ask
                available = book.asks[0].size if book.asks else 0
                fill_size = min(order.remaining_size, available)
                if fill_size > 0:
                    await self._execute_fill(order, fill_price, fill_size)
        else:
            # Fill if our ask <= best bid
            if book.best_bid is not None and order.price <= book.best_bid:
                fill_price = book.best_bid   # conservative: we receive the bid
                available = book.bids[0].size if book.bids else 0
                fill_size = min(order.remaining_size, available)
                if fill_size > 0:
                    await self._execute_fill(order, fill_price, fill_size)

    async def _execute_fill(self, order: Order, price: float, size: float) -> None:
        fee = size * price * _MAKER_FEE

        fill = Fill(
            order_id=order.order_id,
            market_id=order.market_id,
            token_id=order.token_id,
            outcome=order.outcome,
            side=order.side,
            price=price,
            size=size,
            fee=fee,
        )

        # Update order state
        order.filled_size += size
        order.updated_at = time.time()
        if order.remaining_size <= 1e-6:
            order.status = OrderStatus.FILLED
        else:
            order.status = OrderStatus.PARTIALLY_FILLED

        # Update balance and inventory
        if order.side == Side.BUY:
            actual_cost = price * size + fee
            collateral_released = order.price * size  # release reserved
            self._reserved -= collateral_released
            # If fill price < order price, refund difference
            self._balance -= actual_cost
            # Update inventory
            self._inventory.record_fill(fill)
        else:
            # Sell: receive USDC
            self._balance += price * size - fee
            self._inventory.record_fill(fill)

        self._fills.append(fill)
        await self._bus.publish(FillEvent(fill=fill))

        log.info(
            "paper.fill",
            order_id=order.order_id[:8],
            side=order.side.value,
            price=price,
            size=size,
            token=order.token_id[:12],
            balance=round(self._balance, 2),
        )

    def _available_balance(self) -> float:
        return max(0.0, self._balance - self._reserved)

    def _release_collateral(self, order: Order) -> None:
        if order.side == Side.BUY:
            released = order.price * order.remaining_size
            self._reserved = max(0.0, self._reserved - released)

    @property
    def balance(self) -> float:
        return self._balance

    @property
    def reserved(self) -> float:
        return self._reserved
