"""Fetch public USDT perpetual archives into a resumable, venue-specific cache."""

import argparse
import asyncio
import gzip
import io
import json
import shutil
import time
import zipfile
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import httpx

from .binance_gate import BINANCE, CACHE, GATE

ROOT = CACHE / "normalized"
START = 1672531200
STEP = 300
DAY = 86400
VISION = "https://data.binance.vision/data/futures/um"
GATEDATA = "https://download.gatedata.org/futures_usdt"


@dataclass(frozen=True, slots=True)
class Listing:
    venue: str
    symbol: str
    launch: int
    status: str
    spec: dict

    @property
    def active(self) -> bool:
        if self.status == "SETTLING":
            expiry = self.spec.get("deliveryDate")
            return not expiry or int(expiry) > time.time() * 1000
        return self.status not in {"DELISTED", "DELIVERED", "SETTLED"}


def receipt_path(root: Path, listing: Listing) -> Path:
    return root / "inventory" / listing.venue / f"{listing.symbol}.json"


def inventory(root: Path, listing: Listing) -> dict:
    path = receipt_path(root, listing)
    return json.loads(path.read_bytes()) if path.is_file() else {}


def imported_until(receipt: dict, kind: str) -> int:
    """Financing may be published even when there is no tradable candle history."""
    end = receipt.get("end", 0)
    if kind in ("marks", "index", "mark4h", "funding"):
        return max(end, receipt.get("financing_end", 0))
    return end


def listings(root: Path) -> list[Listing]:
    """Keep exchange identifiers intact, including Unicode symbols and contract prefixes."""
    result = []
    for venue in ("gate", "binance"):
        rows = json.loads(
            (root / "sources" / f"{venue}.json").read_bytes(), parse_float=Decimal
        )
        if venue == "binance":
            rows = rows["symbols"]
        for row in rows:
            if venue == "gate":
                symbol = row["name"]
                if not symbol.endswith("_USDT"):
                    continue
                launch = int(row["launch_time"])
            else:
                if row["quoteAsset"] != "USDT" or not row["contractType"].endswith(
                    "PERPETUAL"
                ):
                    continue
                symbol = row["symbol"]
                launch = int(row["onboardDate"]) // 1000
            if not symbol.replace("_", "").isalnum() or launch <= 0:
                raise ValueError(f"Invalid {venue} listing {symbol!r}")
            result.append(Listing(venue, symbol, launch, row["status"].upper(), row))
    return result


def months(start: int, end: int):
    """Yield calendar months intersecting [start, end) in UTC."""
    date = datetime.fromtimestamp(start, UTC).replace(day=1, hour=0, minute=0, second=0)
    while date.timestamp() < end:
        following = date.replace(
            year=date.year + date.month // 12, month=date.month % 12 + 1
        )
        yield date.strftime("%Y-%m"), int(date.timestamp()), int(following.timestamp())
        date = following


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    url: str
    params: dict | None = None
    summary: str | None = None


def archive(root: Path, listing: Listing, kind: str, period: str) -> Source:
    """Resolve the exact exchange file for a month, day or Gate order-book hour."""
    venue, symbol = listing.venue, listing.symbol
    key = quote(symbol, safe="")
    path = root / "sources" / venue / kind / symbol
    if venue == "gate":
        group = {
            "candles": "candlesticks_5m",
            "short": "candlesticks_10s",
            "marks": "mark_prices",
            "funding_updates": "funding_updates",
            "trades": "trades",
            "depth": "orderbooks",
        }[kind]
        stamp = period.replace("-", "")
        return Source(
            path / f"{period}.gz",
            f"{GATEDATA}/{group}/{stamp[:6]}/{key}-{stamp}.csv.gz",
            summary="mark_ticks" if kind == "marks" else None,
        )
    group = {
        "candles": "klines",
        "marks": "markPriceKlines",
        "index": "indexPriceKlines",
        "funding": "fundingRate",
        "trades": "trades",
        "depth": "bookDepth",
    }[kind]
    freq = "monthly" if len(period) == 7 else "daily"
    interval = group in {"klines", "markPriceKlines", "indexPriceKlines"}
    prefix = "5m/" if interval else ""
    tag = "5m" if interval else group
    return Source(
        path / f"{period}.zip",
        f"{VISION}/{freq}/{group}/{key}/{prefix}{key}-{tag}-{period}.zip",
    )


def atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as f:
        temp = Path(f.name)
        f.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def checked_bytes(path: Path, raw: bytes) -> bytes:
    if path.suffix == ".gz":
        return gzip.decompress(raw)
    if path.suffix == ".zip":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if len(z.namelist()) != 1:
                raise ValueError(f"Unexpected file count for {path}")
            return z.read(z.namelist()[0])
    return raw


def gate_depth(raw: bytes) -> dict:
    """Summarize the opening snapshot only when the first delta proves it is complete."""
    decoder = zlib.decompressobj(31)
    rows = decoder.decompress(raw).splitlines()
    levels = []
    for row in rows if decoder.eof else rows[:-1]:
        _, action, price, size, *_ = row.split(b",")
        if action != b"set":
            break
        levels.append((Decimal(price.decode()), Decimal(size.decode())))
    else:
        if not decoder.eof:
            raise ValueError("Incomplete opening snapshot")
    if not levels:
        raise ValueError("Missing opening snapshot")
    bid, bid_size = max((p, v) for p, v in levels if v > 0)
    ask, ask_size = min((p, -v) for p, v in levels if v < 0)
    if not 0 < bid < ask:
        raise ValueError("Invalid order book")
    mid = (bid + ask) / 2
    return {
        "ts_ms": int(Decimal(rows[0].split(b",")[0].decode()) * 1000),
        "bid": bid,
        "ask": ask,
        "bid_size": bid_size,
        "ask_size": ask_size,
        "bid_depth": sum(v for p, v in levels if v > 0 and p >= mid * Decimal("0.99")),
        "ask_depth": sum(-v for p, v in levels if v < 0 and p <= mid * Decimal("1.01")),
    }


def binance_depth(raw: bytes) -> dict:
    """Keep the first paired +/-1 percent liquidity observation on the sample day."""
    data = checked_bytes(Path("depth.zip"), raw)
    pair = {}
    for row in data.splitlines()[1:]:
        stamp, percent, qty, _ = row.decode().split(",")
        if abs(Decimal(percent)) != 1:
            continue
        t = int(datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp()) * 1000
        if pair.get("ts_ms") != t:
            pair = {"ts_ms": t}
        pair["bid_depth" if Decimal(percent) < 0 else "ask_depth"] = Decimal(qty)
        if len(pair) == 3:
            return pair
    raise ValueError("Unpaired depth")


def depth_job(root: Path, listing: Listing, t: int) -> Source:
    fmt = "%Y-%m-%d%H" if listing.venue == "gate" else "%Y-%m-%d"
    src = archive(root, listing, "depth", datetime.fromtimestamp(t, UTC).strftime(fmt))
    return Source(src.path.with_suffix(".json"), src.url, summary=listing.venue)


def mark_closes(raw: bytes, root: Path) -> bytes:
    """Retain the last real index and mark in each observed five-minute bucket."""
    import duckdb

    with NamedTemporaryFile(dir=root, suffix=".csv.gz", delete=False) as f:
        source = Path(f.name)
        f.write(raw)
    try:
        with duckdb.connect(config={"threads": 1, "memory_limit": "384MB"}) as db:
            rows = db.execute(
                """
                SELECT max(ts), arg_max(i,ts), arg_max(m,ts)
                FROM read_csv(?,header=false,auto_detect=false,
                  columns={'ts':'DECIMAL(20,9)','i':'VARCHAR','m':'VARCHAR','last':'VARCHAR'})
                GROUP BY floor(ts)::BIGINT // 300 ORDER BY 1
            """,
                [str(source)],
            ).fetchall()
        if not rows:
            raise ValueError("Empty mark file")
        return gzip.compress(
            "".join(f"{t},{i},{m}\n" for t, i, m in rows).encode(), compresslevel=1
        )
    finally:
        source.unlink(missing_ok=True)


