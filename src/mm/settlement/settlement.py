"""
SettlementEngine: handles the full prediction-market resolution lifecycle.

On Polymarket:
  1. Market resolves → one outcome wins
  2. Winning token = 1.0 USDC, losing token = 0.0
  3. Holder redeems winning tokens for USDC (reclaim)
  4. Capital is freed and re-enters the trading balance
  5. Inventory for the old market is cleared
  6. Rollover proceeds to the next market

In paper mode: all steps are simulated by PaperBroker.settle_market().
In live mode: step 3 calls the Polymarket redeem endpoint.
"""

from __future__ import annotations

import time

import structlog

from mm.core.events import EventBus, MarketResolvedEvent
from mm.core.models import MarketInfo, Outcome, SettlementEvent
from mm.inventory_engine.inventory import InventoryEngine

log = structlog.get_logger(__name__)


class SettlementEngine:
    """
    Coordinates market resolution: determines winner, redeems tokens, fires events.
    Works in both paper and live mode via the broker abstraction.
    """

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus
        self._settled: set[str] = set()   # condition_ids already settled

    async def settle(
        self,
        market: MarketInfo,
        winning_outcome: Outcome,
        broker,       # IBroker (paper or live)
        inventory: InventoryEngine,
    ) -> SettlementEvent:
        """
        Called when a market resolves.
        In paper mode: broker.settle_market() handles redemption logic.
        """
        if market.condition_id in self._settled:
            log.warning("settlement.already_settled", condition_id=market.condition_id[:8])
            return SettlementEvent(
                market_id=market.condition_id,
                condition_id=market.condition_id,
                winning_outcome=winning_outcome,
                resolved_at=time.time(),
                tokens_redeemed={},
                usdc_received=0.0,
            )

        log.info(
            "settlement.resolving",
            condition_id=market.condition_id[:8],
            winner=winning_outcome.value,
        )

        # Collect token quantities before they are cleared
        win_token = market.token_for_outcome(winning_outcome)
        lose_outcome = Outcome.NO if winning_outcome == Outcome.YES else Outcome.YES
        lose_token = market.token_for_outcome(lose_outcome)

        tokens_redeemed = {
            win_token.token_id: inventory.get_inventory(win_token.token_id),
            lose_token.token_id: inventory.get_inventory(lose_token.token_id),
        }

        # Delegate actual redemption to broker (paper or live)
        usdc_received = await broker.settle_market(market, winning_outcome)

        event = SettlementEvent(
            market_id=market.condition_id,
            condition_id=market.condition_id,
            winning_outcome=winning_outcome,
            resolved_at=time.time(),
            tokens_redeemed=tokens_redeemed,
            usdc_received=usdc_received,
        )

        self._settled.add(market.condition_id)

        await self._bus.publish(MarketResolvedEvent(market=market, settlement=event))

        log.info(
            "settlement.complete",
            condition_id=market.condition_id[:8],
            winner=winning_outcome.value,
            usdc_received=round(usdc_received, 4),
            winning_tokens=round(tokens_redeemed.get(win_token.token_id, 0), 4),
        )

        return event


class MockResolutionOracle:
    """
    In paper mode we need to detect when a market resolves.
    In production this would be a Polymarket event subscription.

    This class polls the Gamma API for market resolution status.
    """

    def __init__(self, gamma_base: str = "https://gamma-api.polymarket.com") -> None:
        self._gamma_base = gamma_base

    async def check_resolution(self, market: MarketInfo) -> tuple[bool, Outcome | None]:
        """
        Query Gamma API to see if market has resolved.
        Returns (resolved, winning_outcome_or_None).
        """
        import httpx
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{self._gamma_base}/markets/{market.condition_id}"
                )
                if resp.status_code != 200:
                    return False, None

                data = resp.json()
                resolved = data.get("resolved", False) or data.get("closed", False)
                if not resolved:
                    return False, None

                # Determine winner from outcome prices
                tokens = data.get("tokens", [])
                for t in tokens:
                    price = float(t.get("price", 0))
                    if price >= 0.99:
                        outcome_str = t.get("outcome", "").upper()
                        outcome = Outcome.YES if outcome_str == "YES" else Outcome.NO
                        return True, outcome

                return False, None

        except Exception as exc:
            log.debug("oracle.check_error", error=str(exc))
            return False, None
