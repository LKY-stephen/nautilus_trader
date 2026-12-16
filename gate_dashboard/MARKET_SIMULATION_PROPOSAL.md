# Proposal for Yearlong Market Simulations

**Status** — Proposal for review. The annual acceptance test has not been run.

A 28-day strategy has only 13 scheduled resets in the desk's last archived year. Running the same
strategy on 10,000 simulated years gives researchers 130,000 scheduled resets while preserving
its calendar, lookbacks and execution delays. For each target, at least 1,000 of those years must
match the observed market closely enough for the intended orders.

**Recommendation** — Start with a synchronized market simulation for Gate perpetuals and their
Binance signals. Compare a simple historical resampling method with one that models changing
volatility and liquidity. Validate the generated market independently of strategy returns. Only
then use the results to judge which weaknesses deserve investigation in forward shadow runs.

## What counts as a round

The requested unit is **one continuous year**. A seed identifies one market shared by all legs,
venues and strategy variants. Initialize once from information available before the year starts.
Carry the generated prices, books, features, pending orders, balances, positions, funding and risk
state through the final timestamp. Never restart at a decision or correct a path with actual prices
from inside the test year. A stop can put the strategy in cash. The market still runs for the year.

Use the desk's [fixed one-year scenario](scenarios.py), in UTC with an exclusive end.

| Phase          | Proposed boundary                    | Permitted use                                                                         |
| -------------- | ------------------------------------ | ------------------------------------------------------------------------------------- |
| Development    | Before 2025-12-14 00:00              | Fit and select generators, estimate scales, choose tolerances and warm up strategies. |
| Evaluation     | 2025-12-14 00:00 to 2026-12-14 00:00 | Compare complete generated years with the same 365 observed days.                     |
| Forward shadow | After the archived evaluation        | Check feed delays, account reconciliation and live fill assumptions.                  |

Training must precede 2026. The last 18 days of 2025 are already in the desk's test window, so
exclude them from fitting. Filter by both event time and when an observation became available.
Exclude training blocks, forward labels, model fits and membership files that cross the cutoff.
Use earlier rolling one-year validation windows where history permits. Record short histories
explicitly. This historical year has already informed strategy selection and exploratory data
checks. It can measure reconstruction quality, but it cannot establish prospective profitability.

I propose **N = 10,000** with a fixed seed list and no early stopping. Reuse the same years
for paired strategy comparisons. Start accounts flat after warming the signal models, just
as the historical desk does. Report actual decisions, changed targets and fills separately.
The number of independent observed test years is still one.

## Which targets need coverage

A target is a venue and instrument together with the strategy's observation schedule, execution
delay, order types and size range. A portfolio also needs a joint test across its legs. Freeze
these requirements before generating paths. Use actual historical holdings only to audit
coverage. Selecting future constituents from the test ledger would leak the answer.

The sibling `TestStrategy` checkout contains the strategy sources and research ledgers. I counted
distinct Gate contracts in the archived year. The last column counts contracts for which the
[local candle archive](../shared_data/README.md) had no positive-volume five-minute bar completed
strictly before the cutoff. Even a complete candle history would still require a separate book audit.

| Strategy              | Default interval | Scheduled resets | Contracts | No earlier traded bar |
| --------------------- | ---------------- | ---------------- | --------- | --------------------- |
| BG04213               | 7 days           | 52               | 233       | 29                    |
| BG00355               | 7 days           | 52               | 306       | 30                    |
| BG05767               | 7 days           | 52               | 262       | 28                    |
| BG06019               | 7 days           | 52               | 305       | 38                    |
| BG08137               | 7 days           | 52               | 197       | 26                    |
| BG08541               | 14 days          | 26               | 177       | 26                    |
| BG08811               | 14 days          | 26               | 172       | 26                    |
| BG06472               | 14 days          | 26               | 178       | 15                    |
| BG06226               | 14 days          | 26               | 227       | 22                    |
| BG07380               | 28 days          | 13               | 137       | 14                    |
| Equal weight          | 28 days          | 13               | 313       | 28                    |
| Inverse downside risk | 28 days          | 13               | 313       | 28                    |
| Dynamic RL            | 7 days           | 52               | 130       | 7                     |

