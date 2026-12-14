# Gate Cross-Stablecoin Perpetual Basis Study

**Decision.** Keep the USDT–USD1 basis as a read-only research signal. Gate’s history shows
large deviations and a few reversions, but traded candles are too sparse to establish an
executable edge. Gate USDC perpetuals were unverified, so the study evaluates two perpetual
legs and reports USDC spot separately.

## Markets and data

The study uses 28 complete UTC days from **2026-11-15 through 2026-12-12**, with the first
14 days for initial calibration and the last 14 for forward evaluation. Gate’s API supplied
8,064 five-minute candles and 84 funding records for each of six contracts, their mark candles,
and the `USD1_USDT` and `USDC_USDT` spot conversion series. A candle contributes to the primary
spread only when both perpetuals and the conversion pair reported traded volume in the same
five-minute bucket. Candle closes can still represent trades at different instants in that bucket.
[Gate futures candles](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#list_futures_candlesticks) ·
[Gate futures funding history](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#list_futures_funding_rate_history) ·
[Gate spot candles](https://github.com/gate/gateapi-python/blob/master/docs/SpotApi.md#list_candlesticks)

Gate’s public lists and returned history confirm `BTC`, `ETH`, and `SOL` each have a USDT and a
USD1 perpetual. The USDT current and all-contract lists contained no `BTC_USDC`, `ETH_USDC`, or
`SOL_USDC` perpetual. Requests under the `usdc` futures path asked for `Timestamp` and then
`KEY`, so that path did not provide public listing or history confirmation. All three USDC spot
pairs were verified. Those spot prices can inform a different spot–perpetual study.
[Gate USDT futures list](https://api.gateio.ws/api/v4/futures/usdt/contracts) ·
[Gate USD1 futures list](https://api.gateio.ws/api/v4/futures/usd1/contracts) ·
[Gate USDC futures listing response](https://api.gateio.ws/api/v4/futures/usdc/contracts) ·
[Gate spot pairs](https://api.gateio.ws/api/v4/spot/currency_pairs)

## Signal and results

The normalized last-trade spread in basis points is
`10,000 × (USD1 perpetual close × USD1/USDT spot close ÷ USDT perpetual close − 1)`.
For each asset, use the prior seven calendar days of eligible observations to calculate the
rolling median and median absolute deviation (MAD). Require 30 prior observations and flag
`abs(spread − median) ÷ (1.4826 × MAD) ≥ 3`. The rolling baseline only uses past observations.
A threshold crossing is an outlier flag and carries no claim of statistical significance.

| Underlying | USD1 candles with trades, full sample | Calibration spread median and 5th–95th percentile | Forward spread median and 5th–95th percentile | Forward outliers / eligible scores |
| --- | --- | --- | --- | --- |
| BTC | 1,324 / 8,064 (16.4%) | +7.9 bp, −22.8 to +54.3 bp | −56.8 bp, −131.6 to +92.0 bp | 50 / 278 |
| ETH | 613 / 8,064 (7.6%) | −4.6 bp, −32.0 to +20.6 bp | +2.4 bp, −77.0 to +79.0 bp | 9 / 123 |
| SOL | 62 / 8,064 (0.8%) | +4.7 bp, −107.3 to +80.1 bp | +43.7 bp, −540.2 to +70.1 bp | 0 eligible. Only 11 forward spread observations. |

BTC’s median moved by about 65 bp between the two segments. A single fixed normal range would
miss that shift. The paired source data also recorded a USD1/USDT spot candle close of `0.86526`
at 07:00 UTC on November 28. Treat that as a Gate spot observation that illustrates currency
conversion and data-quality risk. Tradeable conversion prices require a current two-sided market.

As a separate benchmark, converting the USDC spot price to USDT and comparing it with the USDT
perpetual gave forward median spreads of +4.8 bp for BTC, +5.3 bp for ETH, and +6.3 bp for SOL.
This comparison combines spot and perpetual prices. Its financing and execution assumptions differ
from those of a two-perpetual trade.

### Did outliers pay to trade?

Starting at each outlier, model an entry at the next five-minute close using equal underlying
size on both contracts, long the cheap leg and short the rich leg. Require qualifying traded
candles at that entry and at a fixed exit time. Use the earliest qualifying event when holding
windows overlap within a contract. Value each leg’s native linear futures P&L in USDT, convert
each USD1 funding charge at the contemporary FX close, and use Gate’s settled funding rates and
mark candles at funding boundaries. Apply the published taker rate of 7.5 bp per fill to each
leg’s own quote-currency notional. The modeled round trip costs about 30 bp of one leg’s entry
notional. These are last-trade-price estimates before bid/ask spread, slippage, actual contract
lot rounding, and collateral conversion or hedging costs. The screen selects on whether an exit
candle traded, which biases it toward more active periods.
[Gate contract metadata and fees](https://github.com/gate/gateapi-python/blob/master/docs/Contract.md)

| Underlying | 60-minute observations | Moved toward signal-time median | Average after modeled fees and funding |
| --- | --- | --- | --- |
| BTC | 2 on the same UTC day | 2 | +84.5 bp |
| ETH | 1 | 0 | +0.9 bp |
| SOL | 0 | — | — |

BTC’s 15-minute and four-hour checks each had one observation and were negative after modeled
costs (−4.6 and −23.9 bp). Allowing a USD1 conversion trade up to 15 minutes old raised the
one-hour BTC sample to three observations across two days, averaging +41.2 bp. The only ETH
episode had already flipped to the opposite side of the signal’s median at the modeled entry.
A strategy that revalidates the signal at entry would skip it. Neither asset has enough
independent observations to estimate a reliable success rate or confidence interval.

### Why the apparent edge may be untradeable

In one Gate snapshot around 07:50 UTC on December 13, `BTC_USD1` bid `48,250` and asked `53,286`,
a width of about **992 bp** of midpoint. The `BTC_USDT` book was about **0.02 bp** wide at the
same time. The top-five `ETH_USD1` and `SOL_USD1` snapshots returned empty bid and ask arrays.
This snapshot illustrates the gap between candle prices and executable quotes. It provides no
historical bid/ask estimate for the study events.
[Gate futures order book endpoint](https://github.com/gate/gateapi-python/blob/master/docs/FuturesApi.md#list_futures_order_book)

## Candidate shadow strategy

1. Start with BTC, then assess ETH after sustained two-sided liquidity is observed. Record
   timestamped bid and ask prices and sizes for both perpetuals and `USD1_USDT`. Require fresh
   quotes, a maximum timestamp difference, and enough displayed size for both legs. Capture
   funding times, settled rates, marks, and the account’s actual per-contract maker and taker
   fees. Model USD1 collateral and any FX hedge separately.
2. Keep the rolling spread score as a first filter. Revalidate it at entry and model buying at
   the cheap market’s ask and selling at the rich market’s bid. Use sides appropriate to the
   currency conversion. Estimate closing prices from the target spread and observed liquidity.
   Require expected convergence to cover entry and expected exit spreads, fees, adverse funding,
   FX hedging and slippage, and a margin of safety. Suppress entries during stale feeds, sharp
   currency dislocations, or weak depth. A quote score can be displayed even when a trade fails
   these filters.
3. Simulate the two legs with matched base exposure after lot rounding, and measure each fill and
   residual exposure. Use the proposal’s partial-fill and reduce-only recovery rules. Exit on
   convergence, a time limit, or an adverse move. Backtest recorded bid/ask data with conservative
   fills and a time-ordered holdout. Compare net outcomes with a simple no-signal baseline and
   assess stability across trading days and cost assumptions before proposing a live test.

Reproduction inputs are `interval=5m`, the half-open UTC window `[2026-11-15, 2026-12-13)`,
`contract={BTC,ETH,SOL}_{USDT,USD1}` on their respective settle paths, and
`currency_pair=USD1_USDT` on the spot candle path. Use the futures candle `mark_` prefix for marks.
Map candle opening timestamps to candle close, discard zero-volume market candles, and join on
close timestamp. Funding at the modeled entry is excluded and funding at the modeled exit is
included. This study used public data and sent no orders.

Run the same historical screen from the repository root. It fetches the public Gate data and
writes JSON with the 15-, 60-, and 240-minute episodes, including fees and funding in basis points
of the entry USDT leg. The USDC series is a spot reference.

```bash
python/.venv/bin/python -m gate_dashboard.basis_research --end 2026-12-13
```
