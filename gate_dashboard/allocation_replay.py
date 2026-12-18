"""Backtest-only controls for compatible version 1 strategy exports."""

from dataclasses import replace
from decimal import Decimal

from .strategy_imports import (
    TRADING_FEE,
    BacktestRequest,
    StrategyParameter,
    StrategyPlugin,
)
from .target_export import standard_export

_ALLOCATIONS = {
    "altcoins_dynamic_rl",
    "altcoins_equal_weight",
    "altcoins_risk_weighted",
}
_STOP = StrategyParameter(
    label="Max drawdown stop (%, 0 disables)",
    kind="decimal",
    default="0",
    minimum="0",
    maximum="100",
    step="0.1",
)


def backtest_plugin(plugin: StrategyPlugin) -> StrategyPlugin:
    """Expose desk controls only for supported replays, leaving paper sessions unchanged."""
    fields = plugin.parameters or {}
    if (
        plugin.backtest is not None
        and "slippage_bp" in fields
        and "trading_fee_bp" not in fields
        and standard_export(plugin.backtest)
    ):
        spread = replace(fields["slippage_bp"], label="Synthetic half-spread (bp)")
        return replace(
            plugin,
            parameters={**fields, "trading_fee_bp": TRADING_FEE, "slippage_bp": spread},
        )

    if (
        plugin.backtest is None
        or len(plugin.variants) != 1
        or not _ALLOCATIONS.issuperset(plugin.variants)
        or "max_drawdown_pct" in fields
        or not {"capital_usdt", "switch_cost_bp", "decision_interval", "downside_pct"}
        <= fields.keys()
    ):
        return plugin

    def replay(request: BacktestRequest) -> dict:
        options = request.options.copy()
        limit = Decimal(options.pop("max_drawdown_pct"))
        original = replace(request, options=options)
        result = plugin.backtest(original)
        if not limit:
            return result
        return _with_stop(plugin, original, result, limit)

    return replace(
        plugin, parameters={**fields, "max_drawdown_pct": _STOP}, backtest=replay
    )


def _breach(curve: list[dict], limit: Decimal) -> dict | None:
    """Observe each completed equity mark, including the initial capital."""
    peak = Decimal(curve[0]["c"])
    for point in curve:
        equity = Decimal(point["c"])
        peak = max(peak, equity)
        if (peak - equity) * 100 >= peak * limit:
            return point
    return None


def _with_stop(
    plugin: StrategyPlugin, request: BacktestRequest, result: dict, limit: Decimal
) -> dict:
    """Replay through the breach to use the export's own free terminal redemption."""
    if "allocations" not in result or "stress_net" not in result:
        raise ValueError("Expected the allocation study's redemption and stress model")
    curve = result["curve"]
    hit = _breach(curve, limit)
    # This export redeems at marked equity with no exit charge. The 15 bp comparison
    # has a different equity path and must use its own high-water mark.
    stress_options = {**request.options, "switch_cost_bp": "15"}
    stress = plugin.backtest(replace(request, options=stress_options))
    stress_curve = stress["curve"]
    capital = Decimal(curve[0]["c"])
    if Decimal(stress_curve[-1]["c"]) - capital != Decimal(result["stress_net"]):
        raise ValueError("Allocation stress replay does not reconcile")
    stress_hit = _breach(stress_curve, limit)
    if hit:
        stop = hit["t"]
        if stop < request.end:
            result = plugin.backtest(replace(request, end=stop))
            if result["curve"] != [point for point in curve if point["t"] <= stop]:
                raise ValueError("Allocation replay changed before the drawdown stop")
        trades = result["trades"]
        if not trades or trades[-1]["closed"] != stop:
            raise ValueError("Allocation replay could not close at the drawdown stop")
        trades[-1]["reason"] = "Max drawdown"
        result["curve"].extend(
            {"t": point["t"], "c": hit["c"]} for point in curve if point["t"] > stop
        )
        flat = dict.fromkeys(result["allocations"][-1], 0)
        result["allocations"].append({**flat, "t": stop, "cash": 1})
    return {
        **result,
        "max_drawdown_pct": limit,
        "drawdown_stop_at": hit["t"] if hit else None,
        "stress_stop_at": stress_hit["t"] if stress_hit else None,
        "stress_net": Decimal((stress_hit or stress_curve[-1])["c"]) - capital,
        "accounting": result["accounting"]
        + f" Drawdown stop {limit}% at completed equity marks. Redemption is free.",
    }
