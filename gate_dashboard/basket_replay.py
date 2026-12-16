"""Read holdings during legacy Binance–Gate basket replays in the isolated worker."""

import re
import sys
from collections.abc import Callable
from decimal import Decimal

from .strategy_imports import BacktestRequest


def replay_with_positions(backtest: Callable, request: BacktestRequest) -> dict:
    """Preserve actual fills for version 1 exports that return only basket totals.

    The standalone exporter keeps its primary and stress books local to replay().
    Observe only the primary book as its rebalance returns. Never modify the strategy,
    repeat its decisions, or substitute requested weights for missing fills.
    """
    if not re.fullmatch(r"bg[0-9]{5}_[a-z0-9_]+", request.variant):
        return backtest(request)
    namespace = getattr(backtest, "__globals__", {})
    replay = getattr(namespace.get("replay"), "__code__", None)
    rebalance = getattr(
        getattr(namespace.get("_Book"), "rebalance", None), "__code__", None
    )
    if (
        namespace.get("KEY") != request.variant
        or replay is None
        or rebalance is None
        or sys.getprofile() is not None
    ):
        return backtest(request)

    snapshots = {}

    def observe(frame, event, _arg):
        if event != "return" or frame.f_code is not rebalance:
            return
        parent = frame.f_back
        if parent is None or parent.f_code is not replay:
            return
        book = parent.f_locals.get("book")
        fields = frame.f_locals
        if book is None or fields.get("self") is not book:
            return
        epoch, held = fields.get("epoch"), getattr(book, "held", None)
        if type(epoch) is int and isinstance(held, dict):
            snapshots[epoch] = held.copy()

    sys.setprofile(observe)
    try:
        result = backtest(request)
    finally:
        sys.setprofile(None)

    if not snapshots or not isinstance(result, dict) or "position_snapshots" in result:
        return result
    # The v1 exporter sizes from pre-fee equity and stores signed underlying units.
    equity = {point["t"]: Decimal(point["c"]) for point in result["curve"]}
    stop = result.get("drawdown_stop_at") or request.end
    positions = []
    for t, held in snapshots.items():
        if t >= stop:
            break
        if t not in equity or equity[t] <= 0:
            return result
        rows = []
        for symbol, (quantity, price) in held.items():
            quantity, price = Decimal(str(quantity)), Decimal(str(price))
            rows.append(
                {
                    "symbol": symbol,
                    "quantity": quantity,
                    "price": price,
                    "weight": quantity * price / equity[t],
                }
            )
        positions.append({"t": t, "positions": rows})
    positions.append({"t": stop, "positions": []})
    return {**result, "position_snapshots": positions}
