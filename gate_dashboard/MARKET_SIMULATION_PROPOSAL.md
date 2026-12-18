# Proposal for RL Market Simulation and Strategy Comparison

**Status** - The [simulation benchmark](SIMULATION_BENCHMARK.md) and its
[offline scorer](simulation_benchmark.py) are available. The reinforcement learning (RL)
simulator is proposed. The 2025 calibration and 2026 comparison have not run.

Where does a strategy's 2026 backtest fall among **100 alternative markets**? Train an RL
policy to generate synchronized Gate and Binance market data. Calibrate the simulator against
2025 observations until it meets the market requirements. Freeze it, then run the same trading
strategy once on historical 2026 data and once on each simulated path.

The report is a reference for researchers. A high volume rank might reflect frequent signals,
more executable orders or unusually high prices. Show the evidence for those explanations
alongside the rank. A percentile alone cannot establish robustness or future profitability.

## What the researcher sees

The first comparison uses **average daily strategy trading volume** in USDT. Call the historical
value `X` and the simulated values `V_1` through `V_100`. Each run contributes one value.

For example, suppose the historical backtest traded 34,700 USDT in 347 days. The following
numbers illustrate the report layout.

| Metric              | Historical X | Simulated median | 5th to 95th percentiles | Below X | Equal to X | Above X |
| ------------------- | -----------: | ---------------: | ----------------------: | ------: | ---------: | ------: |
| Daily volume (USDT) | 100          | 80               | 0 to 140                | 84      | 4          | 12      |

Here the historical strategy traded 25% more than the simulated median. Its volume ranks at
the 86th percentile when each tie counts half. Check whether the high volume coincided with
more accepted rebalances, larger positions or fewer rejections. Then compare returns and
drawdowns on the same paths to see how the strategy performed when it traded less.

Display a histogram with a vertical marker at `X`. Include the 100 individual values,
seed IDs, mean, median, 5th, 25th, 75th and 95th percentiles, and counts below, equal to and
above `X`. Link each value to its orders, fills and equity curve.

## Data boundaries

Use UTC and half-open intervals `[start, end)`. Check both event time and when the observation
became available. Apply the same cutoff to labels, fitted transforms and instrument membership.

| Phase                      | Window                                 | Permitted use                                                                                                                             |
| -------------------------- | -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| RL training                | Before 2024-01-01                      | Fit policy weights, feature transforms and reward scales. Keep earlier chronological splits for model development.                        |
| Initialization             | 2024-01-01 to 2025-01-01               | Proposed use of 2024 is limited to the history needed to initialize the 2025 simulation. Exclude it from training and calibration scores. |
| Estimation and calibration | 2025-01-01 to 2026-01-01               | Compare generated markets with 2025, estimate calibration parameters and repeat until the requirements pass.                              |
| Reference comparison       | 2026-01-01 to the common exclusive end | Measure the historical strategy and its 100 simulated counterparts. Keep 2026 outcomes out of simulator fitting and selection.            |

The [desk calendar](scenarios.py) currently ends at 2026-12-14 00:00 UTC. Request an explicit
2026 window of **347 days** through December 13. The existing `1y` preset starts on 2025-12-14
and overlaps calibration. Once the complete year is available, use 2027-01-01 as the exclusive
end and rerun all 101 accounts for 365 days. If missing inputs shorten the historical backtest,
report the gap and rerun every account over the same complete UTC days. Label shorter comparisons
with their actual dates.

Initialize the 2026 paths from the same information available just before January 1, including
the required lookbacks and last known market state. After initialization, each path evolves
from its own history. Keep the 2026 historical tape in the reference backtest. Only the report
combines historical and simulated strategy results.

## What the RL policy learns

The policy generates a market. The strategy under review keeps its own rules, parameters and
any fitted trading policy. Its positions, profits and trading volume never enter the simulator's
reward. This keeps a comparison with `X` meaningful even for a strategy that uses RL itself.

A proposed first implementation uses a stochastic actor-critic policy.

