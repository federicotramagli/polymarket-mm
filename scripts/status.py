#!/usr/bin/env python3
"""
Live status viewer for paper trading session.
Reads directly from SQLite — safe to run while the bot is live.

Usage:
    uv run python scripts/status.py
    uv run python scripts/status.py --db data/paper_trading.db
    uv run python scripts/status.py --watch   # refresh every 5s
"""
from __future__ import annotations

import argparse
import asyncio
import os
import time
from datetime import datetime

import aiosqlite


DB_DEFAULT = "data/paper_trading.db"


def _ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


async def show_status(db_path: str) -> None:
    if not os.path.exists(db_path):
        print(f"DB not found: {db_path}  (bot not started yet?)")
        return

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row

        # ── Balance / equity ──────────────────────────────────────────────────
        cur = await db.execute(
            "SELECT balance, total_equity, realized_pnl, unrealized_pnl, open_orders, ts "
            "FROM portfolio_snapshots ORDER BY ts DESC LIMIT 1"
        )
        snap = await cur.fetchone()
        print("\n" + "=" * 60)
        print("  PAPER TRADING STATUS")
        print("=" * 60)
        if snap:
            print(f"  Balance       : {snap['balance']:>10.2f} USDC")
            print(f"  Total equity  : {snap['total_equity']:>10.2f} USDC")
            print(f"  Realized PnL  : {snap['realized_pnl']:>+10.2f} USDC")
            print(f"  Unrealized PnL: {snap['unrealized_pnl']:>+10.2f} USDC")
            print(f"  Open orders   : {snap['open_orders']}")
            print(f"  Snapshot at   : {_ts(snap['ts'])}")
        else:
            print("  No portfolio snapshots yet.")

        # ── Open orders ───────────────────────────────────────────────────────
        cur = await db.execute(
            "SELECT side, price, size, filled_size, status, token_id, market_id, created_at "
            "FROM orders WHERE status IN ('open','partial') "
            "ORDER BY created_at DESC LIMIT 30"
        )
        rows = await cur.fetchall()
        print(f"\n  OPEN ORDERS ({len(rows)})")
        print(f"  {'Side':<6} {'Price':>7} {'Size':>7} {'Filled':>7} {'Status':<9} {'Token':<14} {'At'}")
        print("  " + "-" * 62)
        for r in rows:
            print(
                f"  {r['side']:<6} {r['price']:>7.4f} {r['size']:>7.2f} "
                f"{r['filled_size']:>7.2f} {r['status']:<9} "
                f"{r['token_id'][:12]:<14} {_ts(r['created_at'])}"
            )

        # ── Recent fills ──────────────────────────────────────────────────────
        cur = await db.execute(
            "SELECT side, price, size, market_id, token_id, ts "
            "FROM fills ORDER BY ts DESC LIMIT 20"
        )
        rows = await cur.fetchall()
        print(f"\n  RECENT FILLS ({len(rows)})")
        print(f"  {'Side':<6} {'Price':>7} {'Size':>7} {'Market':<10} {'Token':<14} {'At'}")
        print("  " + "-" * 56)
        for r in rows:
            print(
                f"  {r['side']:<6} {r['price']:>7.4f} {r['size']:>7.2f} "
                f"{r['market_id'][:8]:<10} {r['token_id'][:12]:<14} {_ts(r['ts'])}"
            )
        if not rows:
            print("  (no fills yet — orders are passive, waiting for book crosses)")

        # ── All orders summary ────────────────────────────────────────────────
        cur = await db.execute(
            "SELECT status, COUNT(*) as cnt FROM orders GROUP BY status"
        )
        summary = await cur.fetchall()
        if summary:
            print("\n  ALL ORDERS SUMMARY")
            for r in summary:
                print(f"    {r['status']:<12}: {r['cnt']}")

        print()


async def watch(db_path: str, interval: int = 5) -> None:
    try:
        while True:
            os.system("clear")
            print(f"[auto-refresh every {interval}s — Ctrl+C to quit]")
            await show_status(db_path)
            await asyncio.sleep(interval)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Paper trading live status")
    parser.add_argument("--db", default=DB_DEFAULT, help="Path to SQLite DB")
    parser.add_argument("--watch", action="store_true", help="Auto-refresh every 5s")
    parser.add_argument("--interval", type=int, default=5, help="Refresh interval (s)")
    args = parser.parse_args()

    if args.watch:
        asyncio.run(watch(args.db, args.interval))
    else:
        asyncio.run(show_status(args.db))


if __name__ == "__main__":
    main()
