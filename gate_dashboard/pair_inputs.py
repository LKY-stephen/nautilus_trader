"""Validate the same daily BTC/ETH inputs on publisher restart and at Shadow reads."""

import json
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import ModuleType

from .option_feed import validate_option_rows
from .pair_markets import (
    DAY,
    SYMBOLS,
    reference_prices,
    validate_rates,
    validate_settlement,
)

FEED = "TESTSTRATEGY_BTC_ETH_FEED"

PAIR_STRATEGIES = {
    "btc_eth_option_curvature": "options",
    "btc_eth_option_depth": "options",
    "btc_eth_funding_differential": "funding",
}


def daily_path(folder: Path, day: int, kind: str) -> Path:
    date = datetime.fromtimestamp(day, UTC).date()
    return folder / f"{date}.{kind}.json"


def validate_snapshot(data: dict, day: int, now_ns: int) -> None:
    """Check an unpublished capture or the option component of a daily signal."""
    if (
        not isinstance(data, dict)
        or type(data.get("time")) is not int
        or data["time"] != day
    ):
        raise ValueError("Invalid saved option date")
    clock = data.get("greek_clock")
    if clock not in ("event", "ticker_publication"):
        raise ValueError("Expected Gate event or ticker publication time for Greeks")
    rejected = data.get("rejected", 0)
    if type(rejected) is not int or rejected < 0:
        raise ValueError("Invalid excluded option count")
    rows = data["options"]
    depth_only = data.get("depth_only", False)
    if type(depth_only) is not bool or (depth_only and clock != "ticker_publication"):
        raise ValueError("Invalid depth-only option flag")
    validate_option_rows(day, rows, greek_clock=clock, require_delta=not depth_only)
    if depth_only and all("delta" in row for row in rows):
        raise ValueError("A complete delta chain cannot be marked depth-only")

    if any(
        max(row["quote_receipt_ns"], row["greeks_receipt_ns"]) > now_ns for row in rows
    ):
        raise ValueError("Option receipt is in the future")


def read_daily(folder: Path, day: int, kind: str, now_ns: int) -> dict:
    """Return the validated payload itself so a file change cannot bypass its checks."""
    path = daily_path(folder, day, kind)
    try:
        data = json.loads(path.read_bytes(), parse_float=str)
    except RecursionError as exc:
        raise ValueError("Invalid nested BTC/ETH input") from exc

    if kind == "settlement":
        validate_settlement(data, day)
        return data

    if (
        not isinstance(data, dict)
        or type(data.get("time")) is not int
        or data["time"] != day
    ):
        raise ValueError("Invalid saved signal date")
    data["reference"] = reference_prices(data["reference"])
    if kind == "options":
        data["gate_reference"] = reference_prices(data["gate_reference"])
        validate_snapshot(data, day, now_ns)
        data.setdefault("rejected", 0)
    elif kind == "funding":
        validate_rates(day, data["rates"])
        # Options are reconciled first. An invalid or unavailable chain must not
        # prevent independent funding, but two valid signals must size identically.
        try:
            other = read_daily(folder, day, "options", now_ns)
        except (OSError, ValueError, KeyError, ArithmeticError):
            return data

        if any(
            Decimal(data["reference"][s]) != Decimal(other["reference"][s])
            for s in SYMBOLS
        ):
            raise ValueError("Binance sizing references disagree")
    else:
        raise ValueError("Unexpected BTC/ETH input")
    return data


def _read_feed(day: int, kind: str, *, strategy: str) -> dict:
    folder = os.environ.get(FEED)
    if not folder:
        raise ValueError(f"Waiting for {FEED}")

    if (
        type(day) is not int
        or day <= 0
        or day % DAY
        or kind not in (PAIR_STRATEGIES[strategy], "settlement")
    ):
        raise ValueError("Unexpected BTC/ETH input or date")
    data = read_daily(Path(folder), day, kind, time.time_ns())

    if (
        kind == "options"
        and data.get("depth_only")
        and strategy != "btc_eth_option_depth"
    ):
        raise ValueError("Waiting for signed delta for option curvature")
    return data


def bind_pair_reader(module: ModuleType, variants: dict[str, str]) -> None:
    """Supply the dashboard reader at the standalone v1 exports' module-level hook."""
    key = getattr(module, "KEY", None)
    if (
        isinstance(key, str)
        and key in PAIR_STRATEGIES
        and isinstance(variants, dict)
        and variants.keys() == {key}
        and getattr(module, "FEED", None) == PAIR_STRATEGIES[key]
        and getattr(module, "SYMBOLS", None) == SYMBOLS
        and callable(getattr(module, "_read_feed", None))
        and callable(getattr(getattr(module, "PaperSession", None), "_poll", None))
    ):
        module._read_feed = partial(_read_feed, strategy=key)
