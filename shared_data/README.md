# Shared Binance and Gate Data

`market/` is a local archive of public exchange data excluded from Git. Keep the original
snapshot to reproduce older studies. Store models, account records and reports with each
strategy.

The [dashboard history reader](../gate_dashboard/README.md#read-historical-inputs) fills
gaps in SQLite from these paths under `market/`. Studies use the common period
after launch and warm-up through the first unresolved input. The
[public repair command](../gate_dashboard/README.md#read-historical-inputs) stores
evidence of quiet intervals separately from observed candles.

| Input | Archive path |
| ----- | ------------ |
| Contract terms | `gate.json` |
| Five-minute candles | `positioning/gate/` |
| Funding rates and marks | `settlements/`, `marks/`, `hourly_rl/` |

For direct archive access, [binance_gate.py](binance_gate.py) provides cache paths,
public HTTP requests and compressed series. [`trade_closes(symbol, hour)`](gate_bars.py)
returns twelve five-minute closes with `None` for missing trades. Pass a token such as
`BTC` and the UTC hour's start in epoch seconds.
