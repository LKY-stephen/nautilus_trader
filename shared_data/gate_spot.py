"""Publish the checksum-pinned Gate four-hour spot history for offline replays."""

import argparse
import asyncio
import csv
import json
import re
import time
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import duckdb
import httpx

from .archives import ROOT, Fetcher, Source
from .backfill import _checked_file
from .normalize import PRICE, publish, sql_path

STEP = 4 * 3600
MANIFEST = Path(__file__).with_name("gate_spot_4h.csv")
PARTITION = Path("tables") / "spot_candles_4h" / "gate.parquet"


class SpotPage(NamedTuple):
    """Identify a single Gate response by pair, half-open UTC window and digest."""

    symbol: str
    start: int
    end: int
    sha256: str

    def source(self, root: Path) -> Source:
        """Return the exact public request and corresponding cache file."""
        asset = self.symbol.removesuffix("_USDT")

        return Source(
            root / "sources" / "gate" / "spot_4h" / f"{asset}-{self.start}.json",
            "https://api.gateio.ws/api/v4/spot/candlesticks"
            f"?currency_pair={self.symbol}&interval=4h&from={self.start}&to={self.end - 1}",
        )


def _pages(manifest: Path) -> list[SpotPage]:
    pages = []
    starts = set()
    stops = {}
    with manifest.open(encoding="ascii", newline="") as stream:
        for row in csv.DictReader(stream):
            symbol = row["symbol"]
            start, end = int(row["start_t"]), int(row["end_t"])
            if (
                not re.fullmatch(r"[A-Z0-9]+_USDT", symbol)
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
                or start % STEP
                or end % STEP
                or not 0 <= start < end <= time.time()
                or start != stops.get(symbol, start)
            ):
                raise ValueError(f"Invalid Gate spot window for {symbol} at {start}")

            if symbol not in stops:
                starts.add(start)
            stops[symbol] = end
            pages.append(SpotPage(symbol, start, end, row["sha256"]))

    if len(starts) != 1 or len(set(stops.values())) != 1:
        raise ValueError("Expected a common Gate spot history window")
    return pages


def spot_candles(rows: list, symbol: str, start: int, end: int) -> Iterator[tuple]:
    """Decode a contiguous range of closed four-hour Gate spot candles."""
    times = range(start, end, STEP)
    if start % STEP or end % STEP or start >= end:
        raise ValueError("Invalid Gate spot candle window")

    if not isinstance(rows, list) or len(rows) != len(times):
        raise ValueError(f"Incomplete Gate spot page for {symbol} at {start}")

    for t, row in zip(times, rows, strict=True):
        if (
            not isinstance(row, list)
            or len(row) != 8
            or row[0] != str(t)
            or not (row[7] == "true" or row[7] is True)
            or not all(isinstance(value, str) for value in row[1:7])
        ):
            raise ValueError(f"Invalid closed Gate spot candle for {symbol} at {t}")

        # Gate reports turnover first and base volume after the opening price
        try:
            values = [Decimal(value) for value in row[1:7]]
        except InvalidOperation as e:
            raise ValueError(f"Invalid Gate spot OHLCV for {symbol} at {t}") from e
        turnover, close, high, low, opening, volume = values

        if (
            not all(
                v.is_finite() and v.as_tuple().exponent >= -18 and v.adjusted() < 20
                for v in values
            )
            or not 0 < low <= min(opening, close) <= max(opening, close) <= high
            or min(volume, turnover) < 0
        ):
            raise ValueError(f"Invalid Gate spot OHLCV for {symbol} at {t}")

        yield t, opening, high, low, close, volume, turnover


def _rows(root: Path, page: SpotPage) -> Iterator[tuple]:
    source = page.source(root)
    rows = json.loads(_checked_file(source.path, page.sha256))
    for bar in spot_candles(rows, page.symbol, page.start, page.end):
        yield page.symbol, *bar, source.url, page.sha256


def publish_spot(root: Path, manifest: Path = MANIFEST) -> int:
    """Validate every page before replacing the single spot partition."""
    columns = {
        "symbol": "VARCHAR",
        "t": "BIGINT",
        **dict.fromkeys(
            ("open", "high", "low", "close", "volume", "quote_volume"), PRICE
        ),
        "source_url": "VARCHAR",
        "sha256": "VARCHAR",
    }

    with TemporaryDirectory(dir=root) as directory, duckdb.connect() as db:
        path = Path(directory) / "spot.csv"
        with path.open("w", encoding="ascii", newline="") as stream:
            writer = csv.writer(stream)
            for page in _pages(manifest):
                writer.writerows(_rows(root, page))
        return publish(
            db,
            root / PARTITION,
            f"""SELECT 'gate' AS venue, *, t+{STEP} AS close_t
            FROM read_csv({sql_path(path)}, header=false, auto_detect=false, columns={columns})
            ORDER BY symbol,t""",
        )


async def _download(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=35) as client:
        fetcher = Fetcher(client, root, delay=0.2, reserve=1024**3)
        await fetcher.run((p.source(root) for p in _pages(MANIFEST)), workers=4)


def main() -> None:
    """Refresh the local spot partition, optionally downloading missing inputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--download", action="store_true", help="Fetch missing public pages"
    )
    args = parser.parse_args()
    if args.download:
        asyncio.run(_download(args.root))
    print(f"Published {publish_spot(args.root):,} Gate spot candles")


if __name__ == "__main__":
    main()