The ten baskets proposed 7,540 legs across 391 contracts. The allocators' underlying order
ledgers add 30 more distinct contracts. **50 of the 421** lack even the earlier traded bar in
this archive. Those counts are a lower bound on data work. Report new listings, missing feeds
and incomplete histories separately. A model borrowed from similar contracts can support a
labeled stress experiment. It cannot establish the missing contract's historical accuracy.

For reproduction, filter `research/binance_gate_screen/results/targets.csv.gz` by `date` and
group `gate_contract` by `id`. For allocations, filter `window_utc_s` in `combined_orders.csv.gz`,
`equal_orders.csv.gz` and `rl_orders.csv.gz` under `research/altcoins/liquidity/results/`. Append `_USDT` to
`contract`. These are underlying demand records from the capacity study. Check the schedule
against `strategies/README.md`, `BINANCE_GATE.md` and `NAUTILUS_ALLOCATIONS.md`. The baskets
anchor on 2024-12-14 and allocations on 2025-01-01. Neither calendar resets at the test boundary.

### What the existing studies can supply

- **Binance–Gate baskets** need up to 103 completed daily rows to warm all ten. Recompute the
  ranked universe from Binance close, low, quote and taker-buy turnover, Gate turnover, trade
  count, last trade and dated eligibility. Freeze targets at midnight before execution at 00:05.
  Check 00:15 separately. The exported rankings, future fills and net returns cannot drive a new path.
- **Allocators** need 366 days of context, three underlying net return streams, liquidity flags
  and, for RL, eight market features delayed by 24 hours. Rebuild the sleeves and liquidity
  filters from each simulated market. Supply the existing `AltcoinAllocationDay` events and
  preserve the frozen policy. Resampling sleeve returns alone can test allocation logic only.
- **Hourly pairs and cross-market research** need separate profiles. Preserve the five-minute
  pair delay, both legs and any hedge timeouts. Option-driven BTC/ETH rules need synchronized
  surfaces, strikes, expiry and funding clocks. Dated contracts need rolls and settlement.
  The cross-market funding controls also use Binance, BNB and LTC. Audit those venue-specific
  targets separately from the 421 Gate contracts above. A policy selected using 2026 outcomes
  must be refit and selected on earlier data for this test or labeled exploratory.
  Do not claim depth validation for price-only products or passive execution without order flow.

The [history reader](history.py) and [catalog writer](native_catalog.py) already cover candles,
contract terms, rates and marks. [Tape replay](shadow_replay.py) can check recorded decisions and
matching. A new market requires recomputing the decisions. The cross-market study's
`confidence/depth.py` already walks displayed levels. Its depth manifest has BTC and ETH files
for 362 of the 365 test days per instrument, with November 7–9 missing. File presence alone
does not certify freshness, adequate size or a valid book at order arrival.

## Why copying old books is insufficient

I checked a simple bound using Gate's [public hourly order books](https://download.gatedata.org/futures_usdt/orderbooks/202412/SOL_USDT-2024121400.csv.gz).
For each symbol I compared 53 Saturday opening images from 2024-12-14 through 2025-12-13
with the 48 available openings out of 52 test Saturdays. January 31, October 24, October 31
and November 7 returned HTTP 404 for all four symbols. These are midnight images, five minutes
before the basket execution time.

To reproduce this check, use `futures_usdt/orderbooks/YYYYMM/SYMBOL-YYYYMMDD00.csv.gz`
with the full Gate name. Sum contracts across the best ten levels of the initial `set` image
on each side, taking positive quantities as bids and absolute negative quantities as asks.
Count a test date if **any** earlier image for that symbol matches both sums within 25% of
their observed values. Ignore prices and give each date the best possible historical choice.

| Instrument | Test openings with any compatible earlier book | Compatible pairs out of 2,544 |
| ---------- | ---------------------------------------------- | ----------------------------- |
| BTC_USDT   | 31 of 48                                       | 44                            |
| ETH_USDT   | 33 of 48                                       | 60                            |
| SOL_USDT   | 5 of 48                                        | 9                             |
| XRP_USDT   | 12 of 48                                       | 33                            |

Even choosing with hindsight, copying raw sizes cannot match 80% of those weekly checkpoints
for any of the four under this tolerance. This bounds one simple method at midnight. It gives
no annual hit rate or execution-time fill evidence. It motivates modeling the quantity on each
side conditional on current liquidity and price. The 25% tolerance is a proposal for review.

