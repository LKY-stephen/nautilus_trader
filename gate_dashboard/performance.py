"""Compute comparable account statistics on fee-inclusive backtest equity."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from math import isfinite
from statistics import mean
from typing import TYPE_CHECKING

from nautilus_trader.analysis import ReturnsVolatility, SharpeRatio

from .execution import DAY, HOUR, ZERO

if TYPE_CHECKING:
    from .strategy_imports import BacktestRequest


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


def partial_window(result: dict) -> dict | None:
    """Flag shortened replays while keeping intentional cash periods in the scenario."""
    coverage = result.get("coverage")
    if not isinstance(coverage, dict) or not coverage.get("adjustments"):
        return None
    requested = coverage.get("requested_start"), coverage.get("requested_end")
    if (result["start"], result["end"]) == requested:
        return None
    return {
        "start": result["start"],
        "end": result["end"],
        "adjustments": coverage["adjustments"],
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
        "commission": result.get("commission"),
        "funding": result.get("funding"),
        "partial_window": partial_window(result),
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


def _amount(value: object) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise TypeError("Use decimal strings, Decimal or integers for backtest amounts")
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid backtest amount") from exc
    if not amount.is_finite():
        raise ValueError("Expected a finite backtest amount")
    return amount


def _check_positions(snapshots: list, request: BacktestRequest) -> None:
    """Validate complete post-action books, including explicit empty books."""
    if not isinstance(snapshots, list):
        raise TypeError("Expected a list of position snapshots")
    previous = request.start - 1
    for snapshot in snapshots:
        if (
            not isinstance(snapshot, dict)
            or type(snapshot.get("t")) is not int
            or not previous < snapshot["t"] <= request.end
            or not isinstance(snapshot.get("positions"), list)
        ):
            raise ValueError("Expected ordered position snapshots in UTC seconds")
        previous = snapshot["t"]
        for row in snapshot["positions"]:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("symbol"), str)
                or not row["symbol"]
                or not ("quantity" in row or "weight" in row)
            ):
                raise ValueError(
                    "Expected position symbol and signed quantity or weight"
                )
            for field in ("quantity", "weight"):
                if field in row:
                    _amount(row[field])
            if "price" in row and _amount(row["price"]) <= 0:
                raise ValueError("Expected a positive position price")


def report(result: dict, request: BacktestRequest, name: str) -> dict:
    if not isinstance(result, dict):
        raise TypeError("Expected a backtest result dictionary")
    curve, trades = result.get("curve"), result.get("trades")
    if not isinstance(curve, list) or not curve or not isinstance(trades, list):
        raise ValueError("Expected a nonempty equity curve and a trade list")

    previous = request.start - 1
    peak = drawdown = Decimal(0)
    for point in curve:
        if not isinstance(point, dict) or type(point.get("t")) is not int:
            raise ValueError("Expected UTC seconds in the equity curve")
        if not previous < point["t"] <= request.end:
            raise ValueError(
                "Equity points must be in order within the requested period"
            )
        previous = point["t"]
        equity = _amount(point.get("c"))
        peak = max(peak, equity)
        if peak <= 0:
            raise ValueError("Expected positive starting equity")
        drawdown = max(drawdown, (peak - equity) / peak)
    if curve[0]["t"] != request.start or previous != request.end:
        raise ValueError("Equity curve must cover the entire requested period")

    if "position_snapshots" in result:
        _check_positions(result["position_snapshots"], request)

    commission = funding = realized = Decimal(0)
    wins = 0
    for trade in trades:
        if (
            not isinstance(trade, dict)
            or not all(
                isinstance(trade.get(k), str) for k in ("symbol", "side", "reason")
            )
            or type(trade.get("opened")) is not int
            or type(trade.get("closed")) is not int
            or not request.start <= trade["opened"] <= trade["closed"] <= request.end
        ):
            raise ValueError("Invalid trade or trade outside the requested period")
        commission += _amount(trade.get("fee"))
        funding += _amount(trade.get("funding"))
        value = _amount(trade.get("net"))
        realized += value
        wins += value > 0
        if "volume" in trade and _amount(trade["volume"]) < 0:
            raise ValueError("Expected nonnegative traded volume")

    net = equity - _amount(curve[0]["c"])
    if abs(realized - net) > Decimal("0.00000001"):
        raise ValueError("Closed trade P&L does not reconcile with ending equity")
    for key in ("stress_net", "taker_rate", "slippage_rate"):
        if result.get(key) is not None:
            _amount(result[key])

    if result.get("report_version") == 2:
        # Drawdown uses every closed candle. Store only the hourly display series.
        result = {
            **result,
            "curve": [
                point
                for point in curve
                if point["t"] in (request.start, request.end) or point["t"] % HOUR == 0
            ],
        }
        if "first_eligible_open" in result:
            result.update(_breakdown(result, request.start, request.end))
    return {
        **result,
        "strategy": request.variant,
        "symbol": name,
        "start": request.start,
        "end": request.end,
        "options": request.options,
        "net": net,
        "drawdown": drawdown,
        "commission": commission,
        "funding": funding,
        "trade_count": len(trades),
        "wins": wins,
    }


def _breakdown(result: dict, start: int, end: int) -> dict:
    trades = result["trades"]

    def totals(items):
        return {
            field: str(sum(Decimal(item[field]) for item in items))
            for field in ("gross", "fee", "funding", "net")
        }

    names = result.get("manifest", {row["symbol"] for row in trades})
    holdout = None
    if end - start == 90 * DAY:
        recent = [row for row in trades if row["opened"] >= end - 30 * DAY]
        holdout = {**totals(recent), "trades": len(recent)}
    return {
        "instruments": {
            symbol: totals([row for row in trades if row["symbol"] == symbol])
            for symbol in sorted(names)
        },
        "holdout": holdout,
    }
