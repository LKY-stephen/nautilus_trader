"""Persist closed Gate market observations independently of individual strategy runs."""

import asyncio
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .execution import HOUR, STEP, Contract, MarketBar, first_open
from .gate import (
    FUNDING_CLOCK_SKEW,
    INTERVALS,
    GateError,
    GateRest,
    current_ms,
    number,
    settle_for,
)
from .scenarios import (
    FIVE_MINUTES,
    aggregate,
    archived_candles,
    archived_funding,
    candle,
)


class MissingHistory(ValueError):
    """An unresolved observation in an otherwise usable local archive."""

    def __init__(self, symbol: str, kind: str, t: int | None) -> None:
        self.t = t
        message = f"Missing stored Gate {kind} for {symbol}"
        if t is not None:
            message += f" at {datetime.fromtimestamp(t, UTC):%Y-%m-%d %H:%M} UTC"
        super().__init__(
            f"{message}. Restore the local data or choose a covered window."
        )


class WindowChange(ValueError):
    """Rebuild the study and the account over a smaller, fully covered window."""

    def __init__(self, start: int, end: int, reason: str) -> None:
        super().__init__(reason)
        self.start = start
        self.end = end


def _gaps(
    times: Iterable[int], start: int, end: int, step: int
) -> Iterator[tuple[int, int]]:
    cursor = start
    for t in times:
        if t < cursor or (t - cursor) % step:
            raise GateError(f"Unexpected stored timestamp at {t}")
        if cursor < t:
            yield cursor, t
        cursor = t + step

    if cursor < end:
        yield cursor, end


