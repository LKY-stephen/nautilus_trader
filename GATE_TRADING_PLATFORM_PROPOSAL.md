# Gate USDT Perpetual Trading Platform Proposal

Proposal for review, based on NautilusTrader v2 on `develop` at `8a5defafab`.

Build a self-hosted application where an operator can select a versioned strategy, run a
reproducible backtest, shadow it on Gate’s live market data, and validate the order lifecycle in a
Gate test environment. The first release targets multi-asset strategies on `BTC_USDT`, `ETH_USDT`,
`SOL_USDT`, and `XRP_USDT`. Gate’s public production contract list reports all four USDT perpetuals
as trading. Shadow orders and fills are simulated. Shadow trading
fees and funding rates come from Gate’s real API for each contract. Production order routing is
disabled for the first release and requires a separate release decision.
[Gate USDT perpetual contract list](https://api.gateio.ws/api/v4/futures/usdt/contracts)

The strategy developer needs to reproduce results and inspect signals, orders, fills, and costs.
The operator needs to start and stop runs, distinguish simulated and venue state, and recover
after disconnects or restarts. The initial deployment assumes one operator or a small trusted
team on one host. The public NautilusTrader Pro workflow is a reference for node control and
real-time monitoring. Use an original dashboard design and ship the application and adapter
outside the upstream repository. [NautilusTrader Pro](https://nautilustrader.io/pro/) ·
[Upstream project scope](ROADMAP.md#open-source-scope)

## NautilusTrader event flow

A v2 `LiveNode` owns the clock, engines, and runtime lifecycle. Its `Trader` starts strategies
and actors and manages their subscriptions. A Gate data client converts venue messages into
typed Nautilus instruments, quotes, trades, marks, and funding updates. The `DataEngine`
processes that input and publishes it on the `MessageBus`. Strategies, monitors, and other
subscribers consume the resulting events. [NautilusTrader architecture](docs/concepts/architecture.md)

A strategy submits an order command to the `RiskEngine`, which checks quantities, balances,
notionals, and trading state. The `ExecutionEngine` routes accepted commands to the configured
execution client. Execution reports update orders and positions in the `Cache`, and the
`Portfolio` uses account, position, and market events to value exposure and P&L. Gate testnet
reconciliation checks the local state against authenticated orders, fills, and positions.
[Order routing](docs/concepts/live.md#execution-client-routing) ·
[Execution reconciliation](docs/concepts/execution/reconciliation.md)

`BacktestNode` supplies historical data and a simulated venue to the backtest engine. A live
sandbox uses a live clock and venue data with a simulated execution client. This separation
lets strategy logic consume familiar events in either environment, with the selected data
source and fill model determining the result. [Backtesting](docs/concepts/backtesting/index.md)

## 1. Node service and dashboard

| Run mode | Data input | Execution | Credentials |
| --- | --- | --- | --- |
| Backtest | Versioned Gate historical catalog and recorded fixtures. | Nautilus `BacktestNode` and simulated matching. | None in the worker. |
| Shadow | Public Gate production quotes, trades, marks, and funding data. | Nautilus `LiveNode` and the sandbox execution client. | A separate read-only fee collector holds the Gate key. |
| Live test | Market data and account state from the verified Gate test environment. | Nautilus `LiveNode` with the Gate execution client. | Test-environment trading key, available only to the test worker. |

Use the same strategy package and parameter schema across modes. Each run declares its mode,
instrument universe, strategy version, configuration, data source, and execution model. Mode,
universe, and account are immutable after creation. Record latency and liquidity assumptions
alongside the result. [Nautilus architecture](docs/concepts/architecture.md) ·
[Sandbox example](examples/live/sandbox/exec_tester.py)

```mermaid
flowchart LR
    UI[Web dashboard] -->|REST commands and snapshots| API[Control API and run supervisor]
    API -->|WebSocket updates| UI
    API -->|Launch and stop| B[Backtest worker]
    API -->|Launch and stop| S[Shadow worker]
    API -->|Launch and stop| T[Live-test worker]
    B <-->|Historical data| C[(Parquet catalog)]
    P[Gate public production API] -->|Quotes trades marks and funding| S
    P -->|Historical data and recording| C
    F[Read-only Gate fee collector] -->|Versioned fee snapshots| S
    T <-->|Test data orders and fills| G[Gate test environment]
    B --> R[(Run events and results)]
    S --> R
    T --> R
    R --> API
```

**Service.** Use a Python ASGI control API and a supervisor that launches separate worker processes.
Run one `LiveNode` per real-time worker and one job per backtest worker, with a concurrency limit
for backtests. Use Parquet for market history and SQLite for run metadata, control audit, and the
durable live-test order identity journal on the initial single host. Persist large reports as
artifacts. Keep the API and dashboard outside the strategy loop. Workers publish plain, typed
telemetry through a bounded queue. Coalesce chart ticks under load and expose sequence gaps.
Preserve order, fill, control, and reconciliation events durably. If critical persistence is
unavailable, disable new test orders and surface the fault. Store Gate secrets separately from
run configuration, and inject only the credential required by the process. Custom Python clients
use a separate application journal because this Nautilus version does not support its cache
database backing with custom Python clients. [Live node lifecycle and process limits](docs/concepts/live.md#host-integration-and-limits) ·
[Python adapter runtime](docs/developer_guide/python_adapters.md#choose-a-launch-mode) ·
[Data catalog](docs/concepts/data/catalog.md)

**Controls.** Provide authenticated start, stop, and status commands. Starts are idempotent. One
live-test worker may own an account at a time. A run is ready after instrument and required feed
checks, plus account and order reconciliation in live-test mode. Disable new entries on stale data,
unknown order state, or a failed account check. Show whether the worker is starting, running,
degraded, stopping, stopped, or failed. Stop first disables new orders and requests graceful
termination. Make canceling working orders explicit and track its outcome. Display remaining
orders, positions, and unresolved submissions after stop. Require an authenticated operator,
fresh venue state, and explicit confirmation for any reduce-only flatten action. Audit the action
and its result. Restrict the test worker to approved test hosts and paths. Restrict the fee
collector to the read-only fee endpoint, and give the shadow worker a public-data-only route.
[Nautilus shutdown and submission recovery](docs/concepts/live.md#submission-recovery-at-shutdown)

**Dashboard.** Show the strategy version, universe, parameters, prices, spread or rankings, and
signal reasons. Group related orders and fills so the operator can see each leg’s target and actual
exposure and any partial execution. Backtest shows dataset coverage, assumptions, equity, drawdown,
and a trade blotter with exports. Shadow and live test show streaming prices, health, open orders,
and positions by instrument. Show portfolio gross and net exposure and break out P&L, commissions,
and funding by instrument and in total. Include mode, environment, the freshness of each feed and
fee snapshot, and any unresolved order. Serve a snapshot with a sequence cursor. After WebSocket
reconnect, replay from that cursor or fetch a fresh snapshot when history has expired. The initial
API needs strategy listing, run creation, run status and results, stop, and run event streaming.
Register approved strategy versions with typed parameters.

## 2. Gate USDT perpetual integration

Implement a standalone Python adapter against the v2 `DataClient` and `ExecutionClient` interfaces.
Use one shared instrument mapping and separate public, read-only account, and test execution
connections. Map `BTC_USDT` to `BTC_USDT-PERP.GATE_IO` and use the same rule for all other
contracts. Keep the raw Gate symbol on each instrument. Start with one-way net positions per
contract under one preconfigured account and margin profile. Validate the profile and each
contract at startup. Leave account mode and leverage changes under operator control.
The repository’s Python adapter template provides factory registration and a deterministic
integration test pattern. [Python adapter interface](docs/developer_guide/python_adapters.md) ·
[Adapter template](examples/live/_template/README.md) ·
[Gate symbology in Tardis](docs/integrations/tardis.md#exchange-specific-normalizations)

| Capability | Gate API | Nautilus behavior |
| --- | --- | --- |
| Contract discovery | `GET /futures/usdt/contracts/{contract}` | Load each contract’s multiplier, tick and size constraints, settlement currency, and status before strategy startup. |
| Real-time public data | `futures.book_ticker`, `futures.trades`, `futures.tickers` | Emit normalized quotes, trades, marks, and funding indicators for every subscribed instrument. Track staleness and gaps per contract. |
| Historical market data | `GET /futures/usdt/candlesticks` and `GET /futures/usdt/funding_rate` | Load each contract’s closed trade and mark candles plus settled funding in bounded time windows. Store normalized timestamps and coverage metadata. |
| Account fee rates | `GET /futures/usdt/fee` | Fetch maker and taker rates with read-only authorization. Verify and version the returned schedule for every configured contract. |
| Testnet execution | `POST /futures/usdt/orders` and `DELETE /futures/usdt/orders/{order_id}` | Submit GTC and post-only limits, bounded IOC limits, and reduce-only exits. Emit accepted, denied, rejected, filled, canceled, and expired states when supported by the corresponding local or venue evidence. |
| Private updates and reconciliation | `futures.orders`, `futures.usertrades`, `futures.balances`, `futures.positions` plus REST accounts, orders, trades, and positions | Reconcile before startup and after stream interruptions. Deduplicate fills, match orders across REST and WebSocket, and track unresolved outcomes. |

[Gate Futures API](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md) ·
[Gate WebSocket channels](https://github.com/gate/gatews/blob/master/python/gate_ws/futures.py)

Use decimal arithmetic. Define exactly whether a Nautilus quantity is in base units or contracts,
then convert to Gate’s signed contract size at the adapter boundary using the instrument multiplier.
Reject sizes and prices outside confirmed increments or limits. Verify Gate’s fractional-size
capability and `X-Gate-Size-Decimal` behavior rather than inferring an integer lot from truncated
metadata. Write the instrument, Nautilus ID, and Gate `text` mapping durably before submitting, then
record the venue order ID from acknowledgement or reconciliation. Gate’s `t-` prefix and byte constraints
apply to the client reference. After a submit timeout, pause new entries and resolve the order using
orders and fills before any retry. On private stream reconnect, buffer incoming updates while
taking the REST snapshot, then reconcile overlapping events and verify balances, orders, and
positions before resuming. Verify event identity and deduplication across contracts. Test out-of-order
and duplicate events. [Gate contract fields](https://github.com/gate/gateapi-python/blob/master/docs/Contract.md) ·
[Gate futures order fields](https://github.com/gate/gateapi-python/blob/master/docs/FuturesOrder.md) ·
[Nautilus reconciliation](docs/concepts/execution/reconciliation.md#submission-recovery)

### Shadow fee and funding accounting

- **Maker and taker commissions.** Fetch the account-specific maker and taker rates for every
  contract before a shadow run and poll during it. Record fetch time, profile, contract, and rates. Charge each partial
  fill by its simulated liquidity side using `abs(contracts) × multiplier × fill price × rate`.
  Preserve negative maker rates as rebates. Apply the last fresh snapshot observed at the fill
  time. If the API does not provide a rate’s effective time, record the observation-time assumption.
  Treat fills with unknown liquidity side or without a fresh rate as pending fee coverage. When a
  rate becomes stale, block new entries and flag cost coverage. The live-test view uses
  venue-reported commissions when available.
- **Funding.** Show each contract’s latest indicated rate and next projected settlement.
  Finalize each settlement from that contract’s Gate funding history. Use the signed shadow position
  at its settlement boundary and its observed Gate mark. For a linear contract,
  model the USDT cash adjustment as `−signed contracts × multiplier × mark price × settled rate`.
  Positive funding debits longs and credits shorts. Store one settlement per run, instrument, and
  timestamp. Flag missing rates, marks, or position history as pending coverage. Apply the entry
  when evidence arrives and preserve its original settlement time. A flat position incurs no debit
  or credit. Add the resulting USDT cash flows across contracts. Equal-dollar longs and shorts can
  still produce nonzero funding when their rates differ.
- **Accounting boundary.** Use Nautilus margin simulation for fills. Reconcile its commissions
  with the cost ledger so each fill is charged once. If the sandbox model cannot refresh rates in
  place, apply the difference between its fee and the API-priced fee in the shadow ledger. The
  reviewed sandbox client consumes quotes, trades, and book data. Verify funding support in the
  prototype and use an application funding ledger if required. Expose fee- and funding-adjusted
  equity to the shadow risk gate, and halt new entries when it cannot be established. Calculate net
  P&L from gross realized and unrealized P&L, less signed commissions, plus signed funding cash
  flows. Attribute each component to its contract and roll it up to the run. Label the margin model
  and funding mark convention in results. Gate’s rate is observed,
  while a shadow position, its execution, and any cash adjustment are modeled.

[Gate account fee API](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#get_futures_fee) ·
[Gate settled funding API](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#list_futures_funding_rate_history) ·
[Nautilus funding settlement](docs/concepts/backtesting/accounts-and-margin.md#funding) ·
[Sandbox execution client](crates/adapters/sandbox/src/execution.rs)

## 3. Test strategies and validation

Implement two classic multi-asset strategies using **closed 15-minute bars**. Each has an
independent run and simulated balance. The parameters below are proposed test inputs. Evaluation
focuses on reproducibility, cross-instrument execution, and cost accounting.

### BTC–ETH pairs mean reversion

Use the prior 96 synchronized bars to regress log BTC price on log ETH price. Standardize the
current spread residual against the fitted window. Require a finite positive hedge ratio and
nonzero spread variance. Enter when the absolute z-score is at least 2 and below 3.5. For a negative
signal, go long BTC and short ETH. For a positive signal, reverse the sides. Use the fitted hedge
ratio to weight the legs’ USDT notionals and keep that ratio
fixed for the open pair. Exit when the spread returns within 0.5 standard deviations of its mean
or crosses through it, reaches a 3.5-standard-deviation adverse threshold, or has been held for
eight hours. Use the entry model for those exit calculations. Start with a post-only entry on the
first leg and hedge each confirmed fill on the other contract with a price-bounded IOC order.
Expire the resting entry after a configured deadline. This strategy exercises maker fills, taker
hedges, residual exposure, and funding on both legs.

### Cross-sectional momentum

At each hourly boundary, rank BTC, ETH, SOL, and XRP by their trailing four-hour returns from
aligned closed bars. Use a stable instrument ID to break ties and skip rebalances with incomplete
data. Target a long position in the highest-ranked contract and a short position in the
lowest-ranked contract with equal USDT notional before lot rounding. Keep existing positions when
they meet the new targets within the configured tolerance. When ranks change, confirm reductions
of outgoing legs before opening replacements. Use price-bounded IOC orders for the rebalance.
This strategy exercises four-instrument data alignment, portfolio targets, and per-contract
costs as holdings rotate.

### Same-asset stablecoin basis research

Explore whether the same underlying’s USDT and USD1 perpetuals converge after a large
FX-adjusted price gap. The historical Gate study found sparse USD1 trade activity and too few
matched entries and exits for an execution conclusion. The USDC perpetual leg remains unverified.
Keep this as a read-only signal in the first release. Use synchronized bid and ask quotes, sizes,
and stablecoin conversion data to decide whether the signal warrants simulated shadow execution.
Before enabling a shadow order, require enough depth for both legs and projected convergence
after fees, funding, FX costs, and slippage. [Gate stablecoin basis study](GATE_STABLECOIN_BASIS_RESEARCH.md)

### Portfolio controls

Size all orders using each contract’s own multiplier and increments. Apply per-leg and portfolio
gross exposure limits and measure net USDT exposure after rounding and fills. For the pair, also
measure deviation from the intended hedge ratio. Skip a group if a required leg cannot meet minimum
size or rounding tolerance. Track every leg independently under one strategy order-group ID.
If a partial, rejected, or unresolved leg leaves exposure beyond the allowed amount or duration,
pause entries and cancel working orders. Confirm order and position state, then reduce the excess
with price-bounded reduce-only orders where possible. Report unresolved exposure and alert the
operator if safe reduction cannot be confirmed. The live-test release check uses a separate,
explicitly armed order-lifecycle fixture on at least two verified Gate test contracts.

### Data and comparability

- **History.** Use a common 90-day window across all four contracts, with a separate warm-up period
  and a final 30-day holdout. Load one-minute trade and mark candles and realized funding for each
  contract. Gate documents a 2,000-point candle limit per request. Respect API limits, deduplicate,
  and record missing data by instrument. Version files with checksums and instrument metadata.
  Aggregate complete bars to the common UTC strategy interval. Evaluate a signal once after every
  required bar for that close is present. In shadow, if the configured wait expires, skip the
  decision and record the gap. Avoid stale carried-forward prices and future observations.
  [Gate candles](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#list_futures_candlesticks) ·
  [Nautilus bar timestamps](docs/concepts/data/bar.md)
- **Execution fidelity.** Use bar runs for signal and directional sensitivity tests. Start simulated
  execution after the signal bar closes and use documented spread, cost, and fill assumptions.
  Bar data cannot establish passive fills or queue priority. Capture Gate L1 quotes and trades for
  replay of shadow sessions and make recorded quote/trade replay the acceptance environment for
  passive behavior. Record the execution resolution on charts and exports. Use date-versioned fee
  snapshots when available. Historical runs without period-specific fee evidence show a separately
  labeled fee assumption. [Nautilus backtest execution](docs/concepts/backtesting/execution-flow.md) ·
  [Quote and trade simulation](docs/concepts/backtesting/trade-execution.md)
- **Comparison.** Store strategy revision, parameters, catalog manifest, random seed when used,
  fill and latency model, fee and funding coverage, and output hashes. Compare identical closed-bar
  inputs first for signal parity, then compare simulated fills with the latency and liquidity
  assumptions visible. Report per-leg and portfolio costs and P&L, trade counts, fill ratio, turnover,
  drawdown, exposure imbalance, and time to complete a hedge or rebalance. Include a higher-cost
  sensitivity case. Keep those results independent of the correctness criteria.

## Acceptance criteria

| ID | Requested outcome | Observable evidence |
| --- | --- | --- |
| S1 | Run control and isolation | Launch and stop all three modes from the dashboard. Repeating the same start creates one run. Killing a worker records a failure. A second live-test run for the same account is rejected while ownership is active or unresolved. |
| S2 | Real-time strategy and execution visibility | Under four-contract load and five active viewers, p95 event receipt to browser update is at most one second over 30 minutes on the reference host. Reconnect preserves the run and per-contract positions and orders. Stale feeds and dropped chart updates are visible. Order and fill records survive an API restart. |
| G1 | Gate normalization and recovery | Test contract-specific multipliers, signed and fractional quantities, tick and lot constraints, open orders across contracts on restart, duplicate and out-of-order events, and ambiguous submits. Final state agrees with venue reports, or unresolved orders keep the run degraded. |
| G2 | Gate live test | In the verified test environment, exercise a resting submit and cancel, a capped fill, and a reduce-only exit on at least two contracts. Reconnect with an open order and compare final balances, orders, and positions to REST. Record any credential, listing, or liquidity blocker. |
| T1 | Reproducible multi-asset backtests | Both strategies reproduce signals, fills, and per-contract and portfolio P&L on versioned data. Fixtures cover missing, late, and reordered bars, deterministic ranks, next-event order timing, and partial, rejected, and timed-out legs. Verify no rebalance proceeds when required input is absent. |
| T2 | Shadow economics and isolation | Run each strategy for 24 hours or longer across a funding boundary, using production-market input, authenticated fee snapshots, and settled funding. Verify zero venue order traffic. Check maker, taker, rebates, and funding against independent calculations. If the strategies do not hold both legs across a live boundary, use a bounded shadow fixture with opposing positions on two contracts and verify both postings and their sum. |
| T3 | Cost data failure | Simulate a stale fee snapshot or missing funding mark on one contract. Display the affected leg and incomplete portfolio costs. Pause entries according to the risk policy. Restore the evidence and verify a single posting at the original boundary. |
| T4 | Multi-leg exposure control | Force one leg to fill while another is rejected or delayed. Verify that the dashboard shows the imbalance, the worker blocks new entries, and confirmed excess exposure is reduced or remains explicitly unresolved. |

## Delivery plan and open decisions

| Milestone | Deliverable and exit evidence | Estimated engineering time |
| --- | --- | --- |
| Feasibility | Pin a v2 build and prove Python Gate data feeds native sandbox execution on multiple instruments. Verify shadow funding and per-contract fees, sample history, and access to at least two Gate test contracts. | 4–6 days |
| Data and backtests | Normalize four-market history, align bars, build both strategies, and validate multi-leg execution and funding on fixtures. | 8–12 days |
| Service and dashboard | Build run supervision, persistence, strategy and portfolio views, per-contract charts, and reconnect tests. | 8–11 days |
| Shadow validation | Enable streaming, per-contract fee and funding accounting, order-group controls, and quote/trade replay. Collect 24-hour run evidence. | 8–12 days |
| Gate live test | Implement private execution, reconciliation, and recovery. Pass the dedicated test-account checks across contracts and document operating procedures. | 9–14 days |

Estimate **37–55 engineer-days** for the first release, subject to the feasibility results and Gate
test account access. Data/backtest and service work can overlap after the run and event contracts
are agreed. Gate’s official WebSocket SDK documents a futures testnet configuration. The exact
REST and WebSocket pair, market availability, credentials, and account profile still require
environment verification. If that environment is unavailable, replay and shadow can proceed while
live-test acceptance remains open. [Gate SDK testnet configuration](https://github.com/gate/gatews/blob/master/python/gate_ws/client.py)

- **Environment isolation is fixed.** Keep backtest, shadow, and test credentials and order paths
  separate. Treat a release that can reach production order endpoints as a new decision.
- **Exchange evidence governs order and cost state.** Use Gate’s confirmed outcomes for real test
  orders and timestamped rates for shadow costs. Display unknown and incomplete results as such.
- **Comparable research is required.** Share strategy code across modes and preserve the input
  manifest and fill assumptions with every result.
- **Proposed implementation choices.** Single-host deployment, the four-contract universe, strategy
  frequencies, one account profile, and initial service targets are open to adjustment after the
  feasibility work. Start with a proposed 15-minute fee refresh and one-hour freshness limit. Before
  running tests, set the acceptable bar delay, hedge deadline, exposure imbalance limits, and
  account size, notional, loss, and order-rate caps. Confirm the supported test margin profile.
  Compare historical funding marks against Gate’s available data and document timestamp precision.

The first release defers spot, hedge mode, multi-venue routing, order-book queue simulation,
multi-user tenancy, and distributed backtests. Production enablement has its own acceptance
review for limits, credentials, recovery, and operator procedures.
