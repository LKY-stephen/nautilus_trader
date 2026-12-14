"""Deterministic candle-based strategy research using Gate public data."""

import asyncio
import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from itertools import pairwise

from .gate import (
    FUNDING_CLOCK_SKEW,
    GateError,
    GateRest,
    current_ms,
    number,
    settle_for,
)

STEP = 300
HOUR = 3600
RISK_WINDOW = 24
LOOKBACK = 14


@dataclass(frozen=True)
class Candle:
    t: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


class WilderRsi:
    """Wilder RSI using a simple seed and incremental smoothing."""

    def __init__(self) -> None:
        self.previous = None
        self.samples = 0
        self.gain = Decimal(0)
        self.loss = Decimal(0)

    def update(self, close: Decimal) -> Decimal | None:
        previous, self.previous = self.previous, close
        if previous is None:
            return None
        delta = close - previous
        zero = Decimal(0)
        up, down = max(zero, delta), max(zero, -delta)
        self.samples += 1
        if self.samples <= LOOKBACK:
            self.gain += up / LOOKBACK
            self.loss += down / LOOKBACK
            if self.samples < LOOKBACK:
                return None
        else:
            self.gain = (self.gain * (LOOKBACK - 1) + up) / LOOKBACK
            self.loss = (self.loss * (LOOKBACK - 1) + down) / LOOKBACK
        total = self.gain + self.loss
        return 100 * self.gain / total if total else Decimal(50)


def shock(bar: Candle, history: list[Candle]) -> bool:
    if len(history) < RISK_WINDOW:
        return True
    changes = [(item.high - item.low) / item.open for item in history[-RISK_WINDOW:]]
    return (bar.high - bar.low) / bar.open > max(
        Decimal("0.003"), 3 * sum(changes) / RISK_WINDOW
    )


async def run_gate_backtest(gate: GateRest, symbol: str, days: int) -> dict:
    if settle_for(symbol) != "usdt" or days not in {2, 7, 14}:
        raise ValueError("Choose a USDT perpetual and a 2, 7, or 14 day window")
    end = current_ms() // 1000 // HOUR * HOUR
    start = end - days * 86400
    warmup = start - 3 * 86400
    spec = await gate.contract(symbol)
    multiplier = number(spec.get("quanto_multiplier"))
    minimum = number(spec.get("order_size_min"))
    maximum = number(spec.get("order_size_max"))
    fee = number(spec.get("taker_fee_rate"))
    if None in (multiplier, minimum, maximum, fee):
        raise GateError("Gate contract sizing or fee data unavailable")
    if min(multiplier, minimum) <= 0 or maximum < minimum or fee < 0:
        raise GateError("Invalid Gate contract sizing or fee data")
    # Whole contracts avoid assuming an unpublished fractional size increment.
    lot = Decimal(max(1, math.ceil(minimum)))
    rows = {}
    for first in range(warmup, end, STEP * 1900):
        last = min(end, first + STEP * 1900)
        data = await gate.historical_candles(symbol, "5m", first, last)
        rows.update({int(row["t"]): row for row in data})
    if any(t not in rows for t in range(warmup, end, STEP)):
        raise GateError("Gate history has missing candles in the requested interval")
    candles = []
    for t in range(warmup, end, STEP):
        row = rows[t]
        values = [number(row.get(key)) for key in "ohlc"]
        if any(x is None or x <= 0 for x in values) or (number(row.get("v")) or 0) <= 0:
            raise GateError("Gate history includes invalid or zero-volume candles")
        bar = Candle(t, *values)
        if (
            not bar.low
            <= min(bar.open, bar.close)
            <= max(bar.open, bar.close)
            <= bar.high
        ):
            raise GateError("Gate history contains invalid price bounds")
        candles.append(bar)
    rates, marks = await asyncio.gather(
        gate.funding(symbol, start, end),
        gate.historical_candles(symbol, "1h", start - HOUR, end, mark=True),
    )
    interval = int(spec["funding_interval"])
    if not rates or not marks or interval <= 0:
        raise GateError("Gate funding or mark history unavailable")
    mark_at = {int(row["t"]) + HOUR: number(row.get("c")) for row in marks}
    settlement = {}
    for row in rates:
        published = int(row["t"])
        boundary = published // HOUR * HOUR
        rate = number(row.get("r"))
        mark = mark_at.get(boundary)
        if (
            not start <= boundary < end
            or published - boundary > FUNDING_CLOCK_SKEW
            or rate is None
            or mark is None
            or mark <= 0
        ):
            raise GateError("Gate funding rate or boundary mark is missing")
        if boundary in settlement and settlement[boundary] != (rate, mark):
            raise GateError("Gate returned conflicting funding rates for one boundary")
        settlement[boundary] = (rate, mark)
    boundaries = sorted(settlement)
    if abs(start - boundaries[0]) > interval or end - boundaries[-1] > interval:
        raise GateError("Gate funding history does not cover the requested interval")
    if any(b - a > interval for a, b in pairwise(boundaries)):
        raise GateError("Gate funding history has a missing settlement")
    return simulate(candles, symbol, start, multiplier, lot, maximum, fee, settlement)


