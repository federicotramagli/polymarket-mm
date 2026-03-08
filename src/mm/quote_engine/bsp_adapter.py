"""
BspQuoteEngine — Python implementation of the bs-p (polymarket-kernel) math.

This file implements the exact Logit Avellaneda-Stoikov model documented in:
  lubluniky/bs-p  (Shaw & Dalen 2025: "Toward Black-Scholes for Prediction Markets")

The math lives here in pure Python so the rest of the codebase can run without
building the Rust crate. In production you can swap the hot path to call the
compiled Rust/C kernel via ctypes for sub-microsecond latency.

Public API is identical regardless of backend:
    engine.compute_quote(market, book, inventory, tau, sigma_b) -> QuoteDecision
"""

from __future__ import annotations

import math
from typing import Optional

import structlog

from mm.core.interfaces import IQuoteEngine
from mm.core.models import (
    MarketInfo,
    Outcome,
    OrderBook,
    QuoteDecision,
    RiskState,
)

log = structlog.get_logger(__name__)


# ─── Logit / Sigmoid primitives ───────────────────────────────────────────────

_LOGIT_CLIP = 1e-6  # prevent log(0)


def sigmoid(x: float) -> float:
    """Numerically stable sigmoid: p = 1 / (1 + exp(-x))."""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    ex = math.exp(x)
    return ex / (1.0 + ex)


def logit(p: float) -> float:
    """Logit: x = log(p / (1-p)).  p is clamped to avoid inf."""
    p = max(_LOGIT_CLIP, min(1.0 - _LOGIT_CLIP, p))
    return math.log(p / (1.0 - p))


def greeks(x: float) -> tuple[float, float]:
    """
    First and second derivatives of sigmoid at logit x.
    delta_x = S'(x) = p(1-p)
    gamma_x = S''(x) = p(1-p)(1-2p)
    """
    p = sigmoid(x)
    q = 1.0 - p
    return p * q, p * q * (1.0 - 2.0 * p)


# ─── Core quoting math ────────────────────────────────────────────────────────

def _reservation_logit(x_t: float, q_t: float, gamma: float, sigma_b: float, tau: float) -> float:
    """
    Inventory-adjusted reservation logit:
        r_x = x_t - q_t * gamma * sigma_b^2 * tau
    """
    return x_t - q_t * gamma * (sigma_b ** 2) * tau


def _half_spread_logit(gamma: float, sigma_b: float, tau: float, k: float) -> float:
    """
    Optimal half-spread in logit space:
        delta_x = 0.5 * gamma * sigma_b^2 * tau + (1/k) * log(1 + gamma/k)
    """
    risk_term = 0.5 * gamma * (sigma_b ** 2) * tau
    liquidity_term = (1.0 / k) * math.log(1.0 + gamma / k)
    return risk_term + liquidity_term


def calculate_quotes_logit(
    x_t: float,
    q_t: float,
    sigma_b: float,
    gamma: float,
    tau: float,
    k: float,
) -> tuple[float, float]:
    """
    Single-market version of bs-p calculate_quotes_logit.
    Returns (bid_prob, ask_prob) in [0,1].
    """
    r_x = _reservation_logit(x_t, q_t, gamma, sigma_b, tau)
    delta_x = _half_spread_logit(gamma, sigma_b, tau, k)

    bid_x = r_x - delta_x
    ask_x = r_x + delta_x

    return sigmoid(bid_x), sigmoid(ask_x)


def implied_belief_volatility(
    bid_p: float,
    ask_p: float,
    gamma: float,
    tau: float,
    k: float,
    max_iter: int = 20,
    tol: float = 1e-8,
) -> float:
    """
    Newton-Raphson calibration of sigma_b from observed market spread.
    delta_x_market = logit(ask) - logit(bid)
    delta_x_model(sigma) = gamma * tau * sigma^2 + (2/k) * log(1 + gamma/k)
    """
    if tau <= 0 or gamma <= 0:
        return 0.25  # fallback

    delta_mkt = logit(ask_p) - logit(bid_p)
    liquidity_offset = (2.0 / k) * math.log(1.0 + gamma / k)
    target = delta_mkt - liquidity_offset

    if target <= 0:
        return 0.05  # very tight spread → low vol

    # f(sigma) = gamma * tau * sigma^2 - target = 0
    sigma = math.sqrt(max(target / (gamma * tau), 1e-6))
    for _ in range(max_iter):
        f = gamma * tau * sigma ** 2 - target
        fp = 2.0 * gamma * tau * sigma
        if abs(fp) < 1e-14:
            break
        sigma = max(0.0, sigma - f / fp)
        if abs(f) < tol:
            break

    return max(0.01, min(sigma, 5.0))  # clamp to reasonable range


