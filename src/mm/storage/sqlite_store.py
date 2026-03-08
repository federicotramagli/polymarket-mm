"""
SQLiteStore: persistent storage for fills, orders, PnL snapshots, and events.

Schema is intentionally simple for MVP.
Interface is designed to be swappable with PostgreSQL later.
"""

from __future__ import annotations

import json
import os

import aiosqlite
import structlog

from mm.core.models import Fill, Order

log = structlog.get_logger(__name__)


class SQLiteStore:
    """
    Async SQLite-backed store.
    Opens the DB lazily on first write.
    """

    def __init__(self, db_path: str = "data/paper_trading.db") -> None:
        self._db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        self._db = await aiosqlite.connect(self._db_path)
        await self._create_schema()
        log.info("store.opened", path=self._db_path)

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    async def _create_schema(self) -> None:
        assert self._db
        await self._db.executescript("""
        CREATE TABLE IF NOT EXISTS fills (
            fill_id TEXT PRIMARY KEY,
            order_id TEXT,
            market_id TEXT,
            token_id TEXT,
            outcome TEXT,
            side TEXT,
            price REAL,
            size REAL,
            fee REAL,
            ts REAL
        );

        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            market_id TEXT,
            token_id TEXT,
            outcome TEXT,
            side TEXT,
            price REAL,
            size REAL,
            filled_size REAL,
            status TEXT,
            created_at REAL,
            updated_at REAL
        );

        CREATE TABLE IF NOT EXISTS portfolio_snapshots (
            ts REAL PRIMARY KEY,
            balance REAL,
            inventory_value REAL,
            realized_pnl REAL,
            unrealized_pnl REAL,
            total_equity REAL,
            open_orders INTEGER
        );

        CREATE TABLE IF NOT EXISTS risk_events (
            ts REAL,
            market_id TEXT,
            state TEXT,
            reason TEXT
        );

        CREATE TABLE IF NOT EXISTS market_events (
            ts REAL,
            event_type TEXT,
            market_id TEXT,
            data TEXT
        );
        """)
        await self._db.commit()

    # ── Public write methods ──────────────────────────────────────────────────

    async def save_fill(self, fill: Fill) -> None:
        if not self._db:
            return
        await self._db.execute(
            """
            INSERT OR REPLACE INTO fills
            (fill_id, order_id, market_id, token_id, outcome, side, price, size, fee, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (fill.fill_id, fill.order_id, fill.market_id, fill.token_id,
             fill.outcome.value, fill.side.value, fill.price, fill.size, fill.fee, fill.ts),
        )
        await self._db.commit()

    async def save_order(self, order: Order) -> None:
        if not self._db:
            return
        await self._db.execute(
            """
            INSERT OR REPLACE INTO orders
            (order_id, market_id, token_id, outcome, side, price, size, filled_size, status,
             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (order.order_id, order.market_id, order.token_id, order.outcome.value,
             order.side.value, order.price, order.size, order.filled_size,
             order.status.value, order.created_at, order.updated_at),
        )
        await self._db.commit()

    async def save_portfolio_snapshot(self, snap: dict) -> None:
        if not self._db:
            return
        await self._db.execute(
            """
            INSERT OR REPLACE INTO portfolio_snapshots
            (ts, balance, inventory_value, realized_pnl, unrealized_pnl, total_equity, open_orders)
            VALUES (:ts, :balance, :inventory_value, :realized_pnl, :unrealized_pnl,
                    :total_equity, :open_orders)
            """,
            snap,
        )
        await self._db.commit()

    async def save_risk_event(self, event: dict) -> None:
        if not self._db:
            return
        await self._db.execute(
            "INSERT INTO risk_events (ts, market_id, state, reason) VALUES (?, ?, ?, ?)",
            (event.get("ts"), event.get("market_id"), event.get("state"), event.get("reason")),
        )
        await self._db.commit()

    async def save_market_event(self, event: dict) -> None:
        if not self._db:
            return
        await self._db.execute(
            "INSERT INTO market_events (ts, event_type, market_id, data) VALUES (?, ?, ?, ?)",
            (event.get("ts"), event.get("event_type"), event.get("market_id"),
             json.dumps(event.get("data", {}))),
        )
        await self._db.commit()

    # ── Read methods (for monitoring / replay) ────────────────────────────────

    async def get_fills(self, market_id: str | None = None) -> list[dict]:
        if not self._db:
            return []
        if market_id:
            cursor = await self._db.execute(
                "SELECT * FROM fills WHERE market_id = ? ORDER BY ts DESC", (market_id,)
            )
        else:
            cursor = await self._db.execute("SELECT * FROM fills ORDER BY ts DESC LIMIT 500")
        rows = await cursor.fetchall()
        cols = [d[0] for d in cursor.description]
        return [dict(zip(cols, row)) for row in rows]

    async def get_latest_snapshot(self) -> dict | None:
        if not self._db:
            return None
        cursor = await self._db.execute(
            "SELECT * FROM portfolio_snapshots ORDER BY ts DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        if not row:
            return None
        cols = [d[0] for d in cursor.description]
        return dict(zip(cols, row))