## How to generate a year

1. **Build one clock and one panel.** Align dated instrument definitions, listing status,
   cross-venue mappings and contract multipliers. Keep exchange time and receipt time. Collect
   snapshots plus ordered updates around decisions, arrival, retry, stop and liquidation times.
   Track sequence gaps and stale books. Missing observations stay unknown. Five-minute volume
   cannot supply displayed liquidity.
1. **Establish a baseline.** Resample contiguous training blocks with replacement, drawing one
   calendar index for the entire panel. Apply returns to simulated prices and translate book
   ladders by whole ticks. Carry inventory and orders over block boundaries. Compare 7-, 14-
   and 28-day blocks in development. Truncate only the final block at the year boundary.
   This adapts [Künsch's block bootstrap](https://doi.org/10.1214/aos/1176347265) for joint
   scenarios. It assumes the sampled relationships persist, which the validation must test.
1. **Fit a conditional alternative.** Estimate market, sector and contract returns from
   prior data. Model volatility, cross-venue basis, funding, turnover, spread in ticks, imbalance
   and cumulative depth by side. Estimate typical depth in quote currency by instrument, time
   of week and liquidity regime. For each block, find historical starts with similar trailing
   volatility, spreads and turnover. Draw from those starts using the same dates for every leg.
   For example, a bid side 60% as deep as usual in the source block contributes 60% of the
   simulated state's typical bid depth. Convert that notional to contracts at the simulated price
   and multiplier. Reconstruct nonnegative incremental sizes from increasing cumulative depths.
   Reject crossed or off-grid books. Every update uses only the simulated past.
1. **Generate execution events.** Produce book updates and trades at the resolution required
   by each order model. Derive bars and features from the same stream. Apply availability
   delays, scheduled funding on the contemporaneous mark, fees, lot limits and partial fills.
   Consume liquidity once across concurrent orders. Reserve independent stress runs for market
   impact beyond observed size, outages, delayed hedges and liquidity withdrawals.
1. **Freeze before scoring.** Choose the method using earlier data only. Record data hashes,
   feature lags, regime definitions, block lengths, seed list, tolerances, software version,
   strategy settings and unavailable targets. Report distinct donor blocks, duplicated paths
   and concentration by regime. No searching for favorable seeds or tuning on the final year.

## How to decide whether a year is close

The fixed acceptance rule is **at least 10% of N complete years per target**. The following
numerical tolerances and checkpoint rules are proposed defaults for review. Before scoring,
check them against each strategy's smallest material change in order size, execution cost or
risk decision using development data. Freeze a written profile for each strategy and venue.

Compare corresponding UTC timestamps throughout the year. Use a fixed schedule of valuation
and execution probes, including both sides and small, typical and maximum intended sizes,
independent of whether the strategy chose to trade. This keeps a strategy from improving the
score by staying in cash. Use relative error against the absolute observed value for positive
quantities and prices. For a true zero require an exact zero. One basis point (bp) is 0.01%.

| Test              | Proposed rule at each required checkpoint                                                                                                                                            |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Prices            | Best bid, best ask and required marks each within 5% of their observed level.                                                                                                        |
| Spread and depth  | Spread within one tick. Cumulative bid and ask size each within 25% at the required levels, initially 1, 5 and 10.                                                                   |
| Execution         | Same full, partial or unavailable outcome, filled fraction within 5 percentage points, and volume-weighted slippage from the touch within one tick.                                  |
| Funding and terms | Correct settlement times, rate within 1 bp per payment and exact contract rules.                                                                                                     |
| Strategy inputs   | Same availability and eligibility flags. Score each required numeric signal input against a predeclared tolerance in its own units. An unspecified required field blocks acceptance. |

For the basket pilot, test turnover within 25%, taker-buy share within five percentage points,
active five-minute intervals within 12 per day and the cross-venue premium within 10 bp.
Use stricter price limits where a strategy depends on a smaller price difference. Preserve
the actual feature lag and check whether the same threshold decisions would be triggered.

A checkpoint passes only if all applicable tests pass together. Require at least **80% of
checkpoints in each required group** over the year, separately for valuations, signals,
execution and settlements. For 13 execution dates this means at least 11 joint matches.
Require the final price within 5%, maximum price drawdown within five percentage points and
the 95th percentile of executable slippage within two ticks per side. Report worst gaps and
the dates of failures. Treat a confirmed empty book as an observed state. An absent record is
a data gap. Missing required market evidence makes the affected result **unscorable**.

Count each generated year once. An invalid or incomplete generated year counts as a miss and
stays in the denominator. A target passes at `hits >= ceil(N / 10)`, or 1,000 of 10,000.
Report each target's count and the number of years in which all required portfolio legs
passed together. Require that joint count to clear the same threshold before certifying a
multi-leg strategy environment. Never pool hits across symbols, legs, timestamps or seeds.

Report Monte Carlo uncertainty, per-regime errors and performance against the baseline.
At 10% with 10,000 independent draws the sampling standard error is about 0.3 percentage
points, conditional on this history and fitted model. More draws reduce simulation noise.
They do not add independent market years. Check the whole ensemble for collapsed diversity,
spread, volume, imbalance, tail moves and cross-asset dependence, following the types of
diagnostics in [LOB-Bench](https://proceedings.mlr.press/v267/nagy25a.html). A broad portfolio
may rarely follow the realized year this closely. If the test fails, publish the miss rate and
the fields that caused it. Do not relax tolerances or substitute distributional similarity
after inspecting results. Reserve another unseen interval for any revised model.

## Proposed Rust boundary and review sequence

Add a Rust `market_scenarios` module to the desk's proposed downstream backtest worker under
`gate_dashboard/`, consistent with the [project scope](../ROADMAP.md#open-source-scope).
Keep Gate archive parsing, model fitting and orchestration there. The existing
[simulation module interface](../docs/concepts/backtesting/simulation-modules.md) processes
exchange snapshots and account adjustments. Supply generated data through
[BacktestEngine::add_data](../crates/backtest/src/engine.rs) or a versioned replay catalog.
Leave matching, risk checks and funding in Nautilus. A strategy that reads embedded test prices
needs an adapter to consume generated events before it can participate.

**Check funding first.** The current [catalog writer](native_catalog.py) supplies the rate
and timestamps. The [simulated exchange](../crates/backtest/src/exchange.rs) also needs
`next_funding_ns` or a valid interval boundary to [settle a payment](../docs/concepts/backtesting/accounts-and-margin.md#funding).
Supply that boundary and the corresponding mark. Confirm an actual cash adjustment exactly
once per eligible position, including at a batch boundary.

- **Research data review** — Produce a coverage table by instrument, field and time. Start
  with BTC/ETH as a paired execution check and SOL/XRP as basket constituents. Resolve missing
  history and confirm depth at order arrival before extending to the full dated universe.
- **Engineering review** — Propose three operations to fit a frozen training model, stream a
  seeded year and score a completed year. The generator receives no test data. Emit native
  `OrderBookDepth`, `OrderBookDeltas`, `TradeTick`, `MarkPriceUpdate` and `FundingRateUpdate`
  events as required. Use fixed-point domain types or `Decimal`. Run each account in a fresh
  engine with a virtual clock, no credentials, network clients or order routing.
- **Runtime sizing** — Measure runtime and peak memory on a small development run before
  scheduling 10,000 years. Stream batches through the engine, keeping all events at a given
  `ts_init` together. Finalize once at year end. Generate detailed books around required
  execution windows and throughout any resting order's lifetime. Keep the signal and risk
  clocks running between orders. Persist summaries and replay seeds for every year.
- **Verification** — Test deterministic regeneration, synchronized legs, no future reads,
  exact cutoff and calendar phases, stale or crossed books, volume exhaustion, funding once,
  state across block boundaries and 999 versus 1,000 joint hits. Replay a known real tape
  through the same execution path and reconcile orders, positions, costs and equity.
- **Strategy review** — Run every valid generated year, including years that missed the
  similarity criteria. Compare paired settings on identical shocks. Report net return and
  drawdown quantiles, loss and stop frequency, turnover, funding, slippage, partial fills,
  time unhedged, residual exposure and worst seeds with replayable ledgers. Separate deliberate
  stresses from validation draws. A failed market model can still expose failure cases, but
  its strategy loss frequencies remain exploratory.

The decision for this review is whether the proposed definitions of a close year and the
coverage requirements suit each strategy. Rust implementation and dashboard integration
would follow review.
