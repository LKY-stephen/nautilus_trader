"""Save the exact portfolio replay inputs in a versioned Nautilus Parquet catalog."""

import gzip
import hashlib
import json
import tempfile
from decimal import Decimal
from pathlib import Path

from nautilus_trader.model import (
    Bar,
    BarType,
    FundingRateUpdate,
    MarkPriceUpdate,
    Price,
    Quantity,
)
from nautilus_trader.persistence import ParquetDataCatalog

from .nautilus_node import BY_SYMBOL, make_instrument

NS = 1_000_000_000


def _price(number: Decimal, precision: int) -> Price:
    price = Price.from_str(f"{number:.{precision}f}")
    if price.as_decimal() != number:
        raise ValueError("Unrepresentable Gate price")
    return price


def perpetual(symbol: str, contract, observed_ns: int):
    """Create the same instrument for catalog and streaming replays."""
    return make_instrument(
        {
            "name": symbol,
            "order_price_round": str(contract.tick),
            "quanto_multiplier": str(contract.multiplier),
            "order_size_min": str(contract.minimum),
            "order_size_max": str(contract.maximum),
            "enable_decimal": contract.fractional,
        },
        observed_ns=observed_ns,
    )


def write_catalog(
    root: Path,
    data: dict,
    manifest: dict,
    start: int,
    end: int,
    step: int,
    *,
    inputs: dict[str, bytes],
) -> str:
    description = {
        "schema": 3,
        "start": start,
        "end": end,
        "step": step,
        "contracts": manifest,
    }
    manifest_bytes = json.dumps(
        description, sort_keys=True, separators=(",", ":")
    ).encode()
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    root.mkdir(parents=True, exist_ok=True)
    destination = root / digest
    if destination.is_dir():
        read_catalog_inputs(destination, tuple(data))
        return digest
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        directory = Path(temporary) / "catalog"
        directory.mkdir()
        source = directory / "inputs"
        source.mkdir()
        catalog = ParquetDataCatalog(str(directory))
        for symbol, (contract, bars, funding) in data.items():
            if not contract.tick:
                raise ValueError(
                    f"Missing price increment for catalog instrument {symbol}"
                )
            instrument = perpetual(symbol, contract, min(bars) * NS)
            catalog.write_instruments([instrument])
            bar_type = BarType.from_str(
                f"{instrument.id}-{step // 60}-MINUTE-LAST-EXTERNAL"
            )
            if any(None in (bar.high, bar.low, bar.volume) for bar in bars.values()):
                raise ValueError(
                    f"Missing OHLCV values for catalog instrument {symbol}"
                )
            prices = (
                value
                for bar in bars.values()
                for value in (bar.open, bar.high, bar.low, bar.close)
            )
            precision = max(
                instrument.price_precision,
                max(-value.normalize().as_tuple().exponent for value in prices),
            )
            volume_precision = max(
                instrument.size_precision,
                max(
                    -bar.volume.normalize().as_tuple().exponent for bar in bars.values()
                ),
            )
            records = []
            for t, bar in sorted(bars.items()):
                ts = (t + step) * NS
                records.append(
                    Bar(
                        bar_type,
                        _price(bar.open, precision),
                        _price(bar.high, precision),
                        _price(bar.low, precision),
                        _price(bar.close, precision),
                        Quantity.from_str(f"{bar.volume:.{volume_precision}f}"),
                        ts,
                        ts,
                    )
                )
            catalog.write_bars(records)
            if funding:
                mark_precision = max(
                    instrument.price_precision,
                    max(
                        -mark.normalize().as_tuple().exponent
                        for _, mark in funding.values()
                    ),
                )
                catalog.write_mark_price_updates(
                    [
                        MarkPriceUpdate(
                            instrument.id,
                            _price(mark, mark_precision),
                            t * NS,
                            t * NS,
                        )
                        for t, (_, mark) in sorted(funding.items())
                    ]
                )
                catalog.write_funding_rate_updates(
                    [
                        FundingRateUpdate(
                            instrument.id, rate, t * NS, t * NS, next_funding_ns=t * NS
                        )
                        for t, (rate, _) in sorted(funding.items())
                    ]
                )
            (source / f"{symbol}.json.gz").write_bytes(
                gzip.compress(inputs[symbol], mtime=0)
            )
        (directory / "manifest.json").write_bytes(manifest_bytes)
        try:
            directory.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
            read_catalog_inputs(destination, tuple(data))
    return digest


