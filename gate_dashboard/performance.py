"""Compute comparable account statistics on fee-inclusive backtest equity."""

from decimal import Decimal
from statistics import mean, stdev

from .portfolio import DAY, HOUR, ZERO


def performance(result: dict) -> dict:
    """Include idle days, use UTC day closes and annualize with 365 days and zero risk-free rate."""
    curve = result["curve"]
    capital = previous = Decimal(curve[0]["c"])
    net = Decimal(result["net"])
    closes = {}
    hourly = []
    last = result["start"]
    for point in curve:
        t = point["t"]
        equity = Decimal(point["c"])
        point["pnl"] = str(equity - capital)
        if t > result["start"]:
            closes[(t - 1) // DAY] = equity
            if t - last == HOUR and previous > 0:
                hourly.append(equity / previous - 1)
        previous = equity
        last = t

    daily = []
    previous = capital
    for day in range(result["start"] // DAY, (result["end"] - 1) // DAY + 1):
        if day not in closes or previous <= 0:
            daily = []
            break
        daily.append(closes[day] / previous - 1)
        previous = closes[day]
    volatility = stdev(daily) if len(daily) > 1 else None
    annual = Decimal(365).sqrt()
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
        "sharpe": mean(daily) / volatility * annual if volatility else None,
        "annual_vol": volatility * annual if volatility is not None else None,
        "worst_day": min(daily, default=None),
        "best_day": max(daily, default=None),
        "worst_hour": min(hourly, default=None),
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
