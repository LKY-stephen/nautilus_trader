"""Verify Gate public data with the native Nautilus sandbox execution client."""

import argparse
import asyncio
import json
from collections import Counter
from decimal import Decimal

from .gate import UNIVERSE, GateError
from .nautilus_node import VENUE, run_node
from .products import GateProduct
from .sandbox import build_sandbox_node
from .testnet_smoke import OrderLifecycle

SYMBOLS = UNIVERSE["usdt"][:2]


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run a local Gate order lifecycle using public data"
    )
    parser.add_argument(
        "--product",
        type=GateProduct,
        choices=list(GateProduct),
        default=GateProduct.FUTURES,
    )
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--max-notional", type=Decimal, default=Decimal(100))
    parser.add_argument("--simulated-quote-size", type=Decimal, default=Decimal(0))
    args = parser.parse_args()
    if args.product != GateProduct.FUTURES and not args.symbol:
        parser.error("Select an instrument with --symbol")
    if not args.max_notional.is_finite() or args.max_notional <= 0:
        parser.error("Select a positive notional cap")
    symbols = tuple(args.symbol) if args.symbol else SYMBOLS
    finished = asyncio.Event()
    lifecycle = OrderLifecycle(
        symbols, args.max_notional, finished, product=args.product
    )
    node = build_sandbox_node(
        args.product, symbols, simulated_quote_size=args.simulated_quote_size
    )
    node.add_strategy(lifecycle)
    handle = node.handle()
    task = asyncio.create_task(run_node(node))
    completion = asyncio.create_task(finished.wait())
    try:
        done, _ = await asyncio.wait(
            (task, completion), return_when=asyncio.FIRST_COMPLETED, timeout=60
        )
        if task in done:
            await task
            raise GateError("Nautilus sandbox shut down before verification")
        if completion not in done or lifecycle.outcome:
            raise GateError(lifecycle.outcome or "Nautilus sandbox lifecycle timed out")
        if (
            lifecycle.exposure
            or lifecycle.cache.positions_open(venue=VENUE)
            or lifecycle.cache.orders_open(venue=VENUE)
        ):
            raise GateError("Nautilus sandbox has outstanding simulated exposure")
    finally:
        completion.cancel()
        await asyncio.gather(completion, return_exceptions=True)
        handle.stop()
        await task

    required = {"resting accepted", "resting canceled", "open fill", "reduce fill"}
    steps = {
        symbol: Counter(
            step for market, step, _ in lifecycle.evidence if market == symbol
        )
        for symbol in symbols
    }
    if any(set(confirmed) != required for confirmed in steps.values()):
        raise GateError("Nautilus sandbox lifecycle evidence is incomplete")
    print(json.dumps({"steps": steps, "positions": 0, "orders": 0}))


if __name__ == "__main__":
    asyncio.run(main())
