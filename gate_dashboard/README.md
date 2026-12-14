# Gate Trading Desk

Run a local dashboard for Gate USDT and USD1 perpetuals. The market view streams prices, closed
candles, funding, and one-hour RSI. The basis view compares the BTC, ETH, and SOL USDT and USD1
contracts after currency conversion. The operations view controls separate Nautilus market-data
and Gate testnet reconciliation workers.

The local implementation streams dashboard snapshots through Server-Sent Events. Gate market
data arrives over WebSockets. The public node and testnet worker use the v2 `LiveNode`,
and portfolio backtests verify archived data delivery with `BacktestNode`. Portfolio P&L uses
the candle model for historical runs and the quote-and-trade matcher for shadow runs. Gate
testnet order execution uses the native adapter.

## Run locally

From the repository root, install the dependencies in the project's Python environment. The
dependency file pins the v2 wheel used for the feature tests.

```bash
uv venv --python 3.14 python/.venv
uv pip install --python python/.venv/bin/python -r gate_dashboard/dependencies.txt
python/.venv/bin/python -m gate_dashboard
```

On Windows, use `python/.venv/Scripts/python.exe`. Open [the local dashboard](http://127.0.0.1:8765).
The server binds to loopback. Use `--port` to choose another port. `GATE_DASHBOARD_STATE` selects
the directory for the local SQLite journals and defaults to `~/.gate-dashboard`. Use the same
directory whenever operating the same dedicated test account to preserve order identity.

## Backtests and shadow runs

- **RSI scalping.** A 14-period Wilder RSI on closed hourly bars permits longs at 55 or above
  and shorts at 45 or below. The signal is a five-minute RSI pullback. An adverse move or lost
  trend biases the position toward an exit, and a range shock pauses new entries. The run starts
  with 10,000 USDT and caps entry size at 1,000 USDT notional.
- **BTC–ETH pairs.** Uses a rolling log-price regression and an outlying spread residual to
  enter opposing legs. The model exits on convergence, an adverse spread, or a time limit.
- **Cross-sectional momentum.** Ranks four contracts by four-hour return and targets equal
  USDT exposure long the strongest and short the weakest. Rebalances wait for aligned
  15-minute bars from all four instruments.

Historical runs use simulated candle fills, Gate’s published taker schedule, funding settlements,
mark candles, and a slippage assumption. The portfolio runs also include a higher-slippage case,
per-contract attribution, an input manifest and output checksum in the JSON export. The 90-day
window includes a 30-day holdout summary. Candle replays model both sides as taker fills because
candle lows and highs alone cannot establish maker fills or queue priority.

The dashboard runs backtests in a cancellable child process that receives no Gate credentials.
Portfolio runs archive their Gate inputs under `catalogs/<catalog-id>` in the local state
directory. A Nautilus `BacktestNode` verifies delivery of the archived bars, marks, and funding
records. The cash results use the documented candle execution model.

New portfolio catalogs also retain the exact candle execution inputs, including decimal prices
and contract fee parameters. The command below replays a saved catalog offline. Its
`output_sha256` can be compared with the dashboard export.

```bash
python/.venv/bin/python -m gate_dashboard.portfolio pairs /path/to/catalogs/catalog-id
```

Use `momentum` for the cross-sectional strategy. The replay checks each archived input checksum
before regenerating the signals, fills, funding, and P&L. Older catalogs require a fresh backtest
to save the additional replay inputs.

A new backtest charges funding to the position held immediately before the scheduled settlement.
Catalogs created before this timing correction replay with their original input timestamps.

A 90-day Gate replay reproduced both saved strategy reports exactly. BTC–ETH pairs closed 620
legs for −979.19 simulated USDT, including −334.57 USDT in the final 30 days. Cross-sectional
momentum closed 1,764 legs for −3,510.43 USDT, including −1,131.72 USDT in the final 30 days.

The pairs and momentum shadow runs use live Gate quotes and trades. A simulated maker order needs
a public trade through its price. Taker fills use available top-of-book size. The shadow strategy
checks fee freshness, portfolio equity and hedge deadlines. Run events and position snapshots are
stored in SQLite and available after reconnect or restart. A restart records an interrupted run.
Before a rebalance, the matcher checks depth for each closing and opening leg and preserves the
existing positions when replacement depth is insufficient. If execution stops after one leg has
filled, the matcher attempts to flatten and keeps entries paused until the exposure is resolved.
Each run also records public ticks and strategy decisions to bounded, compressed segments under
`tapes/<run-id>` in the state directory. The [shadow replay module](shadow_replay.py) replays
recorded decisions through the same quote and trade matcher. A tape with dropped events is
incomplete and the dashboard reports its gaps.

The dashboard and testnet CLI read `gate_dashboard/.env`. Keep the file owner-readable only
(`chmod 600 gate_dashboard/.env` on Unix). Process environment values override file values. The
dashboard detects new credentials for account lookups and new workers. In-flight shadow runs retain
their original fee profile.

Configure `GATE_FEE_KEY` and `GATE_FEE_SECRET` for authenticated maker and
taker rates. Use a read-only production credentials profile with futures fee access. When a
required contract lacks current rates, the shadow run records that condition and pauses new entries.
Shadow funding uses Gate's settled rate, the position immediately before the scheduled boundary,
and the close of the last 15-minute Gate mark candle as the settlement price estimate. A delayed
settlement or missing mark pauses new entries and flags the affected leg and portfolio totals until
the original settlement can be posted once. See the [Gate fee endpoint](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#get_futures_fee).

The shadow worker refreshes the projected schedule and polls settled history independently.
It can detect a published settlement that arrives before the previous forecast. If an earlier
settlement remains unresolved while the strategy held exposure, the worker keeps entries paused.
See the [Gate contract fields](https://github.com/gate/gateapi-python/blob/master/docs/Contract.md).

## Gate testnet

Configure `GATE_TEST_KEY` and `GATE_TEST_SECRET` for a dedicated Gate USDT test account in classic,
single-position mode. The dashboard account view and the testnet worker started by the dashboard
can use read-only credentials. The testnet worker reconciles accounts, orders, fills, and positions
through the native Nautilus execution adapter. It polls authenticated REST for updates and uses
Gate testnet WebSocket market data. Set `GATE_TEST_USER_ID` to trigger earlier REST reconciliation
on private WebSocket notifications. The dashboard can explicitly arm the bounded testnet lifecycle.
The browser never provisions order credentials or supplies a venue endpoint.
While the testnet worker is active, the connection tab refreshes open orders, positions, and
available balance every four seconds. It requests a final account update when the worker stops.
The same tab displays recent reconciled orders and fills for dashboard-owned testnet orders.
These records live in the testnet SQLite journal and remain visible after a dashboard restart.
The worker can import earlier confirmed orders while Gate still returns them in finished history.

The separate CLI can explicitly arm the BTC and ETH order lifecycle for a funded **testnet** account
with test trading permissions. Use the same journal path as the testnet worker, and keep the test
account flat with no working orders before starting. Set the notional cap for the dedicated test
account. The command places a resting order and cancels it, tries a price-capped IOC fill, and
attempts a reduce-only exit on each contract. The final REST check reports any residual orders or
positions. Ambiguous submissions stay in the journal and suspend subsequent submissions until
Gate confirms their identity.

The worker claims the authenticated Gate testnet account for the local OS user while it runs.
An unresolved submission stays associated with its original journal even if another instance
launches with a different state directory.

```bash
python/.venv/bin/python -m gate_dashboard.testnet_node \
  --journal "$HOME/.gate-dashboard/testnet.sqlite3" \
  --arm-testnet --max-notional 100
```

The testnet adapter uses a fixed testnet order origin. The public and shadow modes cannot submit
orders. The stablecoin basis monitor is read-only.

## Native sandbox check

The command below runs the BTC and ETH order lifecycle in a Nautilus `LiveNode` configured
with `SandboxExecutionClient` and public Gate market data. It uses simulated balances, requires
no credentials, and verifies the local cache ends with zero open orders and positions.

```bash
python/.venv/bin/python -m gate_dashboard.sandbox_smoke
```

The dashboard's paired and momentum shadow runs use their quote-and-trade matcher and Gate
fee and funding ledger. The sandbox check verifies the native execution path with zero simulated
fees.

## Verify the implementation

```bash
bash scripts/strip-adapter-env.bash python/.venv/bin/python -m unittest discover -s gate_dashboard/tests
```

Fixtures exercise the native order lifecycle, timeout recovery, contract-specific cost accounting,
and the RSI and portfolio signal rules. Authenticated Gate testnet validation covered BTC and ETH
submit, cancel, IOC fill, and reduce-only exits. A separate authenticated WebSocket reconnect
reconciled a working BTC order, then REST confirmed that no orders or positions remained.
A separate BTC and ETH lifecycle on the current worker received authenticated order, fill,
position, and balance notifications. The 24-hour shadow acceptance still requires sustained
observation with the live fee profile.

With both shadow runs active, five simultaneous dashboard tabs received updates for four Gate
USDT contracts over 30 minutes. The highest per-tab p95 from server receipt to browser DOM
update was 480 ms, with no page errors. A forced browser disconnect restored the active shadow
run and its recorded fills on reconnect.

### RSI scalping baseline

Each contract was tested independently on Gate history from November 29 at 11:00 UTC through
December 13, 2026 at 11:00 UTC. Each run started with 10,000 simulated USDT. Net P&L includes
the published taker rate, funding, and assumed slippage.

| Contract | Closed trades | Net P&L (USDT) | Max drawdown |
| --- | ---: | ---: | ---: |
| BTC_USDT | 90 | −198.44 | 1.98% |
| ETH_USDT | 70 | −141.10 | 1.41% |
| SOL_USDT | 86 | −135.46 | 1.35% |
| XRP_USDT | 92 | −156.81 | 1.57% |

[Platform proposal](../GATE_TRADING_PLATFORM_PROPOSAL.md)
