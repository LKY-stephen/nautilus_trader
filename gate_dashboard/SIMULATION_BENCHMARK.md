# Market Simulation Benchmark

Use this benchmark to answer three questions in order.

1. Can the simulator reproduce the market conditions that determine the strategy's orders?
1. Could a timing error, selection rule, convenient explanation, scoring choice or cost
   assumption distort the comparison?
1. Where does the historical 2026 strategy fall among 100 alternative paths?

A batch has separate findings for market realism, bias and strategy outcomes. A profitable
strategy cannot compensate for a market that fails the realism tests. An unusual volume
rank is a reason to inspect the runs. It has no pass threshold.

## Research basis

- Vyetrenko et al., [Get Real: Realism Metrics for Robust Limit Order Book Market Simulations](https://arxiv.org/abs/1912.04941),
  sections 2 and 4, compare simulated markets with observed returns, order flow and execution.
  A plausible return distribution can coexist with unrealistic timing or volume. Measure these
  properties together against the actual venue. Learn the hourly profile of a 24-hour market
  directly from the tape. The US equity patterns in the paper do not define a crypto target.
- Kong et al., [Evaluating LLMs in Finance Requires Explicit Bias Consideration](https://arxiv.org/abs/2602.14233),
  sections 2 and 3 and appendix C, organize evaluation around five sources of bias. We adapt
  their questions to the RL generator, backtest and interpretation of results. Each finding
  needs its own evidence.

The [proposal](MARKET_SIMULATION_PROPOSAL.md) defines the experiment. All numerical limits,
sample sizes and crypto-specific diagnostics below are study design choices. Neither paper
establishes these values for Gate or Binance.

## Evaluation sequence

| Stage             | Evidence                                                                  | Decision                                                                                                             |
| ----------------- | ------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Train before 2024 | Dated inputs, label horizons, transforms, policy and reward hashes        | Fit the market policy only on data available before 2024. Reserve 2024 for initialization.                           |
| Estimate on 2025  | Full-year tape and 100 synchronized paths per iteration                   | Adjust calibration parameters until every required median and the joint path test pass. Keep all failures.           |
| Confirm on 2025   | Another 100 prespecified seeds with unchanged parameters                  | Repeat the same tests. Record any failure and return to estimation. This is still calibration data.                  |
| Freeze            | Versions, seed lists, risk rules, execution assumptions and bias evidence | Resolve any failed or unverified checks before relying on the result. Retain exploratory findings with their limits. |
| Compare on 2026   | One historical account and 100 fresh seeds over the same UTC days         | Report ranks, dispersion, losses and stops. Never tune or filter using the historical outcome.                       |

Use disjoint seeds for estimation, confirmation and comparison. Reuse the estimation seeds
across iterations. Log any reuse of confirmation results when revising parameters. Once a
confirmation batch informs an adjustment, reserve fresh seeds for the next confirmation.
Never include the strategy's volume or returns in the generator reward or calibration targets.

## Market realism

Compute one value per statistic on the 2025 tape and one per simulated year. The scorer
compares the median of the 100 values with the observed value, using the
[proposed tolerances](MARKET_SIMULATION_PROPOSAL.md#market-and-execution-checks). Absolute
limits use the statistic's units. Relative limits multiply the absolute observation, so a
zero observation requires zero error. Every applicable comparison must pass.

| Required fields                                                         | Definition                                                                                                                                                                                                                                 |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `return_p5`, `return_p50`, `return_p95`, `volatility_p50`               | Daily log return quantiles and median daily square root of the sum of squared five-minute log returns. Use the previous close at the start.                                                                                                |
| `return_acf_30m`, `squared_acf_30m`                                     | Pearson correlation between the series and itself six five-minute bars later, separately for returns and squared returns.                                                                                                                  |
| `volume_volatility`, `hour_00_share` through `hour_23_share`            | Correlation of daily contract volume with realized volatility and each UTC hour's share of total contract volume.                                                                                                                          |
| `turnover_p50`, `turnover_p95`, `active_intervals_p50`, `buy_share_p50` | Daily exchange turnover in quote currency, number of five-minute intervals with trades and taker-buy fraction of traded volume on active days.                                                                                             |
| `basis_p50`, `basis_p95`, `funding_p50`, `funding_p95`                  | Gate price divided by synchronized Binance price minus one at the declared sample times, and funding rates at settlement. Use fractions.                                                                                                   |
| `correlation_PEER`, `joint_loss_PEER`                                   | Pairwise daily log return correlation and fraction of common days with both returns below their respective fixed pre-2024 loss cutoffs. Store each pair on the alphabetically first target using the other target's exact name for `PEER`. |

The [candle helper](simulation_benchmark.py) computes the first three rows from complete
five-minute bars. Close prices are a proxy for midquotes. Preserve the price source across
runs. Missing bars and undefined correlations leave these diagnostics unscorable. Document
the source of any confirmed zero-trade intervals. Derive the remaining rows from synchronized
venue feeds. Keep a breakdown for quiet periods, high volatility and low liquidity, with
regime boundaries fixed using training data.

### Execution evidence

For a book study, also supply the following summaries at the same observation and order
arrival times with the same order sizes in every market.

- Use `spread_ticks_p50` and `spread_ticks_p95`. Supply cumulative depth in contracts as
  `{side}_depth_{level}_p{p}` for bid and ask, levels 1, 5 and 10, and percentiles 50 and 95.
- For both buy and sell probes at small, typical and maximum intended size, use keys such as
  `buy_small_full`, `buy_small_partial`, `buy_small_unavailable`, `buy_small_fraction_p50`
  and `buy_small_slippage_ticks_p95`. The three outcome rates sum to one. Include zero fills
  in the median fraction. Compute adverse slippage on fills against the same-side executable
  quote at arrival, in ticks. Missing quotes are unknown. Record unavailable liquidity only
  when the book was observed. An undefined required quantile cannot pass.

Separately apply the [checkpoint rules](MARKET_SIMULATION_PROPOSAL.md#historical-path-check).
Each group must match at least 80% of its scheduled times. A path also needs final price
within 5%, price drawdown within five percentage points and each applicable slippage
P95 within two ticks. Intersect the passing seed IDs across legs. **At least ten of the same
100 seeds** must survive. Ten different matches per leg can still fail a portfolio.

Keep diagnostic plots outside the fitting loop. Compare tails and skew at five minutes,
one hour and one day, volatility persistence over multiple lags and dispersion across seeds.
With timestamped orders, compare arrival gaps, size distributions, time to first and full
fill, cancellation times and price response conditional on signed order imbalance. Include
unfilled and censored orders. Report which diagnostics were unavailable. A candle study
with synthetic quotes cannot validate queue position, partial fills or causal market impact.

## Bias review

For each identifier, record a reviewer finding and a link or path to the supporting run
artifact. The scorer checks the presence of this evidence and reports the supplied finding.
A reviewer must verify the artifact and the experiment that produced it.

| Bias         | Check identifiers                           | Evidence needed for a pass                                                                                                                                                                                                                              |
| ------------ | ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Look-ahead   | `cutoffs`, `availability`, `decision_trace` | Show event and first usable timestamps, dated revisions, label endpoints and training hashes. Trace decisions to inputs available before the order. Changing the later historical tape must leave earlier decisions and every simulated path unchanged. |
| Survivorship | `membership`, `sampling`, `exits`           | Reconstruct tradability at each decision including delistings and failed legs. Reconcile every declared seed and contract, explain exclusions, check for cloned paths and show outcomes for exits and thin markets.                                     |
| Narrative    | `attribution`, `negative_controls`          | Link each explanation of a rank to signals, decisions, orders and fills. Count unsupported claims. Verify that irrelevant renaming leaves decisions unchanged and that a deliberately broken dependence is detectable.                                  |
| Objective    | `abstention`, `uncertainty`                 | Distinguish voluntary cash, rejected orders and missing data. Report zero activity, losses, stops, all calibration attempts and the spread across seeds. Keep deliberately stressed regimes separate from the reference distribution.                   |
| Cost         | `latency`, `net_costs`                      | Show decision, compute and order delays against arrival quotes. Reconcile fees, funding and slippage to net equity. Compare under identical capital and cost budgets, report omitted impact or overhead and test plausible adverse costs.               |

Missing findings become `unverified`. A single `fail` or `unverified` sets
`audit.exploratory_only` to true, even if `batch_passed` is true. A complete review
does not establish profitability or authorize trading.

## Run the offline scorer

From the repository root, point the scorer at one batch directory. Keep each estimation
iteration, confirmation and 2026 comparison in a separate directory.

```bash
python/.venv/bin/python -m gate_dashboard.simulation_benchmark path/to/batch
```

Use `benchmark.json`, `historical.json` and one `seed-<n>.json` per declared seed. The
[tests](tests/test_simulation_benchmark.py) build complete examples for both phases.
This Python example writes a calibration manifest in the current batch directory.

```python
import json
from pathlib import Path

counts = {"valuation": 365, "signal": 13, "execution": 13, "settlement": 1095}
plan = {
    "phase": "calibration",
    "seeds": list(range(100)),
    "targets": {s: {"book": False, "checkpoints": counts} for s in ("BTC", "ETH")},
    "checks": {"availability": {"status": "unverified", "evidence": "Receipt logs missing"}},
}
Path("benchmark.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
```

Use the actual prespecified checkpoint counts and target names. Each target may add
`absolute` or `relative` maps of statistic names to limits to tighten a test or require
additional statistics. A limit cannot relax a default. For the 2026 comparison, set
`phase` to `reference`, use a fresh seed list, omit `targets` and provide the review
findings for this experiment.

Every historical and seed file contains `start` and exclusive `end` as UTC epoch seconds
at midnight. Include integer `seed` only on simulated runs. Use strings for decimal amounts.

- **Calibration** requires the full 2025 year. Each file has a `targets` object keyed by name.
  Each entry has `statistics` with the fields above, `final_price` and `drawdown` as a
  nonnegative fraction of peak price. Each simulated target also has `matches` with integer
  hit counts for the four checkpoint groups. The producer must retain timestamp-level
  comparisons and probe traces. The scorer checks the aggregates, then reports per-target
  gaps, limits, failures, matching seeds, the joint set and `batch_passed`.
- **Reference** requires the same complete 2026 days for all accounts. Use full
  [dashboard reports](performance.py) including strategy, `source_id`, options, equity
  curve, costs and closed trades with direct `volume`, `fee`, `funding` and `net`. Preserve
  engine and strategy hashes, rate schedules and stop records. Reconcile execution details
  against the fill ledger. Do not substitute fee-derived volume or reuse a historical run as
  a simulated market.

The command prints JSON with decimal values encoded as strings. Exit code 0 means a batch
was scored, including a failed batch. Read the actual findings. Missing seed files return
code 1 with the missing IDs and no score. Invalid inputs return code 2. Repair the original
seeds. The scorer cannot prove that seeds were committed in advance or that two directories
share a frozen model. Verify those facts from the run manifests.

### Reading the reference report

`daily_volume_usdt` compares total executed entry and exit notional divided by all common
days, including inactive and post-stop days. Quantiles use linear interpolation. Compare
unrounded totals first. With 100 runs, the percentile of historical `X` equals the number
below it plus half the ties. The [worked example](MARKET_SIMULATION_PROPOSAL.md#what-the-researcher-sees)
has `X = 100` USDT per day, 84 below and four ties, giving the 86th percentile. The median
is 80, so the historical result is 25% higher. These are test inputs.

Inspect `accounts` by seed alongside turnover, net return, drawdown, commission, funding,
trade counts, losses, stops and capital depletion. Use `recorded_decisions`, `skipped`
and `quiet_skips` where available to investigate inactivity. Missing counts appear as
`null`. Quiet-market skips can be part of the total skipped count. If no account traded,
`no_trading_activity` flags an uninformative comparison. Trace the reasons before
interpreting a rank. The 100 values describe one frozen simulator and starting state.
They cannot establish the true frequency of rare losses.

## Negative control on Gate candles

A simulator that preserves prices and typical volume can still assign trading activity
to the wrong days. To test whether the benchmark catches this, rotate the volume series
by one through 100 whole days, wrapping at the end. Keep prices fixed. This preserves
the distribution of daily volumes and every hourly volume share.

The local [archive](../shared_data/README.md) had 9 missing five-minute timestamps for
BTC and 7 for ETH in 2025. The control used the complete interval from May 1 through
September 30 UTC, 44,064 candles per contract. The table compares the daily volume and
realized volatility correlation. Every other candle diagnostic stayed unchanged.

| Contract | Historical | Median of 100 shifts | Absolute gap | Shifts within 0.10 |
| -------- | ---------: | -------------------: | -----------: | -----------------: |
| BTC_USDT | 0.464      | 0.001                | 0.463        | 0                  |
| ETH_USDT | 0.559      | 0.025                | 0.534        | 0                  |

This checks sensitivity to a known error on a partial year. The shifted samples share
the same tape. They provide no estimate of RL performance or independent failure rates.

To reproduce with the local archive, run this Python code from the repository root.

```python
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from statistics import median

from gate_dashboard.scenarios import DAY, MARKET, archived_candles
from gate_dashboard.simulation_benchmark import candle_statistics

start = int(datetime(2025, 5, 1, tzinfo=UTC).timestamp())
end = int(datetime(2025, 10, 1, tzinfo=UTC).timestamp())
for symbol in ("BTC_USDT", "ETH_USDT"):
    bars = dict(archived_candles(MARKET, symbol, start - 300, end))
    prior = bars.pop(start - 300).close
    observed = candle_statistics(bars, start, end, prior)
    actual = observed.pop("volume_volatility")
    shifted = []
    for k in range(1, 101):
        moved = {
            t: replace(bar, volume=bars[start + (t - start + k * DAY) % (end - start)].volume)
            for t, bar in bars.items()
        }
        stats = candle_statistics(moved, start, end, prior)
        shifted.append(stats.pop("volume_volatility"))
        assert stats == observed
    hits = sum(abs(x - actual) <= Decimal("0.10") for x in shifted)
    print(symbol, actual, median(shifted), abs(actual - median(shifted)), hits)
```
