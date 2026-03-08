"""Tests for RiskEngine."""

import sys
sys.path.insert(0, "src")

import time
import pytest
from datetime import datetime, timezone, timedelta

from mm.risk_engine.risk import RiskEngine
from mm.core.models import (
    MarketInfo, MarketStatus, Outcome, QuoteDecision, RiskState, TokenInfo
)


def make_market(tte_sec: float = 300.0, status: MarketStatus = MarketStatus.ACTIVE) -> MarketInfo:
    expiry = time.time() + tte_sec
    m = MarketInfo(
        condition_id="cid-risk",
        question_id="q1",
        market_slug="test",
        question="Will?",
        description="",
        token_yes=TokenInfo("tok-yes", Outcome.YES, "cid-risk"),
        token_no=TokenInfo("tok-no", Outcome.NO, "cid-risk"),
        end_date_iso="",
        end_date_ts=expiry,
        neg_risk=False,
        status=status,
    )
    return m


def make_decision() -> QuoteDecision:
    return QuoteDecision(
        market_id="cid-risk",
        token_id="tok-yes",
        outcome=Outcome.YES,
        bid_price=0.48,
        ask_price=0.52,
        bid_size=20.0,
        ask_size=20.0,
        fair_value=0.50,
        skew=0.0,
        spread_logit=0.16,
    )


def make_engine(**kwargs) -> RiskEngine:
    defaults = dict(
        max_notional_per_market=500.0,
        max_inventory_tokens=100.0,
        stale_quote_age_ms=5000,
        max_open_orders=20,
        stop_quoting_before_expiry_sec=120.0,
        inventory_skew_threshold=50.0,
        inventory_skew_reduction=0.5,
        error_cooldown_sec=10.0,
        max_consecutive_errors=3,
        kill_switch=False,
    )
    defaults.update(kwargs)
    return RiskEngine(**defaults)


def test_ok_passes_through():
    engine = make_engine()
    dec = make_decision()
    market = make_market(tte_sec=300.0)
    result = engine.check_quote(dec, market, inventory=0.0, open_order_count=0, usdc_balance=5000.0)
    assert result.risk_state == RiskState.OK
    assert result.bid_size == 20.0


def test_kill_switch_halts():
    engine = make_engine(kill_switch=True)
    dec = make_decision()
    market = make_market()
    result = engine.check_quote(dec, market, inventory=0.0, open_order_count=0, usdc_balance=5000.0)
    assert result.risk_state == RiskState.HALT
    assert result.bid_size == 0.0


def test_near_expiry_halts():
    engine = make_engine(stop_quoting_before_expiry_sec=120.0)
    dec = make_decision()
    market = make_market(tte_sec=60.0)   # 60s < 120s threshold
    result = engine.check_quote(dec, market, inventory=0.0, open_order_count=0, usdc_balance=5000.0)
    assert result.risk_state == RiskState.HALT


def test_expired_market_halts():
    engine = make_engine()
    dec = make_decision()
    market = make_market(status=MarketStatus.EXPIRED)
    result = engine.check_quote(dec, market, inventory=0.0, open_order_count=0, usdc_balance=5000.0)
    assert result.risk_state == RiskState.HALT


def test_max_inventory_zeroes_bid_size():
    engine = make_engine(max_inventory_tokens=100.0)
    dec = make_decision()
    market = make_market()
    result = engine.check_quote(dec, market, inventory=100.0, open_order_count=0, usdc_balance=5000.0)
    assert result.bid_size == 0.0   # can't buy more when at max long
    assert result.risk_state == RiskState.WARN


def test_skew_reduction_at_threshold():
    engine = make_engine(inventory_skew_threshold=50.0, inventory_skew_reduction=0.5)
    dec = make_decision()
    market = make_market()
    # inventory > threshold → non-zero reduction kicks in
    result = engine.check_quote(dec, market, inventory=75.0, open_order_count=0, usdc_balance=5000.0)
    assert result.bid_size < 20.0   # reduced
    assert result.risk_state == RiskState.WARN


def test_error_cooldown():
    engine = make_engine(max_consecutive_errors=2, error_cooldown_sec=60.0)
    engine.record_error("cid-risk")
    engine.record_error("cid-risk")   # triggers cooldown

    dec = make_decision()
    market = make_market()
    result = engine.check_quote(dec, market, inventory=0.0, open_order_count=0, usdc_balance=5000.0)
    assert result.risk_state == RiskState.HALT


def test_low_balance_scales_size():
    engine = make_engine()
    dec = make_decision()  # wants 20 bid + 20 ask
    market = make_market()
    # Only 5 USDC available — way less than 20*0.48 + 20 needed
    result = engine.check_quote(dec, market, inventory=0.0, open_order_count=0, usdc_balance=5.0)
    assert result.bid_size < 20.0 or result.ask_size < 20.0
