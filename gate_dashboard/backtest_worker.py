"""Run one public-data backtest in an isolated process."""

import argparse
import json
import sqlite3
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path

from .allocation_replay import backtest_plugin
from .basket_replay import replay_with_positions
from .comparison_data import share_history
from .gate import GateError
from .history import WindowChange, open_history
from .performance import performance
from .performance import report as _report
from .scenarios import END, MARKET, NATIVE_SCENARIOS, SCENARIOS
from .strategy_imports import BacktestRequest, StrategyPlugin, StrategyRegistry
from .strategy_uploads import UploadStore
from .target_export import replay_export


def _replay(plugin: StrategyPlugin, request: BacktestRequest, catalogs: Path) -> dict:
    if plugin.study is not None:
        from .engine import targets

        return targets(request, catalogs, plugin.study(request), plugin.source_id)
    if plugin.native_strategy == "rsi_pullback":
        from .engine import pullback

        return pullback(request, catalogs)
    raw = replay_export(plugin.backtest, request)
    if raw is None:
        raw = replay_with_positions(plugin.backtest, request)
    return {**raw, "report_version": 1, "engine": "Version 1 plugin"}


def _imported(args: argparse.Namespace, *, market: Path | None = None) -> dict:
    market = MARKET if market is None else market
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
    options = plugin.resolve_options(json.loads(args.options), variant=args.strategy)
    label, start = windows[args.period]
    with (
        open_history(args.history_db, market, start, END, local_only=True) as history,
        share_history(getattr(args, "shared_history", None)) as shared,
    ):
        request = BacktestRequest(
            variant=args.strategy,
            scenario=args.period,
            start=start,
            end=END,
            options=options.copy(),
            data_root=market,
            history=history,
        )
        adjustments = []
        while True:
            try:
                raw = _replay(plugin, request, args.history_db.parent / "catalogs")
                break
            except WindowChange as change:
                history.restrict(change.start, change.end)
                adjustments.append(str(change))
                request = replace(
                    request, start=change.start, end=change.end, options=options.copy()
                )
        result = _report(raw, request, plugin.variants[args.strategy])
        result["history"] = {"requests": history.requests, "inserted": history.inserted}
        if shared and (shared.loaded or shared.reused):
            result["history"].update(
                series_loaded=shared.loaded, series_reused=shared.reused
            )
        if (
            adjustments
            or history.flat_bars
            or result.get("size_skips")
            or result.get("balance_skips")
            or result.get("valuation_only_marks")
        ):
            result["coverage"] = {
                "requested_start": start,
                "requested_end": END,
                "adjustments": adjustments,
                "flat_5m_bars": history.flat_bars,
            }
            notes = list(adjustments)
            if history.flat_bars:
                notes.append(
                    f"{history.flat_bars:,} quiet five-minute candles carried the prior close with zero volume."
                )

            if count := result.get("valuation_only_marks"):
                unit = "valuation" if count == 1 else "valuations"
                notes.append(
                    f"The base run used a one-tick bid and two-tick ask for {count:,} "
                    f"position {unit} at the minimum price. These quotes had zero size."
                )

            for key, reason in (
                ("quiet_skips", "for zero volume in the book"),
                (
                    "size_skips",
                    "because no valid order size was within 10% of a leg's target",
                ),
                (
                    "balance_skips",
                    "because the free balance could not cover the proposed trades and fees",
                ),
            ):
                if count := result.get(key):
                    unit = "rebalance" if count == 1 else "rebalances"
                    notes.append(f"Skipped {count:,} {unit} {reason}.")
            result["accounting"] = " ".join(
                [result.get("accounting") or "", *notes]
            ).strip()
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
    parser.add_argument("--market", type=Path, default=MARKET)
    parser.add_argument("--history-db", type=Path, required=True)
    parser.add_argument("--shared-history", type=Path)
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
            result = _imported(args, market=args.market)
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
