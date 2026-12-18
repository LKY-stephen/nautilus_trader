"""Read closed Gate observations from the research database or a separate legacy study."""

import asyncio
import gzip
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .execution import HOUR, STEP, Contract, MarketBar, first_open
from .gate import (
    FUNDING_CLOCK_SKEW,
    INTERVALS,
    GateError,
    GateInvalidParameter,
    GateRest,
    current_ms,
    number,
    settle_for,
)
from .scenarios import (
    FIVE_MINUTES,
    MARKET,
    SettlementTimeError,
    aggregate,
    archived_candles,
    archived_funding,
    candle,
)

VOLUME_BLOCK = 8 * HOUR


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
    """Use one read-only catalogue for the dashboard and keep legacy studies isolated."""
    root = archive / "normalized"

    if local_only and (archive.resolve() == MARKET or root.exists()):
        from shared_data.market_db import DATABASE, connect

        market = connect(root) if (root / DATABASE).is_file() else nullcontext()
        with market as research, asyncio.Runner() as runner:
            yield MarketHistory(None, archive, start, end, runner, None, research)
        return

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
        db: sqlite3.Connection | None,
        archive: Path,
        start: int,
        end: int,
        runner: asyncio.Runner,
        gate: GateRest | None,
        research=None,
    ) -> None:
        self._legacy = db
        self._archive = archive
        self._start = start
        self._end = end
        self._runner = runner
        self._gate = gate
        self._research = research
        self.requests = 0
        self.inserted = 0
        self.flat_bars = 0
        self._snapshot: dict[str, dict] | None = None

    @property
    def _db(self) -> sqlite3.Connection:
        if self._legacy is None:
            raise RuntimeError("SQLite history is unavailable in a database replay")
        return self._legacy

    def _spec(self, symbol: str) -> dict | None:
        if self._snapshot is None:
            if self._legacy is None:
                if self._research is None:
                    raise MissingHistory(symbol, "market database", None)
                rows = self._research.execute(
                    "SELECT symbol, spec FROM contracts WHERE venue='gate'"
                ).fetchall()
                self._snapshot = {
                    name: json.loads(spec, parse_float=Decimal) for name, spec in rows
                }
            else:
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
        if self._research is not None:
            first, stop = self._research.execute(
                "SELECT start_t,end_t FROM snapshot"
            ).fetchone()
            left = max(start, first_open(first, step) + warmup)
            right = min(self._end, stop // step * step)
            if left >= right:
                raise ValueError(
                    "No complete window in the market database after warm-up"
                )
            if left > start or right < self._end:
                raise WindowChange(
                    left, right, "Replay limited by the market database window."
                )

        limiting = None
        for symbol in symbols:
            launch = self._launch(symbol)
            if launch and launch > latest:
                latest, limiting = launch, symbol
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
        """Return the contract specification from the selected study."""
        settle_for(symbol, public_history=True)
        if self._legacy is not None:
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

        if self._legacy is None:
            return spec.copy()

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

    def _launch(self, symbol: str) -> int:
        if self._legacy is None:
            return int((self._spec(symbol) or {}).get("launch_time") or 0)
        spec = self._db.execute(
            "SELECT spec FROM contracts WHERE symbol=?", (symbol,)
        ).fetchone()
        terms = json.loads(spec[0]) if spec else self._spec(symbol) or {}
        return int(terms.get("launch_time") or 0)

    def _verify_quiet(self, symbol: str, start: int, end: int) -> None:
        """Certify sparse intervals only when a separate Gate total accounts for every trade."""
        path = self._archive / "gate" / (symbol.replace("_", "") + ".json.gz")
        if not path.is_file():
            return
        # Only a complete, closed block can account for a missing five-minute trade.
        left = max(
            start - start % VOLUME_BLOCK, first_open(self._launch(symbol), VOLUME_BLOCK)
        )
        end -= end % VOLUME_BLOCK
        if left >= end:
            return
        if left < start:
            self._save_bars(
                symbol, archived_candles(self._archive, symbol, left, start)
            )
        totals = {}
        with gzip.open(path) as stream:
            for row in json.load(stream, parse_float=Decimal):
                t = row["t"]
                if type(t) is not int or t % VOLUME_BLOCK:
                    raise GateError(f"Invalid Gate 8h timestamp for {symbol}")
                if not left <= t < end:
                    continue
                value = number(row.get("v"))
                if t in totals or value is None or value < 0:
                    raise GateError(f"Invalid Gate 8h candle for {symbol}")
                totals[t] = value
        rows = self._db.execute(
            "SELECT t,volume FROM candles WHERE symbol=? AND t>=? AND t<?",
            (symbol, left, end),
        )
        volumes = {t: Decimal(value) for t, value in rows}
        quiet = []
        for t, total in totals.items():
            times = range(t, t + VOLUME_BLOCK, FIVE_MINUTES)
            if sum(volumes.get(at, 0) for at in times) == total:
                quiet.extend(
                    (symbol, at, "Gate 8h volume") for at in times if at not in volumes
                )
        with self._db:
            self.inserted += self._db.executemany(
                "INSERT OR IGNORE INTO quiet_candles VALUES (?,?,?)", quiet
            ).rowcount

    def _block_close(self, symbol: str, end: int) -> Decimal | None:
        """Read the last completed Gate block ending exactly at the quiet run."""
        path = self._archive / "gate" / (symbol.replace("_", "") + ".json.gz")
        if not path.is_file():
            return None
        start = end - VOLUME_BLOCK
        with gzip.open(path) as stream:
            rows = [
                row
                for row in json.load(stream, parse_float=Decimal)
                if row["t"] == start
            ]
        if not rows or "c" not in rows[0]:
            return None
        if len(rows) != 1 or type(rows[0]["t"]) is not int:
            raise GateError(f"Invalid Gate 8h candle for {symbol}")
        return candle(symbol, start, *(str(rows[0][k]) for k in "ohlcv")).close

    def _previous_close(self, symbol: str, start: int) -> Decimal | None:
        # Never cross a hole or take a future trade as the seed for a quiet run.
        launch = self._launch(symbol)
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
                # A block close is an observation at this precise boundary.
                # It cannot bridge a missing interval after that boundary.
                end = t + FIVE_MINUTES
                if end % VOLUME_BLOCK == 0 and end - VOLUME_BLOCK >= launch:
                    close = self._block_close(symbol, end)
                    if close is not None:
                        return close
                left = max(
                    first_open(launch, FIVE_MINUTES), t + FIVE_MINUTES - 24 * HOUR
                )
                gaps = self._load_archive(symbol, left, t + FIVE_MINUTES)
                if gaps and gaps[-1][1] == t + FIVE_MINUTES:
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
        gaps = self._missing(symbol, left, right)
        if gaps and self._gate is None:
            self._verify_quiet(symbol, gaps[0][0], end)
            gaps = self._missing(symbol, left, right)
        return gaps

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

        if self._legacy is None:
            if self._research is None:
                raise MissingHistory(symbol, "market database", None)
            rows = self._research.execute(
                """SELECT t // ? * ? AS bucket, arg_min(open,t), arg_max(close,t),
                          max(high),min(low),sum(volume),countif(synthetic)
                   FROM candles WHERE venue='gate' AND symbol=? AND t>=? AND t<?
                   GROUP BY bucket HAVING count(*)=? AND count(DISTINCT t)=count(*)
                   AND countif(t%300<>0 OR open IS NULL OR close IS NULL OR high IS NULL
                       OR low IS NULL OR volume IS NULL OR synthetic IS NULL)=0
                   ORDER BY bucket""",
                [step, step, symbol, start, end, step // FIVE_MINUTES],
            ).fetchall()
            gap = next(_gaps((row[0] for row in rows), start, end, step), None)
            if gap:
                raise MissingHistory(symbol, f"{interval} candle", gap[0])
            self.flat_bars += sum(row[-1] for row in rows)
            return {
                t: MarketBar(o, c, h, low, volume)
                for t, o, c, h, low, volume, _ in rows
            }

        page = 2000 * FIVE_MINUTES
        for first, last in self._load_archive(symbol, start, end):
            for t in range(first, last, page):
                self._fetch_bars(symbol, t, min(t + page, last))

        return aggregate(
            self._observations(symbol, start, end), step, include_quiet=True
        )

    def _funding_page(
        self, symbol: str, start: int | None, end: int
    ) -> dict[int, Decimal]:
        gate = self._public_client(symbol, "funding history", start)
        page = self._runner.run(gate.funding(symbol, start, end))
        rates = {}
        for row in page:
            t, rate = row.get("t"), number(row.get("r"))
            if (
                type(t) is not int
                or not (start or 0) <= t < end
                or t % HOUR > FUNDING_CLOCK_SKEW
                or rate is None
            ):
                raise GateError(f"Invalid funding for {symbol}")
            boundary = t - t % HOUR
            if boundary in rates:
                raise GateError(f"Duplicate funding for {symbol}")
            rates[boundary] = rate
        return rates

    def _fill_rates(
        self, symbol: str, hours: range, interval: int, rates: dict[int, Decimal]
    ) -> None:
        covered = [t for t in hours if t in rates or t - t % interval in rates]
        for start, end in _gaps(covered, hours.start, hours.stop, HOUR):
            try:
                rates.update(self._funding_page(symbol, start, end))
            except GateInvalidParameter:
                # Gate limits the age of an explicit "from" timestamp.
                break
            if any(
                t not in rates
                for t in range(first_open(start, interval), end, interval)
            ):
                break
        else:
            return

        # The current contract interval can differ from the historical one.
        # Ask for a page around the gap and require actual settlements on both
        # sides of an absent boundary. Never turn an empty response into a rate.
        # The 72-hour chunks leave room for 24 hours of context under the 100-row limit.
        cutoff = min(hours.stop + 24 * HOUR, current_ms() // 1000)
        page = self._funding_page(symbol, None, cutoff)
        if not page:
            raise GateError(f"Incomplete funding history for {symbol}")
        first, last = min(page), max(page)
        for t in hours:
            if t in page:
                if rates.setdefault(t, page[t]) != page[t]:
                    raise GateError(f"Conflicting funding for {symbol}")
            elif first < t < last:
                if t in rates:
                    raise GateError(f"Conflicting funding for {symbol}")
            elif t - t % interval not in rates:
                raise GateError(f"Incomplete funding history for {symbol}")

    def _load_rates(
        self,
        symbol: str,
        start: int,
        end: int,
        interval: int,
    ) -> dict[int, Decimal] | None:
        # A row with no rate represents a checked, non-settlement hour. A rate
        # without a mark is resumable if mark retrieval fails or the worker stops.
        # A verified late event occupies its scheduled hour, but retains its
        # actual timestamp for ordering against trades at the hour's open.
        delayed = {}
        needs_mark = False

        def covered_hours() -> Iterator[int]:
            nonlocal needs_mark
            rows = self._db.execute(
                "SELECT t,rate,mark FROM settlements WHERE symbol=? AND t>=? AND t<? ORDER BY t",
                (symbol, start, end),
            )
            for t, rate, mark in rows:
                if rate is not None and mark is None:
                    needs_mark = True
                boundary = t - t % HOUR
                if t != boundary:
                    if (
                        not FUNDING_CLOCK_SKEW < t - boundary < FIVE_MINUTES
                        or rate is None
                    ):
                        raise GateError(f"Unexpected stored timestamp at {t}")
                    delayed[boundary] = t, number(rate)
                yield boundary

        gaps = list(_gaps(covered_hours(), start, end, HOUR))
        if not gaps and not needs_mark:
            return None

        def verify_delay(t: int, rate: Decimal) -> None:
            boundary = t - t % HOUR
            if boundary in delayed:
                if delayed[boundary] != (t, rate):
                    raise GateError(f"Conflicting delayed funding for {symbol}")
                return
            if self._gate is None:
                raise SettlementTimeError(symbol, t)
            gate = self._public_client(symbol, "funding history", t)
            page = self._runner.run(gate.funding(symbol, None, t + 1))
            matches = [r for r in page if r["t"] // HOUR == t // HOUR]
            if (
                len(matches) != 1
                or matches[0]["t"] != t
                or number(matches[0].get("r")) != rate
            ):
                raise GateError(f"Unconfirmed delayed funding for {symbol} at {t}")
            delayed[boundary] = t, rate

        first_gap = gaps[0][0] if gaps else start
        rates, marks = archived_funding(
            self._archive,
            symbol,
            start,
            end,
            previous_boundary=first_gap - first_gap % interval,
            verify_delay=verify_delay,
        )

        for left, right in gaps:
            # Keep pages below the 100-row funding limit even during hourly settlement
            for first in range(left, right, 72 * HOUR):
                last = min(first + 72 * HOUR, right)
                hours = range(first, last, HOUR)
                self._fill_rates(symbol, hours, interval, rates)

                if any(t in rates and t in marks and marks[t] <= 0 for t in hours):
                    raise GateError(f"Invalid settlement mark for {symbol}")
                with self._db:
                    self.inserted += self._db.executemany(
                        "INSERT OR IGNORE INTO settlements VALUES (?,?,?,?)",
                        (
                            (
                                symbol,
                                delayed[t][0] if t in delayed else t,
                                str(rates[t]) if t in rates else None,
                                str(marks[t]) if t in rates and t in marks else None,
                            )
                            for t in hours
                        ),
                    ).rowcount
        return marks

    def _fetch_mark(self, symbol: str, t: int) -> Decimal:
        gate = self._public_client(symbol, "funding mark", t)
        start = t - STEP
        try:
            rows = self._runner.run(
                gate.historical_candles(symbol, "15m", start, t, mark=True)
            )
        except GateInvalidParameter:
            # Older 15m candles may be unavailable. Both bars close at the same boundary.
            gate = self._public_client(symbol, "funding mark", t)
            start = t - HOUR
            rows = self._runner.run(
                gate.historical_candles(symbol, "1h", start, t, mark=True)
            )

        if (
            isinstance(rows, list)
            and len(rows) == 1
            and isinstance(rows[0], dict)
            and rows[0].get("t") == start
        ):
            mark = number(rows[0].get("c"))
            if mark is not None and mark > 0:
                return mark
        raise GateError(f"Missing funding mark for {symbol} at {t}")

    def _research_settlements(
        self, symbol: str, start: int, end: int, interval: int
    ) -> dict[int, tuple[Decimal, Decimal]]:
        first, cutoff = self._research.execute(
            "SELECT start_t,end_t FROM snapshot"
        ).fetchone()
        if start < first or end > cutoff:
            raise MissingHistory(symbol, "funding", start if start < first else cutoff)

        margin = 8 * HOUR
        checked = set(
            self._research.execute(
                """SELECT previous_t,next_t FROM checked_funding_gaps
               WHERE venue='gate' AND symbol=? AND previous_t<? AND next_t>=?""",
                [symbol, end, start],
            ).fetchall()
        )
        left = min([start - margin, *(a for a, _ in checked)])
        right = max([end + margin, *(b for _, b in checked)])
        rows = self._research.execute(
            """SELECT t,paid_ms//1000,rate,mark FROM funding
               WHERE venue='gate' AND symbol=? AND t>=? AND t<=? ORDER BY paid_ms""",
            [symbol, left, right],
        ).fetchall()
        if not rows or rows[0][0] > start:
            raise MissingHistory(symbol, "funding", start)

        previous = None
        result = {}
        for boundary, paid, rate, mark in rows:
            if (
                previous is not None
                and previous < end
                and boundary >= start
                and not 0 < boundary - previous <= margin
                and (previous, boundary) not in checked
            ):
                raise MissingHistory(symbol, "funding", max(start, previous + HOUR))
            previous = boundary
            if boundary >= end:
                break
            if boundary < start:
                continue
            if paid is None or not 0 <= paid - boundary < FIVE_MINUTES:
                raise SettlementTimeError(symbol, boundary)
            t = paid if paid - boundary > FUNDING_CLOCK_SKEW else boundary
            if t >= end:
                continue
            if rate is None:
                raise MissingHistory(symbol, "funding", t)
            if mark is None or mark <= 0:
                raise MissingHistory(symbol, "funding mark", t)
            result[t] = rate, mark

        if rows[-1][0] + interval < end:
            raise MissingHistory(symbol, "funding", rows[-1][0] + interval)
        return result

    def settlements(
        self,
        symbol: str,
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> dict[int, tuple[Decimal, Decimal]]:
        """Return settled rates and closing marks in execution order."""
        start, end = self._window(symbol, start, end)
        first = (start + HOUR - 1) // HOUR * HOUR
        if first >= end:
            return {}
        interval = int(self.contract(symbol)["funding_interval"])
        if self._legacy is None:
            return self._research_settlements(symbol, first, end, interval)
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
                boundary = t - t % HOUR
                mark = marks.get(boundary) if marks is not None else None
                if mark is None:
                    mark = self._fetch_mark(symbol, boundary)
                elif mark <= 0:
                    raise GateError(f"Invalid settlement mark for {symbol}")

                with self._db:
                    self._db.execute(
                        "UPDATE settlements SET mark=? WHERE symbol=? AND t=? AND mark IS NULL",
                        (str(mark), symbol, t),
                    )
            rate, mark = number(rate), number(mark)
            if rate is None or mark is None or mark <= 0:
                raise GateError(f"Invalid stored funding or mark for {symbol} at {t}")
            result[t] = rate, mark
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
