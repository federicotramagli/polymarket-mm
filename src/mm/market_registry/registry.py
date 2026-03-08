"""
MarketRegistry: single source of truth for which markets are currently active,
their status, and the mapping config_id → MarketInfo.
"""

from __future__ import annotations

import time
from typing import Optional

import structlog

from mm.core.models import MarketInfo, MarketStatus, Outcome

log = structlog.get_logger(__name__)


class MarketRegistry:
    """
    Maintains the set of currently tracked markets.
    Thread-safe for asyncio (single-threaded event loop).
    """

    def __init__(self) -> None:
        # config_id → MarketInfo
        self._markets: dict[str, MarketInfo] = {}
        # token_id → config_id (reverse lookup)
        self._token_to_config: dict[str, str] = {}

    # ── Registration ──────────────────────────────────────────────────────────

    def register(self, config_id: str, market: MarketInfo) -> None:
        old = self._markets.get(config_id)
        if old:
            self._deindex(config_id, old)

        self._markets[config_id] = market
        self._token_to_config[market.token_yes.token_id] = config_id
        self._token_to_config[market.token_no.token_id] = config_id
        log.info(
            "registry.registered",
            config_id=config_id,
            condition_id=market.condition_id,
            slug=market.market_slug,
            expiry=market.end_date_iso,
        )

    def deregister(self, config_id: str) -> Optional[MarketInfo]:
        market = self._markets.pop(config_id, None)
        if market:
            self._deindex(config_id, market)
        return market

    def _deindex(self, config_id: str, market: MarketInfo) -> None:
        self._token_to_config.pop(market.token_yes.token_id, None)
        self._token_to_config.pop(market.token_no.token_id, None)

    # ── Queries ───────────────────────────────────────────────────────────────

    def get_by_config(self, config_id: str) -> Optional[MarketInfo]:
        return self._markets.get(config_id)

    def get_by_token(self, token_id: str) -> Optional[MarketInfo]:
        config_id = self._token_to_config.get(token_id)
        if config_id:
            return self._markets.get(config_id)
        return None

    def get_by_condition(self, condition_id: str) -> Optional[MarketInfo]:
        for m in self._markets.values():
            if m.condition_id == condition_id:
                return m
        return None

    def all_active(self) -> list[MarketInfo]:
        return [m for m in self._markets.values() if m.status == MarketStatus.ACTIVE]

    def all_markets(self) -> list[MarketInfo]:
        return list(self._markets.values())

    def all_token_ids(self) -> list[str]:
        ids = []
        for m in self._markets.values():
            ids.append(m.token_yes.token_id)
            ids.append(m.token_no.token_id)
        return ids

    # ── Status Updates ────────────────────────────────────────────────────────

    def update_status(self, condition_id: str, status: MarketStatus) -> None:
        market = self.get_by_condition(condition_id)
        if market:
            market.status = status
            log.info("registry.status_updated", condition_id=condition_id, status=status.value)

    def resolve(self, condition_id: str, winning_outcome: Outcome, price: float) -> None:
        market = self.get_by_condition(condition_id)
        if market:
            market.status = MarketStatus.RESOLVED
            market.resolved_outcome = winning_outcome
            market.resolution_price = price
            log.info(
                "registry.resolved",
                condition_id=condition_id,
                winner=winning_outcome.value,
            )

    # ── Expiry Checking ───────────────────────────────────────────────────────

    def check_expiries(self, stop_quoting_before_sec: float = 120.0) -> list[tuple[str, MarketInfo]]:
        """
        Returns list of (config_id, market) where market needs status update.
        Caller should act on NEAR_EXPIRY / EXPIRED transitions.
        """
        now = time.time()
        transitions: list[tuple[str, MarketInfo]] = []

        for config_id, market in self._markets.items():
            if market.status not in (MarketStatus.ACTIVE, MarketStatus.NEAR_EXPIRY):
                continue

            tte = market.seconds_to_expiry
            if tte <= 0:
                if market.status != MarketStatus.EXPIRED:
                    market.status = MarketStatus.EXPIRED
                    transitions.append((config_id, market))
            elif tte <= stop_quoting_before_sec:
                if market.status == MarketStatus.ACTIVE:
                    market.status = MarketStatus.NEAR_EXPIRY
                    transitions.append((config_id, market))

        return transitions
