# Gate Trading Desk

The desk opens on **Strategies**. Import and validate trusted local strategies here, then
choose **Backtest** for a historical scenario or **Shadow** for paper execution on live
inputs. You can upload a single Python file directly from the browser. Each paper session
manages its own feeds.

**Node & testnet** controls the separate Nautilus market-data and Gate testnet workers.
The dashboard sends run status to the browser through Server-Sent Events.

For NAS deployment, see the [Synology setup guide](SYNOLOGY.md).

## Run locally

Run from the repository root. Skip the first command if `python/.venv` already exists.

```bash
uv venv --python 3.14 python/.venv
uv pip install --python python/.venv/bin/python -r gate_dashboard/dependencies.txt
python/.venv/bin/python -m gate_dashboard
```

On Windows, use `python/.venv/Scripts/python.exe`. Open [the local dashboard](http://127.0.0.1:8765).
The server binds to loopback. Use `--port` to choose another port. `GATE_DASHBOARD_STATE` selects
the directory for the local SQLite journals and defaults to `~/.gate-dashboard`. Use the same
directory whenever operating the same dedicated test account to preserve order identity.

Closing the browser leaves the server running. To stop it, close the dashboard tabs,
press **Ctrl+C** once in the server terminal and wait for `Application shutdown complete.`

## Upload a strategy

**Only use code you trust.** Validation executes Python with the dashboard process's
permissions, including access to local files and credentials. The checks verify the
strategy interface and accounting behavior. They do not sandbox Python.

1. In **Strategies → Import strategy**, choose one self-contained UTF-8 `.py` file up to
   1 MiB. It must export [`build_strategy()`](#interface-version-1). Use a filename
   starting with a letter and up to 64 letters, digits, hyphens or underscores before
   the extension. The server must already have any required dependencies.
2. Paste the upload code shown in the server terminal at startup. It also lives in
   `strategy-imports/upload.key` under `GATE_DASHBOARD_STATE` and changes on each
   restart. Keep this code private.
3. Select **Validate and import**. On success, choose **Backtest** or **Shadow** beside
   the variant, configure its parameters and start the run. Backtest requires a
   [replay function](#support-historical-replay).

The dashboard saves validated scripts in `strategy-imports/scripts.sqlite3` in its state
directory. Enabled uploads are checked again on startup.

### Manage uploaded scripts

In **Strategies**, stop any active backtest or shadow session for the upload before
making a change. **Replace** and **Delete** both require the current upload code.

- **Replace** opens a file picker. Choose the new script, confirm replacement and select
  **Validate and replace**. The dashboard keeps the original library filename and
  activates the new script only after it passes validation. If validation fails, the
  previous script and its activation state stay intact.
- **Delete** removes the saved script after you select **Delete permanently**. It leaves
  backtest reports, shadow journals and cached market data intact. To see earlier runs
  in the dashboard again, import a strategy with the same variant IDs.
- **Unload** deactivates the script and keeps it available for later import.

If a different browser tab has replaced the script, refresh the library before continuing.

If you see **Unknown strategy action**, the browser may have loaded new controls while
the server is still running older Python code. Stop any active tests, close the dashboard
tabs and restart the server with the same state directory. Reopen the page and use the
new upload code.

## Optional strategy repository

Use a repository for multi-file packages, custom JavaScript views or report files.
Uploads cannot replace repository entries.

Place the strategy in `strategies/example.py` in the external repository. The filename
must match the name in `strategies/dashboard.toml`. A single file requires no
`__init__.py`. Existing packages with `strategies/example/plugin.py` are also supported.
Use one layout per name. Allow the file with the following entry.

```toml
[plugins.example]
enabled = false
```

Run these commands from the NautilusTrader checkout. Substitute your own trusted repository
path to load other strategies.

```bash
python/.venv/bin/python -m gate_dashboard --strategy-root ../TestStrategy --validate-strategies
python/.venv/bin/python -m gate_dashboard --strategy-root ../TestStrategy
```

The first command validates every listed package offline and exits. The second imports
packages marked `enabled = true` at startup. In **Strategies**, select **Validate** to
preview a package or **Import** to check and activate it. **Revalidate** checks a loaded
package without replacing active sessions. **Unload** leaves the manifest unchanged.
Restart after editing repository code or the manifest.

## Interface version 1

Export a synchronous `build_strategy()` that returns a
[`StrategyPlugin`](strategy_imports.py) with `api_version=1`, a display name, a mapping
of variant IDs to labels, a session factory and an offline check. The
[unit test fixture](tests/test_strategy_imports.py) shows the minimum registration and
session lifecycle in `example()` and `ExampleSession`.

- Identifiers start with a lowercase letter and use up to 64 lowercase letters, digits or
  underscores. Variant IDs must be unique across imported packages.
- `validate()` runs synchronously without network access. Return `None` on success or raise
  an exception for invalid data, model parameters or decisions.
- `create(variant, store)` builds a fresh, flat [paper session](strategy_imports.py) and
  journals its initial state via `store.append(snapshot, kind, payload)`. The dashboard passes
  the variant ID and a [ShadowStore](shadow.py). Start public data processing only in the
  session's asynchronous `run()`. The synchronous `stop()` must work before or during the run,
  release resources, mark it closed and journal the stopped state.
- `create_configured(variant, store, options)` builds a session with the selected parameters.
  Validate relationships between parameters before opening a journal entry. Raise
  `ValueError` for incompatible settings.
- `snapshot()` returns the session identity, UTC start in milliseconds, state, reason,
  symbols, positions, fee rates, equity, net P&L, commission, funding and fill and settlement
  counts. Use exact values for money. See the [working test session](tests/test_strategy_imports.py)
  for the field names and lifecycle checks. Each validation uses a temporary SQLite journal.
- Optional `view`, `reports` and `metrics` expose a JavaScript view, named JSON or CSV files,
  and per-run statistics. The browser can request only configured package names and declared
  assets.

### Declare runtime parameters

Pass a dictionary of [StrategyParameter](strategy_imports.py) definitions as `parameters`
on `StrategyPlugin`. Supply `create_configured` whenever the dictionary has fields.
Both forms build controls from this declaration. All values and bounds are strings,
so decimal inputs retain their precision.

```python
from gate_dashboard.strategy_imports import StrategyParameter

parameters = {
    "contract": StrategyParameter(
        label="Contract", kind="choice", choices=("BTC_USDT", "ETH_USDT"), default="BTC_USDT"
    ),
    "limit": StrategyParameter(
        label="Position limit", kind="integer", minimum="1", maximum="10", default="2"
    ),
    "size": StrategyParameter(
        label="Size", kind="decimal", minimum="0.05", maximum="1", step="0.05", default="0.20"
    ),
}
```

Use the same identifier rules as for variants. A `boolean` takes `"true"` or `"false"`.
A `text` field accepts nonblank strings of up to 256 characters. Numeric values use plain
decimal notation. Bounds are inclusive. Steps start at the minimum or zero when omitted.
The server fills omitted keys from defaults and rejects unknown keys and out-of-domain
values before starting a run. The worker checks the resolved values again. The configured
factory receives the defaults during offline validation.

Use `parameters={}` for a fixed configuration. Leaving the declaration unset preserves
the original version 1 custom controls named `option.<key>` on `shadow-form` or `backtest-form`.
Those plugins must validate their own option strings. Keep secrets out of run settings.
The dashboard includes settings in request URLs and local run records.

### Support historical replay

Register a synchronous `backtest` function on `StrategyPlugin` to enable Backtest. Plugins
without it remain available in Shadow. Validation checks that the function accepts one
[BacktestRequest](strategy_imports.py). The cancellable worker passes the selected `variant`,
`scenario`, resolved `options`, and UTC epoch seconds `start` (inclusive) and `end` (exclusive).
It strips Gate environment variables and checks the returned report on each replay.

Start flat, apply commissions, slippage, and funding in the simulator, and close all positions by
the end of the window. Return a dictionary with the following fields.

- `curve` contains increasing UTC seconds `t` and net equity `c`. Include both exact endpoints
  and hourly and daily UTC closes for the risk metrics.
- `trades` contains closed trades with `symbol`, `side`, `reason`, `opened`, `closed`, `fee`,
  `funding`, and `net`. Use UTC seconds, positive costs, and signed funding. Include two-sided
  notional `volume` for turnover. Use `Decimal`, decimal strings, or integers for amounts.
- Optional `taker_rate` and `slippage_rate` are fractions per side. Optional `stress_net` gives
  the net USDT result of a second simulation at 15 basis points total cost per side.

The worker checks that total trade P&L matches the equity change within 0.00000001 USDT.
It computes the metrics without charging fees again.

### Read historical inputs

Use `request.history` inside the backtest. The worker opens `history.sqlite3` in the dashboard
state directory. All strategies and scenarios running against that directory share the same
public data. The following calls use the scenario window by default.

```python
symbol = request.options["contract"]
terms = request.history.contract(symbol)
bars = request.history.bars(symbol, "15m", start=request.start - 86400)
settlements = request.history.settlements(symbol)
```

- `contract` pins the first available Gate contract specification. The snapshot records one
  set of terms for the study. It does not reconstruct historical fee schedules.
- `bars` returns a dictionary of [MarketBar](portfolio.py) values by UTC opening second.
  Intervals are `5m`, `15m`, `1h` and `4h`. The database retains five-minute observations.
  Aggregation uses complete, aligned intervals with positive traded volume. Zero-volume
  observations stay cached and are excluded from traded bars.
- `settlements` maps scheduled UTC seconds to decimal `(rate, mark)` pairs. Missing marks
  use the close of the preceding 15-minute Gate mark candle. An unresolved mark or
  missing scheduled rate fails the replay.
- Both series accept optional `start` and `end` in UTC seconds. Warm-up may precede the
  scenario. Reads cannot extend beyond its end or include an open candle.

The reader checks SQLite first, fills gaps from the read-only [archive](../shared_data/README.md)
when available, then requests missing inputs from Gate's public API. Each completed page
survives cancellation. Missing candles cause an error and remain eligible for retry.
The report shows the number of inserted database records and public requests made through
this reader. Older plugins can still use `request.data_root` for frozen research files.
Direct file reads and a plugin's own network requests bypass the reader.

## Backtests and shadow runs

### Historical scenarios

All windows end at **2026-12-14 00:00 UTC**, exclusive, the cutoff of the archived study.
The one-year and two-year windows stay fixed for reproducibility.

| Scenario            | ID       | Start (UTC)      |
| ------------------- | -------- | ---------------- |
| 1 year              | `1y`     | 2025-12-14 00:00 |
| 2 years             | `2y`     | 2024-12-14 00:00 |
| Since BTC ATH       | `record` | 2025-10-06 18:55 |
| Since BTC cycle low | `cycle`  | 2022-11-21 21:50 |
| Binance 10/10       | `crash`  | 2025-10-09 21:15 |

The cycle low is the BTC low between the two highs used by the study. The Binance window starts
24 hours before the October 10 event, matching the previous comparison. Each strategy starts
at its first eligible signal boundary at or after the selected time.

The P&L chart shows net equity minus starting capital in USDT. The report includes fees,
funding, net return, drawdown, Sharpe ratio, volatility, APY, turnover, and holding times.
Risk metrics use UTC daily closes, a 365-day year, and a zero risk-free rate. A dash indicates
an unavailable metric. Use **Completed runs** to reopen a result or **Download JSON** for the
curve, settings, and full trade ledger.

### Shadow execution

A variant can have one active session. Stop it before changing its parameters. A second
variant can run independently. Select **Recorded runs** to inspect an earlier session.
The equity chart, fees, funding, positions and journal refer to the displayed run.
The dashboard saves the resolved options with its snapshots, records equity at journal
events and samples active sessions each minute in `runs.sqlite3`. Older journals retain
their available samples. Restarting the server marks unfinished sessions as interrupted.

The dashboard and testnet CLI read `gate_dashboard/.env`. Keep the file owner-readable only
(`chmod 600 gate_dashboard/.env` on Unix). Process environment values override file values.
`GATE_FEE_KEY` and `GATE_FEE_SECRET` configure the optional account fee lookup. Use a
read-only profile. Each imported strategy defines its own execution and cost model.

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
orders.

## Native sandbox check

The command below runs the BTC and ETH order lifecycle in a Nautilus `LiveNode` configured
with `SandboxExecutionClient` and public Gate market data. It uses simulated balances, requires
no credentials, and verifies the local cache ends with zero open orders and positions.

```bash
python/.venv/bin/python -m gate_dashboard.sandbox_smoke
```

## Verify the implementation

```bash
bash scripts/strip-adapter-env.bash python/.venv/bin/python -m unittest discover -s gate_dashboard/tests
```

The suite includes the [test-only strategy](tests/test_strategy_imports.py), offline import
and parameter validation, market-history gap filling, replay accounting, journal recovery
and native execution fixtures.
