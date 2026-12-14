"""Cache public Binance and Gate USDT perpetual history for the cross-venue study."""

import asyncio
import gzip
import json
import time
from collections.abc import Awaitable
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

import httpx


BINANCE = "https://fapi.binance.com/fapi/v1"
GATE = "https://api.gateio.ws/api/v4/futures/usdt"
CACHE = Path(__file__).resolve().parent / "market"
POSITION = CACHE / "positioning"
HOURLY = CACHE / "hourly_rl"
EARLY = HOURLY / "risk" / "cycle"
ALT = CACHE / "altcoins"
FACTORS = CACHE / "factors"
STEP = 8 * 3600


class PublicHistory:
    """Pace read-only requests and retry transient transport and rate-limit failures."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        """Set independent venue clocks for concurrent downloads."""
        self.client = client
        self.locks = {key: asyncio.Lock() for key in ("gate", "binance")}
        self.available = dict.fromkeys(self.locks, 0.0)

    async def request(self, url: str, **params: str | int) -> list | dict:
        """Return public JSON, treating unlisted Gate contracts as absent."""
        key, delay = ("gate", 0.12) if url.startswith(GATE) else ("binance", 0.18)
        for attempt in range(6):
            async with self.locks[key]:
                await asyncio.sleep(max(0, self.available[key] - monotonic()))
                self.available[key] = monotonic() + delay
            try:
                response = await self.client.get(url, params=params)

                if (
                    response.status_code == 400
                    and response.json().get("label") == "CONTRACT_NOT_FOUND"
                ):
                    return []

                if response.status_code == 429:
                    self.available[key] = monotonic() + int(
                        response.headers.get("Retry-After", "60")
                    )
                    continue

                if response.status_code < 500:
                    response.raise_for_status()
                    return response.json()
            except httpx.TransportError:
                if attempt == 5:
                    raise
            await asyncio.sleep(2**attempt)
        raise RuntimeError(f"Unable to retrieve {url} {params}")

    async def candles(
        self,
        symbol: str,
        venue: str,
        start: int,
        end: int,
    ) -> list:
        """Collect complete eight-hour pages for a candidate market."""
        rows = []
        interval = "8h"
        chunk = (2000 if venue == "gate" else 1000) * STEP
        for first in range(start, end, chunk):
            stop = min(first + chunk, end)

            if venue == "gate":
                page = await self.request(
                    f"{GATE}/candlesticks",
                    contract=f"{symbol}_USDT",
                    interval=interval,
                    **{"from": first, "to": stop - 1},
                )
            else:
                page = await self.request(
                    f"{BINANCE}/klines",
                    symbol=f"{symbol}USDT",
                    interval=interval,
                    startTime=first * 1000,
                    endTime=stop * 1000 - 1,
                    limit=1000,
                )
            rows.extend(page)
        return rows


def load_rows(group: str, root: str) -> list:
    """Read one completed request series from the local cache."""
    return json.loads(gzip.decompress((CACHE / group / f"{root}USDT.json.gz").read_bytes()))


async def cache_rows(group: str, root: str, request: Callable[[], Awaitable[list]]) -> list:
    """Save each successful series atomically so a stopped scan can resume."""
    path = CACHE / group / f"{root}USDT.json.gz"
    if path.exists():
        return load_rows(group, root)
    rows = await request()
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(gzip.compress(json.dumps(rows).encode(), compresslevel=2, mtime=0))
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return rows


async def fetch(client: httpx.AsyncClient, url: str, **params: object) -> list | dict:
    """Read unsigned market data only."""
    response = await client.get(
        url, params=params, headers={"X-Gate-Size-Decimal": "1"} if url.startswith(GATE) else {}
    )
    response.raise_for_status()
    return response.json()


async def batch(items: list, fn: Callable[..., Awaitable], rate: float, workers: int = 16) -> dict:
    """Bound both concurrency and request pacing for a group of independent public inputs."""
    pending = iter(items)
    lock = asyncio.Lock()
    result = {}
    ready = 0.0

    async def worker() -> None:
        nonlocal ready

        for name in pending:
            async with lock:
                await asyncio.sleep(max(ready - time.monotonic(), 0.0))
                ready = time.monotonic() + 1 / rate
            try:
                result[name] = await fn(name)
            except httpx.HTTPStatusError as e:
                if e.response.status_code in {418, 429}:
                    raise
            except (httpx.TransportError, ValueError, KeyError):
                continue

    jobs = [asyncio.create_task(worker()) for _ in range(min(workers, len(items)))]
    try:
        await asyncio.gather(*jobs)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
    return result
