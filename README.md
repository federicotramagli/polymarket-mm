# Polymarket Market Maker

Production-grade market making bot for Polymarket prediction markets.

**Paper trading by default. Live trading is structurally ready but intentionally not wired.**

---

## Architecture

```
main.py
└── bootstrap.py  (composition root — wires everything)
    ├── market_registry/
    │   ├── discovery.py     Gamma API → finds active BTC/ETH 5m/15m markets
    │   ├── registry.py      In-memory map of active markets + token IDs
    │   └── rollover.py      Detects expiry, discovers next market, fires events
    ├── market_data/
    │   ├── book.py          In-memory order book store (bid/ask levels)
    │   └── feed.py          Polymarket WS → BookStore → EventBus
    ├── quote_engine/
    │   └── bsp_adapter.py   bs-p math (Logit A-S) → QuoteDecision
    ├── risk_engine/
    │   └── risk.py          Validates/adjusts QuoteDecision (size, halt, skew)
    ├── inventory_engine/
    │   └── inventory.py     Token positions, avg cost, realized PnL per market
    ├── execution_engine/
    │   └── executor.py      Cancel/replace logic, quote age management
    ├── broker/
    │   ├── paper_broker.py  Full simulation: fills, balance, settlement, redeem
    │   └── live_broker.py   Stub: NotImplementedError (Phase 4 TODO)
    ├── portfolio/
    │   └── portfolio.py     Mark-to-market aggregation across all positions
    ├── settlement/
    │   └── settlement.py    Resolution lifecycle: winner→1.0, loser→0.0, reclaim
    ├── strategy/
    │   └── market_maker.py  Main loop: quote → risk → execute → snapshot
    ├── adapters/polymarket/
    │   ├── client.py        Public HTTP client (Gamma + CLOB APIs)
    │   ├── auth.py          Auth stub (live only)
    │   └── models.py        Pydantic DTOs for API responses
    ├── storage/
    │   └── sqlite_store.py  Fills, orders, PnL snapshots in SQLite
    ├── monitoring/
    │   └── logger.py        structlog configuration (dev + JSON modes)
    └── config/
        └── settings.py      YAML profile loader + .env support
```

### Pricing kernel: bs-p (Shaw & Dalen 2025)

`bsp_adapter.py` implements the **Logit Avellaneda-Stoikov** model from [polymarket-kernel](https://github.com/lubluniky/bs-p):

- Probabilities mapped to logit space: `x = log(p/(1-p))`
- Reservation quote: `r_x = x_t - q_t · γ · σ_b² · τ`
- Half-spread: `δ_x = ½γσ_b²τ + (1/k)·log(1 + γ/k)`
- Quotes: `bid = σ(r_x - δ_x)`, `ask = σ(r_x + δ_x)`
- Implied vol calibration via Newton-Raphson from market spread
- Adaptive Kelly sizing from edge vs market

The engine outputs a `QuoteDecision` dataclass — the only contract between the pricing brain and the execution layer.

### Event flow

```
WS message → BookStore.process_ws_message()
           → EventBus.publish(BookUpdateEvent)
           → MarketMakerStrategy._on_book_update()
           → BspQuoteEngine.compute_quote()       [pure, no side effects]
           → RiskEngine.check_quote()             [pure, stateful error tracking]
           → ExecutionEngine.execute_quote()      [cancel/replace orders]
           → PaperBroker.place_order()
           → PaperBroker._try_fill()              [crosses book → Fill]
           → EventBus.publish(FillEvent)
           → InventoryEngine.record_fill()
           → SQLiteStore.save_fill()
```

---

## Quick Start

```bash
cd polymarket-mm

# Install deps (requires uv)
uv sync

# Paper trading
uv run python main.py --profile paper

# Or via script
./scripts/run_paper.sh
```

---

## Configuration

Edit `config/paper.yaml`:

| Key | Default | Description |
|-----|---------|-------------|
| `paper.starting_balance_usdc` | 10000 | Simulated USDC balance |
| `quote_engine.gamma` | 0.08 | Risk-aversion coefficient (A-S model) |
| `quote_engine.k` | 1.40 | Liquidity / order-arrival parameter |
| `quote_engine.base_order_size` | 20 | USDC per quote leg |
| `risk.max_notional_per_market` | 500 | Max USDC gross exposure per market |
| `risk.stop_quoting_before_expiry_sec` | 120 | Stop quoting 2 min before expiry |
| `risk.max_inventory_tokens` | 200 | Hard cap on signed token inventory |
| `execution.quote_refresh_ms` | 2000 | Re-quote interval |

---

## Tests

```bash
uv run pytest tests/ -v
```

32 tests covering:
- bs-p math (sigmoid/logit roundtrip, spread widening, IBV calibration)
- PaperBroker (fills, cancels, settlement, losing tokens expire worthless)
- RiskEngine (kill switch, near-expiry halt, inventory skew, cooldown)
- InventoryEngine (avg cost, realized PnL, market reset)

---

## Market Lifecycle in Paper Mode

```
1. MarketDiscovery → finds active BTC/ETH 5m market on Gamma API
2. MarketRegistry.register() → tokens subscribed to WS feed
3. BookStore receives real Polymarket order book
4. BspQuoteEngine prices bid/ask using real mid + calibrated σ_b
5. RiskEngine validates: size, inventory, balance, TTE
6. PaperBroker places simulated limit orders
7. On book update: PaperBroker._try_fill() → passive fill simulation
8. InventoryEngine tracks token positions + avg cost
9. RolloverManager detects NEAR_EXPIRY (2 min before) → stops quoting
10. On EXPIRED: MockResolutionOracle polls Gamma API
11. SettlementEngine.settle() → PaperBroker.settle_market()
    → winning tokens * 1.0 USDC credited to balance
    → losing tokens expire worthless
    → InventoryEngine.reset_market() clears positions
12. RolloverManager discovers next market → registry updated
13. New token IDs subscribed → cycle restarts
```

---

## Switching to Live (Phase 4 TODO)

To go live, replace **one line** in `bootstrap.py`:

```python
# Change this:
broker = PaperBroker(...)

# To this:
broker = LivePolymarketBroker(auth=PolymarketAuthProvider())
```

Then implement `live_broker.py`:
- [ ] `PolymarketAuthProvider`: load PK from env, derive API key, HMAC headers
- [ ] `OrderSigner`: EIP-712 typed data signing via `eth_account`
- [ ] `LiveExecutionGateway`: httpx client with retry + rate limiting
- [ ] `LivePolymarketBroker.place_order()`: POST to CLOB `/order`
- [ ] `LivePolymarketBroker.cancel_order()`: DELETE to CLOB `/order/{id}`
- [ ] User WebSocket subscription for real-time fills
- [ ] Reconnect + heartbeat logic
- [ ] State recovery on restart (fetch open orders on startup)

Everything else — strategy, pricing, risk, inventory, settlement — stays identical.

---

## What's NOT yet implemented

- Live broker (stubs in place)
- NO token quoting (currently quotes both YES and NO independently; symmetry can be enforced)
- Real network reconnection test (requires mock WS server)
- Metrics export (Prometheus / Grafana hooks — add in monitoring/)
- Alerting (Slack/PD hooks — add in monitoring/)
- Postgres migration (interface ready in IStore)
