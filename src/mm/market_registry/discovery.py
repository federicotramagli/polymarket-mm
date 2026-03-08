"""
Market discovery: queries the Polymarket Gamma API to find active,
order-book-enabled markets matching configured slug/keyword filters.

Supports three matching modes per config entry:

1. slug_prefix + cadence_sec  [time-series markets, e.g. ETH/BTC 5m Up/Down]
   Slug is deterministic: f"{slug_prefix}-{int(ceil(now/cadence_sec)*cadence_sec)}"
   Fetches by exact slug from Gamma API — no listing needed.
   Tries current window and next windows until one is found with TTE > 0.

2. required_slug_contains  [strict slug substring, no fallback]
   ALL substrings must appear in the slug (case-insensitive).
   Matched against the Gamma API market listing.

3. required_keywords  [legacy loose match, no fallback]
   ALL keywords must appear in slug + question (case-insensitive).

exclude_keywords always applied to the slug. No fallback across modes.
"""

from __future__ import annotations

import json
import math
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
    Build MarketInfo from a Gamma API market dict.
    Supports Yes/No and Up/Down outcomes.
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

        end_date_str = raw.get("endDate", "")
        end_ts = _parse_iso(end_date_str)

        clob_ids_raw = raw.get("clobTokenIds", "[]")
        if isinstance(clob_ids_raw, str):
            try:
                clob_ids = json.loads(clob_ids_raw)
            except Exception:
                clob_ids = []
        else:
            clob_ids = list(clob_ids_raw)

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

        # Map outcomes: Yes/Up → YES (idx 0 default), No/Down → NO (idx 1 default)
        yes_idx, no_idx = 0, 1
        for i, o in enumerate(outcomes):
            ou = str(o).upper()
            if ou in ("YES", "Y", "UP"):
                yes_idx = i
            elif ou in ("NO", "N", "DOWN"):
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

    Per-config matching strategy (in priority order):
    1. slug_prefix + cadence_sec → deterministic slug construction (5m rolling markets)
    2. required_slug_contains    → strict substring match on listing
    3. required_keywords         → loose keyword match on listing (legacy)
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
        """Returns list of (config_id, MarketInfo) for each enabled config."""
        results: list[tuple[str, MarketInfo]] = []
        now = time.time()

        # Determine which configs need the listing (modes 2 & 3)
        need_listing = [
            cfg for cfg in self._market_configs
            if not cfg.get("slug_prefix")
        ]

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            # Fetch listing only if needed
            listing: list[dict] = []
            if need_listing:
                listing = await self._fetch_accepting_markets(client)
                log.info("discovery.fetched", count=len(listing))

            for cfg in self._market_configs:
                try:
                    if cfg.get("slug_prefix"):
                        info = await self._match_by_slug_prefix(cfg, client, now)
                    else:
                        info = self._match_from_listing(cfg, listing, now)

                    if info:
                        results.append((cfg["id"], info))
                        log.info(
                            "discovery.found",
                            config_id=cfg["id"],
                            slug=info.market_slug,
                            question=info.question[:60],
                            expiry=info.end_date_iso,
                            tte_sec=round(info.end_date_ts - now),
                        )
                    else:
                        log.warning(
                            "discovery.not_found",
                            config_id=cfg["id"],
                            mode="slug_prefix" if cfg.get("slug_prefix") else
                                 "slug_contains" if cfg.get("required_slug_contains") else "keywords",
                        )
                except Exception as exc:
                    log.error("discovery.error", config_id=cfg["id"], error=str(exc))

        return results

    # ── Mode 1: deterministic slug (5m rolling markets) ───────────────────────

    async def _match_by_slug_prefix(
        self,
        cfg: dict,
        client: httpx.AsyncClient,
        now: float,
    ) -> Optional[MarketInfo]:
        """
        Build slug from prefix + current 5m window timestamp and fetch directly.
        Tries current window + up to 3 future windows.
        """
        prefix = cfg["slug_prefix"]
        cadence = int(cfg.get("cadence_sec", 300))
        excluded = [k.lower() for k in cfg.get("exclude_keywords", []) if k]

        # Try current window and a few ahead
        current_end = int(math.ceil(now / cadence) * cadence)

        for offset in range(4):
            end_ts = current_end + offset * cadence
            slug = f"{prefix}-{end_ts}"

            if any(kw in slug for kw in excluded):
                continue

            raw = await self._fetch_by_slug(client, slug)
            if not raw:
                continue

            # Must be accepting orders and not expired
            market_end = _parse_iso(raw.get("endDate", ""))
            if market_end > 0 and market_end < now:
                continue
            if not raw.get("acceptingOrders", False):
                continue

            info = _build_market_info_from_gamma(raw)
            if info:
                return info

        return None

    async def _fetch_by_slug(self, client: httpx.AsyncClient, slug: str) -> Optional[dict]:
        """Fetch a single market by exact slug."""
        try:
            resp = await client.get(
                f"{self._gamma_base}/markets",
                params={"slug": slug},
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                return data[0] if data else None
            if isinstance(data, dict) and data.get("conditionId"):
                return data
            return None
        except Exception as exc:
            log.debug("discovery.slug_fetch_error", slug=slug, error=str(exc))
            return None

    # ── Mode 2 & 3: listing-based matching ────────────────────────────────────

    async def _fetch_accepting_markets(self, client: httpx.AsyncClient) -> list[dict]:
        """Fetch active, accepting-orders markets from Gamma API."""
        params = {
            "active": "true",
            "closed": "false",
            "acceptingOrders": "true",
            "enableOrderBook": "true",
            "limit": 200,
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

    def _match_from_listing(
        self,
        cfg: dict,
        markets: list[dict],
        now: float,
    ) -> Optional[MarketInfo]:
        """
        Mode 2 (required_slug_contains) or Mode 3 (required_keywords).
        No fallback: returns None if no match.
        """
        slug_contains = [s.lower() for s in cfg.get("required_slug_contains", []) if s]
        required_kw   = [k.lower() for k in cfg.get("required_keywords", []) if k]
        excluded       = [k.lower() for k in cfg.get("exclude_keywords", []) if k]

        candidates: list[tuple[float, MarketInfo]] = []

        for raw in markets:
            slug = raw.get("slug", "").lower()
            end_ts = _parse_iso(raw.get("endDate", ""))

            if end_ts > 0 and end_ts < now:
                continue

            if any(kw in slug for kw in excluded):
                continue

            if slug_contains:
                if not all(s in slug for s in slug_contains):
                    continue
            elif required_kw:
                text = slug + " " + raw.get("question", "").lower()
                if not all(kw in text for kw in required_kw):
                    continue

            info = _build_market_info_from_gamma(raw)
            if info:
                sort_key = end_ts if end_ts > 0 else float("inf")
                candidates.append((sort_key, info))

        if not candidates:
            return None

        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]