def read_catalog_inputs(
    path: Path, symbols: tuple[str, ...]
) -> tuple[dict, dict[str, bytes]]:
    manifest_bytes = (path / "manifest.json").read_bytes()
    if hashlib.sha256(manifest_bytes).hexdigest() != path.name:
        raise ValueError("Catalog directory does not match its input manifest")
    description = json.loads(manifest_bytes)
    if description.get("schema") not in (2, 3):
        raise ValueError("This catalog predates lossless strategy replay inputs")
    manifest = description["contracts"]
    if set(manifest) != set(symbols):
        raise ValueError("Catalog contracts do not match the selected strategy")
    inputs = {}
    for symbol in symbols:
        payload = gzip.decompress((path / "inputs" / f"{symbol}.json.gz").read_bytes())
        if hashlib.sha256(payload).hexdigest() != manifest[symbol]["sha256"]:
            raise ValueError(f"Archived Gate inputs failed checksum for {symbol}")
        inputs[symbol] = payload
    return description, inputs


def verify_native_replay(path: Path, manifest: dict, step: int) -> dict:
    """Replay archived inputs through BacktestNode and verify each native delivery count."""
    from collections import Counter

    from nautilus_trader.backtest import (
        BacktestDataConfig,
        BacktestEngineConfig,
        BacktestNode,
        BacktestRunConfig,
        BacktestVenueConfig,
    )
    from nautilus_trader.common import DataActor, LoggerConfig, LogLevel
    from nautilus_trader.execution import MakerTakerFeeModel
    from nautilus_trader.model import (
        AccountType,
        BookType,
        Currency,
        NautilusDataType,
        OmsType,
    )
    from nautilus_trader.persistence import DataCatalogConfig

    class DeliveryCounter(DataActor):
        def __init__(self) -> None:
            super().__init__()
            self.bars = Counter()
            self.marks = Counter()
            self.funding = Counter()

        def on_start(self) -> None:
            for symbol in manifest:
                identifier = BY_SYMBOL[symbol]
                self.subscribe_bars(
                    BarType.from_str(f"{identifier}-{step // 60}-MINUTE-LAST-EXTERNAL")
                )
                self.subscribe_mark_prices(identifier)
                self.subscribe_funding_rates(identifier)

        def on_bar(self, bar) -> None:
            self.bars[str(bar.bar_type.instrument_id)] += 1

        def on_mark_price(self, mark) -> None:
            self.marks[str(mark.instrument_id)] += 1

        def on_funding_rate(self, funding) -> None:
            self.funding[str(funding.instrument_id)] += 1

    catalog = DataCatalogConfig(path=str(path))
    ids = [BY_SYMBOL[symbol] for symbol in manifest]
    data = [
        BacktestDataConfig(
            data_type=NautilusDataType.Bar,
            catalog=catalog,
            bar_types=[f"{i}-{step // 60}-MINUTE-LAST-EXTERNAL" for i in ids],
        )
    ]
    data.extend(
        BacktestDataConfig(data_type=kind, catalog=catalog, instrument_ids=ids)
        for kind in (
            NautilusDataType.MarkPriceUpdate,
            NautilusDataType.FundingRateUpdate,
        )
    )
    venue = BacktestVenueConfig(
        name="GATE_IO",
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        book_type=BookType.L1_MBP,
        starting_balances=["10000 USDT"],
        base_currency=Currency.from_str("USDT"),
        fee_model=MakerTakerFeeModel(Decimal(0), Decimal(0)),
    )
    config = BacktestRunConfig(
        venues=[venue],
        data=data,
        engine=BacktestEngineConfig(logging=LoggerConfig(stdout_level=LogLevel.OFF)),
        raise_exception=True,
        dispose_on_completion=False,
    )
    node = BacktestNode([config])
    actor = DeliveryCounter()
    try:
        node.build()
        node.add_actor(config.id, actor)
        node.run()
        delivery = {
            symbol: {
                "bars": actor.bars[str(BY_SYMBOL[symbol])],
                "mark": actor.marks[str(BY_SYMBOL[symbol])],
                "funding": actor.funding[str(BY_SYMBOL[symbol])],
            }
            for symbol in manifest
        }
        for symbol, expected in manifest.items():
            if delivery[symbol] != {
                "bars": expected["bars"],
                "mark": expected["funding"],
                "funding": expected["funding"],
            }:
                raise ValueError(
                    f"Nautilus native replay differs from the Gate input manifest for {symbol}"
                )
        return delivery
    finally:
        node.dispose()
