"""Publish the UTC BTC/ETH paper feed independently of trading sessions."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
import websockets
from nautilus_trader.model import CryptoOption, OptionGreeks, QuoteTick

from .gate import GateError
from .option_feed import capture_options, native_snapshot
from .pair_inputs import FEED, daily_path, read_daily, validate_snapshot
from .pair_markets import (
    DAY,
    STEP,
    binance_reference,
    funding_signal,
    gate_reference,
    settlement,
)
from .testnet_journal import exclusive_lease

STATUS = "pair-status.json"
SIGNALS = ("options", "funding")
WAITING = "Waiting for a complete timestamped option chain"
LOG = logging.getLogger(__name__)

READ_ERRORS = (
    GateError,
    httpx.HTTPError,
    OSError,
    ValueError,
    ArithmeticError,
    KeyError,
    RecursionError,
)


def _write(path: Path, value: dict, deadline: int | None = None) -> None:
    pending = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        ) as tmp:
            pending = Path(tmp.name)
            json.dump(value, tmp, allow_nan=False, separators=(",", ":"))
            tmp.flush()
            os.fsync(tmp.fileno())

        if deadline is not None and time.time() >= deadline:
            raise ValueError("Signal missed the 00:05 UTC cutoff")
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _day() -> int:
    return int(time.time()) // DAY * DAY


def _digest(snapshot: dict) -> str:
    raw = json.dumps(snapshot, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def read_status(folder: Path) -> dict:
    """Return a bounded health report without letting a bad feed break the dashboard."""
    try:
        with (folder / STATUS).open("rb") as stream:
            data = json.loads(stream.read(16384))
        updated, due = data["updated"], data["next_settlement"]
        last, errors = data["last"], data["errors"]

        if (
            not isinstance(last, dict)
            or not isinstance(errors, dict)
            or not last.keys() <= {"options", "funding", "settlement"}
            or not all(
                type(t) is int and 0 < t < 253402300800
                for t in (updated, due, *last.values())
            )
            or (due - STEP) % DAY
            or type(data["rejected"]) is not int
            or data["rejected"] < 0
            or type(data.get("depth_only", False)) is not bool
            or data["greek_clock"] not in ("event", "ticker_publication")
            or not all(isinstance(e, str) for e in errors.values())
        ):
            raise ValueError("Invalid publisher status")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {"state": "unavailable"}

    return {
        "state": "running" if 0 <= time.time() - updated < 90 else "stale",
        "last": last,
        "errors": errors,
        "next_settlement": due,
        "rejected": data["rejected"],
        "depth_only": data.get("depth_only", False),
        "greek_clock": data["greek_clock"],
    }


class PairPublisher:
    """Own one public feed directory and the next unconfirmed settlement."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        folder: Path,
        *,
        accept_ticker_time: bool = False,
    ) -> None:
        self.client = client
        self.folder = folder
        self.accept_ticker_time = accept_ticker_time
        self._capture_task: asyncio.Task[None] | None = None
        self.snapshot = None
        self.reference_day = None
        self.reference = {}
        self.errors = {}
        self.last = {}
        self.rejected = 0
        self.depth_only = False
        self.greek_clock = "ticker_publication" if accept_ticker_time else "event"
        self.due = _day()
        status = folder / STATUS
        if status.exists():
            saved = read_status(folder)
            if saved["state"] == "unavailable":
                raise ValueError("Cannot recover the paper settlement cursor")
            self.due = saved["next_settlement"] - STEP

            if (
                type(self.due) is not int
                or self.due <= 0
                or self.due % DAY
                or self.due > _day() + DAY
            ):
                raise ValueError("Invalid paper settlement cursor")
            self.last = saved["last"]
            self.rejected = saved["rejected"]
            self.depth_only = saved["depth_only"]
            if "options" in self.last:
                self.greek_clock = saved["greek_clock"]
            self.errors = saved["errors"]

    def stage_native(
        self,
        day: int,
        observations: Iterable[tuple[CryptoOption, QuoteTick, OptionGreeks]],
    ) -> None:
        """Stage a complete collection from native callbacks for the next tick."""
        self._stage(native_snapshot(day, observations))

    def _stage(self, snapshot: dict) -> None:
        # The minute ending at midnight cannot be collected again after a restart.
        day = snapshot["time"]
        if time.time() >= day + STEP or self._path(day, "options").exists():
            return
        _write(
            self._path(day, "options.pending"),
            {
                "snapshot": snapshot,
                "sha256": _digest(snapshot),
            },
        )
        self.snapshot = snapshot

    def _pending(self, day: int) -> dict | None:
        if self.snapshot and self.snapshot["time"] == day:
            return self.snapshot
        path = self._path(day, "options.pending")
        if not path.exists():
            return None
        saved = json.loads(path.read_bytes())

        if (
            not isinstance(saved, dict)
            or not isinstance(saved.get("snapshot"), dict)
            or saved.get("sha256") != _digest(saved["snapshot"])
        ):
            raise ValueError("Invalid pending option snapshot checksum")
        return saved["snapshot"]

    def _path(self, day: int, kind: str) -> Path:
        return daily_path(self.folder, day, kind)

    def _record(self, kind: str, day: int, data: dict) -> None:
        if kind == "options":
            # A restart can recover a successful retry before status was saved.
            self.errors.pop("capture", None)

            self.greek_clock, self.rejected = (
                data["greek_clock"],
                data.get("rejected", 0),
            )

            self.depth_only = data.get("depth_only", False)
        self.errors.pop(kind, None)
        self.last[kind] = day

    def _error(self, kind: str, error: Exception | str) -> None:
        message = str(error)[:512] or type(error).__name__
        if self.errors.get(kind) != message:
            LOG.warning("%s: %s", kind, message)
        self.errors[kind] = message

    def _restore_signals(self, day: int) -> None:
        # One signal may have been installed just before a crash. Recover its sizing
        # reference even if the second file is missing, and isolate invalid files.
        self.reference_day = day
        self.reference = {}
        self.errors.pop("reference", None)

        for kind in SIGNALS:
            path = self._path(day, kind)
            if not path.exists():
                if self.last.get(kind) == day:
                    self._error(kind, f"Published {kind} file is missing")
                continue
            try:
                data = read_daily(self.folder, day, kind, time.time_ns())
                self._record(kind, day, data)
                self.reference = data["reference"]
            except READ_ERRORS as e:
                if self.last.get(kind) == day:
                    del self.last[kind]
                self._error(kind, f"Invalid saved {kind} file ({e})")

    async def _signal(self, kind: str, day: int) -> None:
        if kind == "options":
            snapshot = self._pending(day)
            if snapshot is None:
                self._error("options", WAITING)
                return
            validate_snapshot(snapshot, day, time.time_ns())

            if (
                snapshot["greek_clock"] == "ticker_publication"
                and not self.accept_ticker_time
            ):
                raise ValueError("Pending Gate snapshot requires --accept-ticker-time")

            data = {
                **snapshot,
                "reference": self.reference,
                "gate_reference": await gate_reference(self.client, day),
            }
        else:
            data = await funding_signal(self.client, day, self.reference)
        _write(self._path(day, kind), data, day + STEP)
        self._record(kind, day, data)

    async def _signals(self, day: int) -> None:
        if self.reference_day != day:
            self._restore_signals(day)

        missing = [
            kind
            for kind in SIGNALS
            if self.last.get(kind) != day and not self._path(day, kind).exists()
        ]

        if not missing:
            return

        if time.time() >= day + STEP:
            for kind in missing:
                if kind in self.last or self.errors.get(kind) == WAITING:
                    self._error(kind, f"Missed {kind} signal before 00:05 UTC")
            return

        # The ticker window can stay open past midnight. Let capture finish
        # staging before any reference request, without delaying settlements.
        if self._capture_task is not None and not self._capture_task.done():
            return

        if not self.reference:
            self.reference = await binance_reference(self.client, day)
            self.errors.pop("reference", None)

        # Neither Gate's strike prices nor Binance's funding history should
        # consume the other signal's remaining time before the cutoff.
        results = await asyncio.gather(
            *(self._signal(kind, day) for kind in missing), return_exceptions=True
        )

        for kind, result in zip(missing, results, strict=True):
            if isinstance(result, READ_ERRORS):
                self._error(kind, result)
            elif isinstance(result, BaseException):
                raise result

    def _save_status(self) -> None:
        _write(
            self.folder / STATUS,
            {
                "updated": int(time.time()),
                "last": self.last,
                "next_settlement": self.due + STEP,
                "rejected": self.rejected,
                "depth_only": self.depth_only,
                "errors": self.errors,
                "greek_clock": self.greek_clock,
            },
        )

    async def tick(self) -> None:
        """Publish due inputs, with independent retries for signals and settlement."""
        day = _day()

        # Persist the first unpaid day before any cancellable requests.
        if not (self.folder / STATUS).exists():
            self._save_status()
        try:
            await self._signals(day)
        except READ_ERRORS as e:
            self._error("reference", e)

        if self.last.get("options") == day or time.time() >= day + STEP:
            try:
                self._path(day, "options.pending").unlink(missing_ok=True)
                self.errors.pop("cleanup", None)
            except OSError as e:
                self._error("cleanup", e)

            if self.snapshot and self.snapshot["time"] == day:
                self.snapshot = None

        if time.time() >= self.due + STEP:
            try:
                path = self._path(self.due, "settlement")
                if path.exists():
                    data = read_daily(
                        self.folder, self.due, "settlement", time.time_ns()
                    )
                else:
                    data = await settlement(self.client, self.due)
                    _write(path, data)
                self._record("settlement", self.due, data)
                self.due += DAY
            except READ_ERRORS as e:
                self._error("settlement", e)
        self._save_status()

    async def _capture(self, day: int) -> None:
        while time.time() < day:
            try:
                self._stage(await capture_options(self.client, day))
                self.errors.pop("capture", None)
                return
            except (*READ_ERRORS, websockets.WebSocketException) as e:
                self._error("capture", e)
                await asyncio.sleep(3)

    async def run(self) -> None:
        """Collect once per UTC day while keeping overdue settlements independent."""
        scheduled = None
        async with asyncio.TaskGroup() as tasks:
            while True:
                tomorrow = _day() + DAY
                if (
                    self.accept_ticker_time
                    and time.time() >= tomorrow - 120
                    and scheduled != tomorrow
                ):
                    scheduled = tomorrow
                    self._capture_task = tasks.create_task(self._capture(tomorrow))
                await self.tick()
                second = int(time.time()) % DAY
                await asyncio.sleep(3 if second < 360 or second >= DAY - 120 else 30)


async def serve(folder: Path, *, accept_ticker_time: bool) -> None:
    """Run a single public-data publisher with no account client or strategy imports."""
    folder.mkdir(parents=True, exist_ok=True)
    with exclusive_lease(
        folder / "publisher.sqlite3", "Another publisher owns this feed"
    ):
        async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
            await PairPublisher(
                client, folder, accept_ticker_time=accept_ticker_time
            ).run()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--accept-ticker-time",
        action="store_true",
        help="Use Gate publication time as the Greek clock for paper signals. Always require a timestamped matching book.",
    )
    args = parser.parse_args()
    folder = os.environ.get(FEED)
    if not folder:
        parser.error(f"Set {FEED} to the shared feed directory")

    if not args.accept_ticker_time:
        LOG.warning(
            "Only funding and settlement are automatic without --accept-ticker-time"
        )
    asyncio.run(serve(Path(folder), accept_ticker_time=args.accept_ticker_time))


if __name__ == "__main__":
    main()
