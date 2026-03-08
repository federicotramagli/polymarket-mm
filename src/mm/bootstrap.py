"""
Bootstrap: wires all components together and starts the system.

This is the composition root — the only place where concrete classes
are instantiated and injected.

If you want to switch from PaperBroker to LivePolymarketBroker:
  1. Change broker = PaperBroker(...) to broker = LivePolymarketBroker(...)
  2. Everything else stays identical.
"""

from __future__ import annotations

import asyncio
import signal
from typing import Optional

import structlog

from mm.broker.paper_broker import PaperBroker
from mm.config.settings import load_config
from mm.core.events import EventBus
from mm.execution_engine.executor import ExecutionEngine
from mm.inventory_engine.inventory import InventoryEngine
from mm.market_data.book import BookStore
from mm.market_data.feed import MarketDataFeed
from mm.market_registry.discovery import MarketDiscovery
from mm.market_registry.registry import MarketRegistry
from mm.market_registry.rollover import RolloverManager
from mm.monitoring.logger import configure_logging
from mm.portfolio.portfolio import Portfolio
from mm.quote_engine.bsp_adapter import BspQuoteEngine
from mm.risk_engine.risk import RiskEngine
from mm.settlement.settlement import MockResolutionOracle, SettlementEngine
from mm.storage.sqlite_store import SQLiteStore
from mm.strategy.market_maker import MarketMakerStrategy

log = structlog.get_logger(__name__)


class Application:
    """
    Top-level application object.
    Manages component lifecycle: startup, run, shutdown.
    """

    def __init__(self, profile: str | None = None) -> None:
        self._cfg = load_config(profile)
        self._running = False
        self._components: list = []   # ordered for shutdown

    async def run(self) -> None:
        cfg = self._cfg

        # ── Logging ───────────────────────────────────────────────────────────
        log_cfg = cfg.get("logging", {})
        configure_logging(
            level=log_cfg.get("level", "INFO"),
            json_output=log_cfg.get("json", False),
        )
        log.info("bootstrap.starting", profile=cfg.get("_profile", "paper"))

        # ── Core infrastructure ───────────────────────────────────────────────
        bus = EventBus()
        book_store = BookStore()
        inventory = InventoryEngine()

        # ── Storage ───────────────────────────────────────────────────────────
        store_cfg = cfg.get("storage", {})
        store = SQLiteStore(db_path=store_cfg.get("db_path", "data/paper_trading.db"))
        await store.open()

        # ── Broker ────────────────────────────────────────────────────────────
        mode = cfg.get("mode", "paper")
        if mode == "paper":
            starting_balance = cfg.get("paper", {}).get("starting_balance_usdc", 10_000.0)
            broker = PaperBroker(
                starting_balance=starting_balance,
                book_store=book_store,
                inventory_engine=inventory,
                bus=bus,
            )
            log.info("bootstrap.broker", type="paper", balance=starting_balance)
        else:
            raise NotImplementedError(f"Mode '{mode}' not yet supported. Use 'paper'.")

        # ── Engines ───────────────────────────────────────────────────────────
        quote_engine = BspQuoteEngine.from_config(cfg)
        risk_engine = RiskEngine.from_config(cfg)

        # ── Market registry & discovery ───────────────────────────────────────
        registry = MarketRegistry()
        discovery_cfg = cfg.get("discovery", {})
        discovery = MarketDiscovery(
            market_configs=cfg.get("markets", []),
            gamma_base=discovery_cfg.get("gamma_api_base", "https://gamma-api.polymarket.com"),
            clob_base=discovery_cfg.get("clob_api_base", "https://clob.polymarket.com"),
        )

        # ── Market data feed ──────────────────────────────────────────────────
        feed = MarketDataFeed(
            book_store=book_store,
            bus=bus,
            ws_url=discovery_cfg.get("ws_market_url", "wss://ws-subscriptions-clob.polymarket.com/ws/market"),
        )

        # ── Execution ─────────────────────────────────────────────────────────
        exec_cfg = cfg.get("execution", {})
        executor = ExecutionEngine(
            broker=broker,
            max_quote_age_ms=exec_cfg.get("order_timeout_ms", 30_000),
            bus=bus,
        )

        # ── Portfolio ─────────────────────────────────────────────────────────
        portfolio = Portfolio(
            inventory=inventory,
            book_store=book_store,
            starting_balance=starting_balance if mode == "paper" else 0.0,
        )

        # ── Settlement ────────────────────────────────────────────────────────
        settlement_engine = SettlementEngine(bus=bus)
        oracle = MockResolutionOracle(
            gamma_base=discovery_cfg.get("gamma_api_base", "https://gamma-api.polymarket.com")
        )

        # ── Rollover manager ──────────────────────────────────────────────────
        risk_cfg = cfg.get("risk", {})
        rollover = RolloverManager(
            registry=registry,
            discovery=discovery,
            bus=bus,
            check_interval_sec=10.0,
            stop_quoting_before_sec=risk_cfg.get("stop_quoting_before_expiry_sec", 120.0),
        )

        # ── Strategy ──────────────────────────────────────────────────────────
        exec_refresh_ms = exec_cfg.get("quote_refresh_ms", 2000)
        strategy = MarketMakerStrategy(
            registry=registry,
            book_store=book_store,
            quote_engine=quote_engine,
            risk_engine=risk_engine,
            inventory=inventory,
            executor=executor,
            broker=broker,
            portfolio=portfolio,
            settlement_engine=settlement_engine,
            resolution_oracle=oracle,
            store=store,
            bus=bus,
            quote_refresh_ms=exec_refresh_ms,
        )

        # ── Discover initial markets ──────────────────────────────────────────
        log.info("bootstrap.discovering_markets")
        found = await discovery.find_active_markets()
        if not found:
            log.warning("bootstrap.no_markets_found",
                        note="Check Gamma API connectivity and market configs")
        else:
            for config_id, market_info in found:
                registry.register(config_id, market_info)

        # Subscribe feed to all discovered tokens
        feed.subscribe(registry.all_token_ids())

        # ── Start everything ──────────────────────────────────────────────────
        await feed.start()
        await rollover.start()
        await strategy.start()

        log.info(
            "bootstrap.running",
            markets=len(registry.all_markets()),
            tokens=len(registry.all_token_ids()),
        )

        # ── Run until interrupted ─────────────────────────────────────────────
        self._running = True
        stop_event = asyncio.Event()

        def _handle_signal():
            log.info("bootstrap.shutdown_signal")
            stop_event.set()

        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _handle_signal)

        await stop_event.wait()

        # ── Graceful shutdown ─────────────────────────────────────────────────
        log.info("bootstrap.shutting_down")
        await strategy.stop()
        await rollover.stop()
        await feed.stop()
        await store.close()
        log.info("bootstrap.stopped")


async def main(profile: str | None = None) -> None:
    app = Application(profile=profile)
    await app.run()
