"""Score one frozen simulation batch offline. See SIMULATION_BENCHMARK.md."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from math import log, sqrt
from pathlib import Path
from statistics import correlation
from typing import TYPE_CHECKING

from .gate import INTERVALS, number

if TYPE_CHECKING:
    from .execution import MarketBar


HOUR = INTERVALS["1h"]
DAY = 24 * HOUR
BAR = INTERVALS["5m"]
N = 100
GROUPS = {"valuation", "signal", "execution", "settlement"}

CHECKS = (
    "cutoffs",
    "availability",
    "decision_trace",
    "membership",
    "sampling",
    "exits",
    "attribution",
    "negative_controls",
    "abstention",
    "uncertainty",
    "latency",
    "net_costs",
)


def _amount(value: object) -> Decimal:
    result = number(value)
    if result is None or isinstance(value, (float, bool)):
        raise ValueError(f"Expected a finite decimal amount, received {value!r}")
    return result


def _quantile(values: list[Decimal], p: int) -> Decimal:
    i, remainder = divmod((len(values) - 1) * p, 100)
    if not remainder:
        return values[i]
    return values[i] + (values[i + 1] - values[i]) * remainder / 100


def candle_statistics(
    bars: dict[int, MarketBar],
    start: int,
    end: int,
    previous_close: Decimal,
) -> dict[str, Decimal]:
    """Compute price and activity diagnostics from complete five-minute UTC bars."""
    if start % DAY or end % DAY or end - start < 3 * DAY or previous_close <= 0:
        raise ValueError("Expected complete UTC days and a positive prior close")

    returns = []
    daily = []
    volatility = []
    volumes = []
    hours = [Decimal(0)] * 24
    price = previous_close
    for day in range(start, end, DAY):
        opening = price
        volume = Decimal(0)

        for t in range(day, day + DAY, BAR):
            bar = bars.get(t)
            if bar is None or bar.volume is None or bar.volume < 0 or bar.close <= 0:
                raise ValueError(f"Missing or invalid market observation at {t}")
            returns.append(log(bar.close / price))
            price = bar.close
            volume += bar.volume
            hours[(t - day) // HOUR] += bar.volume

        daily.append(Decimal(str(log(price / opening))))
        volatility.append(sqrt(sum(x * x for x in returns[-(DAY // BAR) :])))
        volumes.append(volume)

    # Keep price and contract arithmetic in Decimal. Correlations use dimensionless ratios.
    total = sum(volumes)
    if total <= 0:
        raise ValueError("No traded volume for the activity diagnostics")
    squared = [x * x for x in returns]

    result = {
        "return_acf_30m": correlation(returns[:-6], returns[6:]),
        "squared_acf_30m": correlation(squared[:-6], squared[6:]),
        "volume_volatility": correlation(
            [float(v / total) for v in volumes], volatility
        ),
    }

    daily.sort()

    return {
        **{name: Decimal(str(value)) for name, value in result.items()},
        **{f"return_p{p}": _quantile(daily, p) for p in (5, 50, 95)},
        **{f"hour_{i:02}_share": v / total for i, v in enumerate(hours)},
        "volatility_p50": _quantile(sorted(Decimal(str(v)) for v in volatility), 50),
    }


def _audit(checks: dict) -> dict:
    if not isinstance(checks, dict) or checks.keys() - set(CHECKS):
        raise ValueError("Unknown bias check")
    results = {}

    for key in CHECKS:
        item = checks.get(key)
        if item is None:
            results[key] = {"status": "unverified"}
            continue

        if (
            not isinstance(item, dict)
            or item.get("status") not in ("pass", "fail", "unverified")
            or not isinstance(item.get("evidence"), str)
            or not item["evidence"].strip()
        ):
            raise ValueError(f"Expected a finding and evidence for {key}")
        results[key] = item

    return {
        "checks": results,
        "exploratory_only": any(item["status"] != "pass" for item in results.values()),
    }


def _distribution(observed: Decimal, values: list[Decimal], divisor: int = 1) -> dict:
    ordered = sorted(values)
    below = sum(v < observed for v in ordered)
    equal = ordered.count(observed)
    median = _quantile(ordered, 50)

    return {
        "historical": observed / divisor,
        "mean": sum(ordered) / (N * divisor),
        **{f"p{p}": _quantile(ordered, p) / divisor for p in (5, 25, 50, 75, 95)},
        "below": below,
        "equal": equal,
        "above": N - below - equal,
        "percentile": below + Decimal(equal) / 2,
        "difference": (observed - median) / divisor,
    }


def _account(report: dict, reference: dict) -> dict:
    for key in (
        "strategy",
        "source_id",
        "engine",
        "engine_version",
        "engine_sha256",
        "strategy_sha256",
        "options",
        "fill_model",
        "slippage_rate",
        "taker_rate",
        "taker_rates",
    ):
        if report.get(key) != reference.get(key):
            raise ValueError(f"Account differs from reference on {key}")
    curve = report["curve"]
    if not curve or (curve[0]["t"], curve[-1]["t"]) != (report["start"], report["end"]):
        raise ValueError("Equity curve does not cover the requested window")
    capital = _amount(curve[0]["c"])
    if capital <= 0 or capital != _amount(reference["curve"][0]["c"]):
        raise ValueError("Expected identical positive starting capital")

    trades = report["trades"]

    if (
        not isinstance(trades, list)
        or type(report["trade_count"]) is not int
        or len(trades) != report["trade_count"]
        or report.get("missing_frames", 0)
    ):
        raise ValueError("Incomplete trade ledger or market data")

    for key in ("drawdown_stop_at", "depleted_at"):
        at = report.get(key)
        if at is not None and (
            type(at) is not int or not report["start"] <= at <= report["end"]
        ):
            raise ValueError(f"Invalid account event for {key}")

    for key in ("skipped", "quiet_skips"):
        if key in report and (type(report[key]) is not int or report[key] < 0):
            raise ValueError(f"Invalid count for {key}")

    if "decisions" in report and not isinstance(report["decisions"], list):
        raise ValueError("Expected a decision list")
    volume = fees = funding = realized = Decimal(0)

    for trade in trades:
        if (
            type(trade["opened"]) is not int
            or type(trade["closed"]) is not int
            or not report["start"]
            <= trade["opened"]
            <= trade["closed"]
            <= report["end"]
        ):
            raise ValueError("Trade outside comparison window")
        traded = _amount(trade.get("volume", 0))
        if traded <= 0:
            raise ValueError("Expected direct executed volume on every trade")
        volume += traded
        fees += _amount(trade["fee"])
        funding += _amount(trade["funding"])
        realized += _amount(trade["net"])

    drawdown = _amount(report["drawdown"])
    net = _amount(report["net"])

    if (
        drawdown < 0
        or fees != _amount(report["commission"])
        or funding != _amount(report["funding"])
        or abs(net - realized) > Decimal("0.00000001")
        or net != _amount(curve[-1]["c"]) - capital
    ):
        raise ValueError("Trade totals disagree with account")

    return {
        "volume": volume,
        "turnover": volume / capital,
        "net_return": net / capital,
        "drawdown": drawdown,
        "commission": fees,
        "funding": funding,
        "trades": Decimal(len(trades)),
        "stopped": int(report.get("drawdown_stop_at") is not None),
        "depleted": int(report.get("depleted_at") is not None),
        "recorded_decisions": len(report["decisions"])
        if "decisions" in report
        else None,
        "skipped": report.get("skipped"),
        "quiet_skips": report.get("quiet_skips"),
    }


def _comparison(historical: dict, accounts: dict[int, dict], days: int) -> dict:
    if (
        not historical["strategy"]
        or not historical["source_id"]
        or not isinstance(historical["options"], dict)
    ):
        raise ValueError("Expected a pinned strategy, source and options")
    reference = _account(historical, historical)
    metrics = {
        key: _distribution(reference[key], [row[key] for row in accounts.values()])
        for key in (
            "turnover",
            "net_return",
            "drawdown",
            "commission",
            "funding",
            "trades",
        )
    }
    volume = _distribution(
        reference["volume"], [r["volume"] for r in accounts.values()], days
    )

    if volume["p50"] > 0:
        volume["difference_pct"] = 100 * volume["difference"] / volume["p50"]

    for row in [reference, *accounts.values()]:
        row["daily_volume_usdt"] = row["volume"] / days

    return {
        "strategy": historical["strategy"],
        "days": days,
        "no_trading_activity": reference["volume"] == 0 and volume["mean"] == 0,
        "daily_volume_usdt": volume,
        "metrics": metrics,
        "zero_volume_runs": sum(row["volume"] == 0 for row in accounts.values()),
        "losses": sum(row["net_return"] < 0 for row in accounts.values()),
        "stops": sum(row["stopped"] for row in accounts.values()),
        "depletions": sum(row["depleted"] for row in accounts.values()),
        "historical": reference,
        "accounts": accounts,
    }


def _limits(spec: dict, peers: list[str]) -> dict[str, tuple[str, Decimal]]:
    absolute = {
        "return_p5": "0.01",
        "return_p50": "0.01",
        "return_p95": "0.01",
        "return_acf_30m": "0.10",
        "squared_acf_30m": "0.10",
        "volume_volatility": "0.10",
        **{f"hour_{i:02}_share": "0.01" for i in range(24)},
        "active_intervals_p50": "12",
        "buy_share_p50": "0.05",
        "basis_p50": "0.001",
        "basis_p95": "0.001",
        "funding_p50": "0.0001",
        "funding_p95": "0.0001",
        **{f"correlation_{peer}": "0.10" for peer in peers},
        **{f"joint_loss_{peer}": "0.02" for peer in peers},
    }

    relative = {
        "volatility_p50": "0.20",
        "turnover_p50": "0.25",
        "turnover_p95": "0.25",
    }

    if type(spec["book"]) is not bool:
        raise ValueError("Declare whether the target requires book data")

    if spec["book"]:
        for p in (50, 95):
            absolute[f"spread_ticks_p{p}"] = "1"

            for side in ("bid", "ask"):
                for level in (1, 5, 10):
                    relative[f"{side}_depth_{level}_p{p}"] = "0.25"

        for side in ("buy", "sell"):
            for size in ("small", "typical", "maximum"):
                for field in ("full", "partial", "unavailable", "fraction_p50"):
                    absolute[f"{side}_{size}_{field}"] = "0.05"
                absolute[f"{side}_{size}_slippage_ticks_p95"] = "2"

    limits = {}

    for kind, defaults in (("absolute", absolute), ("relative", relative)):
        for key, raw in {**defaults, **spec.get(kind, {})}.items():
            limit = _amount(raw)
            if key in limits or limit < 0 or limit > _amount(defaults.get(key, raw)):
                raise ValueError(f"Conflicting or relaxed limit for {key}")
            limits[key] = kind, limit
    return limits


def _statistics(target: dict, limits: dict) -> dict[str, Decimal]:
    if set(target["statistics"]) != set(limits):
        raise ValueError(
            f"Unexpected or missing statistics: {set(limits) ^ set(target['statistics'])}"
        )
    stats = {key: _amount(value) for key, value in target["statistics"].items()}

    if (
        not 0 <= _amount(target["drawdown"]) <= 1
        or not stats["return_p5"] <= stats["return_p50"] <= stats["return_p95"]
        or not 0 <= stats["turnover_p50"] <= stats["turnover_p95"]
        or not 0 <= stats["active_intervals_p50"] <= DAY // BAR
        or stats["volatility_p50"] < 0
        or not 0 <= stats["buy_share_p50"] <= 1
        or abs(sum(stats[f"hour_{i:02}_share"] for i in range(24)) - 1)
        > Decimal("1e-8")
    ):
        raise ValueError("Invalid market statistics")

    for key, value in stats.items():
        is_correlation = key in (
            "return_acf_30m",
            "squared_acf_30m",
            "volume_volatility",
        ) or key.startswith("correlation_")
        if is_correlation and abs(value) > 1:
            raise ValueError(f"Invalid correlation for {key}")

        if key.startswith(("hour_", "joint_loss_")) and not 0 <= value <= 1:
            raise ValueError(f"Invalid fraction for {key}")

        if key.endswith("_full"):
            prefix = key.removesuffix("full")
            shares = [stats[prefix + k] for k in ("full", "partial", "unavailable")]
            if (
                min(shares) < 0
                or abs(sum(shares) - 1) > Decimal("1e-8")
                or not 0 <= stats[prefix + "fraction_p50"] <= 1
            ):
                raise ValueError(f"Invalid fill outcomes for {prefix}")

        if key.endswith("_p50") and value > stats.get(key[:-3] + "p95", value):
            raise ValueError(f"Inverted quantiles for {key}")

        if key.startswith(("spread_ticks_", "bid_depth_", "ask_depth_")) and value < 0:
            raise ValueError(f"Negative spread or depth for {key}")

    for side in ("bid", "ask"):
        for p in (50, 95):
            prefix = f"{side}_depth_"
            if f"{prefix}1_p{p}" in stats:
                levels = [stats[f"{prefix}{level}_p{p}"] for level in (1, 5, 10)]
                if levels != sorted(levels):
                    raise ValueError(f"Decreasing cumulative {side} depth")
    return stats


def _path_match(spec: dict, observed: dict, path: dict) -> bool:
    counts = spec["checkpoints"]
    matches = path["matches"]
    if set(counts) != GROUPS or set(matches) != GROUPS:
        raise ValueError("Missing checkpoint group")

    for key, n in counts.items():
        if (
            type(n) is not int
            or n < 1
            or type(matches[key]) is not int
            or not 0 <= matches[key] <= n
        ):
            raise ValueError(f"Invalid checkpoint count for {key}")
    price = _amount(observed["final_price"])
    final = _amount(path["final_price"])
    if price <= 0 or final <= 0:
        raise ValueError("Expected positive final prices")
    return (
        all(5 * matches[k] >= 4 * n for k, n in counts.items())
        and 20 * abs(final - price) <= price
        and abs(_amount(path["drawdown"]) - _amount(observed["drawdown"]))
        <= Decimal("0.05")
        and all(
            abs(_amount(path["statistics"][key]) - _amount(value)) <= 2
            for key, value in observed["statistics"].items()
            if key.endswith("_slippage_ticks_p95")
        )
    )


def _calibration(specs: dict, historical: dict, paths: dict[int, dict]) -> dict:
    if not specs or set(specs) != set(historical["targets"]):
        raise ValueError("Expected a fixed set of calibration targets")

    if any(set(path["targets"]) != set(specs) for path in paths.values()):
        raise ValueError("Calibration targets changed between paths")

    targets = {}
    joint = set(paths)
    names = sorted(specs)
    for i, name in enumerate(names):
        spec = specs[name]
        observed = historical["targets"][name]
        samples = {seed: path["targets"][name] for seed, path in paths.items()}
        limits = _limits(spec, names[i + 1 :])
        actuals = _statistics(observed, limits)
        rows = [_statistics(sample, limits) for sample in samples.values()]
        metrics = {}

        for key, (kind, limit) in limits.items():
            actual = actuals[key]
            values = [row[key] for row in rows]
            summary = _distribution(actual, values)
            tolerance = abs(actual) * limit if kind == "relative" else limit

            metrics[key] = {
                **summary,
                "tolerance": tolerance,
                "passed": abs(summary["difference"]) <= tolerance,
            }
        matches = [
            seed
            for seed, sample in samples.items()
            if _path_match(spec, observed, sample)
        ]
        joint.intersection_update(matches)

        targets[name] = {
            "metrics": metrics,
            "failed_metrics": [
                key for key, row in metrics.items() if not row["passed"]
            ],
            "matching_seeds": matches,
        }

    return {
        "targets": targets,
        "joint_matching_seeds": sorted(joint),
        "batch_passed": len(joint) >= 10
        and not any(t["failed_metrics"] for t in targets.values()),
    }


def _load(path: Path) -> dict:
    def unique(pairs: list[tuple[str, object]]) -> dict:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f"Duplicate JSON key in {path.name}")
        return obj

    result = json.loads(
        path.read_bytes(),
        parse_float=Decimal,
        parse_constant=_amount,
        object_pairs_hook=unique,
    )

    if not isinstance(result, dict):
        raise TypeError(f"Expected a JSON object in {path.name}")
    return result


def _evaluate(directory: Path) -> dict:
    plan = _load(directory / "benchmark.json")
    phase = plan["phase"]
    seeds = plan["seeds"]

    if phase not in ("calibration", "reference"):
        raise ValueError("Unknown benchmark phase")

    if (
        not isinstance(seeds, list)
        or len(seeds) != N
        or any(type(s) is not int or s < 0 for s in seeds)
        or len(set(seeds)) != N
    ):
        raise ValueError("Declare 100 distinct nonnegative integer seeds")

    historical = _load(directory / "historical.json")
    if historical.get("seed") is not None:
        raise ValueError("Historical input must not be a simulated seed")
    start, end = historical["start"], historical["end"]
    year = 2025 if phase == "calibration" else 2026
    first = int(datetime(year, 1, 1, tzinfo=UTC).timestamp())
    last = int(datetime(year + 1, 1, 1, tzinfo=UTC).timestamp())
    if (
        type(start) is not int
        or type(end) is not int
        or start % DAY
        or end % DAY
        or not first <= start < end <= last
        or (phase == "calibration" and (start, end) != (first, last))
    ):
        raise ValueError(f"Invalid {phase} window for {year}")

    result = {
        "phase": phase,
        "start": start,
        "end": end,
        "seeds": seeds,
        "audit": _audit(plan.get("checks", {})),
    }

    paths = {}
    missing = []
    ids = set()

    for seed in seeds:
        file = directory / f"seed-{seed}.json"
        if not file.is_file():
            missing.append(seed)
            continue
        path = _load(file)
        if (
            type(path["start"]) is not int
            or type(path["end"]) is not int
            or (path["start"], path["end"]) != (start, end)
            or type(path["seed"]) is not int
            or path["seed"] != seed
        ):
            raise ValueError(f"Wrong window or seed for {file.name}")

        if path.get("id"):
            if path["id"] in ids or path["id"] == historical.get("id"):
                raise ValueError(f"Reused report for {file.name}")
            ids.add(path["id"])
        # Discard long trade ledgers and curves before loading the next seed
        paths[seed] = _account(path, historical) if phase == "reference" else path

    if missing:
        return {**result, "complete": False, "missing_seeds": missing}

    if phase == "calibration":
        score = _calibration(plan["targets"], historical, paths)
    else:
        score = _comparison(historical, paths, (end - start) // DAY)
    return {**result, "complete": True, **score}


def evaluate(directory: Path) -> dict:
    """Score the declared seeds and preserve missing evidence in the output."""
    with localcontext() as context:
        context.prec = 60
        return _evaluate(directory)


def main() -> None:
    """Print a benchmark report as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        result = evaluate(args.directory)
    except (OSError, ValueError, ArithmeticError, KeyError, TypeError) as e:
        parser.error(f"Invalid benchmark input: {e}")
    print(json.dumps(result, default=str, allow_nan=False))
    if not result["complete"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
