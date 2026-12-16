"""Compute comparable account statistics on fee-inclusive backtest equity."""

from decimal import Decimal
from math import isfinite
from statistics import mean

from nautilus_trader.analysis import ReturnsVolatility, SharpeRatio

from .portfolio import DAY, HOUR, ZERO


def _initial_cash_end(result: dict, capital: Decimal) -> int:
    """Find the last unchanged equity mark before any possible exposure."""
    boundary = min((t["opened"] for t in result["trades"]), default=result["end"])
    for key in ("position_snapshots", "allocations"):
        events = result.get(key, [])
        if not isinstance(events, list):
            return result["start"]
        for event in events:
            if not isinstance(event, dict) or type(event.get("t")) is not int:
                return result["start"]
            boundary = min(boundary, event["t"])

    until = result["start"]
    for point in result["curve"]:
        if point["t"] > boundary or Decimal(point["c"]) != capital:
            break
        until = point["t"]
    return until


def equity_risk(result: dict) -> dict:
    """Use observed one-hour changes and UTC daily returns, including initial idle days."""
    curve = result["curve"]
    capital = Decimal(curve[0]["c"])
    closes = {}
    worst_hour = None
    left = 0
    for point in curve:
        t = point["t"]
        if t > result["start"]:
            closes[(t - 1) // DAY] = point["c"]
        # Intraday marks can fall between the two ends of an observed hour.
        while curve[left]["t"] < t - HOUR:
            left += 1
        if curve[left]["t"] == t - HOUR:
            opening = Decimal(curve[left]["c"])
            if opening > 0:
                change = Decimal(point["c"]) / opening - 1
                if worst_hour is None or change < worst_hour:
                    worst_hour = change

    first_day = result["start"] // DAY
    stop_day = (result["end"] - 1) // DAY + 1
    if len(closes) < stop_day - first_day:
        # A flat-start strategy may omit marks until its first scheduled reset.
        # Only complete UTC days ending in that confirmed cash interval are safe.
        cash_end = _initial_cash_end(result, capital)
        for day in range(first_day, cash_end // DAY):
            closes.setdefault(day, capital)

    daily = []
    previous = capital
    for day in range(first_day, stop_day):
        if day not in closes or previous <= 0:
            daily = []
            break
        close = Decimal(closes[day])
        daily.append(close / previous - 1)
        previous = close
    sharpe = volatility = None
    if len(daily) > 1:
        # The analysis API downsamples by UTC date. Keep idle dates in the input.
        returns = {
            (first_day + i) * DAY * 1_000_000_000: float(value)
            for i, value in enumerate(daily)
        }
        ratio = SharpeRatio(365).calculate_from_returns(returns)
        vol = ReturnsVolatility(365).calculate_from_returns(returns)
        if ratio is not None and isfinite(ratio):
            sharpe = Decimal(str(ratio))
        if vol is not None and isfinite(vol):
            volatility = Decimal(str(vol))
    return {
        "sharpe": sharpe,
        "annual_vol": volatility,
        "worst_day": min(daily, default=None),
        "best_day": max(daily, default=None),
        "worst_hour": worst_hour,
    }


def performance(result: dict) -> dict:
    """Compute fee-inclusive account and trade metrics and annotate the P&L chart."""
    curve = result["curve"]
    capital = Decimal(curve[0]["c"])
    for point in curve:
        point["pnl"] = str(Decimal(point["c"]) - capital)

    net = Decimal(result["net"])
    duration = result["end"] - result["start"]
    apy = None
    if duration >= DAY and net >= -capital:
        apy = (1 + net / capital) ** (Decimal(365 * DAY) / duration) - 1

    trades = result["trades"]
    holds = [t["closed"] - t["opened"] for t in trades]
    pnl = [Decimal(t["net"]) for t in trades]
    profits = sum((n for n in pnl if n > 0), ZERO)
    losses = sum((n for n in pnl if n < 0), ZERO)
    volume = ZERO
    rate = result.get("taker_rate")
    for trade in trades:
        if "volume" in trade:
            volume += Decimal(trade["volume"])
        elif rate is not None and Decimal(rate) > 0:
            volume += Decimal(trade["fee"]) / Decimal(rate)
        else:
            volume = None
            break

    return {
        "starting_usdt": capital,
        "ending_usdt": Decimal(curve[-1]["c"]),
        "return": net / capital,
        "apy": apy,
        **equity_risk(result),
        "win_rate": Decimal(result["wins"]) / len(trades) if trades else None,
        "profit_factor": -profits / losses if losses else None,
        "avg_trade": mean(pnl) if pnl else None,
        "closed_positions": len(trades),
        "volume": volume,
        "turnover": volume / capital if volume is not None else None,
        "avg_hold_s": mean(holds) if holds else None,
        "min_hold_s": min(holds, default=None),
        "max_hold_s": max(holds, default=None),
        "stress_return": Decimal(result["stress_net"]) / capital
        if result.get("stress_net") is not None
        else None,
    }
