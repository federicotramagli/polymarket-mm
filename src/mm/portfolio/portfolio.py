"""
Portfolio: aggregates PnL, balance, and mark-to-market across all positions.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import structlog

from mm.core.models import PortfolioSnapshot
from mm.inventory_engine.inventory import InventoryEngine
from mm.market_data.book import BookStore

log = structlog.get_logger(__name__)


class Portfolio:
    """
    Computes the current portfolio state from inventory + balance + book prices.
    """

    def __init__(
        self,
        inventory: InventoryEngine,
        book_store: BookStore,
        starting_balance: float,
    ) -> None:
        self._inventory = inventory
        self._book_store = book_store
        self._starting_balance = starting_balance
        self._last_snapshot: Optional[PortfolioSnapshot] = None

    def snapshot(self, usdc_balance: float, open_orders_count: int) -> PortfolioSnapshot:
        """
        Compute current portfolio snapshot.
        Mark-to-market: each token marked at book mid price.
        """
        total_inv_value = 0.0
        realized_pnl = 0.0

        for pos in self._inventory.all_positions():
            book = self._book_store.get_book(pos.token_id)
            mark = book.mid_price if book and book.mid_price else pos.avg_cost

            inv_value = pos.size * mark
            total_inv_value += inv_value
            realized_pnl += pos.realized_pnl

        unrealized_pnl = total_inv_value - sum(
            pos.size * pos.avg_cost
            for pos in self._inventory.all_positions()
        )

        total_equity = usdc_balance + total_inv_value

        snap = PortfolioSnapshot(
            ts=time.time(),
            usdc_balance=round(usdc_balance, 4),
            total_inventory_value=round(total_inv_value, 4),
            realized_pnl=round(realized_pnl, 4),
            unrealized_pnl=round(unrealized_pnl, 4),
            total_equity=round(total_equity, 4),
            open_orders_count=open_orders_count,
        )
        self._last_snapshot = snap
        return snap

    def log_snapshot(self, usdc_balance: float, open_orders_count: int) -> PortfolioSnapshot:
        snap = self.snapshot(usdc_balance, open_orders_count)
        log.info(
            "portfolio.snapshot",
            balance=snap.usdc_balance,
            inventory_value=snap.total_inventory_value,
            realized_pnl=snap.realized_pnl,
            unrealized_pnl=snap.unrealized_pnl,
            total_equity=snap.total_equity,
            pnl_vs_start=round(snap.total_equity - self._starting_balance, 4),
            open_orders=snap.open_orders_count,
        )
        return snap

    @property
    def last_snapshot(self) -> Optional[PortfolioSnapshot]:
        return self._last_snapshot
