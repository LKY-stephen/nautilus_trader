"""Replay the Gate cross-stablecoin basis study from public historical candles.

Run `python -m gate_dashboard.basis_research --end 2026-12-13` to reproduce
the 28-day screen with a 14-day calibration period and an exclusive UTC cutoff.
Sparse USD1 trades limit what candle spreads can establish about executable fills.
"""

import argparse
import asyncio
import json
from bisect import bisect_right
from datetime import UTC, date, datetime, time
from decimal import Decimal
from itertools import pairwise
from statistics import mean, median, quantiles

import httpx

from .gate import FUNDING_CLOCK_SKEW, FX_SYMBOL, UNIVERSE, GateError, GateRest, number

STEP = 300
DAY = 86_400
BP = Decimal(10_000)
TAKER_RATE = Decimal("0.00075")
ASSETS = tuple(symbol.removesuffix("_USD1") for symbol in UNIVERSE["usd1"])


def candle_closes(rows: list, start: int, end: int, *, spot: bool, mark: bool) -> dict:
    seen, traded = set(), {}
    for row in rows:
        opened = int(row[0] if spot else row["t"])
        close = number(row[2] if spot else row["c"])
        volume = number(row[1] if spot else row["v"])
        closed = not spot or row[7] in (True, "true")
        if opened in seen or not (closed and close and close > 0):
            raise GateError("Gate returned a duplicate, open, or invalid basis candle")
        seen.add(opened)
        if mark or (volume is not None and volume > 0):
            traded[opened + STEP] = close
    if seen != set(range(start, end, STEP)):
        raise GateError("Gate candle history has gaps in the requested basis window")
    return traded


async def futures_data(gate: GateRest, symbol: str, start: int, end: int) -> tuple:
    async def candles(*, mark: bool):
        rows = []
        chunk = STEP * 1900
        for first in range(start, end, chunk):
            rows.extend(
                await gate.historical_candles(
                    symbol, "5m", first, min(end, first + chunk), mark=mark
                )
            )
        return candle_closes(rows, start, end, spot=False, mark=mark)

    traded, marks, rates = await asyncio.gather(
        candles(mark=False), candles(mark=True), gate.funding(symbol, start, end)
    )
    funding = {}
    for row in rates:
        published = int(row["t"])
        due = published // STEP * STEP
        rate = number(row["r"])
        if published - due > FUNDING_CLOCK_SKEW or rate is None or due in funding:
            raise GateError(f"Invalid funding history for {symbol}")
        funding[due] = rate
    times = sorted({start, end, *funding})
    if not funding or any(b - a > 8 * 3600 for a, b in pairwise(times)):
        raise GateError(f"Funding history is incomplete for {symbol}")
    return traded, marks, funding


async def spot_data(gate: GateRest, pair: str, start: int, end: int) -> dict:
    rows = []
    chunk = STEP * 900
    for first in range(start, end, chunk):
        rows.extend(await gate.historical_spot(pair, first, min(end, first + chunk)))
    return candle_closes(rows, start, end, spot=True, mark=False)


def currency_at(spot: dict, start: int, end: int, max_lag: int) -> dict:
    ordered = sorted(spot)
    conversion = {}
    for t in range(start + STEP, end + STEP, STEP):
        index = bisect_right(ordered, t) - 1
        if index >= 0 and t - ordered[index] <= max_lag:
            conversion[t] = spot[ordered[index]]
    return conversion


def spreads(usdt: dict, other: dict, fx: dict) -> dict:
    return {
        t: BP * (other[t] * fx[t] / usdt[t] - 1)
        for t in sorted(usdt.keys() & other.keys() & fx.keys())
    }


def summary(values: list) -> dict:
    result = {"observations": len(values)}
    if values:
        result["median_bp"] = median(values)
    if len(values) > 1:
        limits = quantiles(values, n=20)
        result.update(p05_bp=limits[0], p95_bp=limits[-1])
    return result


def score_spreads(basis: dict, cutoff: int) -> list:
    times = list(basis)
    scores = []
    for index, t in enumerate(times):
        if t <= cutoff:
            continue
        first = bisect_right(times, t - 7 * DAY, hi=index)
        if index - first < 30:
            continue
        history = [basis[k] for k in times[first:index]]
        center = median(history)
        deviation = median(abs(value - center) for value in history)
        if deviation:
            scores.append(
                (t, center, (basis[t] - center) / (Decimal("1.4826") * deviation))
            )
    return scores


