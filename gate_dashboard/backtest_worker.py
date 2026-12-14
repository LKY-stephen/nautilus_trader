"""Run one public-data backtest in an isolated process."""

import argparse
import json
import sqlite3
import sys
from contextlib import redirect_stdout
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .gate import GateError
from .history import open_history
from .performance import performance
from .scenarios import END, MARKET, SCENARIOS
from .strategy_imports import BacktestRequest, StrategyRegistry
from .strategy_uploads import UploadStore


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


def _report(result: dict, request: BacktestRequest, name: str) -> dict:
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


def _imported(args: argparse.Namespace) -> dict:
    registry = StrategyRegistry(args.strategy_root)
    if args.uploaded:
        enabled = registry.attach_uploads(UploadStore(args.history_db.parent))
        if args.package not in enabled:
            raise ValueError("Uploaded strategy is not active")
    plugin = registry.validate(args.package)
    if (
        not plugin.backtest
        or args.strategy not in plugin.variants
        or args.period not in SCENARIOS
    ):
        raise ValueError("Strategy does not support this backtest")
    options = plugin.resolve_options(json.loads(args.options))
    label, start = SCENARIOS[args.period]
    with open_history(args.history_db, MARKET, start, END) as history:
        request = BacktestRequest(
            variant=args.strategy,
            scenario=args.period,
            start=start,
            end=END,
            options=options.copy(),
            data_root=MARKET,
            history=history,
        )
        result = _report(
            plugin.backtest(request), request, plugin.variants[args.strategy]
        )
        result["history"] = {"requests": history.requests, "inserted": history.inserted}
    result["package"] = args.package
    result["options"] = options
    result["scenario"] = args.period
    result["scenario_label"] = label
    result["performance"] = performance(result)
    return result


def main() -> None:
    """Run a single replay and send the supervisor a JSON result or error."""
    parser = argparse.ArgumentParser(description="Replay an imported strategy")
    parser.add_argument("strategy")
    parser.add_argument("period")
    parser.add_argument("--history-db", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--strategy-root", type=Path)
    source.add_argument("--uploaded", action="store_true")
    parser.add_argument("--package", required=True)
    parser.add_argument("--options", default="{}")
    args = parser.parse_args()
    try:
        # Keep research diagnostics separate from the worker's JSON response
        with redirect_stdout(sys.stderr):
            result = _imported(args)
        print(
            json.dumps(
                {"result": result}, separators=(",", ":"), default=str, allow_nan=False
            )
        )
    except (ValueError, TypeError) as exc:
        print(json.dumps({"invalid": str(exc)}))
    except (GateError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}))
    except FileNotFoundError as exc:
        print(json.dumps({"error": f"Missing backtest input: {exc.filename}"}))


if __name__ == "__main__":
    main()