def aggregate_trades(data: bytes, t: int) -> bytes:
    """Reduce one disputed Binance interval to OHLC, quantities, count and buy flow."""
    opening = high = low = close = previous = None
    volume = quote_qty = buy = buy_quote = Decimal(0)
    count = 0
    with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(z.namelist()[0]) as trades:
        for line in trades:
            if line.startswith(b"id,"):
                continue
            ident, p, v, q, ms, maker = line.strip().split(b",")
            if int(ms) < t * 1000:
                continue
            if int(ms) >= (t + STEP) * 1000:
                break
            if previous is not None and int(ident) <= previous:
                raise ValueError("Unordered trade identifiers")
            previous = int(ident)
            close, size, turnover = (Decimal(value.decode()) for value in (p, v, q))
            if min(close, size, turnover) <= 0 or maker.lower() not in {
                b"true",
                b"false",
            }:
                raise ValueError("Invalid public trade")
            opening = opening or close
            high = max(high or close, close)
            low = min(low or close, close)
            volume += size
            quote_qty += turnover
            count += 1
            if maker.lower() == b"false":
                buy += size
                buy_quote += turnover
    if not count:
        raise ValueError("No trades in requested interval")
    return json.dumps(
        [opening, high, low, close, volume, quote_qty, count, buy, buy_quote],
        default=str,
    ).encode()


class Fetcher:
    """Limit concurrent unsigned requests and stop on venue throttling or low disk space."""

    def __init__(
        self, client: httpx.AsyncClient, root: Path, delay: float, reserve: int
    ):
        self.client = client
        self.root = root
        self.delay = delay
        self.reserve = reserve
        self.next_request = 0.0
        self.counts = Counter()
        self.started = time.monotonic()

    async def fetch(self, job: Source) -> None:
        if job.path.is_file():
            self.counts["cached"] += 1
            return
        for attempt in range(4):
            now = time.monotonic()
            at = max(now, self.next_request)
            self.next_request = at + self.delay
            await asyncio.sleep(at - now)
            if shutil.disk_usage(self.root).free < self.reserve:
                raise OSError("Market download stopped at disk reserve")
            try:
                headers = (
                    {"Range": f"bytes=0-{(65536 << attempt) - 1}"}
                    if job.summary == "gate"
                    else {}
                )
                response = await self.client.get(
                    job.url, params=job.params, headers=headers
                )
                if response.status_code in (403, 418, 429):
                    raise RuntimeError(
                        f"Stopped at HTTP {response.status_code} for {job.url}"
                    )
                if response.status_code in (400, 404):
                    self.counts[str(response.status_code)] += 1
                    print("unavailable", response.status_code, job.path, flush=True)
                    return
                response.raise_for_status()
                data = response.content
                if job.summary == "mark_ticks":
                    data = await asyncio.to_thread(mark_closes, data, self.root)
                elif job.summary == "trading":
                    data = await asyncio.to_thread(
                        aggregate_trades, data, int(job.path.stem)
                    )
                elif job.summary:
                    row = (
                        gate_depth(data)
                        if job.summary == "gate"
                        else binance_depth(data)
                    )
                    data = json.dumps(row, default=str).encode()
                elif job.path.suffix == ".json":
                    if not isinstance(response.json(), list):
                        raise ValueError("Invalid response")
                elif not checked_bytes(job.path, data).strip():
                    raise ValueError("Empty archive")
                atomic(job.path, data)
                self.counts["saved"] += 1
                self.counts["bytes"] += len(data)
                return
            except (
                httpx.HTTPError,
                ValueError,
                zipfile.BadZipFile,
                EOFError,
                gzip.BadGzipFile,
                zlib.error,
            ) as e:
                if attempt == 3:
                    self.counts["errors"] += 1
                    print("failed", job.path, e, flush=True)
                    return
                await asyncio.sleep(2**attempt)

    async def run(self, jobs, workers: int) -> None:
        pending = iter(jobs)

        async def worker():
            for source in pending:
                await self.fetch(source)
                n = sum(self.counts.values()) - self.counts["bytes"]
                if n % 250 == 0:
                    print(
                        round(time.monotonic() - self.started),
                        dict(self.counts),
                        flush=True,
                    )

        await asyncio.gather(*(worker() for _ in range(workers)))
        print("finished", dict(self.counts), flush=True)


