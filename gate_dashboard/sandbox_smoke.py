"""Verify Gate public data with the native Nautilus sandbox execution client."""

import asyncio
import json
from collections import Counter
from decimal import Decimal

from nautilus_trader.adapters.sandbox import (
    SandboxExecutionClientConfig,
    SandboxExecutionClientFactory,
)
from nautilus_trader.common import Environment, LoggerConfig, LogLevel
from nautilus_trader.config import RoutingConfig
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.live import LiveNode
from nautilus_trader.model import (
    AccountId,
    AccountType,
    BookType,
    Currency,
    Money,
    OmsType,
    TraderId,
)

from .gate import UNIVERSE, GateError
from .nautilus_node import VENUE, GateDataConfig, GateDataFactory, run_node
from .testnet_smoke import OrderLifecycle

SYMBOLS = UNIVERSE["usdt"][:2]


async def main() -> None:
    finished = asyncio.Event()
    lifecycle = OrderLifecycle(SYMBOLS, Decimal(100), finished)
    node = (
        LiveNode.builder(
            "Gate Sandbox Fixture", TraderId("GATE-SHADOW-001"), Environment.SANDBOX
        )
        .with_logging(LoggerConfig(stdout_level=LogLevel.WARNING))
        .with_reconciliation(False)
        .add_data_client(
            "GATE_IO",
            GateDataFactory,
            GateDataConfig(symbols=SYMBOLS),
            RoutingConfig(venues=["GATE_IO"]),
        )
        .add_simulated_exec_client(
            "GATE_IO",
            SandboxExecutionClientFactory(),
            SandboxExecutionClientConfig(
                VENUE,
                [Money.from_str("10000 USDT")],
                account_id=AccountId("GATE_IO-SANDBOX"),
                base_currency=Currency.from_str("USDT"),
                oms_type=OmsType.NETTING,
                account_type=AccountType.MARGIN,
                book_type=BookType.L1_MBP,
                liquidity_consumption=True,
                fee_model=MakerTakerFeeModel(Decimal(0), Decimal(0)),
            ),
        )
        .build()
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
        for symbol in SYMBOLS
    }
    if any(set(confirmed) != required for confirmed in steps.values()):
        raise GateError("Nautilus sandbox lifecycle evidence is incomplete")
    print(json.dumps({"steps": steps, "positions": 0, "orders": 0}))


if __name__ == "__main__":
    asyncio.run(main())
