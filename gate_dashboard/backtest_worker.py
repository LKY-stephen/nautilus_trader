"""Run one public-data backtest in an isolated process."""

import argparse
import json
import sqlite3
import sys
from contextlib import redirect_stdout
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .allocation_replay import backtest_plugin
from .basket_replay import replay_with_positions
from .gate import GateError
from .history import open_history
from .performance import performance
from .scenarios import END, MARKET, NATIVE_SCENARIOS, SCENARIOS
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
    plugin = backtest_plugin(registry.validate(args.package))
    windows = NATIVE_SCENARIOS if plugin.native_strategy else SCENARIOS
    if (
        not plugin.supports_backtest
        or args.strategy not in plugin.variants
        or args.period not in windows
    ):
        raise ValueError("Strategy does not support this backtest")
    options = plugin.resolve_options(json.loads(args.options))
    label, start = windows[args.period]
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
        if plugin.native_strategy is not None:
            from .engine import portfolio, pullback

            runner = pullback if plugin.native_strategy == "rsi_pullback" else portfolio
            raw = runner(request, args.history_db.parent / "catalogs")
        else:
            raw = replay_with_positions(plugin.backtest, request)
            raw = {**raw, "report_version": 1, "engine": "Version 1 plugin"}
        result = _report(raw, request, plugin.variants[args.strategy])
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