1. **Observe the market.** Build the state from past returns, volatility, cross-venue basis,
   turnover, taker flow, funding, liquidity, contract status and the UTC clock. Include shared
   market and sector conditions so the policy can move related instruments together.
1. **Sample the next interval.** The actor draws joint price, activity and liquidity changes
   for all venues and legs. A transition model applies ticks, lot sizes, contract multipliers,
   price and volume constraints, publication delays and settlement schedules. Derive the bars
   and signal inputs from the same events. Keep bids below asks and cumulative depth monotone.
1. **Score training episodes.** Compare groups of generated windows with comparable pre-2024
   windows. Reward agreement in return and turnover distributions, volatility persistence,
   co-movement, joint losses, basis and funding. Penalize invalid states and loss of diversity.
   Include execution costs at fixed probe sizes where historical books support the comparison.
1. **Update the policy.** Use the critic's estimate of future reward to update the actor on
   training rollouts. Select candidate checkpoints using pre-2024 data. Keep the trained weights
   fixed during calibration and the reference runs.

One seed drives every instrument and venue on a continuous path. Preserve the strategy's
calendar phase, feature lags, orders, inventory, balances, funding and risk state between
decisions. Never restart a path at a rebalance or correct it using later observed prices.

## Calibrate the simulator against 2025

