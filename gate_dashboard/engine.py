"""Adapt desk history to the Rust worker's versioned Nautilus catalog."""

import hashlib
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from nautilus_trader.persistence import ParquetDataCatalog

from .backtest import STEP
from .native import embedded, worker_environment
from .native_catalog import read_catalog_inputs, write_catalog
from .portfolio import (
    CAPITAL,
    DAY,
    UNIVERSES,
    Contract,
    MarketBar,
    portfolio_inputs,
    simulate_portfolio,
)
from .portfolio import STEP as PORTFOLIO_STEP
from .strategy_imports import BacktestRequest

STRESS_SLIPPAGE = Decimal("0.0015")


def provenance(strategy: str) -> dict:
    import _gate_desk

    with Path(sys.executable).open("rb") as stream:
        build = hashlib.file_digest(stream, "sha256")
    strategy_hash = build.copy()
    if strategy in UNIVERSES:
        strategy_hash.update(Path(__file__).with_name("portfolio.py").read_bytes())
    return {
        "engine_version": _gate_desk.version,
        "engine_sha256": build.hexdigest(),
        "strategy_sha256": strategy_hash.hexdigest(),
        "native_strategy": strategy,
        "precision": "high",
        "report_version": 2,
        "seed": None,
    }


def run_catalog(path: Path, symbol: str, slippage: Decimal) -> dict:
    """Read only the immutable input selected for this worker."""
    import _gate_desk

    description, inputs = read_catalog_inputs(path, (symbol,))
    if description["schema"] != 3 or description["step"] != STEP:
        raise ValueError("This strategy requires five-minute schema 3 data")
    contract = Contract.parse(json.loads(inputs[symbol])["contract"])
    catalog = ParquetDataCatalog(str(path))
    (instrument,) = catalog.instruments()
    bars = catalog.query_bars()
    counts = description["contracts"][symbol]
    marks = catalog.query_mark_price_updates() if counts["funding"] else []
    rates = catalog.query_funding_rate_updates() if counts["funding"] else []
    if len(bars) != counts["bars"] or len(rates) != counts["funding"]:
        raise ValueError("Incomplete native market data")
    result = json.loads(
        _gate_desk.replay(
            instrument,
            bars,
            marks,
            rates,
            description["start"],
            format(contract.taker, "f"),
            format(slippage, "f"),
        )
    )
    return {
        **result,
        **provenance("rsi_pullback"),
        "catalog_id": path.name,
        "manifest": description["contracts"],
        "taker_rate": str(contract.taker),
        "slippage_rate": str(slippage),
        # The native replay rejects every missing or out-of-order candle.
        "missing_frames": 0,
    }


def replay(
    request: BacktestRequest,
    root: Path,
    symbol: str,
    contract: Contract,
    bars: dict[int, MarketBar],
    funding: dict,
    slippage: Decimal,
) -> dict:
    data = {symbol: (contract, bars, funding)}
    inputs, manifest = portfolio_inputs(data)
    digest = write_catalog(
        root, data, manifest, request.start, request.end, STEP, inputs=inputs
    )
    path = root / digest
    if embedded():
        return run_catalog(path, symbol, slippage)
    # Compatibility for scripts importing simulate() from ordinary Python.
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "gate_dashboard.native",
            "-m",
            "gate_dashboard.engine",
            str(path),
            symbol,
            str(slippage),
        ],
        env=worker_environment(),
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=900,
    )
    return json.loads(run.stdout)


def pullback(request: BacktestRequest, root: Path) -> dict:
    history = request.history
    if history is None:
        raise ValueError("Missing market history")
    symbol = "BTC_USDT"
    contract = Contract.historical(history.contract(symbol))
    warmup = request.start - 3 * DAY
    bars = history.bars(symbol, start=warmup)
    if len(bars) != (request.end - warmup) // STEP:
        raise ValueError("Missing or zero-volume BTC candles")
    result = replay(
        request,
        root,
        symbol,
        contract,
        bars,
        history.settlements(symbol),
        Decimal(request.options["slippage_bp"]) / 10000,
    )
    stress = run_catalog(root / result["catalog_id"], symbol, STRESS_SLIPPAGE)
    result["stress_net"] = str(Decimal(stress["curve"][-1]["c"]) - CAPITAL)
    result["stress_slippage_rate"] = str(STRESS_SLIPPAGE)
    return result


def portfolio(request: BacktestRequest, root: Path) -> dict:
    """Feed the shared strategy decisions to independent base and stress venues."""
    history = request.history
    if history is None:
        raise ValueError("Missing market history")
    step = PORTFOLIO_STEP
    start = ((request.start + step - 1) // step) * step
    warmup = start - 3 * DAY
    data = {}
    for symbol in UNIVERSES[request.variant]:
        contract = Contract.historical(history.contract(symbol))
        bars = history.bars(symbol, "15m", start=warmup)
        if len(bars) != (request.end - warmup) // step:
            raise ValueError(f"Missing or zero-volume candles for {symbol}")
        data[symbol] = contract, bars, history.settlements(symbol, start=start)
    inputs, manifest = portfolio_inputs(data)
    digest = write_catalog(
        root, data, manifest, request.start, request.end, step, inputs=inputs
    )
    slip = Decimal(request.options["slippage_bp"]) / 10000
    result = simulate_portfolio(request.variant, data, start, request.end, slip)
    stress = simulate_portfolio(
        request.variant, data, start, request.end, STRESS_SLIPPAGE
    )
    fees = {symbol: contract.taker for symbol, (contract, _, _) in data.items()}
    if len(set(fees.values())) == 1:
        result["taker_rate"] = str(next(iter(fees.values())))
    else:
        result["taker_rates"] = {symbol: str(fee) for symbol, fee in fees.items()}
    result["curve"].insert(0, {"t": request.start, "c": str(CAPITAL)})
    return {
        **result,
        **provenance(request.variant),
        "catalog_id": digest,
        "manifest": manifest,
        "slippage_rate": str(slip),
        "stress_net": stress["net"],
        "stress_slippage_rate": str(STRESS_SLIPPAGE),
        "first_eligible_open": start,
    }


if __name__ == "__main__":
    print(json.dumps(run_catalog(Path(sys.argv[1]), sys.argv[2], Decimal(sys.argv[3]))))
