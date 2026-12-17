"""Check missing Gate candle timestamps separately from offline backtests."""

import argparse
import gzip
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from .execution import HOUR, first_open
from .gate import GateError, GateRateLimit, current_ms, number
from .history import MarketHistory, _candle_page, open_history
from .scenarios import FIVE_MINUTES, MARKET

BLOCK = 8 * HOUR
PAGE = 2000 * FIVE_MINUTES


def _check_volume(history: MarketHistory, symbol: str, start: int, end: int) -> None:
    """Certify sparse intervals only when a separate Gate total accounts for every trade."""
    path = history._archive / "gate" / (symbol.replace("_", "") + ".json.gz")
    if not path.is_file():
        return
    totals = {}
    with gzip.open(path) as stream:
        for row in json.load(stream, parse_float=Decimal):
            t = row["t"]
            if type(t) is not int or t % BLOCK:
                raise GateError(f"Invalid Gate 8h timestamp for {symbol}")
            if not start <= t < end:
                continue
            value = number(row.get("v"))
            if t in totals or value is None or value < 0:
                raise GateError(f"Invalid Gate 8h candle for {symbol}")
            totals[t] = value
    rows = history._db.execute(
        "SELECT t,volume FROM candles WHERE symbol=? AND t>=? AND t<?",
        (symbol, start, end),
    )
    volumes = {t: Decimal(value) for t, value in rows}
    quiet = []
    for t, total in totals.items():
        times = range(t, t + BLOCK, FIVE_MINUTES)
        if sum(volumes.get(at, 0) for at in times) == total:
            quiet.extend(
                (symbol, at, "Gate 8h volume") for at in times if at not in volumes
            )
    with history._db:
        history.inserted += history._db.executemany(
            "INSERT OR IGNORE INTO quiet_candles VALUES (?,?,?)", quiet
        ).rowcount


def repair_candles(
    history: MarketHistory, symbol: str, start: int, end: int
) -> list[tuple[int, int]]:
    """Save checked rows by page and return gaps still needing older archive data."""
    start, end = history._window(symbol, start, end)
    launch = int(history.contract(symbol).get("launch_time") or 0)
    start = first_open(max(start, launch), FIVE_MINUTES)
    end -= end % FIVE_MINUTES
    if start >= end:
        raise ValueError(f"No closed candles after launch for {symbol}")
    left, right = start - start % BLOCK, end - end % BLOCK
    if not history._load_archive(symbol, left, end):
        return []
    # The public five-minute API rejects historical windows older than 10,000 points.
    recent = first_open(current_ms() // 1000, FIVE_MINUTES) - 9999 * FIVE_MINUTES
    for t in range(max(start, recent), end, PAGE):
        stop = min(t + PAGE, end)
        gaps = history._missing(symbol, t, stop)
        if not gaps:
            continue
        first, last = gaps[0][0], gaps[-1][1]
        gate = history._public_client(symbol, "5m candle", first)
        rows = history._runner.run(gate.historical_candles(symbol, "5m", first, last))
        page = _candle_page(symbol, rows, first, last)
        history._save_bars(symbol, page.items())
    if left < right:
        _check_volume(history, symbol, max(left, first_open(launch, BLOCK)), right)
    return history._missing(symbol, start, end)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", type=Path, required=True)
    parser.add_argument(
        "--start", type=int, required=True, help="First UTC epoch second"
    )
    parser.add_argument(
        "--end", type=int, required=True, help="Exclusive UTC epoch second"
    )
    parser.add_argument("symbols", nargs="+")
    args = parser.parse_args()
    with open_history(args.history_db, MARKET, args.start, args.end) as history:
        for symbol in args.symbols:
            try:
                gaps = repair_candles(history, symbol, args.start, args.end)
            except GateRateLimit:
                print(
                    f"{symbol} deferred by Gate rate limit. Rerun to resume from the cache."
                )
                break
            if gaps:
                first = datetime.fromtimestamp(gaps[0][0], UTC)
                print(
                    f"{symbol} has {len(gaps)} unresolved ranges from {first.isoformat()}"
                )
            else:
                print(f"{symbol} has complete candle coverage")
        print(
            f"Saved {history.inserted} records using {history.requests} public requests"
        )


if __name__ == "__main__":
    main()
