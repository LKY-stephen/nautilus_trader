"""Run one public-data backtest in an isolated process."""

import argparse
import json
import sqlite3
import sys
from contextlib import redirect_stdout
from pathlib import Path

from .allocation_replay import backtest_plugin
from .basket_replay import replay_with_positions
from .gate import GateError
from .history import open_history
from .performance import performance
from .performance import report as _report
from .scenarios import END, MARKET, NATIVE_SCENARIOS, SCENARIOS
from .strategy_imports import BacktestRequest, StrategyRegistry
from .strategy_uploads import UploadStore


def _imported(args: argparse.Namespace) -> dict:
    registry = StrategyRegistry(args.strategy_root)
    if args.uploaded:
        enabled = registry.attach_uploads(UploadStore(args.history_db.parent))
        if args.package not in enabled:
            raise ValueError("Uploaded strategy is not active")
    plugin = backtest_plugin(registry.validate(args.package))
    if args.source_id and args.source_id != plugin.source_id:
        raise ValueError("Strategy source changed after this run was scheduled")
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
        if plugin.study is not None:
            from .engine import targets

            raw = targets(
                request,
                args.history_db.parent / "catalogs",
                plugin.study(request),
                plugin.source_id,
            )
        elif plugin.native_strategy == "rsi_pullback":
            from .engine import pullback

            raw = pullback(request, args.history_db.parent / "catalogs")
        else:
            raw = replay_with_positions(plugin.backtest, request)
            raw = {**raw, "report_version": 1, "engine": "Version 1 plugin"}
        result = _report(raw, request, plugin.variants[args.strategy])
        result["history"] = {"requests": history.requests, "inserted": history.inserted}
    result["package"] = args.package
    result["source_id"] = plugin.source_id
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
    parser.add_argument("--source-id")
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