Before the first iteration, record each target's instruments, venues, decision and arrival
times, order types and sizes. Probe both sides at small, typical and maximum intended sizes
even when the strategy would stay in cash. Specify every signal field, tolerance and required
data source. Freeze the requirements, scoring code and calibration seeds together. Preserve
the evidence for the [five bias checks](SIMULATION_BENCHMARK.md#bias-review). Report a
missing or failed check even when every numerical tolerance passes.

For a candle-based study, check the market inputs and order sizing under the desk's synthetic
quotes. A study of executable liquidity also requires the depth and fill checks below. Identify
the scope before calibration and keep it fixed if any required field proves unavailable.

### Calibration loop

1. Generate a batch of continuous 2025 markets from the January 1 starting state. Use the same
   seeds across candidate settings to make the effect of each change measurable. The proposed
   batch size is 100. Keep calibration seeds separate from the 100 reference seeds.
1. Measure the gaps below by instrument, liquidity regime and portfolio. Record failed fields,
   unsupported targets and the number of invalid paths. Keep each iteration's settings and scores.
1. Estimate adjustments to volatility, turnover, spread, depth and funding scales from the 2025
   discrepancies. Apply them to the generator's conditional distributions and repeat the batch.
   Changes to the RL policy require a new training run using only pre-2024 data.
1. Once all applicable requirements pass, repeat the checks on a separate, prespecified batch
   of seeds. If confirmation fails, resume calibration and record the failure. After both
   batches pass, freeze the policy, calibration parameters, data versions, scoring rules and
   seed lists before computing `X`. The second batch checks sensitivity to random draws.
   Both batches use the same historical year for calibration.

If a requirement remains unmet, record the mismatch and continue model or data work. Never
relax a threshold, select favorable paths or use 2026 observations to force a pass.

### Market and execution checks

For each required statistic, compute the same summary on each path and on the 2025 tape.
Compare the median simulated summary with the observed summary. Each applicable measure
must meet its tolerance. The table proposes starting values for review. Set stricter limits
in advance where a smaller difference could change an order or risk decision.

| Measure                | 2025 comparison                                                                                                        | Proposed tolerance                                                                         |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| Returns and volatility | 5th, 50th and 95th percentiles of daily log returns and median daily realized volatility                               | 0.01 for log returns and 20% relative error for volatility.                                |
| Persistence            | Autocorrelation of five-minute log returns and squared log returns at a 30-minute lag                                  | 0.10 for each correlation.                                                                 |
| Volume pattern         | Daily volume and realized volatility correlation, and share of contract volume in each UTC hour                        | 0.10 for correlation and 1 percentage point per hourly share.                              |
| Trading activity       | Median and 95th percentile of daily exchange turnover, median taker-buy share and active five-minute intervals per day | 25% for turnover, 5 percentage points for share and 12 intervals for activity.             |
| Dependence             | Pairwise daily return correlation and frequency of concurrent losses below fixed training thresholds                   | 0.10 for correlation and 2 percentage points for joint frequency.                          |
| Basis and funding      | Median and 95th percentile of cross-venue premium and funding per payment                                              | 10 basis points for premium and 1 basis point for funding. Require exact settlement times. |
| Displayed liquidity    | Median and 95th percentile of spread and cumulative depth on each side at levels 1, 5 and 10                           | One tick for spread and 25% for depth.                                                     |
| Execution probes       | Full, partial and unavailable frequencies, median filled fraction and 95th percentile slippage per side and size       | 5 percentage points for frequencies and fraction, two ticks for slippage.                  |

Use absolute observed values as denominators for relative errors. Require an exact zero for
a zero reference in a relative test. A missing record is unknown. A confirmed empty book is
an observation. Missing required evidence makes that target unscorable. Check the diversity
of paths, extreme moves and persistence of quiet and volatile periods alongside these summaries.

### Historical path check

Keep the earlier 10% match requirement in **2025 calibration only**. With a 100-path batch,
at least 10 paths must pass for each target. For a portfolio, at least 10 of the same paths
must pass across all required legs. Invalid or incomplete paths earn no matches. Preserve
the original denominator and repair missing evidence before accepting a batch.

At corresponding UTC checkpoints, require prices and marks within 5%, funding within one
basis point and exact contract rules. Where books are required, test both bid and ask, spread
within one tick and depth within 25%. Require the same fill category, filled fraction within
five percentage points and slippage within one tick. Check availability, eligibility and the
declared signal tolerances together. A checkpoint passes when all applicable tests pass.

Require 80% of checkpoints in each group of valuations, signals, executions and settlements.
For 13 scheduled executions that requires 11 matches. Also require final price within 5%,
maximum price drawdown within five percentage points and 95th percentile slippage within
two ticks per side. This check can be hard to satisfy for a diverse market. Report its
failures separately from distribution errors. It never selects which 2026 paths to retain.

## Compare the same strategy across 101 accounts

Run the historical backtest and 100 preassigned seeds through the same execution and reporting
code. Start each account flat after warm-up, with identical capital, strategy version, options,
fees, latency, stop rules, funding treatment and final liquidation. Recompute signals, rankings,
targets, orders and fills from each market. Never feed archived rankings, holdings, returns or
fills into a simulated strategy. Use the same seeded markets for paired strategy comparisons.

### Volume calculation

For linear Gate perpetuals, sum `abs(filled contracts) * multiplier * fill price` in USDT over
all fills. Count entries, exits, partial fills and the terminal close once each. Rejected
orders contribute zero. Market turnover is a separate input to the simulator.

Divide the total by the number of UTC days in the common window. Include inactive days and
days after a stop. Preserve exact quantities and money with domain types or `Decimal`. Reconcile
the total with the direct trade volumes from [venue.rs](native/src/venue.rs) and the
[performance report](performance.py). Flag any fee-derived volume estimate and keep it out of
a comparison that requires measured fills.

Rank `X` against the 100 simulations alone. With exactly 100 runs, each value below `X` adds
one percentile point and each equal value adds half a point. Compare unrounded totals before
dividing by the common day count. For quantile `p` between zero and one, linearly interpolate
at zero-based index `99 * p` in the sorted daily averages. Report the difference from the
median in USDT per day. Give the percentage difference only for a positive median. If all
101 accounts have zero volume, label the result **no trading activity**.

### Interpreting the distribution

- Show scheduled decisions, changed targets, accepted rebalances, fills, rejections by reason,
  active days, exposure and time in cash. Separate absent signals from lot-size failures and
  liquidity constraints. A flat equity curve can result from an untradeable basket.
- Repeat the comparison for turnover, net return, maximum drawdown, fees, funding and slippage.
  Show joint results by seed so a researcher can examine drawdown on low-volume paths. Count
  losses and stops out of 100. Keep deliberate liquidity, outage and hedge-delay stresses in
  a separate report.
- Include every valid path, even with zero trades, capital exhaustion or an early stop. Keep
  the market running to the common end. Record failures by seed and rerun repaired cases with
  the same seed. Show the count out of 100 and withhold the final rank until the batch is
  complete. Never replace a failure with zero or discard outliers.
- Treat the 100 values as draws conditional on one fitted simulator and starting state.
  They give limited information about rare losses. Use unusual ranks to guide investigation
  and forward shadow checks. There is no required percentile or profit threshold for 2026.

## Coverage and implementation

Begin with BTC and ETH for paired execution and BG07380 for a 28-day basket. SOL and XRP can
exercise individual market feeds. A basket comparison requires its entire eligible ranking
universe. In the sibling `TestStrategy` checkout, BG07380 uses 103 completed daily rows and
freezes its targets at midnight for execution at 00:05 UTC. Preserve its original anchor.
There are 13 scheduled resets in the current 2026 window.

Test whether each proposed basket can trade at the configured capital. At 1,000 USDT, the
review's isolated opening checks skipped all nine BG07380 resets with complete opening bars.
Four more dates had missing bars. The [target executor](native/src/targets.rs) can reject
the whole basket when one leg falls below its minimum or misses its target by more than 10%.
Record that reason separately from a strategy choosing cash.

A local check of `research/native/gate210.json` and BG07380's trained mappings against the
Gate catalog found 209 eligible names. Only 152 had a positive-volume five-minute candle
completed strictly before 2024 in the [local archive](../shared_data/README.md). Audit dated
eligibility, continuous histories, Binance inputs, funding and book coverage separately.
For a contract lacking earlier history, identify any proxy trained on similar pre-2024
contracts. Report the limitation and validate the proxy separately. A restricted universe
requires its own historical `X` on exactly that universe.

Keep the market policy separate from fitted strategy sizing. Pin the strategy version and
the data available at the comparison start. Label any use of a later roster or a trading
policy selected with 2026 information as exploratory. For allocators, regenerate underlying
sleeves and liquidity flags. For hourly pairs, preserve both legs, signal delays and hedge
timeouts. Options strategies also require synchronized surfaces, strikes and expiries.

1. **Prepare data and train.** Build a dated coverage manifest. Test the cutoff for both event
   and receipt time, including lookbacks and forward labels. Save the RL configuration,
   training hashes, policy weights and random seeds.
1. **Calibrate and freeze.** Have the proposed Rust `market_scenarios` module under
   `gate_dashboard/native/` emit market statistics, probe records and checkpoint counts.
   Score each 2025 iteration and the separate confirmation batch with the
   [offline benchmark](SIMULATION_BENCHMARK.md). Save the underlying traces and both
   the numerical result and bias findings.
1. **Replay.** Stream synchronized events into the [Rust backtest engine](../crates/backtest/src/engine.rs)
   or a versioned catalog. Use an isolated virtual clock with no credentials or network access.
   Keep equal timestamps together. Preserve the [catalog's funding boundary](native_catalog.py)
   and mark, and verify one payment per eligible position. Reconcile a known tape before
   running the 100 seeds.
1. **Verify and report.** Check deterministic regeneration, signal timing, order sizing,
   missing bars, zero activity, ties, stops and terminal liquidation. Verify that changing
   the historical 2026 tape can change `X` without changing any simulated path. Save the
   101 run records with a reproducible comparison and all coverage limitations.

The current venue supplies synthetic top-of-book size and the target executor requires
complete rebalances. Apply the same assumptions to both sides of a candle-based comparison
and label it accordingly. Claims about depth, partial fills or unhedged exposure require
an execution model that can carry those states and evidence from books at order arrival.
