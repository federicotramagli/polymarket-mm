"""Tests for BspQuoteEngine / bs-p math."""

import sys
sys.path.insert(0, "src")

import math
import pytest

from mm.quote_engine.bsp_adapter import (
    BspQuoteEngine,
    sigmoid,
    logit,
    greeks,
    calculate_quotes_logit,
    implied_belief_volatility,
)
from mm.core.models import (
    MarketInfo,
    MarketStatus,
    Outcome,
    OrderBook,
    PriceLevel,
    TokenInfo,
    RiskState,
)


# ── Primitives ────────────────────────────────────────────────────────────────

def test_sigmoid_logit_roundtrip():
    for p in [0.1, 0.3, 0.5, 0.7, 0.9]:
        assert abs(sigmoid(logit(p)) - p) < 1e-10


def test_sigmoid_bounds():
    # float64 saturates at extreme values; just verify correct side of 0.5
    assert sigmoid(-100) > 0
    assert sigmoid(-100) < 0.5
    assert sigmoid(100) > 0.5
    assert sigmoid(100) <= 1.0
    assert abs(sigmoid(0) - 0.5) < 1e-10


def test_greeks_at_mid():
    delta, gamma = greeks(0.0)
    assert abs(delta - 0.25) < 1e-6   # S'(0) = 0.5 * 0.5 = 0.25
    assert abs(gamma) < 1e-6          # S''(0) = 0 (symmetric)


# ── Quote math ────────────────────────────────────────────────────────────────

def test_quotes_no_inventory():
    bid, ask = calculate_quotes_logit(0.0, 0.0, 0.25, 0.08, 0.5, 1.4)
    assert 0 < bid < 0.5 < ask < 1.0
    assert ask > bid


def test_inventory_long_pushes_bid_down():
    bid_flat, ask_flat = calculate_quotes_logit(0.0, 0.0, 0.25, 0.08, 0.5, 1.4)
    bid_long, ask_long = calculate_quotes_logit(0.0, 10.0, 0.25, 0.08, 0.5, 1.4)
    # Long inventory → reservation shifts down → bid should be lower
    assert bid_long < bid_flat


def test_inventory_short_pushes_ask_up():
    _, ask_flat = calculate_quotes_logit(0.0, 0.0, 0.25, 0.08, 0.5, 1.4)
    _, ask_short = calculate_quotes_logit(0.0, -10.0, 0.25, 0.08, 0.5, 1.4)
    # Short inventory → reservation shifts up → ask should be higher
    assert ask_short > ask_flat


def test_spread_widens_with_vol():
    bid_low, ask_low = calculate_quotes_logit(0.0, 0.0, 0.10, 0.08, 0.5, 1.4)
    bid_high, ask_high = calculate_quotes_logit(0.0, 0.0, 0.50, 0.08, 0.5, 1.4)
    spread_low = ask_low - bid_low
    spread_high = ask_high - bid_high
    assert spread_high > spread_low


def test_spread_widens_with_tau():
    bid_short, ask_short = calculate_quotes_logit(0.0, 0.0, 0.25, 0.08, 0.01, 1.4)
    bid_long, ask_long = calculate_quotes_logit(0.0, 0.0, 0.25, 0.08, 1.0, 1.4)
    assert (ask_long - bid_long) > (ask_short - bid_short)


def test_ibv_roundtrip():
    """Calibrated sigma_b should reproduce similar spread."""
    bid_p, ask_p = 0.44, 0.56
    gamma, tau, k = 0.08, 0.5, 1.4
    sigma = implied_belief_volatility(bid_p, ask_p, gamma, tau, k)
    assert sigma > 0

    # Re-quote with calibrated vol from mid
    mid = (bid_p + ask_p) / 2
    bid2, ask2 = calculate_quotes_logit(logit(mid), 0.0, sigma, gamma, tau, k)
    # Spread should be close to the original spread
    assert abs((ask2 - bid2) - (ask_p - bid_p)) < 0.05


# ── Full engine ───────────────────────────────────────────────────────────────

def _make_market() -> MarketInfo:
    from datetime import datetime, timezone, timedelta
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp()
    return MarketInfo(
        condition_id="cid-test",
        question_id="qid-test",
        market_slug="test-market",
        question="Will X happen?",
        description="",
        token_yes=TokenInfo("tok-yes", Outcome.YES, "cid-test"),
        token_no=TokenInfo("tok-no", Outcome.NO, "cid-test"),
        end_date_iso="",
        end_date_ts=expiry,
        neg_risk=False,
    )


def _make_book(token_id: str) -> OrderBook:
    return OrderBook(
        token_id=token_id,
        bids=[PriceLevel(0.48, 100), PriceLevel(0.46, 200)],
        asks=[PriceLevel(0.52, 100), PriceLevel(0.54, 200)],
    )


def test_engine_produces_valid_quote():
    engine = BspQuoteEngine()
    market = _make_market()
    book = _make_book("tok-yes")
    tau = market.seconds_to_expiry / (365.25 * 24 * 3600)

    decision = engine.compute_quote(market, book, inventory=0.0, tau=tau)

    assert 0 < decision.bid_price < 1
    assert 0 < decision.ask_price < 1
    assert decision.ask_price > decision.bid_price
    assert decision.bid_size > 0
    assert decision.ask_size > 0
    assert decision.risk_state == RiskState.OK


def test_engine_long_inventory_reduces_bid_size():
    engine = BspQuoteEngine(base_order_size=20.0)
    market = _make_market()
    book = _make_book("tok-yes")
    tau = 0.01

    dec_flat = engine.compute_quote(market, book, inventory=0.0, tau=tau)
    dec_long = engine.compute_quote(market, book, inventory=80.0, tau=tau)

    # Bid size should be reduced when long
    assert dec_long.bid_size <= dec_flat.bid_size