def convergence_screen(
    markets: tuple, basis: dict, fx: dict, signals: list, minutes: int
) -> dict:
    (usdt, marks_usdt, funding_usdt), (usd1, marks_usd1, funding_usd1) = markets
    events = []
    blocked_until = 0
    for t, center, score in signals:
        opened = t + STEP
        closed = opened + 60 * minutes
        if opened <= blocked_until or opened not in basis or closed not in basis:
            continue
        cash_usdt = sum(
            (
                marks_usdt[stamp] * rate
                for stamp, rate in funding_usdt.items()
                if opened < stamp <= closed
            ),
            Decimal(0),
        )
        settlements_usd1 = [stamp for stamp in funding_usd1 if opened < stamp <= closed]
        if any(stamp not in fx for stamp in settlements_usd1):
            continue
        cash_usd1 = sum(
            (
                marks_usd1[stamp] * funding_usd1[stamp] * fx[stamp]
                for stamp in settlements_usd1
            ),
            Decimal(0),
        )
        direction = 1 if score > 0 else -1
        gross = direction * (
            usdt[closed] - usdt[opened] - (usd1[closed] - usd1[opened]) * fx[closed]
        )
        fee = TAKER_RATE * (
            usdt[opened]
            + usdt[closed]
            + usd1[opened] * fx[opened]
            + usd1[closed] * fx[closed]
        )
        funding = direction * (cash_usd1 - cash_usdt)
        scale = BP / usdt[opened]
        events.append(
            {
                "opened": opened,
                "closed": closed,
                "converged": abs(basis[closed] - center) < abs(basis[opened] - center),
                "crossed_median_before_entry": (basis[opened] - center) * direction
                <= 0,
                "net_bp": (gross - fee + funding) * scale,
                "fees_bp": fee * scale,
                "funding_bp": funding * scale,
            }
        )
        blocked_until = closed
    return {
        "events": events,
        "distinct_utc_days": len({(row["opened"] - STEP) // DAY for row in events}),
        "converged": sum(row["converged"] for row in events),
        "mean_net_bp": mean(row["net_bp"] for row in events) if events else None,
    }


async def research(gate: GateRest, end: int) -> dict:
    start, cutoff = end - 28 * DAY, end - 14 * DAY
    futures = tuple(
        f"{asset}_{suffix}" for asset in ASSETS for suffix in ("USDT", "USD1")
    )
    spot = (FX_SYMBOL, "USDC_USDT", *(f"{asset}_USDC" for asset in ASSETS))
    future_rows, spot_rows = await asyncio.gather(
        asyncio.gather(*(futures_data(gate, symbol, start, end) for symbol in futures)),
        asyncio.gather(*(spot_data(gate, pair, start, end) for pair in spot)),
    )
    prices = dict(zip(futures, future_rows, strict=True))
    spot_prices = dict(zip(spot, spot_rows, strict=True))
    profiles = {}
    for max_lag in (0, 900):
        fx = currency_at(spot_prices[FX_SYMBOL], start, end, max_lag)
        markets = {}
        for asset in ASSETS:
            usdt, usd1 = (prices[f"{asset}_{suffix}"] for suffix in ("USDT", "USD1"))
            basis = spreads(usdt[0], usd1[0], fx)
            indicative_usdc = spreads(
                usdt[0], spot_prices[f"{asset}_USDC"], spot_prices["USDC_USDT"]
            )
            scores = score_spreads(basis, cutoff)
            signals = [row for row in scores if abs(row[2]) >= 3]
            markets[asset] = {
                "traded_usd1_candles": len(usd1[0]),
                "calibration": summary(
                    [value for t, value in basis.items() if t <= cutoff]
                ),
                "forward": summary([value for t, value in basis.items() if t > cutoff]),
                "usdc_spot_forward": summary(
                    [value for t, value in indicative_usdc.items() if t > cutoff]
                ),
                "eligible_scores": len(scores),
                "outliers": len(signals),
                "screen": {
                    minutes: convergence_screen(
                        (usdt, usd1), basis, fx, signals, minutes
                    )
                    for minutes in (15, 60, 240)
                },
            }
        profiles[max_lag] = markets
    return {
        "start": start,
        "calibration_end": cutoff,
        "end": end,
        "bars_per_contract": (end - start) // STEP,
        "fee_per_fill": TAKER_RATE,
        "by_fx_age_seconds": profiles,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replay Gate stablecoin basis research"
    )
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 13))
    args = parser.parse_args()
    end = int(datetime.combine(args.end, time(), tzinfo=UTC).timestamp())
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            result = await research(GateRest(client), end)
    except (GateError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
