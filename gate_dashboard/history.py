"""Persist closed Gate market observations independently of individual strategy runs."""

import asyncio
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .gate import (
    FUNDING_CLOCK_SKEW,
    INTERVALS,
    GateError,
    GateRest,
    current_ms,
    number,
    settle_for,
)
from .portfolio import HOUR, STEP, Contract, MarketBar
from .scenarios import (
    FIVE_MINUTES,
    aggregate,
    archived_candles,
    archived_funding,
    candle,
)


def _gaps(
    times: Iterable[int], start: int, end: int, step: int
) -> Iterator[tuple[int, int]]:
    cursor = start
    for t in times:
        if cursor < t:
            yield cursor, t
        cursor = t + step

    if cursor < end:
        yield cursor, end


@contextmanager
def open_history(
    path: Path, archive: Path, start: int, end: int
) -> Iterator["MarketHistory"]:
    """Open one worker's local database and unsigned public client."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db, asyncio.Runner() as runner:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS contracts (
                symbol TEXT PRIMARY KEY, spec TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL, t INTEGER NOT NULL,
                open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL,
                close TEXT NOT NULL, volume TEXT NOT NULL,
                PRIMARY KEY(symbol, t)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS settlements (
                symbol TEXT NOT NULL, t INTEGER NOT NULL, rate TEXT, mark TEXT,
                PRIMARY KEY(symbol, t)
            ) WITHOUT ROWID;
        """)
        client = httpx.AsyncClient(timeout=12, follow_redirects=False)
        try:
            yield MarketHistory(db, archive, start, end, runner, GateRest(client))
        finally:
            runner.run(client.aclose())