def pages(root: Path, s: Listing, kind: str, start: int, end: int):
    """Use closed, bounded request windows, independent of missing response rows."""
    path = root / "sources" / s.venue / kind / s.symbol
    start = max(start, s.launch // STEP * STEP)
    if start >= end:
        return
    if kind == "seed":
        yield Source(
            path / f"{end}.json",
            GATE + "/candlesticks",
            {
                "contract": s.symbol,
                "interval": "4h",
                "from": end - 14400,
                "to": end - 1,
            },
        )
        return
    if kind == "funding":
        if s.venue == "gate":
            for stop in range(end, start, -29 * DAY):
                yield Source(
                    path / f"{stop}.json",
                    GATE + "/funding_rate",
                    {"contract": s.symbol, "limit": 1000, "to": stop - 1},
                )
        else:
            for left in range(start, end, 40 * DAY):
                stop = min(end, left + 40 * DAY)
                yield Source(
                    path / f"{left}-{stop}.json",
                    BINANCE + "/fundingRate",
                    {
                        "symbol": s.symbol,
                        "limit": 1000,
                        "startTime": left * 1000,
                        "endTime": stop * 1000 - 1,
                    },
                )
        return
    size = 1000 if s.venue == "binance" else 1999
    step = 14400 if kind == "mark4h" else 10 if kind == "short" else STEP
    for left in range(start // step * step, end, step * size):
        stop = min(end, left + step * size)
        target = path / f"{left}-{stop}.json"
        if s.venue == "gate":
            prefix = {"marks": "mark_", "mark4h": "mark_", "index": "index_"}.get(
                kind, ""
            )
            contract = prefix + s.symbol
            yield Source(
                target,
                GATE + "/candlesticks",
                {
                    "contract": contract,
                    "interval": {14400: "4h", 10: "10s", STEP: "5m"}[step],
                    "from": left,
                    "to": stop - 1,
                },
            )
        else:
            name = {
                "candles": "klines",
                "marks": "markPriceKlines",
                "index": "indexPriceKlines",
            }[kind]
            yield Source(
                target,
                BINANCE + "/" + name,
                {
                    "pair" if kind == "index" else "symbol": s.symbol,
                    "interval": "5m",
                    "startTime": left * 1000,
                    "endTime": stop * 1000 - 1,
                    "limit": size,
                },
            )


def missing_days(path, start, stop):
    data = checked_bytes(path, path.read_bytes())
    if data.startswith(b"open_time,"):
        data = data.partition(b"\n")[2]
    if data.count(b"\n") >= (stop - start) // STEP:
        return []
    seen = {int(line.partition(b",")[0]) // 1000 for line in data.splitlines()}
    return sorted({t // DAY * DAY for t in range(start, stop, STEP) if t not in seen})


def monthly_jobs(args, daily_checks):
    selected = sorted(
        (
            s
            for s in listings(args.root)
            if s.active
            and s.venue == args.venue
            and (not args.symbol or s.symbol in args.symbol)
        ),
        key=lambda s: (
            s.symbol not in {"BTC_USDT", "ETH_USDT", "BTCUSDT", "ETHUSDT"},
            s.launch,
            s.symbol,
        ),
    )
    recent = list(months(args.start, args.end))[-1][1]
    if args.verify is not None:
        for s in selected:
            t = args.verify
            if s.launch > t or s.status == "PENDING_TRADING":
                continue
            yield from pages(args.root, s, "candles", t, t + STEP)
            if args.trades:
                day = datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")
                url = archive(args.root, s, "trades", day).url
                path = (
                    args.root / "sources" / s.venue / "trading" / s.symbol / f"{t}.json"
                )
                yield Source(path, url, summary="trading")
            yield Source(
                args.root
                / "sources"
                / s.venue
                / "verification"
                / s.symbol
                / f"{t}.json",
                BINANCE + "/klines",
                {
                    "symbol": s.symbol,
                    "interval": "1m",
                    "limit": 5,
                    "startTime": t * 1000,
                    "endTime": (t + STEP) * 1000 - 1,
                },
            )
        return
    if "seed" in args.kind:
        for s in selected:
            if s.launch <= args.start - 14400:
                yield from pages(args.root, s, "seed", args.start - 14400, args.start)
                yield from pages(args.root, s, "mark4h", args.start - 14400, args.start)
        return
    if args.verify_gaps:
        from .market_db import connect

        contracts = {s.symbol: s for s in selected}
        with connect(args.root) as db:
            gaps = db.execute(
                """WITH payments AS (
                SELECT symbol,t,lag(t) OVER (PARTITION BY symbol ORDER BY t) AS previous
                FROM funding WHERE venue=? AND t>=? AND t<?)
                SELECT symbol,previous,t FROM payments WHERE t-previous>28800""",
                [args.venue, args.start, args.end],
            ).fetchall()
        for symbol, left, right in gaps:
            if symbol not in contracts:
                continue
            if args.venue == "gate":
                path = (
                    args.root
                    / "sources"
                    / "gate"
                    / "funding"
                    / symbol
                    / f"{left}-{right + 3600}.json"
                )
                yield Source(
                    path,
                    GATE + "/funding_rate",
                    {
                        "contract": symbol,
                        "from": left,
                        "to": right + 3599,
                        "limit": 1000,
                    },
                )
            else:
                yield from pages(
                    args.root, contracts[symbol], "funding", left, right + 3600
                )
        return
    if args.unpriced:
        from .market_db import connect

        with connect(args.root) as db:
            gaps = db.execute(
                "SELECT symbol,t FROM funding WHERE venue=? AND mark IS NULL AND t>=? AND t<? ORDER BY t",
                [args.venue, args.start, args.end],
            ).fetchall()
        contracts = {s.symbol: s for s in selected}
        for symbol, t in gaps:
            if symbol in contracts:
                yield from pages(args.root, contracts[symbol], "funding", t, t + 3600)
        return
    if "depth" in args.kind:
        for _, begin, stop in reversed(list(months(args.start, args.end))):
            for s in selected:
                first = max(s.launch, begin, args.start)
                unit = 3600 if args.venue == "gate" else DAY
                sample = (first + unit - 1) // unit * unit
                if args.recover:
                    source = depth_job(args.root, s, sample)
                    if any(source.path.parent.glob(f"{source.path.name[:7]}*.json")):
                        continue
                    sample = max(begin + (args.sample_day - 1) * DAY, sample + DAY)
                if sample < min(stop, args.end):
                    yield depth_job(args.root, s, sample)
    receipts = {s.symbol: inventory(args.root, s) for s in selected}
    for s in selected:
        for kind in args.kind:
            start = max(args.start, imported_until(receipts[s.symbol], kind))
            if kind == "mark4h" or (kind == "funding" and args.venue == "gate"):
                yield from pages(args.root, s, kind, start, args.end)
            elif (
                args.recent
                and kind != "depth"
                and not (kind == "funding" and args.venue == "binance")
            ):
                left = args.start if kind == "short" else start
                yield from pages(args.root, s, kind, max(recent, left), args.end)
    if args.recent:
        return
    for name, begin, stop in reversed(list(months(args.start, args.end))):
        if stop > args.end:
            continue
        for s in selected:
            if s.launch >= stop:
                continue
            for kind in args.kind:
                if stop <= imported_until(receipts[s.symbol], kind) and kind in (
                    "candles",
                    "marks",
                    "index",
                    "funding",
                ):
                    continue
                if kind in ("mark4h", "depth") or (
                    kind == "funding" and s.venue == "gate"
                ):
                    continue
                src = archive(args.root, s, kind, name)
                if args.recover:
                    if not src.path.exists() and s.status != "PENDING_TRADING":
                        if s.venue == "gate" and begin < time.time() - 10000 * STEP:
                            continue
                        yield from pages(args.root, s, kind, begin, stop)
                    elif (
                        s.venue == "binance"
                        and kind in ("candles", "marks", "index")
                        and src.path.exists()
                    ):
                        for d in missing_days(
                            src.path, max(begin, s.launch // STEP * STEP), stop
                        ):
                            day = datetime.fromtimestamp(d, UTC).strftime("%Y-%m-%d")
                            daily = archive(args.root, s, kind, day)
                            daily_checks.append((s, kind, d, daily.path))
                            yield daily
                else:
                    yield src


async def recent_funding(fetcher, start, end):
    """Binance accepts exchange-wide pages. Re-read the last millisecond at each boundary."""
    cursor = start * 1000
    data = defaultdict(dict)
    while cursor < end * 1000:
        path = (
            fetcher.root / "sources" / "binance" / "payments" / f"{cursor}-{end}.json"
        )
        await fetcher.fetch(
            Source(
                path,
                BINANCE + "/fundingRate",
                {"startTime": cursor, "endTime": end * 1000 - 1, "limit": 1000},
            )
        )
        rows = json.loads(path.read_bytes())
        for row in rows:
            ts = row["fundingTime"]
            if (
                not cursor <= ts < end * 1000
                or data[row["symbol"]].setdefault(ts, row) != row
            ):
                raise ValueError("Conflicting Binance funding page")
        if len(rows) < 1000:
            break
        if rows[-1]["fundingTime"] <= cursor:
            raise ValueError("Truncated Binance payment millisecond")
        cursor = rows[-1]["fundingTime"]
    for s in listings(fetcher.root):
        if s.venue == "binance" and s.active and s.symbol in data:
            path = (
                fetcher.root
                / "sources"
                / "binance"
                / "funding"
                / s.symbol
                / f"{start}-{end}.json"
            )
            atomic(path, json.dumps(list(data[s.symbol].values())).encode())
    print("funding", len(data), sum(map(len, data.values())), flush=True)


async def snapshot(client, root, venue):
    """Save current contract metadata and best quotes without account credentials."""
    base, terms, book = (
        (GATE, "/contracts", "/tickers")
        if venue == "gate"
        else (BINANCE, "/exchangeInfo", "/ticker/bookTicker")
    )
    response = await client.get(base + terms)
    response.raise_for_status()
    data = response.json()
    if not (data if venue == "gate" else data["symbols"]):
        raise ValueError("Empty listing snapshot")
    path = root / "sources" / f"{venue}.json"
    if path.is_file():
        saved = (
            root
            / "sources"
            / "metadata"
            / venue
            / f"{path.stat().st_mtime_ns // 1000000}.json"
        )
        if not saved.is_file():
            atomic(saved, path.read_bytes())
    atomic(path, response.content)
    response = await client.get(base + book)
    response.raise_for_status()
    if not isinstance(response.json(), list):
        raise TypeError("Invalid quote snapshot")
    atomic(
        root / "sources" / "quotes" / f"{venue}{int(time.time())}.json",
        response.content,
    )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("venue", choices=["binance", "gate"])
    parser.add_argument(
        "kind",
        nargs="*",
        choices=[
            "candles",
            "funding",
            "funding_updates",
            "marks",
            "mark4h",
            "depth",
            "seed",
            "index",
            "short",
        ],
    )
    parser.add_argument("--recent", action="store_true")
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--sample-day", type=int, default=15, choices=range(1, 29))
    parser.add_argument("--unpriced", action="store_true")
    parser.add_argument(
        "--trades",
        action="store_true",
        help="Verify a disputed candle using public trades and save only the summary",
    )
    parser.add_argument(
        "--verify-gaps",
        action="store_true",
        help="Recheck payments more than eight hours apart against an explicit API window",
    )
    parser.add_argument(
        "--verify",
        type=int,
        help="Fetch the five underlying Binance minutes at this UTC second",
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument("--end", type=int, default=int(time.time()) // STEP * STEP)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--delay", type=float, default=0.08)
    parser.add_argument("--reserve-gib", type=int, default=30)
    args = parser.parse_args()
    if (
        args.start >= args.end
        or args.start % STEP
        or args.reserve_gib < 0
        or args.end % STEP
        or args.end > time.time()
        or args.workers < 1
        or args.delay < 0
    ):
        parser.error(
            "Use a nonempty historical window ending on a closed five minute boundary"
        )
    if args.venue == "binance" and ("mark4h" in args.kind or "short" in args.kind):
        parser.error("Use Binance marks")
    if "funding_updates" in args.kind and (
        args.venue != "gate" or args.recent or args.recover
    ):
        parser.error("Funding updates require the monthly Gate archives")
    if args.venue == "gate" and "index" in args.kind and not args.recent:
        parser.error(
            "Use --recent for Gate indexes. Historical indexes are included with marks."
        )
    if "seed" in args.kind and (
        args.venue != "gate" or len(args.kind) > 1 or args.start % 14400
    ):
        parser.error("Use gate seed with a four-hour UTC boundary")
    if args.unpriced and (args.venue != "binance" or args.kind != ["funding"]):
        parser.error("Use binance funding for payment mark recovery")
    if args.trades and (args.verify is None or not args.symbol):
        parser.error("Use --verify and --symbol for trade verification")
    if args.verify_gaps and args.kind != ["funding"]:
        parser.error("Use funding for explicit gap checks")
    if args.verify is not None and (
        args.venue != "binance"
        or args.kind != ["candles"]
        or args.verify % STEP
        or not args.start <= args.verify < args.end
    ):
        parser.error(
            "Specify binance candles and a closed five-minute start for --verify"
        )
    if (
        args.venue == "binance"
        and (
            args.recent
            or args.recover
            or args.unpriced
            or args.verify_gaps
            or args.verify is not None
        )
        and args.kind != ["depth"]
    ):
        args.delay = max(args.delay, 0.7 if "funding" in args.kind else 0.15)
    args.root.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(
        timeout=45,
        follow_redirects=False,
        headers={"X-Gate-Size-Decimal": "1"} if args.venue == "gate" else {},
    ) as client:
        if args.snapshot:
            await snapshot(client, args.root, args.venue)
        if not args.kind:
            return
        fetcher = Fetcher(client, args.root, args.delay, args.reserve_gib * 1024**3)
        if args.venue == "binance" and args.recent and "funding" in args.kind:
            fetcher.delay = max(fetcher.delay, 0.7)
            await recent_funding(
                fetcher,
                max(args.start, list(months(args.start, args.end))[-1][1]),
                args.end,
            )
        daily_checks = []
        await fetcher.run(monthly_jobs(args, daily_checks), args.workers)
        if daily_checks:
            requests = (
                job
                for s, kind, d, path in daily_checks
                if not path.is_file()
                or missing_days(path, max(s.launch // STEP * STEP, d), d + DAY)
                for job in pages(args.root, s, kind, d, d + DAY)
            )
            await fetcher.run(requests, args.workers)


if __name__ == "__main__":
    asyncio.run(main())
