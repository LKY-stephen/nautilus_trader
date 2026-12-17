"""Restore paper accounts from private, versioned JSON state, never from a P&L chart."""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable
from contextlib import closing
from decimal import Decimal
from numbers import Integral
from typing import TYPE_CHECKING

from .pair_inputs import PAIR_STRATEGIES
from .shadow import STOPPING, Fill, ShadowStore, dumps

if TYPE_CHECKING:
    from .strategy_imports import PaperSession, StrategyPlugin


def _kind(run: PaperSession) -> str | None:
    if callable(getattr(run, "checkpoint", None)) and callable(
        getattr(run, "restore", None)
    ):
        return "plugin"
    # The standalone version 1 exports predate the checkpoint interface.
    book = getattr(run, "book", None)
    match type(run).__name__, type(book).__name__:
        case "AllocationSession", "_Account":
            return "allocation"
        case "PaperSession", "_Book" if run.strategy.startswith("bg"):
            return "basket"
        case "PaperSession", "_Book" if run.strategy in PAIR_STRATEGIES:
            return "btc_eth"
        case "PaperRun", "PaperBook":
            return "pairs"
    # Stateless sessions can be recreated without copying arbitrary object attributes.
    if hasattr(run, "__dict__") and vars(run).keys() <= {
        "id",
        "started",
        "strategy",
        "state",
        "closed",
        "store",
        "reason",
        "options",
    }:
        return "stateless"
    return None


def _encode(value):
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, Integral):
        return int(value)
    raise TypeError(f"Unsupported Shadow checkpoint value {type(value).__name__}")


def check_recovery(run: PaperSession) -> None:
    """Exercise the same serialization used for journal writes during offline validation."""
    kind = _kind(run)
    if kind == "plugin":
        if inspect.iscoroutinefunction(run.checkpoint) or inspect.iscoroutinefunction(
            run.restore
        ):
            raise TypeError("Shadow checkpoint and restore must be synchronous")
        inspect.signature(run.restore).bind({})
    if kind:
        json.dumps(_save(run, kind), default=_encode, allow_nan=False)


def _save(run: PaperSession, kind: str) -> dict:
    if kind == "plugin":
        state = run.checkpoint()
        if not isinstance(state, dict):
            raise TypeError("Shadow checkpoint must return a dictionary")
        return state
    if kind == "stateless":
        return {}
    book = run.book
    if kind == "pairs":
        return {
            "held_month": run.held_month,
            "pending_marks": sorted(run.pending_marks),
            "held": list(book.held.items()),
            "marks": book.marks,
            "last_prices": book.last_prices,
            "next_due": book.next_due,
            "pending": sorted(book.pending),
            "costs": book.costs,
            "skipped": book.skipped,
            "missed": book.missed,
            "estimated": book.estimated,
            "fills": [vars(fill) for fill in book.ledger.fills],
            "funding": list(book.ledger.funding.items()),
        }

    state = {
        "equity": book.equity,
        "fees": book.fees,
        "fills": book.fills,
    }
    if hasattr(book, "risk"):
        state.update(
            peak=book.risk.peak, worst=book.risk.worst, hit_at=book.risk.hit_at
        )
    if kind == "btc_eth":
        return {
            **state,
            "day": run.day,
            "pending": run.pending,
            "qty": book.qty,
            "prices": book.prices,
            "entry": book.entry,
            "trades": book.trades,
            "volume": book.volume,
            "funding": book.funding,
            "postings": book.postings,
        }

    state.update(held=book.held, pnl=book.pnl)
    if kind == "allocation":
        state.update(next_open=run.next_open.isoformat(), resets=book.resets)
    else:
        state.update(
            day=run.day,
            pending=run.pending,
            volume=book.volume,
            funding=book.funding,
            reserve=book.reserve,
            postings=book.postings,
            commissions=book.commissions,
            carry=book.carry,
        )
    return state


def _amounts(values: dict) -> dict:
    return {symbol: Decimal(amount) for symbol, amount in values.items()}


