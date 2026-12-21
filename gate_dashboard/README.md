# Gate Trading Desk

The desk opens on **Strategies**. Import and validate trusted local strategies here, then
choose **Backtest** for a historical scenario or **Shadow** for paper execution on live
inputs. You can upload multiple Python strategies together in the browser. Each paper session
manages its own feeds.

**Node & testnet** controls the separate Nautilus market-data and Gate testnet workers.
The dashboard sends run status to the browser through Server-Sent Events.

For NAS deployment, see the [Synology setup guide](SYNOLOGY.md).

## Run locally

Run from the repository root with the repository's Rust toolchain, a C/C++ compiler and a
shared CPython 3.14 library with development headers. Skip the first command if
`python/.venv` already exists. The [downstream workspace](native/Cargo.toml) builds the
engine and Python bindings from this checkout in high-precision mode.

```bash
uv venv --python 3.14 python/.venv
uv pip install --python python/.venv/bin/python -r gate_dashboard/dependencies.txt
export PYO3_PYTHON="$PWD/python/.venv/bin/python"
cargo build --locked --release --manifest-path gate_dashboard/native/Cargo.toml
python/.venv/bin/python -m gate_dashboard --strategy-root gate_dashboard
```

The example opts into the [bundled studies](#native-research). Omit `--strategy-root`
for an uploads-only library or select your trusted strategy directory. The launcher uses
the release executable first, then the debug executable. Rebuild the selected profile
after Rust changes. The Python entry point runs the service and workers inside that executable.

On Windows, use `python/.venv/Scripts/python.exe` and set `PYO3_PYTHON` to its absolute path.
Open [the local dashboard](http://127.0.0.1:8765).
The server binds to loopback. Use `--port` to choose another port. `GATE_DASHBOARD_STATE` selects
the directory for the local SQLite journals and defaults to `~/.gate-dashboard`. Use the same
directory whenever operating the same dedicated test account to preserve order identity.

Closing the browser leaves the server running. To stop it, close the dashboard tabs,
press **Ctrl+C** once in the server terminal and wait for `Application shutdown complete.`

### Separate strategies from account credentials

To split the services, use separate OS accounts or containers, separate state directories
and distinct loopback ports. Keep the existing account journal with the accounts service.
Keep the strategy sources and research journals with the research service.

- Launch `python/.venv/bin/python -m gate_dashboard --research-only --strategy-root ../TestStrategy`
  in the research environment. The launcher strips Gate credentials and preserves
  `GATE_DASHBOARD_STATE`. Startup refuses access to a readable dashboard `.env` file.
  Keep other credentials and account files out of that environment as well.
- Launch `python/.venv/bin/python -m gate_dashboard --accounts-only --port 8766` in the
  account environment. This mode skips strategy registration, uploads and Shadow recovery.
  The usual testnet limits and explicit confirmation still apply.

The default combined mode continues to run trusted plugins in the service process.
The two switches do not sandbox Python or isolate other files accessible to the OS user.

## Native research

See [Using the Rust target executor from TestStrategy](TESTSTRATEGY.md) for the mixed
and research-only installations, replacement imports and offline replay checks. A
version 2 [target plugin](examples/target_weights.py) supplies decisions and data.
Rust runs the venue.

If you already use a strategy repository such as `../TestStrategy`, keep your current
`--strategy-root`. In **Strategies → Import strategy**, upload [gate_rsi.py](strategies/gate_rsi.py)
and [gate_portfolio.py](strategies/gate_portfolio.py) individually. Skip this step when
using `--strategy-root gate_dashboard`, which loads both files automatically.

In **Backtest**, select **14 days** and **All strategies** to compare the three bundled
studies. If version 1 backtests are also active, select an individual native strategy to
use **14 days**. The window runs from 2026-11-30 to 2026-12-14 UTC, exclusive of the end.
The studies first load three days of warm-up. The worker reads the local market
database offline. The report gives the actual replay dates and any
adjustments for contract launches or incomplete history.

- [BTC RSI pullback](strategies/gate_rsi.py) updates the Nautilus Wilder RSI on completed
  five-minute and hourly bars. A pending entry checks the next opening quote. Synthetic
  quotes follow open, low, high and close in that order on traded bars. Quiet bars
  advance RSI and funding without entry quotes. Stops and targets trade at available
  quotes. This assumed path can change the outcome when both levels fall inside one candle.
- [BTC–ETH pairs and momentum](strategies/gate_portfolio.py) use the shared fifteen-minute
  signals and submit signed targets to a Rust Nautilus strategy. It checks the sizes of all
  legs before submission and confirms actual exposure after execution. A zero minimum on
  archived decimal-enabled contracts selects a conservative one-contract minimum and step
  until the decimal size is verified.

Both paths use the Rust `BacktestEngine`, simulated exchange, risk engine and portfolio.
The synthetic book offers the instrument's maximum order size on each side. Each quote
rounds the configured half-spread outward to a full tick. The default is 2 basis points
per side. The independent stress run uses 15 basis points per side. Both use the same
configured fee or contract taker rate and settle funding against boundary marks.
Drawdown uses every completed candle.
The chart uses hourly portfolio equity and the final account balance. Saved portfolio
replays restore the requested start, first eligible open and configured half-spread.
Read archived bar and funding counts from the report's `manifest`. The desk verifies the
records once before the two cost runs. Historical execution uses synthetic liquidity
and has no live trading capability.

The compiled RSI uses `StrategyPlugin.native`. Pairs, momentum and migrated TestStrategy
studies use `StrategyPlugin.targets`. The desk also recognizes earlier uploads of the
bundled portfolio plugin. The engine supplies positions and fills. Native reports include
the build and strategy digests, catalog ID, exact trading costs and fill assumptions. Saved
version 1 results remain readable. Perpetual Shadow is disabled for the new registrations
pending sandbox funding support. See the [migration status](RUST_MIGRATION.md).

## Upload a strategy

**Only use code you trust.** Validation executes Python with the dashboard process's
permissions, including access to local files and credentials. The checks verify the
strategy interface and accounting behavior. They do not sandbox Python.

1. In **Strategies → Import strategy**, choose one or more self-contained UTF-8 `.py`
   files up to 1 MiB each. Each must export [`build_strategy()`](#interface-version-1).
   Start each filename with a letter and use up to 64 letters, digits, hyphens or
   underscores before the extension. The server must already have any required
   dependencies.
2. Review the selected files and paste the upload code once for the batch. The server
   prints the code in the terminal at startup. It also lives in
   `strategy-imports/upload.key` under `GATE_DASHBOARD_STATE` and changes on each
   restart. Keep this code private.
3. Select **Validate and import**. The dashboard checks each script in order. Successful
   imports stay active if another file fails. For mixed results, review the reasons
   beside each file and select **View library**. Retry only the failed scripts.
4. Choose **Backtest** or **Shadow** beside the variant, configure its parameters
   and start the run. Backtest requires a [replay function](#support-historical-replay).

Batch imports skip existing packages and all files with conflicting package names.
For example, `My-Book.py` and `my_book.py` have the same package ID. Use **Replace**
on an individual upload to update it. If several scripts define the same variant ID,
the first one that passes validation keeps it.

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
- For [restart recovery](#resume-a-shadow-test), implement synchronous `checkpoint()`
  and `restore(state)` on the session. Return a JSON dictionary with the full account,
  pending decisions, drawdown state and the next unprocessed input. Encode exact amounts
  as strings. The dashboard sets the original ID, start time and state before calling
  `restore` on a newly configured session. Rebuild the account before starting any feed.
  Journal each change with `store.append` so the event and checkpoint commit together.
  Release feed resources when `run()` is cancelled. See the
  [recovery test](tests/test_shadow_recovery.py) for an example.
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
  notional `volume` for turnover. For individual legs, include absolute `quantity`, `entry`,
  `exit`, and `gross` to show fill details. Use `Decimal`, decimal strings, or integers for
  amounts.
- Optional `position_snapshots` records the complete book after all fills at a UTC second.
  Supply one snapshot per action time in increasing order. Match `t` to the trade's
  `opened` or `closed` time. Include an empty `positions` list when flat. Each position
  has a `symbol` and a signed `quantity` or `weight` (a fraction of equity). Negative values
  indicate shorts. Include the positive fill `price` when available.

  ```python
  [
      {"t": opened, "positions": [
          {"symbol": "BTC_USDT", "quantity": "0.01", "price": "80000", "weight": "0.08"},
          {"symbol": "ETH_USDT", "quantity": "-0.2", "price": "2500", "weight": "-0.05"},
      ]},
      {"t": closed, "positions": []},
  ]
  ```

- Optional `taker_rate` and `slippage_rate` are fractions per side. Optional `stress_net` gives
  the net USDT result of a second simulation at 15 basis points total cost per side.

The worker checks that total trade P&L matches the equity change within 0.00000001 USDT.
It computes the metrics without charging fees again.

### Read historical inputs

Use `request.history` inside the backtest. Dashboard replays read only the shared
[research database](../shared_data/README.md). These calls use the scenario window by default.

```python
symbol = request.options["contract"]
terms = request.history.contract(symbol)
bars = request.history.bars(symbol, "15m", start=request.start - 86400)
settlements = request.history.settlements(symbol)
```

- `contract` reads the Gate specification from the local snapshot. Historical fees can
  differ from the snapshot.
- `bars` returns [MarketBar](execution.py) values by UTC opening second for `5m`, `15m`,
  `1h` or `4h`. Aggregation requires every five-minute timestamp exactly once. A carried
  close has zero activity. Use `synthetic` and `reported` in DuckDB to distinguish
  carried prices from actual trades and identify missing exchange rows.
- `settlements` maps UTC seconds to decimal `(rate, mark)` pairs. Both values must
  be available locally. The reader aligns payments within 15 seconds of the hour to
  that hour and preserves later payments in the first five-minute interval.
- Both series accept optional `start` and `end` in UTC seconds. Warm-up may precede
  the scenario. Reads cannot extend beyond its end or include an open candle.

The reader never fills a gap from SQLite, older study files or a network request.

The original V102, V180, V132, V192, G026 and G018 uploads read
[Gate spot history](../shared_data/README.md#gate-spot-history) from the same
catalogue during dashboard backtests. They use four-hour spot closes and USDT
turnover alongside Gate perpetual candles and funding. Choose **1 year** for
the full study. The six uploads pin the original catalogue checksum and spot
responses. Keep the dated catalogue and its tables together. An explicit
`TESTSTRATEGY_GATE_PANEL` still takes precedence. Standalone scripts and custom
downloaders keep their own data loading behavior.

Studies using `market_data` need complete warm-up data after the latest launch and the
snapshot start. A missing candle, rate or mark can shorten the study to the last
complete interval. Missing inputs at the start stop the replay. The report records
adjustments and the flat candle count under `coverage`.

The target executor rejects a rebalance when a held or requested contract has
zero volume. Unrelated quiet contracts still supply prices to the strategy.
The `quiet_skips` count identifies these rejections. The `size_skips` count identifies
proposals where one or more legs could not meet the contract size limits within
10% of the target notional. The `balance_skips` count covers proposed entries with
insufficient free cash after realizing losses or gains on exits and paying the
book's trading fees. Unrealized gains on retained legs cannot fund new orders.
Each check rejects the whole proposal and leaves existing positions in place.
Exit-only proposals remain possible when cash runs low. A strategy can therefore
have decisions and no trades.
The final account close and drawdown stops use synthetic closing quotes, which may
include a carried price. If older candles use a finer increment than the contract
snapshot, the target executor keeps the observed prices and rounds the synthetic
bid down and ask up to the snapshot tick after applying the half-spread.
Selecting a common start from all symbols used later in a run can bias the
evaluation period. It does not change a strategy's training dates.

Use the [shared import and verification commands](../shared_data/README.md#import-and-refresh)
to repair data and republish the catalogue. The standalone `repair_history` utility
only updates separate legacy SQLite studies. Those files cannot repair dashboard replays.
The report counts requests and inserts through the history reader. Plugins that read
files or use their own network clients bypass this reader.

## Backtests and shadow runs

New backtests and Shadow accounts default to **10,000 USDT**. For strategies that
declare a numeric `capital_usdt` parameter, the dashboard uses this amount when the
strategy's limits allow it. You can change **Starting equity (USDT)** before starting
a run. Variant overrides and saved Shadow settings take precedence over the default.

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
Sharpe and annual volatility use UTC daily closes, a 365-day year, and a zero risk-free rate.
When a strategy starts in cash, omitted closes count as zero-return days only through the last
unchanged equity mark at or before the first trade, position snapshot, or allocation. A missing
day during trading leaves daily risk metrics unavailable. Worst hour uses actual equity marks
exactly one hour apart. A daily-only report cannot supply that metric.

Use **Completed runs** to reopen a result or **Download JSON** for the curve, settings, and
full trade ledger. Reopening an older report calculates missing risk metrics from the saved
observations without rerunning the strategy or rewriting its history. The details explain
unavailable values, including undefined Sharpe when daily volatility is zero.

### Trading costs and active dates

- **Trading fee per side (bp)** sets the commission on each fill in native studies and
  compatible Gate target exports. A blank field uses the contract's stored taker rate.
  Enter `0` to disable commission. The desk accepts 0 to 100 basis points in steps of 0.01.
  At 5 bp, a 1,000 USDT entry and an equal exit cost 1 USDT in total.
- **Synthetic half-spread (bp)** moves buys above and sells below the candle price.
  At 2 bp per side the same round trip costs about 0.40 USDT in spread, before tick
  rounding. The stress run changes the half-spread to 15 bp and repeats execution.
- **Funding** uses the position held just before each settlement. A positive rate costs
  longs and credits shorts. A negative rate reverses the cash flows. Expand a trade's
  **Funding settlements** to see the time, fractional rate, mark and signed USDT amount.
  The JSON includes these in each trade's `funding_postings`. The report distinguishes
  available rate and mark pairs from actual postings, and shows paid and received totals.
- **Active trading in Backtest** limits entries to the selected final period on exports
  with this setting. Earlier cash days count toward annualized results. Use `all` for
  the full eligible window. A one-year scenario with `14d` active measures a year with
  only 14 days eligible for trading.

### Compare strategies

In **Backtest**, choose a scenario and leave **All strategies** selected. **Run all** automatically
runs every loaded, validated backtest variant in parallel. As each variant finishes, the table
shows its Sharpe ratio, annual volatility, drawdown, worst and best day, APY, win rate, and
profit factor alongside net P&L, trading fees, signed funding and trade count.
Select a row to review the full report.

- **Shared settings** sets the drawdown stop, decision interval, initial equity, fee and spread
  for compatible strategies. Each interval shows how many variants support it. For example,
  selecting `8h` leaves a daily-only strategy on its own schedule.
- **More shared settings** groups compatible fields such as positions per side and sizing.
  The annual downside target controls sizing independently of the drawdown stop.
- **Individual strategy settings** shows each variant's supported fields and inherited values.
  Enter a value there to override a shared setting. Clear it to inherit again. **Reset settings**
  restores all defaults. The comparison records the effective parameters for each variant.

The drawdown stop is a percentage of peak equity. Set it to `0` to disable it. Each strategy
uses its own observation and execution rules. A loss can exceed the threshold between
observations. For older `altcoins_dynamic_rl`, `altcoins_equal_weight` and
`altcoins_risk_weighted` uploads without a native stop, the dashboard checks completed
equity marks during backtests. On a breach it replays up to that mark, verifies the equity
path and uses the allocation study's free final redemption. The account stays in cash through
the remaining window. The 15 bp stress replay has an independent stop. This compatibility
setting only applies to backtests and leaves the uploaded script and Shadow settings unchanged.

The comparison endpoint accepts `POST /api/backtest/all?scenario=1y` with an optional JSON
object mapping variant IDs to parameter dictionaries. Use strings for parameter values.
Shared `option.<key>` query values apply to every variant declaring the key and must be valid
for each unless overridden in the body. The browser resolves mixed schedules per variant.
For example, `option.trading_fee_bp=3.25` applies 3.25 bp per fill. The body
`{"pairs":{"trading_fee_bp":"0"}}` overrides that fee for the pairs strategy.
The server validates all settings before starting the queue.

The dashboard starts one process per variant up to the available CPU count, with
at least two slots and at most 16. Additional variants start as slots open. The
comparison keeps rows in their original order. Omit the former `workers` parameter
from API requests.

Parallel runs using `market_data` share candles and funding for matching database
readers, symbols, intervals, warm-up periods and replay windows. The first worker
loads each series from the local database. Other workers read the same temporary
files under the dashboard state directory. The desk removes these files after the
comparison finishes or stops. The report records `history.series_loaded` and
`history.series_reused`. Custom readers and legacy archives keep their own loading
rules. Each strategy runs its own signals, orders, costs, risk checks and stress replay.

Select a completed row or use **Show details for** to switch the chart, metrics,
configuration, trade history and download. A failed strategy shows its error and
releases its slot. **Stop** ends all active replays and skips the remaining queue.
Completed reports remain available. **Saved comparisons** lists recent comparisons
for the chosen scenario.

Expand a **Trade history** row to inspect the positions after entry and after exit or
rebalance. The dashboard shows reported holdings or timestamped `allocations` weights,
including cash. For individual long and short trades it can also reconstruct the open legs
from their timestamps, grouping fills in the same second. A leg is open from `opened`
up to, but excluding, `closed`. The dashboard marks missing details as unavailable.

For the standalone version 1 Binance–Gate basket exports, the isolated worker observes
the primary book at rebalance and records filled quantities, prices and weights relative to
pre-fee equity. This compatibility reader depends on the original exporter layout and
skips capture if a Python profiler is already active. New plugins should supply
`position_snapshots` directly. Rerun older basket reports to capture missing positions.

### Shadow execution

A variant can have one active session. Stop it before changing its parameters. A second
variant can run independently. Select **Recorded runs** to inspect an earlier session.
The equity chart, fees, funding, positions and journal refer to the displayed run.
The dashboard saves the resolved options with its snapshots, records equity at journal
events and samples active sessions each minute in `runs.sqlite3`. Older journals retain
their available samples.

#### Gate spot hedge and directional spread

Select an original **V102, V132, V180, V192, G018 or G026** upload and choose
**Start shadow**. The dashboard recognizes these six files by their source hashes
and supplies the paper session in place of their historical placeholder. Custom
session implementations stay in control of their own execution. This feature uses
public Gate data only and never submits orders. The standalone files are unchanged.

The dashboard shares one feed across these accounts. It uses the
[dated spot and perpetual history](../shared_data/README.md#gate-spot-history)
for the part of the 84-day lookback covered by the archive, then requests the
remaining closed bars and settlements from Gate. The backtest panel override
does not replace current Shadow inputs. Each four-hour close needs all 21 spot
candles, 48 five-minute perpetual observations per pair and priced funding events.
Incomplete data puts the account in **waiting** with its last verified marks.

The first update starts flat. It ranks the pairs through the latest UTC midnight
and sizes the targets at the latest completed four-hour close. The first possible
fill is at the **next four-hour UTC close**. Hedge selection resets every seven
days and spread weights reset every 21 or 42 days according to the upload.
Expand a **spot bar** in the journal to inspect targets, simulated fills and funding.
The spot table displays the close time, both prices and spot turnover in USDT.

The simulation uses the upload's 10,000 USDT allocation, quantity and price
increments, 2 bp slippage, 20 bp spot fee and 7.5 bp perpetual fee. A matched
spot buy and perpetual short require sufficient volume on both markets and execute
together. The directional spread has its own positions. The account retries
unfilled targets at subsequent closes. Funding applies to the existing perpetual
quantities before new fills. Exact decimal sizing rebalances at precisely 15%
spread drift, where a floating-point backtest can round below the threshold.

Recovery restores positions, targets, fees, funding and the last processed close.
The account catches up missed marks and funding without filling during downtime.
It skips fills if a close arrives five minutes late or later. **Stop shadow**
preserves the final marked positions. The historical study's end-of-window
liquidation does not run in Shadow.

#### BTC/ETH options and funding

The separate version 1 TestStrategy exports `btc_eth_option_curvature`,
`btc_eth_option_depth` and `btc_eth_funding_differential` share a local paper feed.
The option strategies use Gate data to choose signals. All three separate exports
simulate Binance perpetual positions. The
[publisher](pair_feed.py) only reads public market data and writes local files.

Some manifests group the two option variants under `btc_eth_options`. That package
reads the same option snapshot and manages its own Gate perpetual positions and
settlements. Use the separate exports for the Binance simulation described below.

Set the same absolute path in both terminals. Start one publisher before 23:58 UTC and
keep it running daily, including days without a position reset.

```bash
export TESTSTRATEGY_BTC_ETH_FEED="$HOME/.gate-dashboard/btc-eth"
python/.venv/bin/python -m gate_dashboard.native -m gate_dashboard.pair_feed --accept-ticker-time
```

In the [isolated research environment](#separate-strategies-from-account-credentials),
start the dashboard with the strategy manifest or [upload](#upload-a-strategy) a trusted
standalone plugin. Select the strategy in **Shadow** to see the last signal, next
settlement, excluded contracts and errors. A heartbeat older than 90 seconds is stale.

```bash
export TESTSTRATEGY_BTC_ETH_FEED="$HOME/.gate-dashboard/btc-eth"
python/.venv/bin/python -m gate_dashboard --research-only --strategy-root ../TestStrategy
```

**Clock choice.** The example explicitly accepts Gate's ticker publication time for
the Greeks. Gate does not provide the separate calculation time in this stream. The
publisher refreshes both chains, requires a boolean activity flag on each contract
and requires ticker coverage for active contracts with eligible 3–10 day expiries.
It pairs each usable ticker with a timestamped book update matching
both prices and sizes in the final minute. It excludes unmatched contracts, rejects
incomplete chains and records event and receipt times in nanoseconds. A local capture
time alone cannot establish freshness.

Depth uses both sides of the book and mark IV. Curvature also requires signed delta.
Neither strategy requires gamma, theta or vega. If a matched ticker omits delta,
the publisher marks the snapshot `depth_only`. Depth can use it while curvature
waits without locking a target. An explicit null or invalid delta is a bad observation.
The publisher checks prices and sizes against each instrument's increments.
Readers check that both sides fit Nautilus precision. Gate ticker quantities must
be whole contracts. Native observations can use the instrument's fractional size step.

Without `--accept-ticker-time`, the command automates funding and settlements only.
For a native source, run a single [PairPublisher](pair_feed.py) in your collector with
the same directory lease as `serve`. Pass UTC midnight in seconds and the complete
collection of `(CryptoOption, QuoteTick, OptionGreeks)` tuples to `stage_native`, then
await `tick()` regularly. Use instrument precision for both prices and both quantities.
The publisher accepts events from 60 seconds before midnight through midnight,
received by publication and strictly before 00:05 UTC.

| Daily file | UTC schedule and contents |
|---|---|
| `YYYY-MM-DD.options.json` | Before 00:05, the frozen chain, Gate perpetual midnight closes for strikes and Binance USDⓈ-M midnight closes for sizing. |
| `YYYY-MM-DD.funding.json` | Before 00:05, the same sizing prices and 21 settled eight-hour rates strictly before midnight. |
| `YYYY-MM-DD.settlement.json` | From 00:05, both Binance five-minute trade closes and signed funding per unit, summed from each settled rate times its own mark through midnight. |

The publisher waits for the collection window to close and saves the midnight chain
atomically in `YYYY-MM-DD.options.pending.json` before fetching references.
Overdue settlements continue during collection. Once Binance sizing prices are
available, the publisher fetches Gate strike references and Binance funding
history independently. If capture fails, the funding signal can still be published.
A restart before 00:05 UTC can reuse the chain after checking its checksum,
date, observations and clock policy. Keep `--accept-ticker-time`
enabled for a pending Gate ticker capture. The publisher removes the day's pending
file after publication or at the cutoff. Shadow reads only the completed daily files.

The publisher installs each complete file atomically and leaves published decisions
unchanged. The dashboard validates the data at each read for the three supported
version 1 TestStrategy exports, including older single-file uploads. Running a script
outside the dashboard uses that script's own reader.

Keep `pair-status.json` with the daily files so restarts retry unpaid dates
in order. A missed signal cannot open a late position. A held account waits for the
settlement to mark and apply funding, even on a non-reset day. The plugins allow new
entries only with a locked signal and a settlement processed before 00:06.

#### Resume a Shadow test

Restart the dashboard with the same state directory, strategy source and feed settings.
After a clean shutdown or crash, compatible active sessions resume automatically from the
last committed checkpoint. Select the strategy in **Shadow** and look for `resumed` in
the journal. The original run ID, settings, positions, costs and history stay together.
**Stop shadow** ends the run permanently. Stopped and failed runs stay closed. Only one
dashboard process can manage the same state directory.

The current TestStrategy allocation, Binance–Gate basket, BTC/ETH and altcoin pair exports have
[recovery support](shadow_recovery.py). The dashboard does not simulate trades during
downtime. Each strategy handles overdue observations and missing feeds. Check the first
fresh marks and funding after a restart.

For an interrupted run, choose **Shadow → Recorded runs** and select the latest run for
that strategy. **Resume shadow** retries restoration with its saved parameters. If the
script changed, load the original version first. Older journals without a checkpoint can
recover only untouched allocation or basket accounts whose schedule can be reconstructed.
Older journals lack a script fingerprint, so check the source yourself before resuming.
If recovery fails, the recorded account remains available for inspection. Select the
blank entry in **Recorded runs** to start a separate test.

#### Fee lookup

The dashboard and testnet CLI read `gate_dashboard/.env`. Keep the file owner-readable only
(`chmod 600 gate_dashboard/.env` on Unix). Process environment values override file values.
`GATE_FEE_KEY` and `GATE_FEE_SECRET` configure the optional account fee lookup. Use a
read-only profile. Each imported strategy defines its own execution and cost model.

## Gate markets in Nautilus

In **Node & testnet → Nautilus market-data node**, select a market. For options, enter an
underlying such as `BTC_USDT` or `AAPL`. Choose **Find symbols**, select a Gate symbol, and start
the node. An empty perpetual symbol keeps the original seven-instrument selection. Other markets
require an explicit symbol. Stop the node before changing markets.

| Market | Product | API v4 path | Nautilus instrument |
| --- | --- | --- | --- |
| Perpetual futures (永续合约) | `futures` | [`/futures/{settle}`](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md) | `CryptoPerpetual` |
| Delivery futures (交割合约) | `delivery` | [`/delivery/usdt`](https://github.com/gate/gateapi-python/blob/master/docs/DeliveryApi.md) | `CryptoFuture` |
| Crypto options (期权) | `options` | [`/options`](https://github.com/gate/gateapi-python/blob/master/docs/OptionsApi.md) | `CryptoOption` |
| Stock options | `stock_options` | [`/stock_options`](https://github.com/gate/gateapi-python/blob/master/docs/StockOptionsApi.md) | `OptionContract` |
| TradFi CFDs | `tradfi` | [`/tradfi`](https://github.com/gate/gateapi-python/blob/master/docs/CFDApi.md) | `Cfd` |
| TradFi stocks | `tradfi_spot` | [`/stock`](https://github.com/gate/gateapi-python/blob/master/docs/StockApi.md) | `Equity` |

The public worker accepts the same product names from the terminal.

```bash
python/.venv/bin/python -m gate_dashboard.native -m gate_dashboard.nautilus_node --product tradfi --symbol XAUUSD
```

For a strategy, use `GateDataConfig(product="options", symbols=(symbol,))` and
`instrument_id(GateProduct.OPTIONS, symbol)` from [instruments.py](instruments.py).
Use one product per node. The public perpetual feed uses WebSockets for direct USDT and the
configured USD1 contracts. Funding applies only to perpetuals. Other products poll REST with a
two-second pause between cycles and a maximum of five instruments per node. Delivery and crypto
options also sample marks and the most recent 100 trades. Bursts can exceed that window.
Stock, stock-option, and CFD prices have no published depth. Public quote ticks use zero sizes
for these products. A closed market or an empty book can leave the node waiting for a quote.

### Simulated orders

Use [build_sandbox_node](sandbox.py) to attach a Nautilus strategy to public Gate data and a
local zero-fee matching engine. For a price-only market, explicitly specify simulated liquidity
per side. For example, the following command uses one simulated share and caps each order at
1,000 USD.

```bash
python/.venv/bin/python -m gate_dashboard.native -m gate_dashboard.sandbox_smoke \
  --product tradfi_spot --symbol AAPL --simulated-quote-size 1 --max-notional 1000
```

The check needs recent two-sided quotes. It cancels a resting order, opens a simulated position
and closes it. Use the current Gate contract symbol for dated products. Stock and CFD sandboxes
use USD. The native equity model takes whole shares. CFDs use underlying units because Gate's
public symbol list omits MT5 contract volume. Stock-option metadata provides an expiry date only.
The instrument uses 16:00 New York time on that date, without early-close adjustments.
The sandbox models fills and position changes. It does not model exercise, assignment, or venue
settlement. The historical funding and basis studies remain perpetual-specific.

### Execution boundaries

- The dashboard's armed check stays on BTC and ETH USDT perpetuals. For a dedicated crypto
  testnet strategy, pass `product="delivery"` or `product="options"` to
  [GateExecutionConfig](nautilus_execution.py) and the exact contracts to `build_testnet_node`.
  Use separate account tags and journals. Only perpetuals support private WebSocket notifications.
  Delivery and crypto-option orders require integer contracts. Crypto-option sales must reduce
  existing exposure. The cap uses the larger of underlying price and option premium times the
  multiplier and absolute contract count.
- The [options fills schema](https://github.com/gate/gateapi-python/blob/master/docs/OptionsMyTrade.md)
  does not guarantee a fee. Native reconciliation requires an explicit trade fee and blocks further
  orders while a fill cannot be reconciled.
- [GateTradFiTestnet](tradfi.py) provides signed REST operations for environments exposing those
  routes. Stock options support day and GTC limits. Stocks support day limits across all sessions,
  including fractional shares where enabled. CFDs use trigger prices and signed quantities in
  Gate lots. The trigger cap checks requested notional and cannot guarantee the execution price.
  Stock options return an order ID. Stocks and CFDs return a task ID. Confirm the actual order
  before cancellation. An uncertain submission must be reconciled before any retry.
- Gate testnet availability varies. The stock, stock-option and CFD routes returned HTTP 404
  during public checks. Use native sandbox execution for these products. No adapter falls back
  to production for orders.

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
python/.venv/bin/python -m gate_dashboard.native -m gate_dashboard.testnet_node \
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
python/.venv/bin/python -m gate_dashboard.native -m gate_dashboard.sandbox_smoke
```

## Verify the implementation

```bash
cargo test --locked --manifest-path gate_dashboard/native/Cargo.toml
bash scripts/strip-adapter-env.bash python/.venv/bin/python -m gate_dashboard.native -m unittest discover -s gate_dashboard/tests
```

The suite includes the [test-only strategy](tests/test_strategy_imports.py), offline import
and parameter validation, market-history gap filling, replay accounting, journal recovery
and native execution fixtures.
