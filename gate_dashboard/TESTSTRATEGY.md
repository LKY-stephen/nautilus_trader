# Using the Rust target executor from TestStrategy

## Choose a strategy root

The TestStrategy checkout contains 20 historical version 2 plugins with 23 variants.
Select a variant ending in `_native` to run the Rust target executor.

- For a desk with Shadow sessions, use `--strategy-root ../TestStrategy`. Its manifest
  also enables the original version 1 packages. The saved variant, source and parameters
  must still match to resume an existing journal.
- For historical studies alone, extract `research/native/strategies.zip` into an empty
  directory and use that directory as the strategy root. The bundle contains its own
  `strategies/dashboard.toml`. Avoid importing a second copy of an enabled package.

## What to import

```python
from decimal import Decimal

from gate_dashboard.execution import Contract, MarketBar, Signal, TargetStudy, Weights
from gate_dashboard.execution import market_data, replay_targets
from gate_dashboard.strategy_imports import BacktestRequest, StrategyPlugin
```

[execution.py](execution.py) supplies the Python interface to the compiled
[TargetAccount](native/src/targets.rs). The dashboard launches both using the same
high-precision Rust build. Use these public imports from TestStrategy. Leave private
extension loading, order submission and the account in the desk.

| TestStrategy owns | The desk owns |
| --- | --- |
| Signals, selection, lookback, rank, decision time and delay | Candle clock, scheduled funding, order timing and final close |
| Signed weights or USDT exposures and a reason | Contract multiplier, quantity increments, sizing, risk checks and matching |
| Strategy-specific exit decisions and parameter definitions | Native account, fees, positions, equity marks, drawdown stop and reports |

A version 2 target plugin is **historical research only**. Keep version 1 running under
its existing ID for paper sessions until its execution and funding tests pass on a
paper venue. The target API cannot route orders to Gate.

## Maintain the generated plugins

Change the maintained sources in TestStrategy under `research/native/`. The common
registration and callback code lives in `common.py.in`. The family templates are
`basket.py.in`, `hourly.py.in`, `allocation.py.in` and `btc_eth.py.in`. The exporter
also reads the original research sources and frozen inputs. Run
`python -m research.native.export` from TestStrategy using the matching desk environment
when regenerating the standalone files, manifest section and bundle. See the sibling
`research/native/README.md` for the inputs and rebuild commands.

For a standalone example, see [target_weights.py](examples/target_weights.py).
The following rules describe a basket such as `bg04213_native`.

1. Keep `targets(history, **options)`, the 61-day closed Binance panel, Gate mappings,
   eligibility rules, rank tie breaks, and the strategy's rebalance calendar. Preserve
   the configured anchor and holding interval. For archived rankings, call the existing
   ranking-to-weights function on the row available at the decision time.
2. Implement a decision object with
   `close(self, timestamp, frame, *, active, enabled)`. Times are UTC seconds.
   `frame` contains the just-closed Gate candles. `active` indicates an open position.
   Consume warm-up data while disabled. The executor ignores disabled actions.
3. Freeze the decision at the configured cutoff. For a five-minute delay, store the
   weights at 00:00 and return them at 00:05 using five-minute candles. The executor
   uses the open stamped 00:05. The [example](examples/target_weights.py) demonstrates
   this timing. Use only the data available at 00:00 to rank candidates.
4. Return `None` to leave the current portfolio unchanged, `Weights({}, "Exit")` to
   flatten, or the **complete** desired book. Omitted holdings close. Convert signal
   output once at the decision boundary.

```python
def basket_action(closed_panel, signal_options):
    weights = targets(closed_panel, **signal_options)
    return Weights(
        {symbol: Decimal(str(weight)) for symbol, weight in weights.items()},
        "Scheduled rebalance",
    )
```

A weight of `Decimal("0.015")` targets 1.5% of pre-trade equity. Negative values
short. For fixed USDT targets use `Signal({"BTC_USDT": Decimal("150")}, "Entry")`.
The executor handles conversions to contracts. Never multiply by the multiplier or
account balance a second time. A decision object can implement
`acknowledge_entry(open_time)` to update a pair model after an accepted entry.

For exits based on account performance, the decision object can implement
`observe_account(timestamp, equity, accepted)`. The desk calls it before
`close` for each trading candle, after marking that candle and before applying
the native drawdown or final close. Both balances are Decimals. `accepted` is
the pre-trade equity at this candle's open if the venue accepted a target,
including a flat or unchanged book. It is `None` on idle or rejected opens.
Use it to commit pending signal state. The callback never runs during warm-up.

## Register a new study

Use `StrategyPlugin.targets` with a synchronous factory. Construct fresh decision
state for each run. The [bundled portfolios](strategies/gate_portfolio.py) use this
same registration. The dashboard supplies `slippage_bp` and executes the base and
stress venues independently. Give each new package and variant a distinct identifier.

The TestStrategy exporter gives both `market_data` and `TargetStudy` the same warm-up
of two execution bars. The signal archive supplies any longer lookback. Pass only
the signal and schedule parameters to the strategy. A legacy all-in
`switch_cost_bp` covers different costs from the synthetic half-spread and Gate fee.
Leave fees, funding, drawdown accounting and final liquidation to the venue.

## Updating older scripts

