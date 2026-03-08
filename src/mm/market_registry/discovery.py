"""
Market discovery: queries the Polymarket Gamma API to find active
short-term (5m / 15m) BTC and ETH markets.

Returns a list of MarketInfo objects.  No hardcoded condition IDs.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

import httpx
import structlog

from mm.core.models import MarketInfo, MarketStatus, Outcome, TokenInfo

log = structlog.get_logger(__name__)

_GAMMA_BASE = "https://gamma-api.polymarket.com"
_CLOB_BASE = "https://clob.polymarket.com"

# Keywords that identify short-term crypto markets on Polymarket
_MARKET_KEYWORDS = {
    "btc_5m": ["btc", "bitcoin", "5"],
    "eth_5m": ["eth", "ethereum", "5"],
    "btc_15m": ["btc", "bitcoin", "15"],
    "eth_15m": ["eth", "ethereum", "15"],
}


def _parse_iso(dt_str: str) -> float:
    """Parse ISO8601 string to unix timestamp."""
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%S+00:00"):
        try:
            dt = datetime.strptime(dt_str, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    # Try fromisoformat as fallback
    try:
        return datetime.fromisoformat(dt_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _market_matches_config(market_cfg: dict, raw: dict) -> bool:
    """Check if a raw Gamma market matches a market config entry."""
    slug = raw.get("slug", "").lower()
    question = raw.get("question", "").lower()
    text = slug + " " + question
    keywords = market_cfg.get("slug_pattern", "").lower().split("-")
    return all(kw in text for kw in keywords if kw)


def _build_market_info(raw: dict, tokens_raw: list[dict]) -> Optional[MarketInfo]:
    """Build a MarketInfo from a Gamma API market dict + token list."""
    try:
        condition_id = raw.get("conditionId") or raw.get("condition_id", "")
        question_id = raw.get("questionID") or raw.get("question_id", condition_id)
        slug = raw.get("slug", "")
        question = raw.get("question", "")
        description = raw.get("description", "")
        end_date_str = raw.get("endDate") or raw.get("end_date_iso", "")
        end_ts = _parse_iso(end_date_str) if end_date_str else 0.0
        neg_risk = bool(raw.get("negRisk", False))

        # Find YES / NO tokens
        yes_token: Optional[TokenInfo] = None
        no_token: Optional[TokenInfo] = None

        for t in tokens_raw:
            outcome_str = t.get("outcome", "").upper()
            tid = t.get("token_id", "") or t.get("tokenId", "")
            if outcome_str == "YES":
                yes_token = TokenInfo(token_id=tid, outcome=Outcome.YES, market_id=condition_id)
            elif outcome_str == "NO":
                no_token = TokenInfo(token_id=tid, outcome=Outcome.NO, market_id=condition_id)

        if not yes_token or not no_token:
            return None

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
        log.warning("discovery.parse_error", error=str(exc))
        return None


class MarketDiscovery:
    """
    Queries Gamma API + CLOB API to discover active markets.

    Usage:
        discovery = MarketDiscovery(market_configs)
        markets = await discovery.find_active_markets()
    """

    def __init__(
        self,
        market_configs: list[dict],
        gamma_base: str = _GAMMA_BASE,
        clob_base: str = _CLOB_BASE,
        timeout: float = 15.0,
    ) -> None:
        self._market_configs = [m for m in market_configs if m.get("enabled", True)]
        self._gamma_base = gamma_base
        self._clob_base = clob_base
        self._timeout = timeout

    async def find_active_markets(self) -> list[tuple[str, MarketInfo]]:
        """
        Returns list of (market_config_id, MarketInfo) for each enabled market config.
        Uses Gamma API search to find the next active market for each config.
        """
        results: list[tuple[str, MarketInfo]] = []
        now = time.time()

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for cfg in self._market_configs:
                try:
                    info = await self._find_for_config(client, cfg, now)
                    if info:
                        results.append((cfg["id"], info))
                        log.info(
                            "discovery.found",
                            config_id=cfg["id"],
                            slug=info.market_slug,
                            expiry=info.end_date_iso,
                        )
                    else:
                        log.warning("discovery.not_found", config_id=cfg["id"])
                except Exception as exc:
                    log.error("discovery.error", config_id=cfg["id"], error=str(exc))

        return results

    async def _find_for_config(
        self,
        client: httpx.AsyncClient,
        cfg: dict,
        now: float,
    ) -> Optional[MarketInfo]:
        """Search Gamma API for one market config, return closest future expiry."""
        # Build search query from slug pattern
        pattern = cfg.get("slug_pattern", "").replace("-", " ").strip()
        asset = cfg.get("asset", "").upper()

        # Try Gamma markets endpoint with tag/keyword search
        params = {
            "active": "true",
            "closed": "false",
            "limit": 50,
            "_order": "endDate",
            "_sort": "asc",
        }
        if asset:
            params["tag"] = asset

        resp = await client.get(f"{self._gamma_base}/markets", params=params)
        resp.raise_for_status()
        data = resp.json()

        # Gamma API may return list directly or {"markets": [...]}
        if isinstance(data, dict):
            raw_markets = data.get("markets", data.get("data", []))
        else:
            raw_markets = data

        candidates: list[tuple[float, MarketInfo]] = []

        for raw in raw_markets:
            end_str = raw.get("endDate") or raw.get("end_date_iso", "")
            end_ts = _parse_iso(end_str)

            # Skip already-expired markets
            if end_ts and end_ts < now:
                continue

            # Check keyword match
            if not self._matches_config(cfg, raw):
                continue

            # Fetch token details from CLOB if needed
            condition_id = raw.get("conditionId") or raw.get("condition_id", "")
            tokens = raw.get("tokens", [])

            if not tokens and condition_id:
                try:
                    tokens = await self._fetch_tokens(client, condition_id)
                except Exception:
                    tokens = []

            info = _build_market_info(raw, tokens)
            if info:
                candidates.append((end_ts, info))

        if not candidates:
            return None

        # Return the market with the earliest future expiry
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]

    def _matches_config(self, cfg: dict, raw: dict) -> bool:
        slug = raw.get("slug", "").lower()
        question = raw.get("question", "").lower()
        text = slug + " " + question
        pattern = cfg.get("slug_pattern", "").lower()
        # Check all significant words from pattern
        words = [w for w in pattern.replace("-", " ").split() if len(w) > 2]
        return any(w in text for w in words)

    async def _fetch_tokens(
        self, client: httpx.AsyncClient, condition_id: str
    ) -> list[dict]:
        """Fetch token details from CLOB API for a condition."""
        resp = await client.get(f"{self._clob_base}/markets/{condition_id}")
        resp.raise_for_status()
        data = resp.json()
        return data.get("tokens", [])
