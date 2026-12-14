"""Run one public-data backtest in an isolated process."""

import argparse
import asyncio
import json
from pathlib import Path

import httpx

from .backtest import run_gate_backtest
from .gate import GateError, GateRest
from .portfolio import run_portfolio_backtest


async def main() -> None:
    parser = argparse.ArgumentParser(description="Replay a Gate strategy")
    parser.add_argument("strategy", choices=("scalp", "pairs", "momentum"))
    parser.add_argument("symbol")
    parser.add_argument("days", type=int)
    parser.add_argument("--catalog-root", type=Path)
    args = parser.parse_args()
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as http:
            gate = GateRest(http)
            if args.strategy == "scalp":
                result = await run_gate_backtest(gate, args.symbol, args.days)
            else:
                result = await run_portfolio_backtest(
                    gate, args.strategy, args.days, catalog_root=args.catalog_root
                )
        print(json.dumps({"result": result}, separators=(",", ":")), flush=True)
    except (GateError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
