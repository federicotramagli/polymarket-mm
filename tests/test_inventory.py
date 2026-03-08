"""Tests for InventoryEngine."""

import sys
sys.path.insert(0, "src")

import pytest

from mm.inventory_engine.inventory import InventoryEngine
from mm.core.models import Fill, Outcome, Side


def make_fill(side: Side, size: float, price: float) -> Fill:
    return Fill(
        order_id="ord-1",
        market_id="mkt-1",
        token_id="tok-yes",
        outcome=Outcome.YES,
        side=side,
        price=price,
        size=size,
    )


def test_buy_increases_inventory():
    inv = InventoryEngine()
    inv.record_fill(make_fill(Side.BUY, 10.0, 0.5))
    assert inv.get_inventory("tok-yes") == 10.0
    assert inv.get_avg_cost("tok-yes") == 0.5


def test_avg_cost_updates_correctly():
    inv = InventoryEngine()
    inv.record_fill(make_fill(Side.BUY, 10.0, 0.40))  # cost = 4.0
    inv.record_fill(make_fill(Side.BUY, 10.0, 0.60))  # cost = 6.0 → avg = 0.50
    assert abs(inv.get_avg_cost("tok-yes") - 0.50) < 1e-9
    assert inv.get_inventory("tok-yes") == 20.0


def test_sell_reduces_inventory():
    inv = InventoryEngine()
    inv.record_fill(make_fill(Side.BUY, 20.0, 0.50))
    inv.record_fill(make_fill(Side.SELL, 10.0, 0.60))
    assert inv.get_inventory("tok-yes") == 10.0


def test_realized_pnl_on_sell():
    inv = InventoryEngine()
    inv.record_fill(make_fill(Side.BUY, 10.0, 0.50))
    inv.record_fill(make_fill(Side.SELL, 10.0, 0.70))
    realized = inv.get_realized_pnl("tok-yes")
    assert abs(realized - 2.0) < 1e-9  # (0.70 - 0.50) * 10


def test_unrealized_pnl():
    inv = InventoryEngine()
    inv.record_fill(make_fill(Side.BUY, 10.0, 0.50))
    unrealized = inv.get_unrealized_pnl("tok-yes", mark_price=0.70)
    assert abs(unrealized - 2.0) < 1e-9


def test_reset_market_clears_inventory():
    inv = InventoryEngine()
    inv.record_fill(make_fill(Side.BUY, 10.0, 0.50))
    assert inv.get_inventory("tok-yes") > 0
    inv.reset_market("mkt-1")
    assert inv.get_inventory("tok-yes") == 0.0


def test_zero_inventory_for_unknown_token():
    inv = InventoryEngine()
    assert inv.get_inventory("unknown-token") == 0.0
    assert inv.get_avg_cost("unknown-token") == 0.0
