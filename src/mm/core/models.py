"""
Core domain models shared across the entire system.
These are pure data types — no business logic here.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Optional


# ─── Enumerations ─────────────────────────────────────────────────────────────

class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"


class MarketStatus(str, Enum):
    ACTIVE = "ACTIVE"
    NEAR_EXPIRY = "NEAR_EXPIRY"    # within stop_quoting_before_expiry_sec
    EXPIRED = "EXPIRED"
    RESOLVED = "RESOLVED"
    ROLLOVER = "ROLLOVER"          # transitioning to next market


class Outcome(str, Enum):
    YES = "YES"
    NO = "NO"


class TradingMode(str, Enum):
    PAPER = "paper"
    STAGING = "staging"
    PROD = "prod"


class RiskState(str, Enum):
    OK = "OK"
    WARN = "WARN"           # reduced size
    HALT = "HALT"           # stop quoting this market
    KILL = "KILL"           # global kill switch


# ─── Market ───────────────────────────────────────────────────────────────────

@dataclass
class TokenInfo:
    token_id: str
    outcome: Outcome
    market_id: str


@dataclass
class MarketInfo:
    """Live market descriptor from Polymarket."""
    condition_id: str          # Polymarket condition ID
    question_id: str
    market_slug: str
    question: str
    description: str
    token_yes: TokenInfo
    token_no: TokenInfo
    end_date_iso: str          # ISO8601 expiry string
    end_date_ts: float         # unix timestamp expiry
    neg_risk: bool
    status: MarketStatus = MarketStatus.ACTIVE
    resolved_outcome: Optional[Outcome] = None
    resolution_price: Optional[float] = None  # 1.0 for winner, 0.0 for loser

    @property
    def seconds_to_expiry(self) -> float:
        return self.end_date_ts - time.time()

    def token_for_outcome(self, outcome: Outcome) -> TokenInfo:
        return self.token_yes if outcome == Outcome.YES else self.token_no


# ─── Order Book ───────────────────────────────────────────────────────────────

@dataclass
class PriceLevel:
    price: float
    size: float


@dataclass
class OrderBook:
    token_id: str
    bids: list[PriceLevel] = field(default_factory=list)   # sorted descending
    asks: list[PriceLevel] = field(default_factory=list)   # sorted ascending
    last_update_ts: float = 0.0

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    @property
    def mid_price(self) -> Optional[float]:
        b, a = self.best_bid, self.best_ask
        if b is not None and a is not None:
            return (b + a) / 2.0
        return None

    @property
    def spread(self) -> Optional[float]:
        b, a = self.best_bid, self.best_ask
        if b is not None and a is not None:
            return a - b
        return None


# ─── Orders ───────────────────────────────────────────────────────────────────

@dataclass
class Order:
    order_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    market_id: str = ""
    token_id: str = ""
    outcome: Outcome = Outcome.YES
    side: Side = Side.BUY
    price: float = 0.0
    size: float = 0.0
    filled_size: float = 0.0
    status: OrderStatus = OrderStatus.PENDING
    created_at: float = field(default_factory=lambda: time.time())
    updated_at: float = field(default_factory=lambda: time.time())
    neg_risk: bool = False

    @property
    def remaining_size(self) -> float:
        return self.size - self.filled_size

    @property
    def is_active(self) -> bool:
        return self.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)


@dataclass
class Fill:
    fill_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    order_id: str = ""
    market_id: str = ""
    token_id: str = ""
    outcome: Outcome = Outcome.YES
    side: Side = Side.BUY
    price: float = 0.0
    size: float = 0.0
    fee: float = 0.0
    ts: float = field(default_factory=lambda: time.time())


# ─── Quote Decision ────────────────────────────────────────────────────────────

@dataclass
class QuoteDecision:
    """
    Output of the BspQuoteEngine for a single outcome token.
    The execution engine translates this into Order objects.
    """
    market_id: str
    token_id: str
    outcome: Outcome

    bid_price: float
    ask_price: float
    bid_size: float
    ask_size: float

    fair_value: float       # sigmoid(reservation_x) in probability space
    skew: float             # logit-space inventory skew applied
    spread_logit: float     # total spread in logit units

    risk_state: RiskState = RiskState.OK
    sigma_b: float = 0.0    # implied / used belief volatility
    tau: float = 0.0        # time-to-resolution fraction used


# ─── Portfolio / PnL ──────────────────────────────────────────────────────────

@dataclass
class InventorySnapshot:
    market_id: str
    token_id: str
    outcome: Outcome
    size: float          # positive = long YES/NO tokens
    avg_cost: float      # USDC paid per token
    mark_price: float    # current mid from book
    unrealized_pnl: float
    ts: float = field(default_factory=lambda: time.time())


@dataclass
class PortfolioSnapshot:
    ts: float
    usdc_balance: float
    total_inventory_value: float    # mark-to-market
    realized_pnl: float
    unrealized_pnl: float
    total_equity: float             # balance + mtm inventory
    open_orders_count: int


# ─── Settlement ───────────────────────────────────────────────────────────────

@dataclass
class SettlementEvent:
    market_id: str
    condition_id: str
    winning_outcome: Outcome
    resolved_at: float
    tokens_redeemed: dict[str, float]   # token_id -> qty redeemed
    usdc_received: float                 # how much came back
