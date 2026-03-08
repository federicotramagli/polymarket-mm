"""
InventoryEngine: tracks token positions and cost basis per market.

Prediction market specifics:
- Inventory is in outcome tokens (YES or NO), not USDC
- Each token eventually resolves to 1.0 (winner) or 0.0 (loser)
- After settlement, all inventory for the resolved market is cleared
- New market has independent inventory state from scratch
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import structlog

from mm.core.interfaces import IInventoryEngine
from mm.core.models import Fill, Outcome, Side

log = structlog.get_logger(__name__)


@dataclass
class TokenPosition:
    token_id: str
    market_id: str
    outcome: Outcome
    size: float = 0.0       # signed: + = long (holding tokens)
    avg_cost: float = 0.0   # USDC paid per token (weighted average)
    realized_pnl: float = 0.0

    def update_fill(self, side: Side, fill_size: float, fill_price: float) -> float:
        """Update position from fill. Returns realized PnL for this fill (0 if adding)."""
        realized = 0.0
        if side == Side.BUY:
            # Adding to long
            total_cost = self.avg_cost * self.size + fill_price * fill_size
            self.size += fill_size
            self.avg_cost = total_cost / self.size if self.size > 0 else fill_price
        else:
            # Selling / reducing long
            if fill_size > self.size:
                # Can't sell more than we hold (shouldn't happen in paper mode)
                fill_size = self.size

            realized = (fill_price - self.avg_cost) * fill_size
            self.realized_pnl += realized
            self.size -= fill_size
            if self.size <= 0:
                self.size = 0.0
                self.avg_cost = 0.0

        return realized

    def mark_to_market(self, mark_price: float) -> float:
        """Unrealized PnL at given mark price."""
        return (mark_price - self.avg_cost) * self.size


class InventoryEngine(IInventoryEngine):
    """
    Tracks positions for all outcome tokens across all active markets.
    """

    def __init__(self) -> None:
        # token_id → TokenPosition
        self._positions: dict[str, TokenPosition] = {}

    # ── IInventoryEngine ──────────────────────────────────────────────────────

    def record_fill(self, fill: Fill) -> None:
        pos = self._get_or_create(fill.token_id, fill.market_id, fill.outcome)
        realized = pos.update_fill(fill.side, fill.size, fill.price)
        log.info(
            "inventory.fill",
            token=fill.token_id[:12],
            side=fill.side.value,
            size=fill.size,
            price=fill.price,
            new_pos=round(pos.size, 4),
            realized=round(realized, 4),
        )

    def get_inventory(self, token_id: str) -> float:
        pos = self._positions.get(token_id)
        return pos.size if pos else 0.0

    def get_avg_cost(self, token_id: str) -> float:
        pos = self._positions.get(token_id)
        return pos.avg_cost if pos else 0.0

    def get_realized_pnl(self, token_id: str) -> float:
        pos = self._positions.get(token_id)
        return pos.realized_pnl if pos else 0.0

    def get_unrealized_pnl(self, token_id: str, mark_price: float) -> float:
        pos = self._positions.get(token_id)
        return pos.mark_to_market(mark_price) if pos else 0.0

    def reset_market(self, market_id: str) -> None:
        """Remove all positions for a settled market."""
        to_remove = [tid for tid, p in self._positions.items() if p.market_id == market_id]
        for tid in to_remove:
            del self._positions[tid]
        if to_remove:
            log.info("inventory.reset_market", market_id=market_id[:12], tokens_cleared=len(to_remove))

    def all_positions(self) -> list[TokenPosition]:
        return list(self._positions.values())

    def snapshot(self) -> dict[str, dict]:
        return {
            tid: {
                "market_id": p.market_id,
                "outcome": p.outcome.value,
                "size": p.size,
                "avg_cost": p.avg_cost,
                "realized_pnl": p.realized_pnl,
            }
            for tid, p in self._positions.items()
        }

    # ── Internal ──────────────────────────────────────────────────────────────

    def _get_or_create(self, token_id: str, market_id: str, outcome: Outcome) -> TokenPosition:
        if token_id not in self._positions:
            self._positions[token_id] = TokenPosition(
                token_id=token_id,
                market_id=market_id,
                outcome=outcome,
            )
        return self._positions[token_id]
