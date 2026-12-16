# Gate Dashboard Rust Migration Proposal

## Implementation status

The [local desk](README.md#run-locally) now launches the [Rust host](native/src/main.rs).
The host links the checkout's high-precision Nautilus crates and registers the same models
for Python. The Synology image builds the same binary. The [comparison queue](native/src/lib.rs)
owns run ordering, frozen parameters, cancellation and item state. Python handles HTTP,
asynchronous pipes and SQLite checkpoints. A comparison report and its item update
commit in one transaction. Workers check the scheduled plugin source digest.
A restarted manager labels unfinished work as interrupted and preserves completed reports.

The [RSI strategy](native/src/strategy.rs) and the [portfolio target strategy](native/src/targets.rs)
share a [simulated venue](native/src/venue.rs). The dashboard and saved catalog replays use
the same Rust execution paths. The Python candle simulators, their candle conversion layer
and the per-order Python interface to the target account have been removed. The worker
uses `BacktestEngine` directly to stream synthetic quote batches and read the cache. Schema 3
catalogs include explicit funding boundaries. The worker compares the Parquet instruments,
candles, marks and rates with checksummed inputs before execution. Schema 2 raw inputs
remain readable.

The [target interface](TESTSTRATEGY.md) lets a Python strategy select signed weights or
USDT targets. The Rust target executor controls settlement, execution timing, mark-to-market
equity, drawdown stops and flattening. Both native runners reconcile closed positions with
the final venue balance. The [report builder](performance.py) validates full-resolution
marks before sampling the chart. CLI and dashboard portfolios share the same cost runs.
The original tape reader and version 1 paper sessions still use the compatibility ledger.

The [three bundled studies](README.md#native-research) are research-only. The existing
Python strategy interface, Shadow sessions, Gate transports, account journal and authenticated
testnet client remain in service. For credential separation, deploy the
[two service modes](README.md#separate-strategies-from-account-credentials) under separate
OS identities. In combined mode, uploads still execute trusted code in the dashboard process.
The TestStrategy research bundle uses the target interface for all 23 migrated variants.
The mixed manifest also enables version 1 for paper sessions and comparison. Complete
historical coverage, paper execution with delayed funding and bounded testnet validation
remain open. The target design below describes those steps and the original plan.

## Migration goal

**Move run management, market data, execution and reporting into Rust.** Start with one BTC
perpetual backtest that produces the dashboard's report from NautilusTrader's simulated fills.
Then run the same strategy in Shadow. Migrate authenticated testnet execution last.

The goal is one implementation of each trading rule. Rewriting the dashboard's simulators in
Rust would preserve the split. Use the [Nautilus kernel](../docs/concepts/architecture.md#common-core)
for trading behavior. Add code only for Gate protocol details, strategy decisions and desk operations
that Nautilus does not provide.

## What changes for users

- **Strategy authors** supply one Nautilus strategy and its parameters. The same implementation
  receives market events and submits orders in historical and paper runs.
- **Researchers** keep scenarios, comparisons, overrides, trade details and downloads. Each result
  identifies its engine, strategy, inputs and simulation assumptions.
- **Operators** keep independent start and stop controls, account history and the explicit testnet
  confirmation. Starting a data monitor remains optional. A Shadow run owns its subscriptions.

This proposal assumes Starlette stays for HTTP, static files and Server-Sent Events (SSE), so
the browser can keep its current API. It also assumes existing version 1 uploads remain runnable
during conversion. Retire their execution interface once converted and keep saved results readable.
Production order routing and permission for uploads to trade on testnet stay out of scope.

## Target architecture

```mermaid
flowchart TD
    UI[Browser] <-->|Existing HTTP routes and SSE| Web[Thin Starlette service]
    Web <-->|Local commands and snapshots| Runs[Rust run manager]
    Runs --> BT[Backtest worker]
    Runs --> SH[Shadow worker]
    Runs --> TN[Testnet worker]
    BT --> B[BacktestNode with SimulatedExchange]
    SH --> S[LiveNode with SandboxExecutionClient]
    TN --> T[LiveNode with Gate testnet client]
    Catalog[Parquet catalog] --> B
    Data[Gate public data client] --> S
    B --> Reports[Rust reports from Nautilus events and snapshots]
    S --> Reports
    T --> Reports
    Reports --> Runs
```

Each worker runs its own `NautilusKernel`. The `DataEngine` delivers observations to the strategy.
Orders pass through the `RiskEngine` and `ExecutionEngine`. Execution events update the cache and
portfolio. Both simulated venues already use the
[Rust matching engine](../crates/execution/src/matching_engine/mod.rs). Testnet uses Gate reports
and native reconciliation. The public data monitor runs a separate data-only node.

Keep the application in a downstream Rust workspace under `gate_dashboard/`, consistent with the
[project scope](../ROADMAP.md#open-source-scope). Build one executable with manager and worker
commands. Respect the [one LiveNode per process](../docs/concepts/live.md) limit. This keeps
independent paper accounts separate and lets a failed replay stop without interrupting another run.
Use bounded local pipes for versioned commands, run IDs, status and report references. Ticks stay
inside the worker. Slow browsers can refresh from a snapshot. Preserve all order and accounting
events even if intermediate UI updates are skipped. If the worker cannot persist required events,
stop accepting new risk and mark the run incomplete.

## Ownership and removal

| Responsibility   | Rust owner                                    | Retire after conversion                                                     |
| ---------------- | --------------------------------------------- | --------------------------------------------------------------------------- |
| Backtest fills   | `BacktestEngine` and `SimulatedExchange`      | Version 1 plugin fill models once paper and historical callers migrate      |
| Paper fills      | `LiveNode` and `SandboxExecutionClient`       | Matching in `shadow.py::ShadowRun` and `shadow_replay.py`                   |
| Decisions        | Nautilus strategy runtime and clock           | Separate historical and paper decision loops                                |
| Order validation | `RiskEngine` and instrument definitions       | Repeated rounding and generic order checks                                  |
| History          | `ParquetDataCatalog` and `DataEngine`         | Public history cache once the catalog covers missing intervals              |
| Accounts         | `Cache`, `Portfolio` and `PortfolioSnapshot`  | `shadow.py::Ledger` and plugin balance books                                |
| Statistics       | `PortfolioAnalyzer` and Rust report code      | Duplicate metrics in `backtest_worker.py` and `performance.py`              |
| Gate data        | Gate `DataClient` and `nautilus-network`      | Transport in `gate.py` and `nautilus_node.py`                               |
| Gate instruments | Adapter instrument definitions                | Duplicate mappings in `products.py`, `instruments.py` and `portfolio.py`    |
| Testnet          | Gate `ExecutionClient` and `ExecutionManager` | Private transport and polling in `gate.py` and `nautilus_execution.py`      |
| Run lifecycle    | Rust manager and node handles                 | `service.py::NodeProcess`, Shadow tasks and `research_worker.py` scheduling |

Keep signal research, parameter definitions and custom views separate from execution. For example,
port the decisions in `portfolio.py::PortfolioSignals` once. Use the existing
[relative strength index](../crates/indicators/src/momentum/rsi.rs) where its warm-up and threshold
decisions match. Preserve strategy-specific rules such as hedge timeouts and drawdown exits in a
strategy or execution algorithm. Gate-specific constraints such as option exposure limits belong in
the adapter. A generic notional limit alone cannot enforce those rules.

Use Nautilus `Price`, `Quantity`, `Money` and `Decimal` for all discrete amounts. Convert Gate
contract counts and multipliers once at the adapter boundary. Reject unrepresentable inputs.
Send exact amounts as decimal strings. Limit floating point to signals and statistical analysis.

## Strategy and report contracts

The [replay worker](backtest_worker.py) sends version 2 target studies through
[the native runner](engine.py). Version 1 plugins still supply a `backtest` function and
their own trades. [Shadow](service.py) starts an independent version 1 `PaperSession`.
A version 2 study cannot resume those sessions.

Keep the variant ID, parameter schema and custom views in version 2 of the desk interface. Replace
`backtest` and `create_configured` with a single strategy registration and declare required
instruments, data and warm-up. Use a compiled Rust strategy or a trusted Python `Strategy` via
[embedded PyO3](../crates/pyo3/README.md#embedding-python). Pass the same
`ImportableStrategyConfig` to the [backtest](../crates/backtest/src/python/node.rs) and
[live](../crates/live/src/python/node.rs) APIs for Python strategies. The worker constructs a
fresh instance per run. Plugins may provide signals and annotations. The engine accounts for
fills, positions, cash movements and equity.

Validate trusted uploads in a worker with no access to order credentials. Keep the upload code,
origin checks and repository allowlist. A process boundary alone does not sandbox Python.
Restrict access to the credential file as well as the environment. The manager passes no keys
to research or public data workers. Serve optional fee lookups through a read-only client.

The manager validates the complete batch before starting it and freezes each variant's effective
settings. Record the strategy hash, engine revision, precision, mode, input manifest, seed, fill
model, costs and report version. Preserve one active Shadow per variant, sequential comparisons,
failure isolation and cancellation that retains completed results. Keep the current `/api/` routes
and SSE fields compatible while adding provenance.

Use engine order, fill, position and account events for the ledger. Capture holdings in event
sequence and project them to the UI's requested timestamps. Use portfolio snapshots for equity,
including idle days, hourly marks and the final balance. Configure the
[Sharpe ratio](../crates/analysis/src/statistics/sharpe_ratio.rs) and
[volatility](../crates/analysis/src/statistics/returns_volatility.rs) for the desk's 365-day
convention. Their defaults use 252. Check UTC closes, zero risk-free rate and missing values.
Calculate only missing display metrics, such as holding times, in the Rust report code.

Keep the script library, run index, comparisons and old reports in SQLite. Use the
[event store](../docs/concepts/event_sourcing.md) where supported for ordered engine history.
Keep market observations in the catalog and durable Gate submission identities in the account
journal. Each store has one purpose. Rebuilding a report must never submit a command to Gate.

## Migration sequence and acceptance checks

### 1. Pin the engine and establish the baseline

The original dashboard and installed wheel used `2.0.0rc10`. The
[checkout](../python/pyproject.toml) declares `2.0.0rc12`. Build the workers and Python package
from one pinned revision and precision mode. Follow the embedding guide so Python and Rust share
one set of Nautilus types. Test both local setup and the [Synology image](synology/Dockerfile).

Inventory enabled uploads, external packages, CLI consumers and saved report versions. Freeze
small input fixtures and expected decisions, orders, fills, costs and snapshots. Run the
[offline tests](tests/) against the aligned build and explain differences before changing
the default runner.

### 2. Run one complete native backtest

The [native desk tests](tests/test_native_desk.py) run the compiled RSI and a target
plugin through `ResearchWorker.run` with a complete local history. The
[replay tests](tests/test_execution_consistency.py) check the catalog records, trades
and equity, including rejection of a replacement Parquet file with the same row count.
These checks need no credentials or Gate connection.

**Test order timing with a price gap.** The RSI study uses the next open. The
[native bar model](../docs/concepts/backtesting/bar-execution.md#order-submission-timing)
can fill an order from `on_bar` at the current close. Adding latency alone cannot guarantee the
next open. Use a completed bar for the signal and wait for the first eligible subsequent quote
to apply the entry gap rule and submit the order, with bar fills disabled. Use the resulting
engine fill price. Where only candles exist, require explicit acceptance of a labeled bar model
before switching that variant.

**Verify funding in the account.** The schema 3 writer sets the settlement boundary on
`FundingRateUpdate`. The [native exchange](../docs/concepts/backtesting/accounts-and-margin.md#funding)
needs `next_funding_ns` or a valid interval boundary. A count of delivered rates proves only that
the strategy saw them. Supply the boundary and matching mark. Preserve when data became observable
so a delayed rate cannot inform an earlier decision.

For a fixture with 10 long contracts, a multiplier of one, a mark of 100 USDT and a
settled rate of 0.002, require exactly one 2 USDT debit. Verify the position adjustment,
account change and report agree. Test the opposite position, duplicate rates, missing marks and
an entry exactly at the boundary using the [funding cases](tests/test_execution_consistency.py).
Check fees once per fill, a flat close and no outstanding orders. Repeating the same inputs,
build and seed must reproduce the ordered decisions and economic events.

### 3. Consolidate Gate data and migrate Shadow

Build one downstream Gate adapter following the [Rust adapter guide](../docs/developer_guide/adapters.md).
Share instrument parsing, identity, precision, REST, WebSocket and historical decoding across the
public node, catalog importer, sandbox and testnet. Start with USDT perpetuals. Migrate USD1,
delivery, crypto options, stock options, stocks and CFDs with their existing capability limits.
Keep price-only liquidity explicit and simulated. Preserve unsupported routes as unavailable.

Import cached history and archived inputs into versioned catalogs. Use coverage queries to fetch
only gaps. Validate complete closed candles, zero-volume handling, pinned contract terms, rates
and marks. Prove the same `[start, end)` scenario and warm-up replay offline before retiring
`history.sqlite3` writes. Preserve source archives and old manifests. Recorded or generated
markets can supply the same native events to `BacktestEngine` without another execution path.

Run the same RSI strategy in Shadow using [the sandbox configuration](sandbox.py) as a wiring
example. Keep zero fees specific to the smoke check. Configure the run's fee, liquidity, slippage
and latency assumptions. Replay recorded quotes and trades through both simulated paths. Check
partial fills, exhausted depth, maker and taker fees, stale quotes, hedge timeouts, cancel races
and stops. Compare exact quantities and cash for identical fill events. Real-time and historical
runs can see different prices and fills.

**Block perpetual Shadow cutover until funding is proven.** The
[sandbox client](../crates/adapters/sandbox/src/execution.rs) shares matching but has no evident
funding settlement path. Prove settlement with a position spanning a boundary. If missing, factor
the reusable settlement behavior out of [the simulated exchange](../crates/backtest/src/exchange.rs)
for both venues. Test delayed marks against exposure at the original boundary. Pause new entries
while required evidence is missing. Never patch the reported equity after a run.

### 4. Verify migrated studies and retire legacy execution

The [TestStrategy guide](TESTSTRATEGY.md) covers the historical bundle, export sources
and reproducible checks. Test the migrated variants with their original signal inputs.

- For **baskets**, verify the ranking cutoff, rebalance calendar and delayed open. Compare
  the signed weights and the actual contract quantities after applying venue increments.
- For **pairs**, verify the five-minute and 30-second delays. Exercise partial fills,
  failed hedges and exposure limits before enabling paper sessions.
- For **allocators**, verify the dated contract targets, net positions and the decision
  calendar. Returns-only research cannot establish fills. Avoid charging embedded
  allocation costs a second time.

Compare version 1 and native runs offline using identical inputs, one variant at a time. Check
signal times and target sizes first, then order outcomes and account movements. Record the first
divergence. For example, replacing free final redemption with an exit that incurs fees will change
returns. Document each intended difference and add a regression test. Keep a variant on its
previous runner until all differences are explained.

Run base and stress scenarios independently with the same stop setting and separate equity peaks.
Check fees and marked equity at the configured times, block re-entry after a breach and verify
that a stop in one run leaves the other untouched.
Move comparison scheduling and Shadow lifecycle to the manager. Test duplicate starts, invalid
batches, cancellation, worker failure, restart and retrieval of previous reports through the API.
Version 2 reports use native position snapshots and drawdown stops. Older version 1 uploads
still rely on [holdings capture](basket_replay.py) and [allocation stops](allocation_replay.py).
Keep these adapters while those uploads remain supported. Preserve the browser fallback for
saved reports without snapshots. Confirm the CLI replay and tape readers have replacements
with equivalent tests before removing their interfaces.

### 5. Move Gate testnet execution last

Implement the native execution client and factories using the existing
[command outcome and recovery rules](../docs/developer_guide/adapters.md#submission-recovery-policy).
Reuse `OrderIdentity`, `OrderContext` and `CommandFailure`. Feed order, fill and position reports
into the [execution manager](../crates/live/src/execution/manager.rs). Serve account views from
reconciled state while running and clearly timestamp any read-only venue query while stopped.
Share the existing [order lifecycle strategy](testnet_smoke.py) between sandbox and testnet checks.
Keep the dashboard's fixed BTC and ETH USDT selection, explicit arming, 100 USDT maximum per
order and fixed testnet endpoints. Retain separate product restrictions for CLI clients.
Retire `tradfi.py` operations only where the Rust adapter also handles task IDs, order IDs and
uncertain outcomes. A public data connection never grants execution access.

Move [account leasing and journal writes](testnet_journal.py) to Rust, preserving existing account
bindings, reference IDs, locks and pending records. Reserve identity durably before submission.
A timeout leaves the order unresolved and blocks further submissions until reconciled.
Test restart, conflicting journals, duplicate fills, missing commission and ambiguous cancellations
with recorded venue responses. Never send orders through both implementations. Require read-only
reconciliation and a separately authorized bounded testnet check before retiring the old client.

## Cutover and rollback

Select the runner once per variant and mode at run creation. Keep existing runs on their original
worker. On failure, mark the run failed or interrupted and preserve its evidence. Switch future
research runs back explicitly while the previous runner is available. Never retry a failed run
automatically on another backend.

Back up state consistently before schema changes and rehearse recovery on a copy. For testnet,
stop submissions, drain the node, retain the latest journal and reconcile orders, fills and
exposure before transferring exclusive ownership. If the old binary cannot read that journal,
stay read-only until recovery succeeds.

The migration is complete when every supported variant uses Nautilus for execution and accounting,
the browser can reopen old and new reports, and no active dashboard path owns a second matcher,
balance ledger, Gate protocol implementation or portfolio calculation. Verify this with the
[dashboard suite](README.md#verify-the-implementation), Rust adapter and engine tests, and a
search for remaining callers of the retired functions.
