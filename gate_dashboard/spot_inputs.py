"""Read the original four-hour Gate hedge and spread inputs from the local catalogue."""

import hashlib
import inspect
from decimal import Decimal, localcontext
from functools import partial
from pathlib import Path
from types import ModuleType, SimpleNamespace

from .gate import INTERVALS

# Only the original v1 downloader is shared by these exports
_DOWNLOADER = "22785cac08dbea6fe68181de7b851c8e9a8c8954bcaba9809b0a5814a4aa865c"

# Only these unmodified exports have the historical placeholder instead of a live session
_SPREAD_EXPORTS = {
    "v102": "11d76917d20f5019af6534013c8ff2c24d49b52ea486e498ebaa13ffccec7cbf",
    "v132": "3f6eb12df13a6c98a8e1f9d4c68b1c4038a9005449d844a85aad2841b71707f5",
    "v180": "c4307a8f263af5ae8ac35b21d5ecefe40ccd5a9514ed1e6c8693d2444dbae53c",
    "v192": "e52bb85677b3fdd2285f07ffde521101a96bef8eecd610dedc497cfc63e858b8",
    "g018": "284fd7a296ee8c0035d18e5b3c241e017d8c52f3256d876bf3c634a9f16b001b",
    "g026": "651de16d0fdf3ceaaec4e605783bb404aa50160a67878ce6202b827ce96a8f36",
}

_STEP = INTERVALS["4h"]
_PAGE = 150 * 86400


def bind_spot_reader(module: ModuleType) -> bool:
    """Bind the local downloader and identify the original historical-only exports."""
    fetch = getattr(module, "fetch", None)

    if (
        not inspect.isfunction(fetch)
        or fetch.__globals__ is not vars(module)
        or not hasattr(module, "SPOT_FILES")
        or not hasattr(module.__loader__, "get_source")
    ):
        return False
    source = module.__loader__.get_source(module.__name__)
    if not source:
        return False
    source = source.replace("\r\n", "\n")
    lines = source.splitlines(keepends=True)
    lines = lines[fetch.__code__.co_firstlineno - 1 :]
    body = "".join(inspect.getblock(lines)).rstrip()
    if hashlib.sha256(body.encode()).hexdigest() == _DOWNLOADER:
        module.fetch = partial(_load_panel, module)
        key = getattr(module, "STRATEGY_ID", "")
        return (
            isinstance(key, str)
            and _SPREAD_EXPORTS.get(key.lower())
            == hashlib.sha256(source.encode()).hexdigest()
        )
    return False


def _load_panel(module: ModuleType, data_root: Path | None = None) -> SimpleNamespace:
    import numpy as np

    from shared_data.market_db import DATABASE, ROOT, connect

    root = ROOT if data_root is None else Path(data_root) / "normalized"
    if module.digest(root / DATABASE) != module.MARKET_SHA:
        raise ValueError("Expected the dated NautilusTrader snapshot")

    start, end = module.HISTORY_START, module.END
    times = np.arange(start, end, _STEP)

    data = {
        "start": start,
        "end": end,
        "names": module.NAMES,
        "times": times,
        **module.TERMS,
    }

    columns = []
    with connect(root) as db:
        if not db.execute(
            "SELECT 1 FROM duckdb_views() WHERE view_name='spot_candles_4h'"
        ).fetchone():
            raise ValueError(
                "Restore the Gate spot partition or run shared_data.gate_spot"
            )

        for asset in module.NAMES:
            symbol = f"{asset}_USDT"
            params = [symbol, start, end]
            spot = db.execute(
                """SELECT t,close,quote_volume,sha256 FROM spot_candles_4h
                WHERE venue='gate' AND symbol=? AND t>=? AND t<? ORDER BY t""",
                params,
            ).fetchall()

            if not np.array_equal([row[0] for row in spot], times):
                raise ValueError(f"Incomplete Gate spot history for {symbol}")

            for t, _, _, digest in spot:
                first = t - (t - start) % _PAGE
                if (
                    not digest
                    or module.SPOT_FILES.get(f"{asset}-{first}.json") != digest
                ):
                    raise ValueError(f"Gate spot snapshot changed for {symbol} at {t}")

            bars = db.execute(
                f"""SELECT t//{_STEP}*{_STEP} AS bar, arg_max(close,t)::DOUBLE AS c,
                   max(high)::DOUBLE AS h, min(low)::DOUBLE AS l, sum(quote_volume)::DOUBLE AS v,
                   countif(reported AND volume>0 AND NOT synthetic) AS active
                FROM candles WHERE venue='gate' AND symbol=? AND t>=? AND t<?
                GROUP BY bar HAVING count(*)=48 AND count(DISTINCT t)=48
                    AND count(quote_volume)=48 AND countif(t%300<>0 OR high IS NULL
                        OR low IS NULL OR close IS NULL OR volume IS NULL
                        OR reported IS NULL OR synthetic IS NULL)=0 ORDER BY bar""",
                params,
            ).fetchnumpy()

            if not np.array_equal(bars.pop("bar"), times):
                raise ValueError(f"Incomplete Gate perpetual history for {symbol}")

            payments = db.execute(
                """SELECT t,paid_ms,rate,mark FROM funding
                WHERE venue='gate' AND symbol=? AND t>=? AND t<? ORDER BY t""",
                params,
            ).fetchall()
            cash, rates = _funding(symbol, start, end, payments)

            # Convert only at the standalone simulator's NumPy interface
            bars.update(
                sc=np.array([row[1] for row in spot], dtype=float),
                sv=np.array([row[2] for row in spot], dtype=float),
                cash=np.array(cash, dtype=float),
                rate=np.array(rates, dtype=float),
            )
            columns.append(bars)

    for key in columns[0]:
        data[key] = np.column_stack([column[key] for column in columns])
    return module.panel(data)


def _funding(
    symbol: str, start: int, end: int, payments: list[tuple]
) -> tuple[list[Decimal], list[Decimal]]:
    cash = [Decimal(0)] * ((end - start) // _STEP)
    rates = cash.copy()
    previous = None
    with localcontext() as context:
        context.prec = 80

        for t, paid_ms, rate, mark in payments:
            if (
                (previous is not None and t <= previous)
                or t - (start if previous is None else previous) > 28800
                or paid_ms is None
                or not t * 1000 <= paid_ms < (t + 300) * 1000
                or rate is None
                or mark is None
                or mark <= 0
            ):
                raise ValueError(f"Invalid Gate funding for {symbol} at {t}")
            index = (t - start) // _STEP
            cash[index] += mark * rate
            rates[index] += rate
            previous = t

    if previous is None or end - previous > 28800:
        raise ValueError(f"Missing Gate funding for {symbol}")
    return cash, rates
