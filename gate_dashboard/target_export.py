"""Replay the original unified Gate target export with the desk's candle checks."""

import hashlib
import inspect
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from .execution import DAY, first_open, replay_targets
from .strategy_imports import BacktestRequest

# SHA-256 of the version 1 generated backtest() function alone. Those exports
# share the same wrapper, which rejects zero volume before calling replay_targets.
# Leave customized callbacks and later export versions in control of their replay.
_TRADED_ONLY = "17d1102f21b9797767671a8c1520cbb0cf94e897fcef2f09d67fd8f8cde63e51"


def standard_export(callback: Callable) -> bool:
    """Recognize the original export whose execution the desk controls."""
    scope = getattr(callback, "__globals__", {})
    if (
        scope.get("backtest") is not callback
        or scope.get("replay_targets") is not replay_targets
    ):
        return False
    loader = scope.get("__loader__")
    if not hasattr(loader, "get_source"):
        return False
    source = loader.get_source(scope["__name__"])
    if not source:
        return False
    lines = source.splitlines(keepends=True)[callback.__code__.co_firstlineno - 1 :]
    body = "".join(inspect.getblock(lines)).rstrip()
    return hashlib.sha256(body.encode()).hexdigest() == _TRADED_ONLY


def replay_export(callback: Callable, request: BacktestRequest) -> dict | None:
    """Keep the approved study, options and independent cost runs of the v1 export."""
    if not standard_export(callback):
        return None
    from .engine import _run, check_bars, with_trading_fee

    export = callback.__globals__
    # The original study validates its own options and knows nothing about desk fees
    options = request.options.copy()
    fee = options.pop("trading_fee_bp", None)
    original = replace(request, options=options)
    start = max(request.start, export["FIRST"])
    window = request.options["backtest_window"]
    if window != "all":
        start = max(start, request.end - int(window[:-1]) * DAY)
    if start >= request.end:
        return callback(original)
    if request.end > export["END"] or request.end % export["delay_for"](
        request.variant
    ):
        raise ValueError("Invalid Gate backtest window")
    study = export["study"](replace(original, start=start))
    study = replace(study, data=with_trading_fee(study.data, fee))
    if first_open(start, study.step) >= request.end or request.end % study.step:
        raise ValueError("Expected a complete Gate trading interval")
    check_bars(study.data, start, request.end, study.step, study.warmup)
    capital = Decimal(request.options["capital_usdt"])
    if study.capital != capital:
        raise ValueError("Gate study capital disagrees with requested capital")
    result = _run(
        lambda slip: replay_targets(study, start, request.end, slip),
        Decimal(request.options["slippage_bp"]) / 10000,
    )
    if request.start < start:
        result["curve"].insert(0, {"t": request.start, "c": capital})
    return {
        **result,
        "active_start": start,
        "fitted_policy": export["policy_for"](request.variant),
        "taker_rates": {s: str(c.taker) for s, (c, _, _) in study.data.items()},
        "accounting": (
            f"Gate USDT perpetuals with {study.step}-second candles, synthetic bid/ask, "
            "taker fees and settled funding. Trading starts "
            f"{datetime.fromtimestamp(start, UTC).isoformat()}. Earlier days stay in cash."
        ),
    }
