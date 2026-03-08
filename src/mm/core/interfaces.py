"""
Abstract interfaces (protocols) for all major components.
Concrete implementations live in their respective modules.
The strategy layer depends only on these interfaces — never on concrete classes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from mm.core.models import (
    Fill,
    MarketInfo,
    Order,
    OrderBook,
    OrderStatus,
    QuoteDecision,
    SettlementEvent,
)


class IBroker(ABC):
    """Venue gateway — submit/cancel orders, query state."""

    @abstractmethod
    async def place_order(self, order: Order) -> Order:
        """Submit an order. Returns the order with updated status/id."""

    @abstractmethod
    async def cancel_order(self, order_id: str) -> bool:
        """Cancel an order. Returns True if successfully cancelled."""

    @abstractmethod
    async def cancel_all_for_token(self, token_id: str) -> int:
        """Cancel all open orders for a token. Returns count cancelled."""

    @abstractmethod
    async def cancel_all_for_market(self, market_id: str) -> int:
        """Cancel all open orders for a market. Returns count cancelled."""

    @abstractmethod
    async def get_order(self, order_id: str) -> Optional[Order]:
        """Fetch current order state."""

    @abstractmethod
    async def get_open_orders(self, market_id: Optional[str] = None) -> list[Order]:
        """All currently open orders, optionally filtered by market."""

    @abstractmethod
    async def get_balance(self) -> float:
        """Available USDC balance."""

    @abstractmethod
    async def get_fills(self, market_id: Optional[str] = None) -> list[Fill]:
        """Recent fills, optionally filtered."""


class IQuoteEngine(ABC):
    """Pricing kernel — computes bid/ask quotes from market state."""

    @abstractmethod
    def compute_quote(
        self,
        market: MarketInfo,
        book: OrderBook,
        inventory: float,          # signed inventory in tokens (+ = long)
        tau: float,                # time-to-resolution as fraction of year
        sigma_b: Optional[float],  # belief vol; None = use default
    ) -> QuoteDecision:
        """Compute a full quote decision for one outcome token."""


class IRiskEngine(ABC):
    """Guardrail layer — approve or block quote decisions."""

    @abstractmethod
    def check_quote(
        self,
        decision: QuoteDecision,
        market: MarketInfo,
        inventory: float,
        open_order_count: int,
        usdc_balance: float,
    ) -> QuoteDecision:
        """
        Validate and possibly modify a quote decision.
        May lower sizes, widen spreads, or set risk_state=HALT/KILL.
        """

    @abstractmethod
    def is_kill_switch_active(self) -> bool:
        """Global emergency stop."""


class IInventoryEngine(ABC):
    """Track token positions and cost basis per market."""

    @abstractmethod
    def record_fill(self, fill: Fill) -> None:
        """Update inventory from a fill."""

    @abstractmethod
    def get_inventory(self, token_id: str) -> float:
        """Signed position in tokens."""

    @abstractmethod
    def get_avg_cost(self, token_id: str) -> float:
        """Average USDC cost per token."""

    @abstractmethod
    def reset_market(self, market_id: str) -> None:
        """Clear inventory for a settled market (after redeem)."""


class ISettlementEngine(ABC):
    """Handle market resolution and token redemption."""

    @abstractmethod
    async def settle_market(
        self,
        market: MarketInfo,
        inventory_engine: IInventoryEngine,
    ) -> SettlementEvent:
        """
        Resolve a market: compute winnings, call broker redeem, return event.
        """


class IStore(ABC):
    """Persistence layer interface."""

    @abstractmethod
    async def save_fill(self, fill: Fill) -> None: ...

    @abstractmethod
    async def save_order(self, order: Order) -> None: ...

    @abstractmethod
    async def save_portfolio_snapshot(self, snapshot: dict) -> None: ...

    @abstractmethod
    async def save_risk_event(self, event: dict) -> None: ...

    @abstractmethod
    async def save_market_event(self, event: dict) -> None: ...