def adaptive_kelly_size(
    belief_p: float,
    market_p: float,
    q_t: float,
    gamma: float,
    risk_limit: float,
    max_clip: float,
) -> tuple[float, float]:
    """
    Size recommendation using Kelly-derived formula from bs-p analytics.
    Returns (maker_clip, taker_clip).
    """
    edge = belief_p - market_p
    variance = market_p * (1.0 - market_p)
    if variance < 1e-9:
        return 0.0, 0.0

    kelly_f = edge / variance
    taker_clip = kelly_f * risk_limit / (1.0 + gamma * abs(q_t))
    taker_clip = max(-max_clip, min(max_clip, taker_clip))
    maker_clip = taker_clip * 0.6  # conservative maker fraction

    return abs(maker_clip), abs(taker_clip)


def order_book_microstructure(
    bid_p: float,
    ask_p: float,
    bid_vol: float,
    ask_vol: float,
) -> dict[str, float]:
    """
    OBI, VWM, and pressure signal from top-of-book.
    """
    total = bid_vol + ask_vol
    if total < 1e-9:
        return {"obi": 0.0, "vwm_p": (bid_p + ask_p) / 2, "pressure": 0.0}

    obi = (bid_vol - ask_vol) / total
    vwm_p = (ask_p * bid_vol + bid_p * ask_vol) / total
    mid_p = (bid_p + ask_p) / 2.0
    spread = ask_p - bid_p
    pressure = obi + (vwm_p - mid_p) / spread if spread > 1e-9 else obi

    return {"obi": obi, "vwm_p": vwm_p, "pressure": pressure}


# ─── BspQuoteEngine ───────────────────────────────────────────────────────────