def simulate(
    candles: list[Candle],
    symbol: str,
    start: int,
    multiplier: Decimal,
    lot: Decimal,
    max_contracts: Decimal,
    fee: Decimal,
    funding: dict,
    *,
    slippage: Decimal = Decimal("0.0002"),
) -> dict:
    balance = Decimal(10_000)
    equity = balance
    peak = balance
    drawdown = Decimal(0)
    trades = []
    curve = []
    scalp_rsi = WilderRsi()
    hourly_rsi = WilderRsi()
    recent = []
    trend = None
    previous = None
    shock_until = 0
    shock_blocks = 0
    pending = 0
    position = None
    pending_exit = None
    depleted_at = None

    for index, bar in enumerate(candles):
        if recent and bar.t != recent[-1].t + STEP:
            # A missing candle invalidates both signals. Exit at the next observed open.
            if position is not None:
                for t in range(recent[-1].t + STEP, bar.t, STEP):
                    if t in funding:
                        rate, mark = funding[t]
                        position["funding"] -= (
                            position["side"] * position["qty"] * mark * rate
                        )
                pending_exit = "Data gap"
            recent.clear()
            pending = 0
            previous = trend = None
            scalp_rsi = WilderRsi()
            hourly_rsi = WilderRsi()
        if position is not None and bar.t in funding:
            rate, mark = funding[bar.t]
            position["funding"] -= position["side"] * position["qty"] * mark * rate
        entry_gap = abs(bar.open / recent[-1].close - 1) if recent else Decimal(0)
        if (
            pending
            and bar.t >= start
            and position is None
            and entry_gap <= Decimal("0.003")
        ):
            entry = bar.open * (1 + pending * slippage)
            cap = min(Decimal(1000) / (entry * multiplier), max_contracts)
            contracts = (cap / lot).to_integral_value(rounding=ROUND_DOWN) * lot
            if contracts >= lot:
                position = {
                    "side": pending,
                    "entry": entry,
                    "qty": contracts * multiplier,
                    "open_time": bar.t,
                    "index": index,
                    "funding": Decimal(0),
                }
        elif pending and entry_gap > Decimal("0.003"):
            shock_blocks += 1
        pending = 0
        if position is not None:
            side, entry, qty = (position[key] for key in ("side", "entry", "qty"))
            stop = entry * (1 - side * Decimal("0.003"))
            target = entry * (1 + side * Decimal("0.0045"))
            stopped = bar.low <= stop if side == 1 else bar.high >= stop
            targeted = bar.high >= target if side == 1 else bar.low <= target
            reason = None
            exit_price = bar.close
            close_time = bar.t + STEP
            if pending_exit:
                reason, exit_price, close_time = pending_exit, bar.open, bar.t
                pending_exit = None
            elif stopped:
                reason = "Stop"
                exit_price = min(stop, bar.open) if side == 1 else max(stop, bar.open)
            elif targeted:
                reason, exit_price = "Target", target
            elif index - position["index"] >= 5 or index == len(candles) - 1:
                reason = "Time limit" if index < len(candles) - 1 else "End of data"
            if reason:
                exit_price *= 1 - side * slippage
                gross = (exit_price - entry) * qty * side
                commission = (exit_price + entry) * qty * fee
                net = gross - commission + position["funding"]
                balance += net
                if balance <= 0:
                    depleted_at = close_time
                trades.append(
                    {
                        "side": "Long" if side == 1 else "Short",
                        "opened": position["open_time"],
                        "closed": close_time,
                        "entry": str(entry),
                        "exit": str(exit_price),
                        "gross": str(gross),
                        "fee": str(commission),
                        "funding": str(position["funding"]),
                        "net": str(net),
                        "reason": reason,
                    }
                )
                position = None
        current = scalp_rsi.update(bar.close)
        if (bar.t + STEP) % HOUR == 0:
            trend = hourly_rsi.update(bar.close)
        volatile = shock(bar, recent)
        if volatile:
            shock_until = bar.t + STEP * 4
        if position is not None:
            side = position["side"]
            if volatile:
                pending_exit = "Volatility exit"
            elif trend is not None and (
                (side == 1 and trend < 55) or (side == -1 and trend > 45)
            ):
                pending_exit = "Trend exit"
        recent.append(bar)
        if (
            current is not None
            and previous is not None
            and trend is not None
            and bar.t + STEP >= start
            and depleted_at is None
        ):
            signal = 0
            if trend >= 55 and previous <= 45 < current:
                signal = 1
            elif trend <= 45 and current < 55 <= previous:
                signal = -1
            if signal and position is None:
                if bar.t + STEP < shock_until:
                    shock_blocks += 1
                else:
                    pending = signal
        previous = current
        if bar.t >= start:
            equity = balance
            if position is not None:
                equity += (
                    (bar.close - position["entry"]) * position["qty"] * position["side"]
                )
                equity += (
                    position["funding"]
                    - (position["entry"] + bar.close) * position["qty"] * fee
                )
            peak = max(peak, equity)
            drawdown = max(drawdown, (peak - equity) / peak)
            if index == len(candles) - 1 or (bar.t + STEP) % HOUR == 0:
                curve.append(
                    {
                        "t": bar.t + STEP,
                        "c": str(equity),
                        "rsi": str(trend) if trend is not None else None,
                    }
                )
    return {
        "symbol": symbol,
        **({"depleted_at": depleted_at} if depleted_at is not None else {}),
        "start": start,
        "end": candles[-1].t + STEP,
        "trend_rsi": str(trend),
        "net": str(balance - 10_000),
        "drawdown": str(drawdown),
        "trade_count": len(trades),
        "wins": sum(Decimal(trade["net"]) > 0 for trade in trades),
        "shock_blocks": shock_blocks,
        "commission": str(sum(Decimal(trade["fee"]) for trade in trades)),
        "funding": str(sum(Decimal(trade["funding"]) for trade in trades)),
        "taker_rate": str(fee),
        "slippage_rate": str(slippage),
        "curve": curve,
        "trades": trades,
    }
