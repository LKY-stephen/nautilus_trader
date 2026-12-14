"""Record public market events in bounded, replayable JSONL segments."""

import asyncio
import gzip
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

QUEUE_SIZE = 16_384
SEGMENT_BYTES = 8 * 1024 * 1024
MAX_BYTES = 512 * 1024 * 1024
BATCH_SIZE = 2048


class MarketTape:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.written = 0
        self.dropped = 0
        self.bytes_written = 0
        self.segment = 0
        self.segment_bytes = 0
        self.closing = False
        self.finished = False
        self.error = None

    def record(self, event: dict) -> None:
        if self.closing or self.error:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    def info(self) -> dict:
        return {
            "written": self.written,
            "dropped": self.dropped,
            "compressed_bytes": self.bytes_written,
            "complete": self.finished and not self.dropped,
            "error": self.error,
        }

    def _write(self, batch: list[dict]) -> int:
        raw = "".join(
            json.dumps(event, separators=(",", ":"), default=str) + "\n"
            for event in batch
        ).encode()
        member = gzip.compress(raw, compresslevel=3, mtime=0)
        if self.bytes_written + len(member) > MAX_BYTES:
            raise OSError("The shadow capture reached its 512 MiB run limit")
        if self.segment_bytes + len(member) > SEGMENT_BYTES:
            self.segment += 1
            self.segment_bytes = 0
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"market-{self.segment:04d}.jsonl.gz"
        with path.open("ab") as target:
            target.write(member)
        self.segment_bytes += len(member)
        return len(member)

    async def capture(self) -> None:
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="gate-tape"
        ) as writer:
            while self.queue.qsize() or not self.closing:
                batch = []
                try:
                    first = await asyncio.wait_for(self.queue.get(), timeout=0.5)
                except TimeoutError:
                    continue
                batch.append(first)
                if not self.closing and self.queue.qsize() < BATCH_SIZE:
                    await asyncio.sleep(0.1)
                while len(batch) < BATCH_SIZE and self.queue.qsize():
                    batch.append(self.queue.get_nowait())
                try:
                    self.bytes_written += await loop.run_in_executor(
                        writer, self._write, batch
                    )
                    self.written += len(batch)
                except (OSError, ValueError) as exc:
                    self.error = str(exc)
                    self.dropped += len(batch) + self.queue.qsize()
                    return
        self.finished = True


def tape_events(path: Path):
    """Read compressed segments in original event order, rejecting corrupt rows."""
    segment_paths = sorted(path.glob("market-*.jsonl.gz"))
    if not segment_paths:
        raise ValueError("No shadow tape segments were recorded")
    for segment in segment_paths:
        with gzip.open(segment, "rt", encoding="utf-8") as source:
            for line in source:
                event = json.loads(line)
                if (
                    not isinstance(event, dict)
                    or not {"kind", "seen", "payload"} <= event.keys()
                ):
                    raise ValueError("Invalid event in the shadow tape")
                yield event