@contextmanager
def open_history(
    path: Path, archive: Path, start: int, end: int, *, local_only: bool = False
) -> Iterator["MarketHistory"]:
    """Open cached history with optional public backfill outside dashboard replays."""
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
            CREATE TABLE IF NOT EXISTS quiet_candles (
                symbol TEXT NOT NULL, t INTEGER NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY(symbol, t)
            ) WITHOUT ROWID;
        """)
        if local_only:
            yield MarketHistory(db, archive, start, end, runner, None)
            return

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
        gate: GateRest | None,
    ) -> None:
        self._db = db
        self._archive = archive
        self._start = start
        self._end = end
        self._runner = runner
        self._gate = gate
        self.requests = 0
        self.inserted = 0
        self.flat_bars = 0
        self._snapshot: dict[str, dict] | None = None

    def _spec(self, symbol: str) -> dict | None:
        if self._snapshot is None:
            path = self._archive / "gate.json"
            if not path.is_file():
                return None
            specs = json.loads(path.read_bytes(), parse_float=Decimal)
            self._snapshot = {s["name"]: s for s in specs}
        return self._snapshot.get(symbol)

    def check_launch(
        self, symbols: Iterable[str], start: int, step: int, warmup: int
    ) -> None:
        """Require a full warm-up after the last known contract launch."""
        if self._gate is not None:
            return
        latest = first_open(start, step) - warmup
        limiting = None
        for symbol in symbols:
            row = self._db.execute(
                "SELECT spec FROM contracts WHERE symbol=?", (symbol,)
            ).fetchone()
            spec = json.loads(row[0]) if row else self._spec(symbol)
            launch = (spec or {}).get("launch_time")
            if launch and int(launch) > latest:
                latest, limiting = int(launch), symbol
        if limiting:
            first = first_open(latest, step) + warmup
            reason = f"{limiting} launched at {datetime.fromtimestamp(latest, UTC):%Y-%m-%d %H:%M:%S} UTC. Warm-up requires {warmup} seconds."
            if first >= self._end:
                raise ValueError(f"No complete window after launch. {reason}")
            raise WindowChange(first, self._end, reason)

    def restrict(self, start: int, end: int) -> None:
        """Discard counts from a partial study while keeping its cached inputs."""
        if not self._start <= start < end <= self._end or (start, end) == (
            self._start,
            self._end,
        ):
            raise ValueError("Expected a smaller covered backtest window")
        self._start, self._end = start, end
        self.flat_bars = 0

    def _public_client(self, symbol: str, kind: str, t: int | None = None) -> GateRest:
        if self._gate is None:
            raise MissingHistory(symbol, kind, t)

        self.requests += 1
        return self._gate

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
        spec = self._spec(symbol)

        if spec is None:
            gate = self._public_client(symbol, "contract specification")
            spec = self._runner.run(gate.contract(symbol))

        if not isinstance(spec, dict) or spec.get("name") != symbol:
            raise GateError(f"Invalid contract for {symbol}")

        Contract.historical(spec)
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
            "SELECT t FROM candles WHERE symbol=? AND t>=? AND t<? "
            "UNION SELECT t FROM quiet_candles WHERE symbol=? AND t>=? AND t<? ORDER BY t",
            (symbol, start, end) * 2,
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
        gate = self._public_client(symbol, "5m candle", start)
        rows = self._runner.run(gate.historical_candles(symbol, "5m", start, end))
        page = _candle_page(symbol, rows, start, end)
        self._save_bars(symbol, page.items())
        if len(page) != (end - start) // FIVE_MINUTES:
            raise GateError(
                f"Incomplete candle history for {symbol} in [{start}, {end})"
            )

    def _previous_close(self, symbol: str, start: int) -> Decimal | None:
        # Never cross a hole or take a future trade as the seed for a quiet run.
        spec = self._db.execute(
            "SELECT spec FROM contracts WHERE symbol=?", (symbol,)
        ).fetchone()
        terms = json.loads(spec[0]) if spec else self._spec(symbol) or {}
        launch = int(terms.get("launch_time") or 0)
        t = start - FIVE_MINUTES
        while t >= launch:
            row = self._db.execute(
                "SELECT close,volume FROM candles WHERE symbol=? AND t=?", (symbol, t)
            ).fetchone()
            if row is not None:
                if Decimal(row[1]):
                    return Decimal(row[0])
            elif not self._db.execute(
                "SELECT 1 FROM quiet_candles WHERE symbol=? AND t=?", (symbol, t)
            ).fetchone():
                left = max(launch, t + FIVE_MINUTES - 24 * HOUR)
                self._save_bars(
                    symbol,
                    archived_candles(self._archive, symbol, left, t + FIVE_MINUTES),
                )
                if not self._db.execute(
                    "SELECT 1 FROM candles WHERE symbol=? AND t=?", (symbol, t)
                ).fetchone():
                    return None
                continue
            t -= FIVE_MINUTES
        return None

    def _observations(
        self, symbol: str, start: int, end: int
    ) -> Iterator[tuple[int, MarketBar]]:
        rows = self._db.execute(
            "SELECT t,open,high,low,close,volume FROM candles "
            "WHERE symbol=? AND t>=? AND t<? ORDER BY t",
            (symbol, start, end),
        )
        quiet = {
            t
            for (t,) in self._db.execute(
                "SELECT t FROM quiet_candles WHERE symbol=? AND t>=? AND t<?",
                (symbol, start, end),
            )
        }
        # A subsequently recovered real candle always wins over a quiet certificate.
        row = next(rows, None)
        previous = None
        for t in range(start, end, FIVE_MINUTES):
            bar = None
            if row and row[0] == t:
                bar = candle(symbol, *row)
                row = next(rows, None)
            elif t not in quiet:
                raise MissingHistory(symbol, "5m candle", t)
            if bar is None or bar.volume == 0:
                if previous is None:
                    previous = self._previous_close(symbol, t)
                if previous is None:
                    if self._gate is None:
                        raise MissingHistory(symbol, "prior close", t)
                    continue
                bar = MarketBar(previous, previous, previous, previous, Decimal(0))
                self.flat_bars += 1
            previous = bar.close
            yield t, bar

    def _load_archive(self, symbol: str, start: int, end: int) -> list[tuple[int, int]]:
        holes = self._missing(symbol, start, end)
        if not holes:
            return []
        left, right = holes[0][0], holes[-1][1]
        self._save_bars(symbol, archived_candles(self._archive, symbol, left, right))
        return self._missing(symbol, left, right)

    def bars(
        self,
        symbol: str,
        interval: str = "5m",
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> dict[int, MarketBar]:
        """Return contiguous UTC bars with prior-close prices for quiet intervals."""
        start, end = self._window(symbol, start, end)

        if interval not in INTERVALS:
            raise ValueError("Unknown Gate candle interval")
        step = INTERVALS[interval]
        start = (start + step - 1) // step * step
        end = end // step * step
        if start >= end:
            return {}

        page = 2000 * FIVE_MINUTES
        for first, last in self._load_archive(symbol, start, end):
            for t in range(first, last, page):
                self._fetch_bars(symbol, t, min(t + page, last))

        return aggregate(
            self._observations(symbol, start, end), step, include_quiet=True
        )

    def _fetch_rates(
        self, symbol: str, start: int, end: int, rates: dict[int, Decimal]
    ) -> None:
        gate = self._public_client(symbol, "funding history", start)
        page = self._runner.run(gate.funding(symbol, start, end))
        for row in page:
            t, rate = row.get("t"), number(row.get("r"))
            if (
                type(t) is not int
                or not start <= t < end
                or t % HOUR > FUNDING_CLOCK_SKEW
                or rate is None
            ):
                raise GateError(f"Invalid funding for {symbol}")
            boundary = t - t % HOUR
            if rates.setdefault(boundary, rate) != rate:
                raise GateError(f"Conflicting funding for {symbol}")

    def _load_rates(
        self,
        symbol: str,
        start: int,
        end: int,
        interval: int,
    ) -> dict[int, Decimal] | None:
        # A row with no rate represents a checked, non-settlement hour. A rate
        # without a mark is resumable if mark retrieval fails or the worker stops.
        rows = self._db.execute(
            "SELECT t FROM settlements WHERE symbol=? AND t>=? AND t<? ORDER BY t",
            (symbol, start, end),
        )
        gaps = list(_gaps((t for (t,) in rows), start, end, HOUR))
        if not gaps:
            return None
        first_gap = gaps[0][0]
        rates, marks = archived_funding(
            self._archive,
            symbol,
            start,
            end,
            previous_boundary=first_gap - first_gap % interval,
        )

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
        return marks

    def _fetch_mark(self, symbol: str, t: int) -> Decimal:
        gate = self._public_client(symbol, "funding mark", t)
        rows = self._runner.run(
            gate.historical_candles(symbol, "15m", t - STEP, t, mark=True)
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
        marks = self._load_rates(symbol, first, end, interval)
        rows = self._db.execute(
            "SELECT t,rate,mark FROM settlements WHERE symbol=? AND t>=? AND t<? "
            "AND rate IS NOT NULL ORDER BY t",
            (symbol, first, end),
        ).fetchall()
        result = {}

        for t, rate, mark in rows:
            if mark is None:
                # A previous run may have pinned the rate before the mark was archived
                if marks is None:
                    _, marks = archived_funding(self._archive, symbol, first, end)
                mark = marks.get(t)
                if mark is None:
                    mark = self._fetch_mark(symbol, t)
                elif mark <= 0:
                    raise GateError(f"Invalid settlement mark for {symbol}")

                with self._db:
                    self._db.execute(
                        "UPDATE settlements SET mark=? WHERE symbol=? AND t=? AND mark IS NULL",
                        (str(mark), symbol, t),
                    )
            result[t] = Decimal(rate), Decimal(mark)
        return result


def _candle_page(symbol: str, rows, start: int, end: int) -> dict[int, MarketBar]:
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
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise GateError(f"Invalid candle data for {symbol}") from exc
    return page