class BspQuoteEngine(IQuoteEngine):
    """
    Quote engine backed by the bs-p / Shaw-Dalen logit Avellaneda-Stoikov model.

    Constructor parameters mirror the YAML config block `quote_engine:`.
    """

    def __init__(
        self,
        gamma: float = 0.08,
        k: float = 1.40,
        sigma_b_default: float = 0.25,
        min_edge_bps: float = 30.0,
        min_spread_bps: float = 20.0,
        max_spread_bps: float = 2000.0,
        base_order_size: float = 20.0,
        max_order_size: float = 100.0,
    ) -> None:
        self.gamma = gamma
        self.k = k
        self.sigma_b_default = sigma_b_default
        self.min_edge_bps = min_edge_bps
        self.min_spread_bps = min_spread_bps
        self.max_spread_bps = max_spread_bps
        self.base_order_size = base_order_size
        self.max_order_size = max_order_size

    # ── IQuoteEngine ──────────────────────────────────────────────────────────

    def compute_quote(
        self,
        market: MarketInfo,
        book: OrderBook,
        inventory: float,
        tau: float,
        sigma_b: Optional[float] = None,
    ) -> QuoteDecision:
        """
        Full quote decision for ONE outcome token (book is for that token).

        Steps:
        1. Extract mid price → logit space
        2. Calibrate sigma_b from market spread (or use default)
        3. Compute reservation logit and optimal spread
        4. Map back to probability space
        5. Apply size via adaptive Kelly
        6. Enforce min/max spread guards
        """
        token_id = book.token_id
        # Determine which outcome this token represents
        outcome = (
            Outcome.YES
            if market.token_yes.token_id == token_id
            else Outcome.NO
        )

        mid = book.mid_price
        bid_ob = book.best_bid
        ask_ob = book.best_ask

        # Fallback mid if book is one-sided
        if mid is None:
            mid = 0.5
        mid = max(0.01, min(0.99, mid))

        x_t = logit(mid)
        q_t = inventory  # signed token inventory

        # ── Calibrate or use default sigma_b ──────────────────────────────────
        used_sigma_b = sigma_b
        if used_sigma_b is None:
            if bid_ob is not None and ask_ob is not None and ask_ob > bid_ob:
                try:
                    used_sigma_b = implied_belief_volatility(
                        bid_ob, ask_ob, self.gamma, max(tau, 1e-4), self.k
                    )
                except Exception:
                    used_sigma_b = self.sigma_b_default
            else:
                used_sigma_b = self.sigma_b_default

        # ── Core bs-p quoting ─────────────────────────────────────────────────
        tau_safe = max(tau, 1e-4)
        bid_p, ask_p = calculate_quotes_logit(
            x_t, q_t, used_sigma_b, self.gamma, tau_safe, self.k
        )

        # ── Spread guards ─────────────────────────────────────────────────────
        min_half = self.min_spread_bps / 20_000.0   # half-spread as price
        max_half = self.max_spread_bps / 20_000.0
        fair = sigmoid(_reservation_logit(x_t, q_t, self.gamma, used_sigma_b, tau_safe))

        bid_p = min(bid_p, fair - min_half)
        ask_p = max(ask_p, fair + min_half)
        bid_p = max(bid_p, fair - max_half)
        ask_p = min(ask_p, fair + max_half)

        # Clamp to valid Polymarket price range
        bid_p = max(0.01, min(0.99, bid_p))
        ask_p = max(0.01, min(0.99, ask_p))

        # ── Size via adaptive Kelly ────────────────────────────────────────────
        maker_clip, _ = adaptive_kelly_size(
            belief_p=fair,
            market_p=mid,
            q_t=q_t,
            gamma=self.gamma,
            risk_limit=self.base_order_size * 5,
            max_clip=self.max_order_size,
        )
        order_size = max(1.0, min(maker_clip if maker_clip > 0.5 else self.base_order_size, self.max_order_size))

        # Inventory skew: reduce ask size when long, reduce bid size when short
        bid_size = order_size * (1.0 + max(-q_t / 100.0, -0.5))
        ask_size = order_size * (1.0 + max(q_t / 100.0, -0.5))
        bid_size = max(1.0, min(bid_size, self.max_order_size))
        ask_size = max(1.0, min(ask_size, self.max_order_size))

        # ── Skew metric ───────────────────────────────────────────────────────
        r_x = _reservation_logit(x_t, q_t, self.gamma, used_sigma_b, tau_safe)
        skew = x_t - r_x  # positive = pushed quotes down (long inventory)
        spread_logit = logit(ask_p) - logit(bid_p)

        log.info(
            "bsp.quote",
            token_id=token_id[:16],
            outcome=outcome.value,
            mid=round(mid, 4),
            bid=round(bid_p, 4),
            ask=round(ask_p, 4),
            sigma_b=round(used_sigma_b, 4),
            tau=round(tau, 4),
            inventory=round(q_t, 2),
            skew=round(skew, 4),
        )

        return QuoteDecision(
            market_id=market.condition_id,
            token_id=token_id,
            outcome=outcome,
            bid_price=round(bid_p, 4),
            ask_price=round(ask_p, 4),
            bid_size=round(bid_size, 2),
            ask_size=round(ask_size, 2),
            fair_value=round(fair, 4),
            skew=round(skew, 4),
            spread_logit=round(spread_logit, 4),
            risk_state=RiskState.OK,
            sigma_b=round(used_sigma_b, 4),
            tau=round(tau, 4),
        )

    @classmethod
    def from_config(cls, cfg: dict) -> "BspQuoteEngine":
        qe = cfg.get("quote_engine", {})
        return cls(
            gamma=qe.get("gamma", 0.08),
            k=qe.get("k", 1.40),
            sigma_b_default=qe.get("sigma_b_default", 0.25),
            min_edge_bps=qe.get("min_edge_bps", 30.0),
            min_spread_bps=qe.get("min_spread_bps", 20.0),
            max_spread_bps=qe.get("max_spread_bps", 2000.0),
            base_order_size=qe.get("base_order_size", 20.0),
            max_order_size=qe.get("max_order_size", 100.0),
        )
