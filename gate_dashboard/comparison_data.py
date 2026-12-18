"""Share immutable, exact Gate replay inputs for the lifetime of one comparison."""

import hashlib
import inspect
import json
import mmap
import sqlite3
from array import array
from collections.abc import Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from struct import Struct

from .execution import MarketBar
from .history import MarketHistory

# The standalone exports replace MarketHistory with their own validated DuckDB
# reader. Only share inputs between copies of that exact DatabaseHistory class.
_EXPORT_READER = "03d74200f1b69e687665bc6f1ac37ec24baaff88be8a7daafa4dec80a13d09d0"
_ROW = Struct("=5I")
_current = ContextVar("comparison_data", default=None)


def _reader(history):
    if type(history) is MarketHistory and history._research is not None:
        return "dashboard", history._research, history._end
    cls = type(history)
    if cls.__name__ != "DatabaseHistory":
        return None
    scope = getattr(getattr(cls, "bars", None), "__globals__", {})
    loader = scope.get("__loader__")
    if scope.get("DatabaseHistory") is not cls or not hasattr(loader, "get_source"):
        return None
    source = loader.get_source(scope["__name__"])
    if not source or "class DatabaseHistory:" not in source:
        return None
    lines = source[source.index("class DatabaseHistory:") :].splitlines(keepends=True)
    body = "".join(inspect.getblock(lines)).rstrip()
    if hashlib.sha256(body.encode()).hexdigest() == _EXPORT_READER:
        return _EXPORT_READER, history.db, history.end
    return None


class _Bars(Mapping[int, MarketBar]):
    """Index a read-only file of OHLCV dictionary codes by aligned UTC second."""

    def __init__(self, data: mmap.mmap, times: range, values: list[str]):
        self._data = data
        self._times = times
        self._values = tuple(map(Decimal, values))

    def __len__(self):
        return len(self._times)

    def __iter__(self):
        return iter(self._times)

    def __contains__(self, t):
        return t in self._times

    def __getitem__(self, t):
        if t not in self._times:
            raise KeyError(t)
        offset = (t - self._times.start) // self._times.step * _ROW.size
        o, c, h, low, v = _ROW.unpack_from(self._data, offset)
        values = self._values
        return MarketBar(values[o], values[c], values[h], values[low], values[v])


def _write(path, times, bars, funding, quiet):
    if len(bars) != len(times):
        raise ValueError("Incomplete comparison history")
    # Index by decimal text to preserve the exact scale, including trailing zeros
    values = {}
    codes = array("I")
    for t, (observed, bar) in zip(times, bars.items(), strict=True):
        if observed != t:
            raise ValueError("Misaligned comparison history")
        for value in (bar.open, bar.close, bar.high, bar.low, bar.volume):
            codes.append(values.setdefault(str(value), len(values)))
    metadata = {
        "values": list(values),
        "funding": [(t, str(rate), str(mark)) for t, (rate, mark) in funding.items()],
        "quiet": quiet,
    }
    temporary = path.with_suffix(".partial")
    with temporary.open("wb") as stream:
        codes.tofile(stream)
        stream.write(json.dumps(metadata, separators=(",", ":")).encode())
    temporary.replace(path)


def _read(path, times):
    with path.open("rb") as stream:
        data = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
    metadata = json.loads(data[len(times) * _ROW.size :])
    funding = {
        t: (Decimal(rate), Decimal(mark)) for t, rate, mark in metadata["funding"]
    }
    return _Bars(data, times, metadata["values"]), funding, metadata["quiet"]


class _ComparisonData:
    def __init__(self, directory: Path):
        self.directory = directory
        self.loaded = 0
        self.reused = 0

    def series(self, history, key, times, load, symbol):
        digest = hashlib.sha256(json.dumps((key, symbol)).encode()).hexdigest()
        path = self.directory / digest
        before = history.flat_bars
        loaded = False
        # A separate SQLite write lock per series permits unrelated reads in
        # parallel. Process exit releases the lock even if a worker is killed.
        if not path.exists():
            with closing(sqlite3.connect(path.with_suffix(".lock"), timeout=900)) as db:
                db.execute("BEGIN IMMEDIATE")
                if not path.exists():
                    bars, funding = load(symbol)
                    _write(path, times, bars, funding, history.flat_bars - before)
                    loaded = True
        bars, funding, quiet = _read(path, times)
        self.loaded += int(loaded)
        self.reused += int(not loaded)
        history.flat_bars = before + quiet
        return bars, funding


@contextmanager
def share_history(directory: Path | None):
    """Limit sharing to the worker's synchronous replay, including window retries."""
    shared = _ComparisonData(directory) if directory else None
    token = _current.set(shared)
    try:
        yield shared
    finally:
        _current.reset(token)


def series_reader(history, interval: str, step: int, start: int, first: int):
    """Read bars from warm-up and settlements from the first eligible open."""

    def load(symbol):
        return (
            history.bars(symbol, interval, start=start),
            history.settlements(symbol, start=first),
        )

    # Keep custom readers, legacy archives and different snapshots independent
    shared = _current.get()
    if shared is None or (reader := _reader(history)) is None:
        return load
    name, db, end = reader
    databases = db.execute("PRAGMA database_list").fetchall()
    if len(databases) != 1 or not databases[0][2] or end % step:
        return load
    path = Path(databases[0][2]).resolve()
    info = path.stat()
    source = (name, str(path), info.st_ino, info.st_size, info.st_mtime_ns)
    key = (source, interval, start, first, end)
    times = range(start, end, step)
    return lambda symbol: shared.series(history, key, times, load, symbol)
