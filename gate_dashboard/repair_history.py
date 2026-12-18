"""Prepare Gate candles, funding or contract sizes separately from offline backtests."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from .execution import Contract, first_open
from .gate import GateError, GateRateLimit, current_ms, number
from .history import VOLUME_BLOCK as BLOCK
from .history import MarketHistory, _candle_page, open_history
from .scenarios import FIVE_MINUTES, MARKET

PAGE = 2000 * FIVE_MINUTES


def repair_contract_size(history: MarketHistory, symbol: str) -> bool:
    """Recover a truncated decimal minimum only from the same Gate configuration."""
    spec = history.contract(symbol)
    if (
        spec.get("enable_decimal") is not True
        or number(spec.get("order_size_min")) != 0
    ):
        return False
    gate = history._public_client(symbol, "decimal contract size")
    current = history._runner.run(gate.contract(symbol))
    # Matching the symbol alone could import new terms into a pinned study.
    fields = (
        "create_time",
        "config_change_time",
        "quanto_multiplier",
        "order_size_max",
        "order_price_round",
    )
    if (
        not isinstance(current, dict)
        or current.get("name") != symbol
        or current.get("enable_decimal") is not True
        or current.get("type") != spec.get("type")
        or any(
            (value := number(spec.get(k))) is None
            or value <= 0
            or number(current.get(k)) != value
            for k in fields
        )
    ):
        raise GateError(f"Gate contract configuration changed for {symbol}")
    minimum = Contract.parse(current).minimum
    if minimum >= 1:
        raise GateError(f"Expected a fractional minimum for {symbol}")
    updated = {**spec, "order_size_min": str(minimum)}
    Contract.parse(updated)
    with history._db:
        original = history._db.execute(
            "SELECT spec FROM contracts WHERE symbol=?", (symbol,)
        ).fetchone()
        if not original or json.loads(original[0]) != spec:
            raise GateError(f"Stored contract changed for {symbol}")
        changed = history._db.execute(
            "UPDATE contracts SET spec=? WHERE symbol=? AND spec=?",
            (json.dumps(updated, allow_nan=False), symbol, original[0]),
        ).rowcount
        if changed != 1:
            raise GateError(f"Stored contract changed for {symbol}")
    return True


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
        history._verify_quiet(symbol, left, right)
    return history._missing(symbol, start, end)


def repair_funding(history: MarketHistory, symbol: str, start: int, end: int) -> int:
    """Cache settled rates and their marks from launch through the exclusive cutoff."""
    start, end = history._window(symbol, start, end)
    launch = int(history.contract(symbol).get("launch_time") or 0)
    if launch >= end:
        raise ValueError(f"No funding window after launch for {symbol}")
    return len(history.settlements(symbol, start=max(start, launch), end=end))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--funding-only",
        action="store_true",
        help="Cache settled funding rates and mark prices without fetching trade candles",
    )
    mode.add_argument(
        "--contract-sizes-only",
        action="store_true",
        help="Verify and repair zero minimums in decimal-enabled contract snapshots",
    )
    parser.add_argument(
        "--start", type=int, required=True, help="First UTC epoch second"
    )
    parser.add_argument(
        "--end", type=int, required=True, help="Exclusive UTC epoch second"
    )
    parser.add_argument("symbols", nargs="+")
    args = parser.parse_args()
    repaired = 0
    with open_history(args.history_db, MARKET, args.start, args.end) as history:
        for symbol in args.symbols:
            try:
                if args.contract_sizes_only:
                    changed = repair_contract_size(history, symbol)
                    repaired += int(changed)
                    print(f"{symbol} minimum {'repaired' if changed else 'unchanged'}")
                    continue
                if args.funding_only:
                    count = repair_funding(history, symbol, args.start, args.end)
                    print(f"{symbol} has {count} funding rates with settlement marks")
                    continue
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
        if args.contract_sizes_only:
            print(
                f"Repaired {repaired} minimums using {history.requests} public requests"
            )
        else:
            print(
                f"Saved {history.inserted} records using {history.requests} public requests"
            )


if __name__ == "__main__":
    main()
