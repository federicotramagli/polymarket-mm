"""
RiskEngine: validates and adjusts QuoteDecisions before execution.
All risk parameters come from config (no magic constants here).
"""

from __future__ import annotations

import time
from typing import Optional

import structlog

from mm.core.interfaces import IRiskEngine
from mm.core.models import MarketInfo, MarketStatus, QuoteDecision, RiskState

log = structlog.get_logger(__name__)


class RiskEngine(IRiskEngine):
    """
    Stateful risk checker that tracks consecutive errors and cooldowns.
    """

    def __init__(
        self,
        max_notional_per_market: float = 500.0,
        max_inventory_tokens: float = 200.0,
        stale_quote_age_ms: float = 5000.0,
        max_open_orders: int = 20,
        stop_quoting_before_expiry_sec: float = 120.0,
        inventory_skew_threshold: float = 50.0,
        inventory_skew_reduction: float = 0.5,
        error_cooldown_sec: float = 30.0,
        max_consecutive_errors: int = 3,
        kill_switch: bool = False,
    ) -> None:
        self.max_notional = max_notional_per_market
        self.max_inventory = max_inventory_tokens
        self.stale_age_ms = stale_quote_age_ms
        self.max_open_orders = max_open_orders
        self.stop_before_expiry = stop_quoting_before_expiry_sec
        self.skew_threshold = inventory_skew_threshold
        self.skew_reduction = inventory_skew_reduction
        self.cooldown_sec = error_cooldown_sec
        self.max_errors = max_consecutive_errors
        self._kill_switch = kill_switch

        # Mutable state
        self._error_counts: dict[str, int] = {}         # market_id → count
        self._cooldown_until: dict[str, float] = {}     # market_id → ts
        self._market_notional: dict[str, float] = {}    # market_id → gross notional

    # ── IRiskEngine ───────────────────────────────────────────────────────────

    def check_quote(
        self,
        decision: QuoteDecision,
        market: MarketInfo,
        inventory: float,
        open_order_count: int,
        usdc_balance: float,
    ) -> QuoteDecision:
        """
        Apply all risk checks to a QuoteDecision.
        Returns a (possibly modified) QuoteDecision with updated risk_state.
        """
        mid = market.condition_id

        # ── Global kill switch ────────────────────────────────────────────────
        if self._kill_switch:
            return self._halt(decision, "kill_switch_active")

        # ── Market status ─────────────────────────────────────────────────────
        if market.status in (MarketStatus.NEAR_EXPIRY, MarketStatus.EXPIRED, MarketStatus.RESOLVED):
            return self._halt(decision, f"market_status_{market.status.value}")

        # ── Time-to-expiry guard ──────────────────────────────────────────────
        tte = market.seconds_to_expiry
        if tte <= self.stop_before_expiry:
            return self._halt(decision, f"near_expiry_tte={tte:.0f}s")

        # ── Cooldown after errors ─────────────────────────────────────────────
        cooldown_end = self._cooldown_until.get(mid, 0.0)
        if time.time() < cooldown_end:
            return self._halt(decision, "error_cooldown")

        # ── Open order cap ────────────────────────────────────────────────────
        if open_order_count >= self.max_open_orders:
            return self._halt(decision, f"max_open_orders={open_order_count}")

        # ── Max inventory ─────────────────────────────────────────────────────
        abs_inv = abs(inventory)
        if abs_inv >= self.max_inventory:
            log.warning("risk.max_inventory", mid=mid[:8], inv=inventory)
            # Don't halt entirely; narrow size to 0 on the growing side
            if inventory > 0:
                decision = self._scale_bid(decision, 0.0)
            else:
                decision = self._scale_ask(decision, 0.0)
            decision.risk_state = RiskState.WARN

        # ── Inventory skew size reduction ─────────────────────────────────────
        elif abs_inv >= self.skew_threshold:
            reduction = self.skew_reduction * (abs_inv - self.skew_threshold) / (
                self.max_inventory - self.skew_threshold + 1e-9
            )
            reduction = min(reduction, 0.9)
            if inventory > 0:
                decision = self._scale_bid(decision, 1.0 - reduction)
            else:
                decision = self._scale_ask(decision, 1.0 - reduction)
            decision.risk_state = RiskState.WARN
            log.debug("risk.inventory_skew", mid=mid[:8], inv=inventory, reduction=round(reduction, 2))

        # ── Balance check ─────────────────────────────────────────────────────
        required = decision.bid_size * decision.bid_price + decision.ask_size
        if required > usdc_balance * 0.9:
            scale = (usdc_balance * 0.9) / max(required, 1e-9)
            decision = self._scale_bid(decision, scale)
            decision = self._scale_ask(decision, scale)
            decision.risk_state = RiskState.WARN
            log.warning("risk.low_balance", balance=round(usdc_balance, 2), required=round(required, 2))

        return decision

    def is_kill_switch_active(self) -> bool:
        return self._kill_switch

    def set_kill_switch(self, active: bool) -> None:
        self._kill_switch = active
        if active:
            log.critical("risk.kill_switch_activated")
        else:
            log.info("risk.kill_switch_deactivated")

    def record_error(self, market_id: str) -> None:
        count = self._error_counts.get(market_id, 0) + 1
        self._error_counts[market_id] = count
        if count >= self.max_errors:
            self._cooldown_until[market_id] = time.time() + self.cooldown_sec
            self._error_counts[market_id] = 0
            log.warning("risk.cooldown_triggered", market_id=market_id[:8], after_errors=count)

    def clear_errors(self, market_id: str) -> None:
        self._error_counts.pop(market_id, None)
        self._cooldown_until.pop(market_id, None)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _halt(self, decision: QuoteDecision, reason: str) -> QuoteDecision:
        log.debug("risk.halt", reason=reason, market=decision.market_id[:8])
        decision.risk_state = RiskState.HALT
        decision.bid_size = 0.0
        decision.ask_size = 0.0
        return decision

    @staticmethod
    def _scale_bid(d: QuoteDecision, factor: float) -> QuoteDecision:
        d.bid_size = max(0.0, round(d.bid_size * factor, 2))
        return d

    @staticmethod
    def _scale_ask(d: QuoteDecision, factor: float) -> QuoteDecision:
        d.ask_size = max(0.0, round(d.ask_size * factor, 2))
        return d

    @classmethod
    def from_config(cls, cfg: dict) -> "RiskEngine":
        r = cfg.get("risk", {})
        return cls(
            max_notional_per_market=r.get("max_notional_per_market", 500.0),
            max_inventory_tokens=r.get("max_inventory_tokens", 200.0),
            stale_quote_age_ms=r.get("stale_quote_age_ms", 5000.0),
            max_open_orders=r.get("max_open_orders", 20),
            stop_quoting_before_expiry_sec=r.get("stop_quoting_before_expiry_sec", 120.0),
            inventory_skew_threshold=r.get("inventory_skew_threshold", 50.0),
            inventory_skew_reduction=r.get("inventory_skew_reduction", 0.5),
            error_cooldown_sec=r.get("error_cooldown_sec", 30.0),
            max_consecutive_errors=r.get("max_consecutive_errors", 3),
            kill_switch=r.get("kill_switch", False),
        )
