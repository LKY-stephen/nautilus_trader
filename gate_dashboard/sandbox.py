"""Build a Gate data node with a local Nautilus matching engine."""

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

from .nautilus_node import VENUE, GateDataClient, GateDataConfig, GateDataFactory
from .products import GateProduct


class _SandboxDataFactory(GateDataFactory):
    def __init__(self, size: Decimal, currency: str) -> None:
        self.size = size
        self.currency = currency

    def create(self, *, name, config, cache, clock) -> GateDataClient:
        return GateDataClient(
            name=name,
            config=config,
            cache=cache,
            clock=clock,
            venue=VENUE,
            simulated_quote_size=self.size,
            simulated_currency=self.currency,
        )


def build_sandbox_node(
    product: GateProduct,
    symbols: tuple[str, ...],
    *,
    starting_balance: Decimal = Decimal(10000),
    simulated_quote_size: Decimal = Decimal(0),
) -> LiveNode:
    """Build a local zero-fee sandbox with explicit liquidity for price-only feeds."""
    product = GateProduct(product)
    config = GateDataConfig(product=product, symbols=symbols)
    if not starting_balance.is_finite() or starting_balance <= 0:
        raise ValueError("Gate sandbox requires a positive starting balance")
    if product.price_only:
        if (
            not simulated_quote_size.is_finite()
            or simulated_quote_size <= 0
            or simulated_quote_size % 1
        ):
            raise ValueError(
                "Specify a positive whole simulated quote size for price-only feeds"
            )
    elif simulated_quote_size:
        raise ValueError("Gate contract books supply their own liquidity")
    currency = "USD" if product.price_only else "USDT"
    if product == GateProduct.FUTURES:
        currencies = {symbol.rpartition("_")[2] for symbol in config.symbols}
        if len(currencies) != 1:
            raise ValueError("Select one settlement currency per Gate sandbox")
        currency = currencies.pop()
    return (
        LiveNode.builder(
            "Gate Sandbox", TraderId("GATE-SHADOW-001"), Environment.SANDBOX
        )
        .with_logging(LoggerConfig(stdout_level=LogLevel.WARNING))
        .with_reconciliation(False)
        .add_data_client(
            "GATE_IO",
            _SandboxDataFactory(simulated_quote_size, currency),
            config,
            RoutingConfig(venues=["GATE_IO"]),
        )
        .add_simulated_exec_client(
            "GATE_IO",
            SandboxExecutionClientFactory(),
            SandboxExecutionClientConfig(
                VENUE,
                [Money.from_str(f"{starting_balance:f} {currency}")],
                account_id=AccountId("GATE_IO-SANDBOX"),
                base_currency=Currency.from_str(currency),
                oms_type=OmsType.NETTING,
                account_type=AccountType.MARGIN,
                book_type=BookType.L1_MBP,
                liquidity_consumption=True,
                fee_model=MakerTakerFeeModel(Decimal(0), Decimal(0)),
            ),
        )
        .build()
    )
