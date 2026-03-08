"""
Market discovery: queries the Polymarket Gamma API to find active,
order-book-enabled markets matching configured keyword filters.

The Gamma API returns all data needed (clobTokenIds, outcomes, outcomePrices)
without requiring a secondary CLOB call.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
import structlog

from mm.core.models import MarketInfo, MarketStatus, Outcome, TokenInfo

log = structlog.get_logger(__name__)

_GAMMA_BASE = "https://gamma-api.polymarket.com"
_CLOB_BASE = "https://clob.polymarket.com"


def _parse_iso(dt_str: str) -> float:
    """Parse ISO8601 string to unix timestamp. Returns 0 on failure."""
    if not dt_str:
        return 0.0
    try:
        return datetime.fromisoformat(dt_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(dt_str, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return 0.0


def _build_market_info_from_gamma(raw: dict) -> Optional[MarketInfo]:
    """
    Build MarketInfo directly from a Gamma API market dict.
    Uses clobTokenIds + outcomes arrays (both stored as JSON strings in Gamma).
    """
    try:
        condition_id = raw.get("conditionId", "")
        if not condition_id:
            return None

        question_id = raw.get("questionID", condition_id)
        slug = raw.get("slug", "")
        question = raw.get("question", "")
        description = raw.get("description", "")
        neg_risk = bool(raw.get("negRisk", False))

        # Parse endDate
        end_date_str = raw.get("endDate", "")
        end_ts = _parse_iso(end_date_str)

        # clobTokenIds is a JSON string: '["token_yes_id", "token_no_id"]'
        clob_ids_raw = raw.get("clobTokenIds", "[]")
        if isinstance(clob_ids_raw, str):
            try:
                clob_ids = json.loads(clob_ids_raw)
            except Exception:
                clob_ids = []
        else:
            clob_ids = list(clob_ids_raw)

        # outcomes is a JSON string: '["Yes", "No"]'
        outcomes_raw = raw.get("outcomes", '["Yes", "No"]')
        if isinstance(outcomes_raw, str):
            try:
                outcomes = json.loads(outcomes_raw)
            except Exception:
                outcomes = ["Yes", "No"]
        else:
            outcomes = list(outcomes_raw)

        if len(clob_ids) < 2 or len(outcomes) < 2:
            return None

        # Map outcomes to YES/NO
        yes_idx, no_idx = 0, 1
        for i, o in enumerate(outcomes):
            if str(o).upper() in ("YES", "Y"):
                yes_idx = i
            elif str(o).upper() in ("NO", "N"):
                no_idx = i

        yes_token = TokenInfo(
            token_id=str(clob_ids[yes_idx]),
            outcome=Outcome.YES,
            market_id=condition_id,
        )
        no_token = TokenInfo(
            token_id=str(clob_ids[no_idx]),
            outcome=Outcome.NO,
            market_id=condition_id,
        )

        return MarketInfo(
            condition_id=condition_id,
            question_id=question_id,
            market_slug=slug,
            question=question,
            description=description,
            token_yes=yes_token,
            token_no=no_token,
            end_date_iso=end_date_str,
            end_date_ts=end_ts,
            neg_risk=neg_risk,
            status=MarketStatus.ACTIVE,
        )
    except Exception as exc:
        log.warning("discovery.parse_error", error=str(exc), slug=raw.get("slug", ""))
        return None


class MarketDiscovery:
    """
    Discovers active, order-book-enabled markets from the Gamma API.

    Strategy per config entry:
    - Fetch markets with acceptingOrders=true, enableOrderBook=true
    - Filter by keyword_must_match (ALL required keywords in question/slug)
    - Sort by endDate ascending, pick nearest future expiry
    - Fall back to top-N by volume if no keyword match
    """

    def __init__(
        self,
        market_configs: list[dict],
        gamma_base: str = _GAMMA_BASE,
        clob_base: str = _CLOB_BASE,
        timeout: float = 20.0,
    ) -> None:
        self._market_configs = [m for m in market_configs if m.get("enabled", True)]
        self._gamma_base = gamma_base
        self._clob_base = clob_base
        self._timeout = timeout

    async def find_active_markets(self) -> list[tuple[str, MarketInfo]]:
        """
        Returns list of (config_id, MarketInfo) for each enabled config.
        """
        results: list[tuple[str, MarketInfo]] = []
        now = time.time()

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            # Fetch all accepting-orders markets once
            all_markets = await self._fetch_accepting_markets(client)
            log.info("discovery.fetched", count=len(all_markets))

            for cfg in self._market_configs:
                try:
                    info = self._match_config(cfg, all_markets, now)
                    if info:
                        results.append((cfg["id"], info))
                        log.info(
                            "discovery.found",
                            config_id=cfg["id"],
                            slug=info.market_slug,
                            question=info.question[:60],
                            expiry=info.end_date_iso,
                        )
                    else:
                        log.warning("discovery.not_found", config_id=cfg["id"])
                except Exception as exc:
                    log.error("discovery.error", config_id=cfg["id"], error=str(exc))

        return results

    async def _fetch_accepting_markets(self, client: httpx.AsyncClient) -> list[dict]:
        """Fetch active, accepting-orders markets from Gamma API."""
        params = {
            "active": "true",
            "closed": "false",
            "acceptingOrders": "true",
            "enableOrderBook": "true",
            "limit": 200,
            "_order": "volume24hr",
            "_sort": "desc",
        }
        try:
            resp = await client.get(f"{self._gamma_base}/markets", params=params)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                return data
            return data.get("markets", data.get("data", []))
        except Exception as exc:
            log.error("discovery.fetch_error", error=str(exc))
            return []

    def _match_config(
        self,
        cfg: dict,
        markets: list[dict],
        now: float,
    ) -> Optional[MarketInfo]:
        """
        Find the best matching market for a config entry.
        Uses required_keywords (ALL must match) and optional exclude_keywords.
        Falls back to picking any valid market when no keyword match.
        """
        required = [k.lower() for k in cfg.get("required_keywords", []) if k]
        excluded = [k.lower() for k in cfg.get("exclude_keywords", []) if k]

        candidates: list[tuple[float, MarketInfo]] = []

        for raw in markets:
            end_ts = _parse_iso(raw.get("endDate", ""))
            # Skip expired
            if end_ts > 0 and end_ts < now:
                continue

            text = (raw.get("slug", "") + " " + raw.get("question", "")).lower()

            # All required keywords must be present
            if required and not all(kw in text for kw in required):
                continue

            # No excluded keyword must be present
            if any(kw in text for kw in excluded):
                continue

            info = _build_market_info_from_gamma(raw)
            if info:
                # Use end_ts for sorting; if 0 (no expiry), put at end
                sort_key = end_ts if end_ts > 0 else float("inf")
                candidates.append((sort_key, info))

        if not candidates:
            return None

        # Return nearest future expiry (or first if no expiry info)
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]
