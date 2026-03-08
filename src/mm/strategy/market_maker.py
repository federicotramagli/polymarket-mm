"""
MarketMakerStrategy: the main strategy loop.

For each active market and each outcome token:
  1. Read current book from BookStore
  2. Compute tau (time-to-resolution)
  3. Call BspQuoteEngine.compute_quote()
  4. Pass through RiskEngine.check_quote()
  5. Pass to ExecutionEngine.execute_quote()
  6. Periodically: take portfolio snapshot, check settlements

This is the ONLY place where all engines are wired together.
The strategy knows nothing about networking or persistence directly.
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

import structlog

from mm.core.events import (
    BookUpdateEvent,
    EventBus,
    FillEvent,
    MarketExpiryEvent,
    MarketResolvedEvent,
    OrderSubmittedEvent,
    RolloverEvent,
)
from mm.core.interfaces import IBroker, IQuoteEngine, IRiskEngine
from mm.core.models import MarketInfo, MarketStatus, Outcome
from mm.execution_engine.executor import ExecutionEngine
from mm.inventory_engine.inventory import InventoryEngine
from mm.market_data.book import BookStore
from mm.market_registry.registry import MarketRegistry
from mm.portfolio.portfolio import Portfolio
from mm.settlement.settlement import MockResolutionOracle, SettlementEngine
from mm.storage.sqlite_store import SQLiteStore

log = structlog.get_logger(__name__)

_YEAR_SECONDS = 365.25 * 24 * 3600


class MarketMakerStrategy:
    """
    Central strategy controller.
    Reacts to book updates and runs a periodic refresh loop.
    """

    def __init__(
        self,
        registry: MarketRegistry,
        book_store: BookStore,
        quote_engine: IQuoteEngine,
        risk_engine: IRiskEngine,
        inventory: InventoryEngine,
        executor: ExecutionEngine,
        broker: IBroker,
        portfolio: Portfolio,
        settlement_engine: SettlementEngine,
        resolution_oracle: MockResolutionOracle,
        store: SQLiteStore,
        bus: EventBus,
        quote_refresh_ms: float = 2000.0,
        portfolio_snapshot_interval_sec: float = 30.0,
        settlement_check_interval_sec: float = 15.0,
    ) -> None:
        self._registry = registry
        self._book_store = book_store
        self._quote_engine = quote_engine
        self._risk_engine = risk_engine
        self._inventory = inventory
        self._executor = executor
        self._broker = broker
        self._portfolio = portfolio
        self._settlement_engine = settlement_engine
        self._oracle = resolution_oracle
        self._store = store
        self._bus = bus

        self._refresh_ms = quote_refresh_ms
        self._snapshot_interval = portfolio_snapshot_interval_sec
        self._settle_interval = settlement_check_interval_sec

        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._last_snapshot_ts = 0.0
        self._last_settle_ts = 0.0

    async def start(self) -> None:
        self._running = True

        # Subscribe to events
        self._bus.subscribe(BookUpdateEvent, self._on_book_update)
        self._bus.subscribe(FillEvent, self._on_fill)
        self._bus.subscribe(OrderSubmittedEvent, self._on_order_submitted)
        self._bus.subscribe(MarketExpiryEvent, self._on_market_expiry)
        self._bus.subscribe(RolloverEvent, self._on_rollover)

        # Periodic tasks
        self._tasks.append(asyncio.create_task(self._quote_loop(), name="quote_loop"))
        self._tasks.append(asyncio.create_task(self._settlement_loop(), name="settlement_loop"))
        log.info("strategy.started")

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        log.info("strategy.stopped")

    # ── Quote loop ────────────────────────────────────────────────────────────

    async def _quote_loop(self) -> None:
        """Periodic re-quote for all active markets."""
        while self._running:
            try:
                await self._requote_all()
                await self._maybe_snapshot()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.error("strategy.quote_loop_error", error=str(exc))
            await asyncio.sleep(self._refresh_ms / 1000.0)

    async def _requote_all(self) -> None:
        for market in self._registry.all_active():
            await self._quote_market(market)

    async def _quote_market(self, market: MarketInfo) -> None:
        """Compute and submit quotes for both outcome tokens of a market."""
        # Only quote YES token (NO is symmetric — 1 - YES price)
        # Can extend to both independently if desired
        for token_info in [market.token_yes, market.token_no]:
            # get_or_create: if no WS snapshot yet, use empty book (mid=0.5, sigma_b_default)
            # This is correct for 5m markets that start near 50/50 with no CLOB liquidity
            book = self._book_store.get_or_create(token_info.token_id)

            inventory = self._inventory.get_inventory(token_info.token_id)
            tau = max(market.seconds_to_expiry / _YEAR_SECONDS, 1e-4)

            try:
                decision = self._quote_engine.compute_quote(
                    market=market,
                    book=book,
                    inventory=inventory,
                    tau=tau,
                    sigma_b=None,  # let engine calibrate from book
                )
            except Exception as exc:
                log.error("strategy.quote_error", token=token_info.token_id[:12], error=str(exc))
                self._risk_engine.record_error(market.condition_id)
                continue

            # Risk check
            open_count = len(await self._broker.get_open_orders())
            balance = await self._broker.get_balance()

            decision = self._risk_engine.check_quote(
                decision=decision,
                market=market,
                inventory=inventory,
                open_order_count=open_count,
                usdc_balance=balance,
            )

            # Execute (cancel/replace as needed)
            await self._executor.execute_quote(decision)

    # ── Book update handler ───────────────────────────────────────────────────

    async def _on_book_update(self, event: BookUpdateEvent) -> None:
        """React to a book update: re-quote the affected token immediately."""
        # Find market for this token
        market = self._registry.get_by_token(event.token_id)
        if not market or market.status != MarketStatus.ACTIVE:
            return

        # Also forward to paper broker for fill simulation
        if hasattr(self._broker, "on_book_update"):
            await self._broker.on_book_update(event.token_id, event.book)

        await self._quote_market(market)

    # ── Fill handler ──────────────────────────────────────────────────────────

    async def _on_fill(self, event: FillEvent) -> None:
        fill = event.fill
        log.info(
            "strategy.fill",
            side=fill.side.value,
            price=fill.price,
            size=fill.size,
            market=fill.market_id[:8],
        )
        await self._store.save_fill(fill)

    # ── Order submitted handler ───────────────────────────────────────────────

    async def _on_order_submitted(self, event: OrderSubmittedEvent) -> None:
        await self._store.save_order(event.order)

    # ── Expiry / rollover handlers ────────────────────────────────────────────

    async def _on_market_expiry(self, event: MarketExpiryEvent) -> None:
        log.info("strategy.market_expiry", market=event.market_id[:8])
        # Cancel all quotes for the expiring market
        await self._broker.cancel_all_for_market(event.market_id)

    async def _on_rollover(self, event: RolloverEvent) -> None:
        log.info(
            "strategy.rollover",
            old=event.old_market_id[:8],
            new=event.new_market.condition_id[:8],
        )

    # ── Settlement loop ───────────────────────────────────────────────────────

    async def _settlement_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self._settle_interval)
                await self._check_settlements()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.error("strategy.settlement_loop_error", error=str(exc))

    async def _check_settlements(self) -> None:
        """Check if any tracked markets have resolved."""
        for market in self._registry.all_markets():
            if market.status in (MarketStatus.RESOLVED,):
                continue  # already handled

            if market.status == MarketStatus.EXPIRED:
                resolved, winner = await self._oracle.check_resolution(market)
                if resolved and winner is not None:
                    await self._settlement_engine.settle(
                        market=market,
                        winning_outcome=winner,
                        broker=self._broker,
                        inventory=self._inventory,
                    )
                    self._registry.resolve(market.condition_id, winner, 1.0 if winner else 0.0)

    # ── Portfolio snapshot ────────────────────────────────────────────────────

    async def _maybe_snapshot(self) -> None:
        now = time.time()
        if now - self._last_snapshot_ts < self._snapshot_interval:
            return
        self._last_snapshot_ts = now

        balance = await self._broker.get_balance()
        open_count = len(await self._broker.get_open_orders())
        snap = self._portfolio.log_snapshot(balance, open_count)
        await self._store.save_portfolio_snapshot({
            "ts": snap.ts,
            "balance": snap.usdc_balance,
            "inventory_value": snap.total_inventory_value,
            "realized_pnl": snap.realized_pnl,
            "unrealized_pnl": snap.unrealized_pnl,
            "total_equity": snap.total_equity,
            "open_orders": snap.open_orders_count,
        })
