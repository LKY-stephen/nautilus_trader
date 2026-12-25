# Shared Binance and Gate data

The normalized research snapshot is local-only and is not stored in this repository.
It consists of `market/normalized/market.duckdb` and its sibling `tables/` directory.
The catalogue reads those compressed Parquet partitions directly. Restore the approved
snapshot from its separately managed archive or provider before using it for training,
testing or replay. Downloads, import receipts, audit reports and backups stay local.

Install [the dashboard dependencies](../gate_dashboard/dependencies.txt) into the managed
Python environment. Run the module commands below from the repository root with
`python/.venv/bin/python` on Unix or `python/.venv/Scripts/python.exe` on Windows.
Only public exchange data is used. The commands require no trading credentials.

## Restoring a snapshot

`git clone` does not fetch the snapshot. Restore the approved snapshot into
`shared_data/market/normalized/`, keeping `market.duckdb` and `tables/` together.
The December 2026 snapshot takes about 56 GiB in the working copy. Verify the snapshot
against checksums supplied by its archive or provider, when available.

The dashboard and `connect()` resolve the tables relative to the catalogue. For a
DuckDB shell, start in `shared_data/market/normalized/` and open `market.duckdb`.
Reading the snapshot requires no import. Rebuilding it also requires the original
`sources/` and `inventory/` directories, including the backfill evidence.

Do not add the generated database or Parquet partitions to Git. Keep refreshed snapshots
in the separately managed data archive or provider, with their checksums and audit reports.

## Reading a snapshot

```python
from shared_data.market_db import connect

with connect() as db:
    print(db.execute("SELECT * FROM snapshot").fetchone())
    print(db.execute("""
        SELECT t,open,high,low,close,volume,synthetic,reported
        FROM candles WHERE venue='gate' AND symbol='1INCH_USDT'
        AND t BETWEEN 1765669800 AND 1765670400 ORDER BY t
    """).fetchall())
```

All times are UTC. The perpetual window is `[start_t,end_t)` in epoch seconds.
Prices, fees and quantities use fixed-point decimal arithmetic. Keep venue and native
symbol in joins, including Binance contract prefixes.

| Relation | Interpretation |
| --- | --- |
| `contracts`, `contract_history` | Current terms and dated observations. History records the first observation per day and changes within the day. A missing snapshot is unknown. |
| `candles` | Five-minute opening time, OHLC, activity and provenance. A missing row or zero volume carries the previous traded close with zero activity. A new listing needs a valid price before carry can begin. |
| `spot_candles_4h` | Closed Gate spot candles with base volume, USDT turnover and source provenance. A pair can share its symbol with a perpetual. |
| `trading` | Gate contracts or Binance base units, base equivalent, USDT turnover, trade count and taker flows. Gate conversion uses the observed contract multiplier. |
| `marks`, `funding` | Closing mark and index observations, signed funding rate, actual payment time in milliseconds and settlement mark source. Marks can include the right boundary. |
| `index_observations`, `index_only` | Verified supplemental Binance index closes, with their own source URLs and hashes. The second relation contains only closes without a matching mark. |
| `raw_marks` | Original partition values before applying supplemental index prices. Mark provenance and timestamps in `marks` remain unchanged. |
| `option_underlying` | Gate one-minute underlying index candles recovered during gaps in the option archive. A candle establishes no option price or liquidity. |
| `depth` | Sampled liquidity summaries and observed top-of-book quotes. The live Shadow node subscribes to Gate best bid, ask and sizes. These samples cannot recreate a continuous order book. |
| `candles_10s` | Traded Gate intervals from trade summaries, published ten-second candles and available short trade windows. |
| `gate_bars_10s(contract,begin_t,end_t)` | Ten-second valuation grid for aligned times. Filter out synthetic rows for strategies requiring an actual trade. |
| `coverage`, `short_coverage` | Per-symbol counts, leading and trailing gaps, missing activity fields, funding without marks and short-bar coverage. |
| `absent_archives`, `range_corrections`, `checked_funding_gaps` | Missing monthly files, original published range exceptions and verified settlement gaps. An absent archive can have REST recovery. |

