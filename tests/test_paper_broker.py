"""Tests for PaperBroker lifecycle."""

import sys
sys.path.insert(0, "src")

import asyncio
import pytest

from mm.broker.paper_broker import PaperBroker
from mm.core.events import EventBus
from mm.core.models import Order, Outcome, Side, OrderStatus, MarketInfo, TokenInfo, MarketStatus
from mm.inventory_engine.inventory import InventoryEngine
from mm.market_data.book import BookStore
from datetime import datetime, timezone, timedelta


def make_book_store_with_asks(token_id: str) -> BookStore:
    bs = BookStore()
    from mm.core.models import PriceLevel
    book = bs.get_or_create(token_id)
    book.bids = [PriceLevel(0.48, 100)]
    book.asks = [PriceLevel(0.52, 100)]
    return bs


def make_market(condition_id: str = "cid-x") -> MarketInfo:
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()
    return MarketInfo(
        condition_id=condition_id,
        question_id="q1",
        market_slug="test",
        question="Will?",
        description="",
        token_yes=TokenInfo("tok-yes", Outcome.YES, condition_id),
        token_no=TokenInfo("tok-no", Outcome.NO, condition_id),
        end_date_iso="",
        end_date_ts=expiry,
        neg_risk=False,
    )


@pytest.fixture
def broker():
    inv = InventoryEngine()
    bs = make_book_store_with_asks("tok-yes")
    bus = EventBus()
    return PaperBroker(10_000.0, bs, inv, bus), inv, bs


@pytest.mark.asyncio
async def test_buy_order_placed_and_reserves_balance(broker):
    b, inv, bs = broker
    order = Order(
        market_id="cid-x", token_id="tok-yes", outcome=Outcome.YES,
        side=Side.BUY, price=0.48, size=10.0
    )
    placed = await b.place_order(order)
    assert placed.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED)
    assert b.reserved > 0 or placed.status == OrderStatus.FILLED


@pytest.mark.asyncio
async def test_buy_order_fills_when_ask_crossed(broker):
    """If bid >= best ask, order should fill immediately."""
    b, inv, bs = broker
    order = Order(
        market_id="cid-x", token_id="tok-yes", outcome=Outcome.YES,
        side=Side.BUY, price=0.55,  # > best ask 0.52
        size=10.0,
    )
    placed = await b.place_order(order)
    # Should have filled (partially at minimum since book size=100 > 10)
    assert placed.filled_size == 10.0
    assert placed.status == OrderStatus.FILLED
    assert inv.get_inventory("tok-yes") == 10.0


@pytest.mark.asyncio
async def test_cancel_order(broker):
    b, inv, bs = broker
    order = Order(
        market_id="cid-x", token_id="tok-yes", outcome=Outcome.YES,
        side=Side.BUY, price=0.40,  # below ask, won't fill
        size=10.0,
    )
    placed = await b.place_order(order)
    assert placed.is_active

    cancelled = await b.cancel_order(placed.order_id)
    assert cancelled

    fetched = await b.get_order(placed.order_id)
    assert fetched.status == OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_balance_decreases_on_fill(broker):
    b, inv, bs = broker
    initial = b.balance
    order = Order(
        market_id="cid-x", token_id="tok-yes", outcome=Outcome.YES,
        side=Side.BUY, price=0.60, size=20.0,
    )
    await b.place_order(order)
    # Balance should have decreased by fill cost
    assert b.balance < initial


@pytest.mark.asyncio
async def test_settlement_credits_balance(broker):
    b, inv, bs = broker
    # Buy some YES tokens
    order = Order(
        market_id="cid-x", token_id="tok-yes", outcome=Outcome.YES,
        side=Side.BUY, price=0.60, size=50.0,
    )
    await b.place_order(order)

    pre_balance = b.balance
    market = make_market()

    # Settle with YES winning
    usdc = await b.settle_market(market, Outcome.YES)
    assert usdc == 50.0  # 50 tokens * 1.0 USDC
    assert b.balance == pre_balance + 50.0
    assert inv.get_inventory("tok-yes") == 0.0  # cleared


@pytest.mark.asyncio
async def test_losing_tokens_expire_worthless(broker):
    b, inv, bs = broker
    order = Order(
        market_id="cid-x", token_id="tok-yes", outcome=Outcome.YES,
        side=Side.BUY, price=0.60, size=30.0,
    )
    await b.place_order(order)
    pre_balance = b.balance
    market = make_market()

    # Settle with NO winning — YES tokens are worthless
    usdc = await b.settle_market(market, Outcome.NO)
    assert usdc == 0.0
    assert b.balance == pre_balance  # no change
