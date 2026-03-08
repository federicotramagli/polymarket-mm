"""
RolloverManager: detects market expiry, triggers settlement,
and discovers + registers the next active market.
"""

from __future__ import annotations

import asyncio
from typing import Optional

import structlog

from mm.core.events import EventBus, MarketExpiryEvent, RolloverEvent
from mm.core.models import MarketInfo, MarketStatus
from mm.market_registry.discovery import MarketDiscovery
from mm.market_registry.registry import MarketRegistry

log = structlog.get_logger(__name__)


class RolloverManager:
    """
    Periodically checks for expired markets and rolls over to next.
    """

    def __init__(
        self,
        registry: MarketRegistry,
        discovery: MarketDiscovery,
        bus: EventBus,
        check_interval_sec: float = 10.0,
        stop_quoting_before_sec: float = 120.0,
    ) -> None:
        self._registry = registry
        self._discovery = discovery
        self._bus = bus
        self._check_interval = check_interval_sec
        self._stop_before = stop_quoting_before_sec
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="rollover_manager")
        log.info("rollover.started")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._check_and_rollover()
            except Exception as exc:
                log.error("rollover.error", error=str(exc))
            await asyncio.sleep(self._check_interval)

    async def _check_and_rollover(self) -> None:
        transitions = self._registry.check_expiries(self._stop_before)

        for config_id, market in transitions:
            if market.status == MarketStatus.NEAR_EXPIRY:
                log.info(
                    "rollover.near_expiry",
                    config_id=config_id,
                    condition_id=market.condition_id,
                    tte_sec=round(market.seconds_to_expiry, 1),
                )
                await self._bus.publish(MarketExpiryEvent(
                    market_id=market.condition_id,
                    condition_id=market.condition_id,
                ))

            elif market.status == MarketStatus.EXPIRED:
                log.info(
                    "rollover.expired",
                    config_id=config_id,
                    condition_id=market.condition_id,
                )
                await self._bus.publish(MarketExpiryEvent(
                    market_id=market.condition_id,
                    condition_id=market.condition_id,
                ))
                # Try to find next market
                await self._do_rollover(config_id, market)

    async def _do_rollover(self, config_id: str, old_market: MarketInfo) -> None:
        """Discover next market for this config and register it."""
        log.info("rollover.discovering_next", config_id=config_id)
        try:
            # Find the market config for this config_id
            cfg = self._discovery._market_configs  # noqa: SLF001
            target_cfg = next((c for c in cfg if c["id"] == config_id), None)
            if not target_cfg:
                log.error("rollover.config_not_found", config_id=config_id)
                return

            # Re-discover: find a market that is DIFFERENT from old_market
            new_markets = await self._discovery.find_active_markets()
            for cid, new_market in new_markets:
                if cid == config_id and new_market.condition_id != old_market.condition_id:
                    self._registry.deregister(config_id)
                    self._registry.register(config_id, new_market)
                    await self._bus.publish(RolloverEvent(
                        old_market_id=old_market.condition_id,
                        new_market=new_market,
                    ))
                    log.info(
                        "rollover.complete",
                        config_id=config_id,
                        old=old_market.condition_id[:8],
                        new=new_market.condition_id[:8],
                    )
                    return

            log.warning("rollover.no_new_market_found", config_id=config_id)
        except Exception as exc:
            log.error("rollover.discover_failed", config_id=config_id, error=str(exc))