def _restore_btc_eth(run: PaperSession, state: dict) -> None:
    day = state["day"]
    if type(day) is not int or day <= 0 or day % 86400:
        raise ValueError("Invalid BTC/ETH settlement date")

    # A locked exit ({}) must not trigger another signal read after a restart.
    pending = state["pending"]
    target = _amounts(pending) if pending is not None else None
    qty = _amounts(state["qty"])
    prices = _amounts(state["prices"])
    symbols = {"BTCUSDT", "ETHUSDT"}
    for legs in (qty, target):
        if legs and (
            legs.keys() != symbols
            or not all(q.is_finite() and q != 0 for q in legs.values())
            or (legs["BTCUSDT"] > 0) == (legs["ETHUSDT"] > 0)
        ):
            raise ValueError("Expected two opposite BTC/ETH legs")
    if prices and (
        prices.keys() != symbols
        or not all(p.is_finite() and p > 0 for p in prices.values())
    ):
        raise ValueError("Invalid BTC/ETH settlement prices")
    if bool(qty) != (state["entry"] is not None) or (qty and not prices):
        raise ValueError("Inconsistent BTC/ETH entry state")

    book = run.book
    if state["entry"] is not None:
        opened, initial, fees, funding, volume = state["entry"]
        if type(opened) is not int or not 0 < opened < day or opened % 86400 != 300:
            raise ValueError("Invalid BTC/ETH entry time")
        book.entry = (
            opened,
            Decimal(initial),
            Decimal(fees),
            Decimal(funding),
            Decimal(volume),
        )
    for row in state["trades"]:
        for key in ("net", "fee", "funding", "volume"):
            row[key] = Decimal(row[key])
        book.trades.append(row)
    book.equity = Decimal(state["equity"])
    book.fees = Decimal(state["fees"])
    book.volume = Decimal(state["volume"])
    book.funding = Decimal(state["funding"])
    book.postings = state["postings"]
    book.prices, book.qty = prices, qty
    run.day, run.pending = day, target


def _restore(run: PaperSession, kind: str, state: dict) -> None:
    if kind == "plugin":
        run.restore(state)
        return
    if kind == "stateless":
        return
    book = run.book
    if kind == "pairs":
        run.held_month = state["held_month"]
        run.pending_marks = set(state["pending_marks"])
        book.held = {tuple(pair): side for pair, side in state["held"]}
        book.marks = _amounts(state["marks"])
        book.last_prices = _amounts(state["last_prices"])
        book.next_due = state["next_due"]
        book.pending = set(state["pending"])
        book.costs.update(_amounts(state["costs"]))
        book.skipped, book.missed, book.estimated = (
            state["skipped"],
            state["missed"],
            state["estimated"],
        )
        for row in state["fills"]:
            for key in ("quantity", "price", "rate"):
                row[key] = Decimal(row[key])
            book.ledger.fill(Fill(**row))
        book.ledger.funding = {
            tuple(key): Decimal(value) for key, value in state["funding"]
        }
        return

    if hasattr(book, "risk"):
        if state["hit_at"] is not None:
            raise ValueError("A drawdown stop cannot be resumed")
        book.risk.peak = Decimal(state["peak"])
        book.risk.worst = Decimal(state["worst"])
    book.fills = state["fills"]
    if kind == "btc_eth":
        _restore_btc_eth(run, state)
    elif kind == "allocation":
        run.next_open = type(run.next_open).fromisoformat(state["next_open"])
        book.resets = state["resets"]
        book.equity = Decimal(state["equity"])
        book.held = _amounts(state["held"])
        book.fees = _amounts(state["fees"])
        book.pnl = _amounts(state["pnl"])
    else:
        # Preserve the exported basket model's original numeric types and key order.
        run.day, run.pending = state["day"], state["pending"]
        book.held = {k: tuple(v) for k, v in state["held"].items()}
        book.equity, book.volume, book.fees = (
            state["equity"],
            state["volume"],
            state["fees"],
        )
        book.reserve, book.funding, book.postings = (
            state["reserve"],
            state["funding"],
            state["postings"],
        )
        book.commissions.update(state["commissions"])
        book.carry.update(state["carry"])
        book.pnl.update(state["pnl"])


def _identity(run: PaperSession, source: str, options: dict) -> dict:
    return {
        "schema": 1,
        "source": source,
        "strategy": run.strategy,
        "id": run.id,
        "started": run.started,
        "options": options,
    }