| Previous interface | Current entry point |
| --- | --- |
| `CandlePortfolio.apply` or `simulate_portfolio` | Return the complete book from `close` and run `replay_targets(study, start, end)`. Read `trades`, `position_snapshots` and the full `curve` from the result. |
| `gate_dashboard.backtest` candle and RSI helpers | Select the bundled `gate_rsi` plugin. Under the Rust host, `gate_dashboard.engine.run_catalog(path, symbol, slippage)` runs both costs. |
| `load_history` | Use `market_data(request, symbols, step)` with the worker's history or supply a complete archive. |
| Portfolio module imports of instrument or market types | Import `Contract`, `MarketBar` and `Signal` from `gate_dashboard.execution`. |
| `portfolio.portfolio_inputs` | Import `portfolio_inputs` from `gate_dashboard.native_catalog` when writing a catalog. |
| `native_replay` delivery counts in saved portfolio replays | Read the archived bar and funding counts in `manifest`. The catalog reader verifies the paired marks before execution. |

## Inputs and execution rules

`market_data` reads the worker's Gate history. It supports 300, 900 and 3600 second
steps. Its default warm-up is three days. Keep the separate signal history needed by
BG04213. When changing the Gate warm-up, pass the same duration to `market_data` and
`TargetStudy`. Dashboard backtests use only the local history database and
[market archive](../shared_data/README.md). Include warm-up in the stored data.
The worker can rebuild the study after moving the start past a contract launch
or clipping the end to the first uncovered interval. Derive signals and exits
from the supplied dates on each call. Keep the decision history independent of
the execution window.

Custom archives also support a 30-second step for delayed pair orders. Supply
real, aligned 30-second OHLCV bars, including warm-up. The five-minute public
reader cannot reconstruct a subminute open.

For a custom archive, supply a dictionary keyed by Gate symbol. Each entry holds
`(Contract.historical(spec), bars, funding)` from `gate_dashboard.execution`.
`bars[open_second]` is a `MarketBar(open, close, high, low, volume)` with exact
Decimal fields. `funding[boundary_second]` is a `(rate, mark)` pair for each settlement.
The dashboard requires a complete aligned window with priced candles, tick size,
multiplier, size limits and taker rate. Sparse daily rankings, aggregated funding cash
and a returns series cannot reconstruct those inputs.
Use a flat prior close with zero volume only for a verified no-trade interval.
Target rebalances require volume in every held and requested contract. A missing
timestamp without independent evidence still ends the continuous window.

For an offline replay of already prepared data, call
`replay_targets(study, start, end, slippage=Decimal("0.0002"))`. This returns the
raw equity curve, trades and post-action holdings for one venue. The registered
dashboard worker also archives inputs, runs a fresh 15 bp stress venue and produces
the validated report. Slippage here is a fraction per side, while the dashboard
setting is in basis points.

- The first eligible opening time is rounded up to the bar grid. Funding at an
  opening boundary applies before new orders. The end is exclusive.
  Settlement marks price funding. Each new executable quote values the
  portfolio, including after a funding payment.
- The synthetic book uses the contract's maximum size and rounds quotes outwards to
  whole price ticks. The executor sizes each leg at its executable side. A leg that
  cannot meet the minimum or is more than 10% from target rejects the rebalance.
  An existing same-direction leg within 10% stays open. Replacements close before
  new entries. This model can produce different turnover from a delta-only book.
- At a price of one tick, a positive half-spread rounds the bid down to zero.
  The replay values open longs at one tick and open shorts at two ticks. Both sides
  have zero size. The report counts these valuations in `valuation_only_marks`.
  Entries and exits still require a valid executable quote, including stop orders
  and the final close.
- The stop observes native equity at each trading candle close. When a stop triggers,
  the venue closes exposure and blocks new entries for the remainder of that run.
  A stop fraction of `None` disables it. Base and stress have independent peaks.
  Drawdown uses the full close series before the dashboard samples hourly points.
- For BTC–ETH pairs, preserve the hedge delay and test rejection of one leg, stale
  quotes, partial fills and unhedged timeouts separately. For allocations, keep
  returns-only analytics separate. Submit signed, netted contract targets only when
  the underlying dated positions and prices are available.

## Verify from the NautilusTrader checkout

Use the [project environment and matching Rust build](README.md#run-locally). Rebuild
the profile selected by the launcher after pulling Rust changes. The release profile
takes precedence over debug.

```bash
export PYO3_PYTHON="$PWD/python/.venv/bin/python"
cargo build --locked --release --manifest-path gate_dashboard/native/Cargo.toml
python/.venv/bin/python -m gate_dashboard.native -m unittest gate_dashboard.tests.test_native_desk gate_dashboard.tests.test_execution_consistency
python/.venv/bin/python -m gate_dashboard --strategy-root ../TestStrategy --validate-strategies
work=$(mktemp -d)
python/.venv/bin/python -m zipfile -e ../TestStrategy/research/native/strategies.zip "$work"
python/.venv/bin/python -m gate_dashboard --strategy-root "$work" --validate-strategies
export PYTHONPATH="$PWD/../TestStrategy:$PWD"
python/.venv/bin/python -m gate_dashboard.native -m unittest research.native.test_native
python/.venv/bin/python -m gate_dashboard.native -m research.native.verify --output "$work/checks.csv"
cmp "$work/checks.csv" ../TestStrategy/research/native/checks.csv
```

Validation executes trusted code. Use [the dedicated research mode](README.md#separate-strategies-from-account-credentials)
under an account without access to credential files. The verifier uses the local archive.
Inspect `first_gap_14d` and `seconds` in the results. A short window can verify order
timing without covering funding, a drawdown stop or a full holding period. A matching
CSV establishes reproducibility only for the listed windows and sizes.