class MarketHistory:
    """Read exact, reusable inputs for a synchronous backtest, including optional warm-up."""

    def __init__(
        self,
        db: sqlite3.Connection,
        archive: Path,
        start: int,
        end: int,
        runner: asyncio.Runner,
        gate: GateRest,
    ) -> None:
        self._db = db
        self._archive = archive
        self._start = start
        self._end = end
        self._runner = runner
        self._gate = gate
        self.requests = 0
        self.inserted = 0

    def _window(
        self,
        symbol: str,
        start: int | None,
        end: int | None,
    ) -> tuple[int, int]:
        settle_for(symbol, public_history=True)
        start = self._start if start is None else start
        end = self._end if end is None else end

        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= min(self._end, current_ms() // 1000)
        ):
            raise ValueError("Expected a closed UTC window within the backtest cutoff")
        return start, end

    def contract(self, symbol: str) -> dict:
        """Pin contract metadata on first use, preferring the local study snapshot."""
        settle_for(symbol, public_history=True)
        row = self._db.execute(
            "SELECT spec FROM contracts WHERE symbol=?", (symbol,)
        ).fetchone()

        if row:
            return json.loads(row[0])
        path = self._archive / "gate.json"
        spec = None

        if path.is_file():
            specs = json.loads(path.read_bytes(), parse_float=Decimal)
            spec = next((s for s in specs if s["name"] == symbol), None)

        if spec is None:
            self.requests += 1
            spec = self._runner.run(self._gate.contract(symbol))

        if not isinstance(spec, dict) or spec.get("name") != symbol:
            raise GateError(f"Invalid contract for {symbol}")

        if (
            spec.get("enable_decimal") is True
            and number(spec.get("order_size_min")) == 0
        ):
            Contract.parse({**spec, "order_size_min": "1"})
        else:
            Contract.parse(spec)
        interval = number(spec.get("funding_interval"))
        if interval is None or interval <= 0 or interval % HOUR:
            raise GateError(f"Invalid funding interval for {symbol}")
        with self._db:
            self.inserted += self._db.execute(
                "INSERT OR IGNORE INTO contracts VALUES (?,?)",
                (symbol, json.dumps(spec, default=str, allow_nan=False)),
            ).rowcount
        return json.loads(
            self._db.execute(
                "SELECT spec FROM contracts WHERE symbol=?", (symbol,)
            ).fetchone()[0]
        )

    def _missing(self, symbol: str, start: int, end: int) -> list[tuple[int, int]]:
        rows = self._db.execute(
            "SELECT t FROM candles WHERE symbol=? AND t>=? AND t<? ORDER BY t",
            (symbol, start, end),
        )
        return list(_gaps((t for (t,) in rows), start, end, FIVE_MINUTES))

    def _save_bars(self, symbol: str, rows: Iterable[tuple[int, MarketBar]]) -> None:
        with self._db:
            self.inserted += self._db.executemany(
                "INSERT OR IGNORE INTO candles VALUES (?,?,?,?,?,?,?)",
                (
                    (
                        symbol,
                        t,
                        str(b.open),
                        str(b.high),
                        str(b.low),
                        str(b.close),
                        str(b.volume),
                    )
                    for t, b in rows
                ),
            ).rowcount

    def _fetch_bars(self, symbol: str, start: int, end: int) -> None:
        self.requests += 1
        rows = self._runner.run(self._gate.historical_candles(symbol, "5m", start, end))
        page = {}
        try:
            for row in rows:
                t = row["t"]

                if (
                    type(t) is not int
                    or not start <= t < end
                    or t % FIVE_MINUTES
                    or t in page
                ):
                    raise GateError(f"Invalid candle time for {symbol}")
                page[t] = candle(symbol, t, *(str(row[k]) for k in "ohlcv"))
        except (KeyError, TypeError, InvalidOperation) as e:
            raise GateError(f"Invalid candle data for {symbol}") from e
        self._save_bars(symbol, page.items())
        if len(page) != (end - start) // FIVE_MINUTES:
            raise GateError(
                f"Incomplete candle history for {symbol} in [{start}, {end})"
            )

    def bars(
        self,
        symbol: str,
        interval: str = "5m",
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> dict[int, MarketBar]:
        """Return traded UTC bars by opening second, filling only missing five-minute slots."""
        start, end = self._window(symbol, start, end)

        if interval not in INTERVALS:
            raise ValueError("Unknown Gate candle interval")
        step = INTERVALS[interval]
        start = (start + step - 1) // step * step
        end = end // step * step
        if start >= end:
            return {}

        gaps = self._missing(symbol, start, end)
        if gaps:
            for first, last in gaps:
                self._save_bars(
                    symbol, archived_candles(self._archive, symbol, first, last)
                )
            page = 2000 * FIVE_MINUTES
            for first, last in self._missing(symbol, start, end):
                for t in range(first, last, page):
                    self._fetch_bars(symbol, t, min(t + page, last))

        rows = self._db.execute(
            "SELECT t,open,high,low,close,volume FROM candles "
            "WHERE symbol=? AND t>=? AND t<? ORDER BY t",
            (symbol, start, end),
        )
        return aggregate(((t, candle(symbol, t, *values)) for t, *values in rows), step)

    def _fetch_rates(
        self, symbol: str, start: int, end: int, rates: dict[int, Decimal]
    ) -> None:
        self.requests += 1
        page = self._runner.run(self._gate.funding(symbol, start, end))
        for row in page:
            t = row["t"]
            rate = number(row.get("r"))
            if not start <= t < end or t % HOUR > FUNDING_CLOCK_SKEW or rate is None:
                raise GateError(f"Invalid funding for {symbol}")
            boundary = t // HOUR * HOUR
            if rates.setdefault(boundary, rate) != rate:
                raise GateError(f"Conflicting funding for {symbol}")

    def _load_rates(
        self,
        symbol: str,
        start: int,
        end: int,
        interval: int,
    ) -> None:
        # A row with no rate represents a checked, non-settlement hour. A rate
        # without a mark is resumable if mark retrieval fails or the worker stops.
        rows = self._db.execute(
            "SELECT t FROM settlements WHERE symbol=? AND t>=? AND t<? ORDER BY t",
            (symbol, start, end),
        )
        gaps = list(_gaps((t for (t,) in rows), start, end, HOUR))
        if not gaps:
            return
        rates, marks = archived_funding(self._archive, symbol, start - interval, end)

        for left, right in gaps:
            # Keep pages below the 100-row funding limit even during hourly settlement
            for first in range(left, right, 72 * HOUR):
                last = min(first + 72 * HOUR, right)
                hours = range(first, last, HOUR)
                covered = [t for t in hours if t in rates or t - t % interval in rates]
                for gap_start, gap_end in _gaps(covered, first, last, HOUR):
                    self._fetch_rates(symbol, gap_start, gap_end, rates)

                if any(t % interval == 0 and t not in rates for t in hours):
                    raise GateError(f"Incomplete funding history for {symbol}")

                if any(t in rates and t in marks and marks[t] <= 0 for t in hours):
                    raise GateError(f"Invalid settlement mark for {symbol}")
                with self._db:
                    self.inserted += self._db.executemany(
                        "INSERT OR IGNORE INTO settlements VALUES (?,?,?,?)",
                        (
                            (
                                symbol,
                                t,
                                str(rates[t]) if t in rates else None,
                                str(marks[t]) if t in rates and t in marks else None,
                            )
                            for t in hours
                        ),
                    ).rowcount

    def _fetch_mark(self, symbol: str, t: int) -> Decimal:
        self.requests += 1
        rows = self._runner.run(
            self._gate.historical_candles(symbol, "15m", t - STEP, t, mark=True)
        )

        if (
            isinstance(rows, list)
            and len(rows) == 1
            and isinstance(rows[0], dict)
            and rows[0].get("t") == t - STEP
        ):
            mark = number(rows[0].get("c"))
            if mark is not None and mark > 0:
                return mark
        raise GateError(f"Missing funding mark for {symbol} at {t}")

    def settlements(
        self,
        symbol: str,
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> dict[int, tuple[Decimal, Decimal]]:
        """Return settled rates and closing marks by scheduled UTC boundary."""
        start, end = self._window(symbol, start, end)
        first = (start + HOUR - 1) // HOUR * HOUR
        if first >= end:
            return {}
        interval = int(self.contract(symbol)["funding_interval"])
        self._load_rates(symbol, first, end, interval)
        rows = self._db.execute(
            "SELECT t,rate,mark FROM settlements WHERE symbol=? AND t>=? AND t<? "
            "AND rate IS NOT NULL ORDER BY t",
            (symbol, first, end),
        ).fetchall()
        result = {}

        for t, rate, mark in rows:
            if mark is None:
                mark = self._fetch_mark(symbol, t)
                with self._db:
                    self._db.execute(
                        "UPDATE settlements SET mark=? WHERE symbol=? AND t=? AND mark IS NULL",
                        (str(mark), symbol, t),
                    )
            result[t] = Decimal(rate), Decimal(mark)
        return result
