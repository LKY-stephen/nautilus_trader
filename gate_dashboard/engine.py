"""Run a pinned market data set through independent Nautilus base and stress venues."""

import hashlib
import json
import sys
from dataclasses import replace
from decimal import Decimal
from functools import cache
from pathlib import Path

from .execution import (
    DAY,
    STRESS_SLIPPAGE,
    MarketData,
    TargetStudy,
    add_funding_details,
    first_open,
    market_data,
    replay_targets,
)
from .native import binary, embedded, manager
from .native_catalog import load_catalog, portfolio_inputs, write_catalog
from .portfolio import UNIVERSES
from .strategy_imports import TRADING_FEE, BacktestRequest

RSI_STEP = manager().RSI_STEP


@cache
def _build():
    with (Path(sys.executable) if embedded() else binary()).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256")


def provenance(strategy: str, source_id: str = "") -> dict:
    build = _build()
    strategy_hash = build.copy()
    strategy_hash.update(Path(__file__).with_name("execution.py").read_bytes())
    if strategy in UNIVERSES:
        strategy_hash.update(Path(__file__).with_name("portfolio.py").read_bytes())
    if source_id:
        strategy_hash.update(source_id.encode())
    return {
        "engine_version": manager().version,
        "engine_sha256": build.hexdigest(),
        "strategy_sha256": strategy_hash.hexdigest(),
        "native_strategy": strategy,
        "precision": "high",
        "report_version": 2,
        "seed": None,
    }


def _run(run, slippage: Decimal) -> dict:
    result = run(slippage)
    result["slippage_rate"] = str(slippage)
    stressed = run(STRESS_SLIPPAGE)
    result["stress_net"] = str(
        Decimal(stressed["curve"][-1]["c"]) - Decimal(stressed["curve"][0]["c"])
    )
    result["stress_slippage_rate"] = str(STRESS_SLIPPAGE)
    if "drawdown_stop_at" in stressed:
        result["stress_drawdown_stop_at"] = stressed["drawdown_stop_at"]
    return result


def run_catalog(path: Path, symbol: str, slippage: Decimal) -> dict:
    """Verify the archived market once and replay the same native records for each cost."""
    description, data, native = load_catalog(path, (symbol,), RSI_STEP)
    if description["schema"] != 3:
        raise ValueError("This strategy requires five-minute schema 3 data")
    import _gate_desk

    fee = data[symbol][0].taker

    def run(slip):
        return json.loads(
            _gate_desk.replay(
                *native[symbol],
                description["start"],
                format(fee, "f"),
                format(slip, "f"),
            )
        )

    result = _run(run, slippage)
    add_funding_details(result, data, description["start"], description["end"])
    return {
        **result,
        **provenance("rsi_pullback"),
        "catalog_id": path.name,
        "manifest": description["contracts"],
        "taker_rate": str(fee),
        "missing_frames": 0,
    }


def check_bars(data, start, end, step, warmup):
    """Require a complete frame and a flat price for every no-trade bar."""
    expected = range(first_open(start, step) - warmup, end, step)
    for symbol, (_, bars, _) in data.items():
        if len(bars) != len(expected):
            raise ValueError(f"Missing or zero-volume candles for {symbol}")
        previous = None
        for t in expected:
            bar = bars.get(t)
            if bar is None or bar.volume is None or bar.volume < 0:
                raise ValueError(f"Missing or invalid candle for {symbol} at {t}")
            if not bar.volume and (
                not bar.low == bar.open == bar.high == bar.close
                or (previous is not None and previous != bar.close)
            ):
                raise ValueError(f"Invalid flat candle for {symbol} at {t}")
            previous = bar.close


def with_trading_fee(data: MarketData, fee_bp: str | None) -> MarketData:
    """Pin the effective per-fill rate without changing the source contract terms."""
    if fee_bp is None:
        return data

    TRADING_FEE.check(fee_bp)
    rate = Decimal(fee_bp) / 10_000
    return {
        symbol: (replace(contract, taker=rate), bars, funding)
        for symbol, (contract, bars, funding) in data.items()
    }


def _archive(request, root, data, step, slippage, warmup=3 * DAY):
    check_bars(data, request.start, request.end, step, warmup)
    data = with_trading_fee(data, request.options.get("trading_fee_bp"))
    inputs, manifest = portfolio_inputs(data)
    digest = write_catalog(
        root,
        data,
        manifest,
        request.start,
        request.end,
        step,
        inputs=inputs,
        slippage=slippage,
    )
    return root / digest


def _slippage(request):
    return Decimal(request.options["slippage_bp"]) / 10000


def pullback(request: BacktestRequest, root: Path) -> dict:
    symbol = "BTC_USDT"
    data = market_data(request, (symbol,), RSI_STEP)
    slip = _slippage(request)
    path = _archive(request, root, data, RSI_STEP, slip)
    return run_catalog(path, symbol, slip)


def targets(
    request: BacktestRequest, root: Path, study: TargetStudy, source_id: str = ""
) -> dict:
    if not isinstance(study, TargetStudy):
        raise TypeError("Expected a TargetStudy")
    path = _archive(
        request, root, study.data, study.step, _slippage(request), study.warmup
    )
    description, data, _ = load_catalog(path, tuple(study.data), study.step)
    return run_targets(request, path, replace(study, data=data), description, source_id)


def run_targets(
    request: BacktestRequest,
    path: Path,
    study: TargetStudy,
    description: dict,
    source_id: str = "",
) -> dict:
    if (description["start"], description["end"]) != (request.start, request.end):
        raise ValueError("Requested window disagrees with the catalog manifest")

    def run(slip):
        return replay_targets(study, request.start, request.end, slip)

    result = _run(run, _slippage(request))
    fees = {symbol: contract.taker for symbol, (contract, _, _) in study.data.items()}
    if len(set(fees.values())) == 1:
        result["taker_rate"] = str(next(iter(fees.values())))
    else:
        result["taker_rates"] = {symbol: str(fee) for symbol, fee in fees.items()}
    return {
        **result,
        **provenance(request.variant, source_id),
        "catalog_id": path.name,
        "manifest": description["contracts"],
    }


if __name__ == "__main__":
    print(json.dumps(run_catalog(Path(sys.argv[1]), sys.argv[2], Decimal(sys.argv[3]))))
