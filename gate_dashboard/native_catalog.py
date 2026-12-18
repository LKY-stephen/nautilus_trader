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
)
from nautilus_trader.persistence import ParquetDataCatalog

from .execution import HOUR, NS, SLIPPAGE, Contract, MarketBar
from .instruments import as_price, as_quantity, make_instrument


def perpetual(symbol: str, contract, observed_ns: int):
    """Create the same instrument for catalog and streaming replays."""
    return make_instrument(
        {"name": symbol, **contract.to_spec()}, observed_ns=observed_ns
    )


def _bar_type(identifier: object, step: int) -> str:
    if step == 30:
        interval = "30-SECOND"
    elif step == HOUR:
        interval = "1-HOUR"
    else:
        interval = f"{step // 60}-MINUTE"
    return f"{identifier}-{interval}-LAST-EXTERNAL"


def _records(symbol, contract, bars, funding, step):
    if not bars:
        raise ValueError(f"Missing market bars for {symbol}")
    if not contract.tick:
        raise ValueError(f"Missing price increment for catalog instrument {symbol}")
    instrument = perpetual(symbol, contract, min(bars) * NS)
    bar_type = BarType.from_str(_bar_type(instrument.id, step))
    if any(None in (bar.high, bar.low, bar.volume) for bar in bars.values()):
        raise ValueError(f"Missing OHLCV values for catalog instrument {symbol}")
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
        max(-bar.volume.normalize().as_tuple().exponent for bar in bars.values()),
    )
    records = []
    for t, bar in sorted(bars.items()):
        ts = (t + step) * NS
        records.append(
            Bar(
                bar_type,
                as_price(bar.open, precision),
                as_price(bar.high, precision),
                as_price(bar.low, precision),
                as_price(bar.close, precision),
                as_quantity(bar.volume, volume_precision),
                ts,
                ts,
            )
        )
    marks, rates = [], []
    if funding:
        mark_precision = max(
            instrument.price_precision,
            max(-mark.normalize().as_tuple().exponent for _, mark in funding.values()),
        )
        marks = [
            MarkPriceUpdate(
                instrument.id,
                as_price(mark, mark_precision),
                t * NS,
                t * NS,
            )
            for t, (_, mark) in sorted(funding.items())
        ]
        rates = [
            FundingRateUpdate(
                instrument.id, rate, t * NS, t * NS, next_funding_ns=t * NS
            )
            for t, (rate, _) in sorted(funding.items())
        ]
    return instrument, records, marks, rates


def portfolio_inputs(data: dict) -> tuple[dict[str, bytes], dict]:
    inputs, manifest = {}, {}
    for symbol, (contract, bars, funding) in data.items():
        payload = {
            "contract": contract.to_spec(),
            "bars": [
                (t, bar.open, bar.close, bar.high, bar.low, bar.volume)
                for t, bar in sorted(bars.items())
            ],
            "funding": [(t, rate, mark) for t, (rate, mark) in sorted(funding.items())],
        }
        encoded = json.dumps(payload, default=str, separators=(",", ":")).encode()
        inputs[symbol] = encoded
        manifest[symbol] = {
            "bars": len(bars),
            "funding": len(funding),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }
    return inputs, manifest


def write_catalog(
    root: Path,
    data: dict,
    manifest: dict,
    start: int,
    end: int,
    step: int,
    *,
    inputs: dict[str, bytes],
    slippage: Decimal = SLIPPAGE,
) -> str:
    description = {
        "schema": 3,
        "start": start,
        "end": end,
        "step": step,
        "contracts": manifest,
    }
    if slippage != SLIPPAGE:
        description["slippage_rate"] = format(slippage, "f")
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
            instrument, records, marks, rates = _records(
                symbol, contract, bars, funding, step
            )
            catalog.write_instruments([instrument])
            catalog.write_bars(records)
            if rates:
                catalog.write_mark_price_updates(marks)
                catalog.write_funding_rate_updates(rates)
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


def load_catalog(
    path: Path, symbols: tuple[str, ...], step: int
) -> tuple[dict, dict, dict]:
    """Bind each native record to the checksummed inputs before passing it to Rust."""
    description, inputs = read_catalog_inputs(path, symbols)
    if description["step"] != step:
        raise ValueError("Catalog bars use an unsupported interval")
    data = {}
    for symbol, encoded in inputs.items():
        payload = json.loads(encoded)
        bars = {
            t: MarketBar(*(Decimal(v) for v in values))
            for t, *values in payload["bars"]
        }
        funding = {
            t: (Decimal(rate), Decimal(mark)) for t, rate, mark in payload["funding"]
        }
        counts = description["contracts"][symbol]
        if len(bars) != counts["bars"] or len(funding) != counts["funding"]:
            raise ValueError(f"Records disagree with the catalog manifest for {symbol}")
        data[symbol] = Contract.parse(payload["contract"]), bars, funding
    if description["schema"] == 2:
        # This version omitted the funding boundary in Parquet.
        return description, data, {}

    catalog = ParquetDataCatalog(str(path))
    native = {}
    for instrument in catalog.instruments():
        symbol = str(instrument.raw_symbol)
        if symbol in native or symbol not in data:
            raise ValueError("Instruments disagree with the catalog manifest")
        native[symbol] = instrument, [], [], []
    if native.keys() != data.keys():
        raise ValueError("Missing instrument in catalog manifest")
    by_id = {rows[0].id: rows for rows in native.values()}
    for index, query in enumerate(
        (
            catalog.query_bars,
            catalog.query_mark_price_updates,
            catalog.query_funding_rate_updates,
        ),
        start=1,
    ):
        for row in query():
            identifier = row.bar_type.instrument_id if index == 1 else row.instrument_id
            if identifier not in by_id:
                raise ValueError("Unexpected instrument outside catalog manifest")
            by_id[identifier][index].append(row)
    for symbol, values in data.items():
        expected = _records(symbol, *values, step)
        actual = native[symbol]
        if actual[0].to_dict() != expected[0].to_dict() or any(
            len(rows) != len(wanted)
            or any(
                a.to_dict() != b.to_dict() for a, b in zip(rows, wanted, strict=True)
            )
            for rows, wanted in zip(actual[1:], expected[1:], strict=True)
        ):
            raise ValueError(
                f"Parquet records disagree with the catalog manifest for {symbol}"
            )
    return description, data, native