`synthetic` flags all carry-forward candles. `reported=false` distinguishes absent
source rows. A carried price can value a position but supplies no evidence of an
executable trade. Unknown turnover, taker flow, counts, rates and marks stay null.
The [dashboard reader](../gate_dashboard/README.md#read-historical-inputs) and
[Gate trade closes](gate_bars.py) use only the published database. The importer
reads exchange files inside `normalized/sources/` and preserves import receipts
in `normalized/inventory/`. Files from older studies outside `normalized/` cannot
override the catalogue.

## Gate spot history

The [spot manifest](gate_spot_4h.csv) covers 21 Gate USDT pairs from 2024-09-15
through 2026-12-13 UTC, including warm-up for the one-year spread studies. Each pair
has 4,920 four-hour candles. Use `t` for the opening second and `close_t` for the
exclusive end. Only use the close after that boundary. The published table preserves
Gate's OHLC even on the 19 reported zero-volume bars. Those bars supply no fills.

Open the existing dated catalogue with `shared_data.market_db.connect()`. It binds
`tables/spot_candles_4h/gate.parquet` as a session view so the catalogue checksum
stays valid for the original uploads. New catalogue builds include the view directly.
For a DuckDB shell on the dated snapshot, run the following from `market/normalized/`.

```sql
CREATE TEMP VIEW spot_candles_4h AS FROM read_parquet('tables/spot_candles_4h/gate.parquet');
SELECT symbol, min(t), max(close_t), count(*) FROM spot_candles_4h GROUP BY symbol;
```

The Parquet file is sufficient for replay. To reproduce it from the 126 pinned
public responses, run `python/.venv/bin/python -m shared_data.gate_spot --download`.
Omit `--download` to rebuild offline from `sources/gate/spot_4h/`. The importer
checks the source hashes, every UTC slot, the closed flag and exact OHLCV before
replacing the partition. It keeps `volume` in base units and `quote_volume` in USDT.
The source URL and SHA-256 identify the exchange response for each candle.

## Verified supplements

The optional `sources/backfill/` directory preserves public response bodies and
manifests. Keep it with the snapshot when rebuilding the catalogue. The normal
`shared_data.market_db` command validates and loads the available supplements
into the replacement catalogue. It leaves the original Parquet partitions intact.
Removing a supplement from the input directory and rebuilding omits its relations.

- `binance_index/manifest.csv` records each five-minute request and a matching
  monthly ZIP or one-minute response. Files in `raw/` are named by SHA-256.
  `t` is the close in UTC seconds, equivalent to `(close_ms + 1) // 1000`.
  `reported_count` retains the ninth exchange field. A zero does not establish
  activity. The index can fill a null only on the same venue, symbol and close.
  A conflicting existing price stops publication.
- `option_underlying/` contains the captured pages, their receipts and the
  offline builder. The catalogue checks the Parquet digest before loading.
  `t` is the opening second and `close_t` the exclusive end. Use a candle
  only once it closes. `received_ns` is the local archive download time.
  Option-chain availability must still come from the original option records.

## Gate BTC and ETH USDT options

`option_contracts` includes expired names. Join on `contract` for underlying, strike,
option type, expiry, listing time and terms. Inspect `expiry_source` for names inferred
from an expiry date and the 08:00 UTC convention. Filter `is_test` out of training.
`option_contract_history` records observed changes in active terms. Expired listings
can lack original terms. `option_settlements` keeps each distinct publication, including
revisions. Conflicting prices leave the contract's summary settlement price null.

`option_minutes` contains one row per unambiguous archived contract and minute.
Use `two_sided` to require usable bid and ask prices and sizes. The table also reports
mark IV, delta, gamma, vega, theta, mark, and available volume and open interest.
An absent side has null price and size. Exact repeats collapse. When Gate gives
incompatible versions at the same timestamp, `option_quote_conflicts` holds the
versions separately. This relation exists when the archive has conflicts.

- `event_ns` is the timestamp from Gate's archive key with one-minute resolution.
  `receipt_ns` is when the local importer finished receiving the file. Historical
  downloads cannot reconstruct the original live receipt clock.
- `option_trading` contains nonempty minute totals in contracts, with last trade
  event time and local receipt time. `option_windows` records the queried ranges.
  Zero volume is reported only within those completed ranges.
- `option_interest` uses Gate's response timestamp and the local receipt clock.
  The archive lacks historical open interest. For point-in-time studies also check
  `interest_event_ns` and `last_trade_ns`. A minute total becomes known after that minute.
- `option_coverage` reports field coverage per underlying and UTC day. Archive
  minutes begin in September 2025. Settlements and transactions extend further back.
  Option observations have their own clocks and do not use the perpetual snapshot cutoff.

Use `option_training_minutes` for BTC and ETH quotes with positive two-sided
prices and sizes, positive mark IV, valid delta, static contract identifiers,
and both clocks. The view includes expired contracts up to expiry. It excludes
test contracts and retains missing recommended fields. A later settlement
publication does not extend the scheduled expiry. Listing terms are available
separately in `option_contract_history` only when observed.

Call `option_quote_gaps(begin_t, stop_t)` with minute-aligned UTC epoch seconds for
the desired half-open window. It reports missing minute ranges per underlying,
including wholly absent days. It checks whether any archived contract exists
for that underlying in each minute. Inspect `option_coverage` for missing sides,
locked or crossed quotes and clock errors. `option_contract_coverage` reports
each strike and expiry, including known contracts without quotes. Its
`missing_inside` count covers the interval between the first and last observed
quotes. A first observation does not establish a listing time.

## Import and refresh

Use a single closed five-minute boundary for the perpetual commands. Pass it as
`--end` in epoch seconds. The default start is 2023-01-01 UTC. Run the metadata
snapshots daily and whenever contract changes are observed. Each invocation records
its own time. These commands do not install a scheduler.

```sh
python/.venv/bin/python -m shared_data.archives gate --snapshot
python/.venv/bin/python -m shared_data.archives binance --snapshot
```

Fetch the desired venue and datasets with `shared_data.archives`. The historical
Gate marks archive includes index prices. For incomplete months use `--recent`.
Use `--recover` on eligible series to check missing days. Gate REST history has a
limited lookback. Use `--symbol` for a focused repair. A typical refresh follows
this order, using the value of `END` chosen for the snapshot.

```sh
python/.venv/bin/python -m shared_data.archives gate candles marks funding depth --end "$END"
python/.venv/bin/python -m shared_data.archives binance candles marks index funding depth --end "$END"
python/.venv/bin/python -m shared_data.archives gate candles marks index --recent --end "$END"
python/.venv/bin/python -m shared_data.archives binance candles marks index funding --recent --end "$END"
python/.venv/bin/python -m shared_data.gate_trades --end "$END"
python/.venv/bin/python -m shared_data.short_bars --end "$END"
python/.venv/bin/python -m shared_data.normalize candles --end "$END"
python/.venv/bin/python -m shared_data.normalize funding --end "$END"
python/.venv/bin/python -m shared_data.market_db --audit --end "$END"
```

For missing Gate marks, request `shared_data.archives gate funding_updates` for
the affected months and symbols. Rerun `shared_data.normalize funding`. The importer
prefers an unambiguous observation at the closing boundary. For an otherwise
empty interval it can use the final observation strictly inside that interval,
marked `funding_update_tick` with its actual `observed_ns`. An index can
supplement an existing mark when the prices agree. For a delayed
payment without a scheduled mark, an update at the actual payment timestamp
must also match the published rate. Look for `funding_update` in `source` or
`mark_source`.

For unpublished months, `shared_data.recent_trades --start ... --end ...` takes
one month or a smaller window within a calendar month. It removes individual trades
after aggregation. Rerun candle normalization after a recovery. Check missing funding
with `shared_data.archives gate funding --verify-gaps` or the Binance equivalent.
Publish the catalogue again after any change of tables, metadata or gaps.

```sh
python/.venv/bin/python -m shared_data.gate_options history
python/.venv/bin/python -m shared_data.gate_options quotes
python/.venv/bin/python -m shared_data.gate_options snapshot --minutes 60
python/.venv/bin/python -m shared_data.market_db --audit --end "$END"
```

The options importer reads all strikes and expirations in the selected dates.
Set an earlier `--start` for pre-2023 settlement and trading history. Repeating
`quotes` skips stored minutes. A listed file can be empty or contain only
other underlyings. These minutes remain gaps and are rechecked on the next import.
The snapshot command runs for the specified number
of samples, once per minute. Check the audit CSVs under `normalized/` after import.

Run `shared_data.compact` without flags first. It verifies candles, payment keys and
marks. With `--apply` it records import receipts in `inventory/` and removes redundant
perpetual staging files from completed months. Keep the receipts for incremental
imports. A receipt with a later `financing_end` protects published marks and funding
while allowing a pending listing's candle history to be imported independently.
A full rebuild with a different start needs its own root. Avoid running
compaction during a download or rebuild of the same perpetual partitions.