def checkpoint_for(
    run: PaperSession, plugin: StrategyPlugin, options: dict
) -> Callable[[dict], str] | None:
    kind = _kind(run)
    if kind is None or not plugin.source_id:
        return None
    identity = _identity(run, plugin.source_id, options.copy())

    def checkpoint(snapshot: dict) -> str:
        payload = json.dumps(
            {
                **identity,
                "kind": kind,
                "state": snapshot["state"],
                "reason": snapshot["reason"],
                "account": _save(run, kind),
            },
            default=_encode,
            allow_nan=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode()).hexdigest() + ":" + payload

    return checkpoint


def _legacy_schedule(
    run: PaperSession, kind: str, store: ShadowStore, saved: dict
) -> None:
    """Recover only explicitly selected, untouched version 1 waiting accounts."""
    if (
        saved["state"] != "interrupted"
        or saved["positions"]
        or saved["fills"]
        or saved["funding_postings"]
    ):
        raise ValueError(
            "No checkpoint for this account. Its recorded holdings cannot be resumed."
        )
    with closing(store.connect()) as db:
        actions = db.execute(
            "SELECT kind,payload FROM shadow_events WHERE run_id=? "
            "AND kind NOT IN ('created','waiting','equity','interrupted') ORDER BY seq",
            (saved["id"],),
        ).fetchall()
    if (
        not actions
        or actions[0][0] != "configuration"
        or json.loads(actions[0][1]).get("options") != saved["options"]
    ):
        raise ValueError("The journal does not confirm the original Shadow settings")
    actions = actions[1:]
    if kind == "allocation" and not actions:
        width = run.width * 1000
        run.next_open += (
            (saved["started"] + width - 1) // width - (run.started + width - 1) // width
        ) * run.step
    elif (
        kind == "basket"
        and actions
        and all(
            event == "reset" and json.loads(payload)["weights"] == {}
            for event, payload in actions
        )
    ):
        run.day = json.loads(actions[-1][1])["utc"] + run.hold * 86400
    else:
        raise ValueError("The journal lacks the strategy state needed to resume safely")


def restore_account(
    run: PaperSession,
    plugin: StrategyPlugin,
    store: ShadowStore,
    saved: dict,
    checkpoint: str | None,
) -> None:
    """Bind a newly constructed session to one verified journal, before starting any feed."""
    kind = _kind(run)
    if kind is None or saved.get("closed") or saved.get("drawdown_stop_at") is not None:
        raise ValueError("This session cannot resume")
    if checkpoint is None:
        _legacy_schedule(run, kind, store, saved)
    if kind == "pairs":
        run.signals.users.remove(run.id)
        run.signals.users.add(saved["id"])
    run.id, run.started = saved["id"], saved["started"]
    if checkpoint is not None:
        digest, _, payload = checkpoint.partition(":")
        if hashlib.sha256(payload.encode()).hexdigest() != digest:
            raise ValueError("Invalid Shadow checkpoint checksum")
        record = json.loads(payload)
        expected = _identity(run, plugin.source_id, saved["options"])
        if record["kind"] != kind or any(record[k] != v for k, v in expected.items()):
            raise ValueError(
                "The original strategy source and settings are required to resume"
            )
        run.state = record["state"]
        if hasattr(run, "reason"):
            run.reason = record["reason"]
        _restore(run, kind, record["account"])

    current = json.loads(dumps(run.snapshot()))
    if (
        run.closed
        or run.state in STOPPING
        or run.strategy != saved["strategy"]
        or run.id != saved["id"]
        or run.started != saved["started"]
        or current["id"] != saved["id"]
        or current["started"] != saved["started"]
    ):
        raise ValueError("Restored Shadow identity or status does not match")
    if kind == "btc_eth" and current.get("last_exit") != saved.get("last_exit"):
        raise ValueError("Restored BTC/ETH account disagrees with recorded exit")
    for key in (
        "positions",
        "net",
        "equity",
        "funding",
        "commission",
        "fills",
        "funding_postings",
        "weights",
        "peak_equity",
        "worst_drawdown_pct",
        "reserve",
        "strategy",
        "pair_cutoff",
        "selection",
    ):
        before, after = saved.get(key), current.get(key)
        if key == "positions" and kind == "pairs":
            # The pair ledger enumerates its symbols from a set.
            before = sorted(before, key=lambda row: row["symbol"])
            after = sorted(after, key=lambda row: row["symbol"])
        if before != after:
            raise ValueError(f"Restored Shadow account disagrees with recorded {key}")
