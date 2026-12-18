"""Public-data shadow runs, an auditable fill ledger, and Gate-priced costs."""

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from .execution import CAPITAL, STEP, ZERO, Contract
from .gate import (
    FUNDING_CLOCK_SKEW,
    GateError,
    GateRest,
    current_ms,
    number,
)
from .performance import equity_risk, partial_window, performance
from .portfolio import PortfolioSignals

if TYPE_CHECKING:
    from .strategy_imports import PaperSession

FEE_TTL_MS = 3_600_000
QUOTE_TTL_MS = 5_000
MAX_UNHEDGED_MS = 5_000
STOPPING = {"stopped", "failed", "interrupted"}


def dumps(value) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


class ShadowStore:
    """Persist each journal event and its corresponding snapshot together."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # Older comparison summaries lack metrics. Cache only their small, immutable
        # results so polling a running batch doesn't reread years of equity marks.
        self._legacy_metrics = lru_cache(maxsize=512)(self._report_metrics)
        self._settings: dict[str, tuple[str, dict[str, str]]] = {}
        self._checkpoints: dict[str, Callable[[dict], str]] = {}
        self._restoring = ContextVar("restoring", default=False)
        self._suspended: set[str] = set()
        with closing(self.connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS shadow_runs (
                    id TEXT PRIMARY KEY, started INTEGER NOT NULL, state TEXT NOT NULL, snapshot TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shadow_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, at INTEGER NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL, equity TEXT
                );
                CREATE INDEX IF NOT EXISTS shadow_run_seq ON shadow_events(run_id, seq);
                CREATE TABLE IF NOT EXISTS shadow_checkpoints (
                    run_id TEXT PRIMARY KEY, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backtest_results (
                    id TEXT PRIMARY KEY, created INTEGER NOT NULL, summary TEXT NOT NULL, result TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backtest_batches (
                    id TEXT PRIMARY KEY, created INTEGER NOT NULL, scenario TEXT NOT NULL, summary TEXT NOT NULL
                );
            """)
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(shadow_events)")
            }
            if "equity" not in columns:
                conn.execute("ALTER TABLE shadow_events ADD COLUMN equity TEXT")
            # The service restores checkpointed sessions after validating the scripts.
            previous = conn.execute(
                "SELECT id,snapshot FROM shadow_runs WHERE state NOT IN ('stopped','failed','interrupted') "
                "AND id NOT IN (SELECT run_id FROM shadow_checkpoints)"
            ).fetchall()
            for run_id, raw in previous:
                snapshot = json.loads(raw)
                snapshot.update(
                    state="interrupted",
                    reason="Service restarted. Recorded positions remain visible.",
                )
                conn.execute(
                    "UPDATE shadow_runs SET state=?,snapshot=? WHERE id=?",
                    ("interrupted", dumps(snapshot), run_id),
                )
                conn.execute(
                    "INSERT INTO shadow_events(run_id,at,kind,payload) VALUES (?,?,?,?)",
                    (
                        run_id,
                        current_ms(),
                        "interrupted",
                        dumps({"positions": snapshot.get("positions", [])}),
                    ),
                )

    def connect(self):
        return sqlite3.connect(self.path, timeout=1)

    @contextmanager
    def restoring(self) -> Iterator[None]:
        """Discard constructor events until the original account has been verified."""
        with self._restoring.set(True):
            yield

    def record_settings(
        self,
        snapshot: dict,
        options: dict[str, str],
        checkpoint: Callable[[dict], str] | None = None,
        *,
        resumed: bool = False,
    ) -> None:
        """Commit the session's settings, account and private state together."""
        run_id = snapshot["id"]
        self._settings[snapshot["strategy"]] = run_id, options.copy()
        if checkpoint:
            self._checkpoints[run_id] = checkpoint
        try:
            self.append(
                snapshot,
                "resumed" if resumed else "configuration",
                {"options": options},
            )
        except Exception:
            self._checkpoints.pop(run_id, None)
            self._settings.pop(snapshot["strategy"], None)
            raise

    def suspend(self, run: "PaperSession") -> None:
        """Keep shutdown cleanup from recording a redemption or an operator stop."""
        try:
            snapshot = run.snapshot()
            if run.id in self._checkpoints:
                self.append(snapshot, "suspended", {"reason": "Dashboard shutdown"})
            else:
                self.interrupt(snapshot, "Strategy has no Shadow checkpoint support.")
        finally:
            self._suspended.add(run.id)
            self._checkpoints.pop(run.id, None)

    def interrupt(self, snapshot: dict, reason: str) -> None:
        self.append(
            {**snapshot, "state": "interrupted", "reason": reason},
            "interrupted",
            {"reason": reason},
        )

    def pending(self) -> list[dict]:
        """Find active sessions independently of the UI's history limit."""
        with closing(self.connect()) as conn:
            return [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT snapshot FROM shadow_runs JOIN shadow_checkpoints ON id=run_id "
                    "WHERE state NOT IN ('stopped','failed','interrupted') ORDER BY started DESC"
                )
            ]

    def recovery(self, strategy: str, run_id: str) -> tuple[dict, str | None]:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT snapshot, data FROM shadow_runs LEFT JOIN shadow_checkpoints ON id=run_id "
                "WHERE json_extract(snapshot,'$.strategy')=? ORDER BY started DESC, shadow_runs.rowid DESC LIMIT 1",
                (strategy,),
            ).fetchone()
        if not row or (snapshot := json.loads(row[0]))["id"] != run_id:
            raise ValueError("Only the latest Shadow run for this strategy can resume")
        return snapshot, row[1]

    def configured_snapshot(self, snapshot: dict) -> dict:
        settings = self._settings.get(snapshot.get("strategy"))
        if settings and settings[0] == snapshot["id"]:
            return {**snapshot, "options": settings[1]}
        return snapshot

    def append(self, snapshot: dict, kind: str, payload: dict) -> None:
        run_id = snapshot["id"]
        if self._restoring.get() or run_id in self._suspended:
            return
        snapshot = self.configured_snapshot(snapshot)
        terminal = snapshot["state"] in {"failed", "stopped"}
        checkpoint = self._checkpoints.get(run_id)
        data = checkpoint(snapshot) if checkpoint and not terminal else None
        with closing(self.connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO shadow_runs VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET state=excluded.state,snapshot=excluded.snapshot
            """,
                (
                    snapshot["id"],
                    snapshot["started"],
                    snapshot["state"],
                    dumps(snapshot),
                ),
            )
            conn.execute(
                "INSERT INTO shadow_events(run_id,at,kind,payload,equity) VALUES (?,?,?,?,?)",
                (
                    snapshot["id"],
                    current_ms(),
                    kind,
                    dumps(payload),
                    str(snapshot["equity"])
                    if snapshot.get("equity") is not None
                    else None,
                ),
            )
            if terminal:
                conn.execute("DELETE FROM shadow_checkpoints WHERE run_id=?", (run_id,))
            elif data is not None:
                conn.execute(
                    "INSERT INTO shadow_checkpoints VALUES (?,?) "
                    "ON CONFLICT(run_id) DO UPDATE SET data=excluded.data",
                    (run_id, data),
                )
        if terminal:
            self._checkpoints.pop(run_id, None)

    def runs(self, strategy: str | None = None) -> list[dict]:
        with closing(self.connect()) as conn:
            return [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT snapshot FROM shadow_runs "
                    "WHERE ? IS NULL OR json_extract(snapshot,'$.strategy')=? "
                    "ORDER BY started DESC, rowid DESC LIMIT 30",
                    (strategy, strategy),
                )
            ]

    def events(self, run_id: str, after: int = 0) -> list[dict]:
        with closing(self.connect()) as conn:
            rows = conn.execute(
                "SELECT seq,at,kind,payload,equity FROM shadow_events "
                "WHERE run_id=? AND seq>? ORDER BY seq LIMIT 500",
                (run_id, after),
            )
            return [
                {
                    "seq": seq,
                    "at": at,
                    "kind": kind,
                    "payload": json.loads(value),
                    "equity": equity,
                }
                for seq, at, kind, value, equity in rows
            ]

    def record_backtest(self, result: dict) -> dict:
        result = {**result, "id": uuid.uuid4().hex}
        with closing(self.connect()) as conn, conn:
            self._insert_report(conn, result)
        return result

    @staticmethod
    def _insert_report(conn: sqlite3.Connection, result: dict) -> None:
        created = current_ms()
        summary = {
            field: result.get(field)
            for field in (
                "id",
                "strategy",
                "symbol",
                "scenario",
                "start",
                "end",
                "net",
                "options",
            )
        }
        summary["created"] = created
        conn.execute(
            "INSERT INTO backtest_results VALUES (?,?,?,?)",
            (result["id"], created, dumps(summary), dumps(result)),
        )

    def backtests(
        self, strategy: str | None = None, scenario: str | None = None
    ) -> list[dict]:
        with closing(self.connect()) as conn:
            return [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT summary FROM backtest_results "
                    "WHERE (? IS NULL OR json_extract(summary,'$.strategy')=?) "
                    "AND (? IS NULL OR json_extract(summary,'$.scenario')=?) "
                    "ORDER BY created DESC LIMIT 30",
                    (strategy, strategy, scenario, scenario),
                )
            ]

    def backtest(self, run_id: str) -> dict | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT result FROM backtest_results WHERE id=?", (run_id,)
            ).fetchone()
        if not row:
            return None
        report = json.loads(row[0])
        if not report.get("curve") or not {"start", "end", "trades"} <= report.keys():
            return report

        # Repair old reports in the response only, preserving recorded values.
        stats = report.get("performance")
        if stats and report.get("coverage"):
            stats.setdefault("partial_window", partial_window(report))
        if not stats and {"net", "wins"} <= report.keys():
            report["performance"] = json.loads(dumps(performance(report)))
        elif stats and any(
            stats.get(key) is None
            for key in ("sharpe", "annual_vol", "worst_day", "best_day", "worst_hour")
        ):
            for key, value in equity_risk(report).items():
                if stats.get(key) is None:
                    stats[key] = str(value) if value is not None else None
        return report

    def _report_metrics(self, run_id: str) -> dict:
        report = self.backtest(run_id)
        return report.get("performance", {}) if report else {}

    def record_batch(self, batch: dict, report: dict | None = None) -> None:
        """Commit the report and the comparison item pointing to it together."""
        with closing(self.connect()) as conn, conn:
            if report is not None:
                self._insert_report(conn, report)
            conn.execute(
                "INSERT INTO backtest_batches VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET summary=excluded.summary",
                (batch["id"], batch["created"], batch["scenario"], dumps(batch)),
            )

    def batches(self, scenario: str) -> list[dict]:
        with closing(self.connect()) as conn:
            batches = [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT summary FROM backtest_batches WHERE scenario=? "
                    "ORDER BY created DESC, rowid DESC LIMIT 30",
                    (scenario,),
                )
            ]
        for batch in batches:
            for item in batch["items"]:
                if item["state"] != "completed":
                    continue
                if "performance" not in item:
                    metrics = self._legacy_metrics(item["id"])
                    if metrics:
                        item["performance"] = metrics.copy()
                elif "partial_window" not in item["performance"]:
                    window = self._legacy_metrics(item["id"]).get("partial_window")
                    if window:
                        item["performance"]["partial_window"] = window
        return batches


@dataclass(frozen=True)
class FeeSnapshot:
    maker: Decimal
    taker: Decimal
    observed: int


@dataclass(frozen=True)
class Fill:
    symbol: str
    at: int
    quantity: Decimal
    price: Decimal
    rate: Decimal
    fee_at: int
    side: str
    group: str

    def wire(self) -> dict:
        return {**vars(self), "fee": abs(self.quantity) * self.price * self.rate}


class Ledger:
    """Track fills and venue settlement evidence separately."""

    def __init__(self) -> None:
        self.fills: list[Fill] = []
        self.funding: dict[tuple[str, int], Decimal] = {}
        self.quantity: dict[str, Decimal] = {}

    def fill(self, fill: Fill) -> None:
        self.fills.append(fill)
        self.quantity[fill.symbol] = (
            self.quantity.get(fill.symbol, ZERO) + fill.quantity
        )

    def settle(
        self, symbol: str, timestamp: int, rate: Decimal, mark: Decimal
    ) -> Decimal | None:
        key = symbol, timestamp
        if key in self.funding:
            return None
        cash = -self.quantity_at(symbol, timestamp) * mark * rate
        self.funding[key] = cash
        return cash

    def quantity_at(self, symbol: str, timestamp: int) -> Decimal:
        return sum(
            (
                fill.quantity
                for fill in self.fills
                if fill.symbol == symbol and fill.at < timestamp * 1000
            ),
            ZERO,
        )

    def totals(self, marks: dict[str, Decimal]) -> dict:
        legs = {}
        for symbol in self.quantity.keys() | {symbol for symbol, _ in self.funding}:
            quantity = self.quantity.get(symbol, ZERO)
            mark = marks.get(symbol)
            fills = [fill for fill in self.fills if fill.symbol == symbol]
            fee = sum((fill.wire()["fee"] for fill in fills), ZERO)
            funding = sum(
                (
                    value
                    for (instrument, _), value in self.funding.items()
                    if instrument == symbol
                ),
                ZERO,
            )
            gross = -sum((fill.quantity * fill.price for fill in fills), ZERO)
            if mark is not None:
                gross += quantity * mark
            priced = mark is not None or not quantity
            legs[symbol] = {
                "quantity": quantity,
                "mark": mark,
                "gross": gross if priced else None,
                "commission": fee,
                "funding": funding,
                "net": gross - fee + funding if priced else None,
            }
        complete = all(row["net"] is not None for row in legs.values())
        net = sum((row["net"] for row in legs.values()), ZERO) if complete else None
        return {
            "legs": legs,
            "net": net,
            "equity": CAPITAL + net if net is not None else None,
            "commission": sum((row["commission"] for row in legs.values()), ZERO),
            "funding": sum((row["funding"] for row in legs.values()), ZERO),
        }


@dataclass
class Resting:
    symbol: str
    remaining: Decimal
    price: Decimal
    since: int
    expires: int
    group: str
    hedge: str
    hedge_per_base: Decimal


class ShadowRun:
    """Replay recorded decisions on historical quote and trade tapes."""

    def __init__(
        self,
        strategy: str,
        book: dict,
        store: ShadowStore,
        *,
        clock=None,
    ) -> None:
        self.id = uuid.uuid4().hex
        self.clock = clock or current_ms
        self.started = self.clock()
        self.strategy = strategy
        self.book = book
        self.store = store
        self.signals = PortfolioSignals(strategy)
        self.ledger = Ledger()
        self.state = "starting"
        self.reason = "Waiting for recorded instrument metadata"
        self.specs: dict[str, Contract] = {}
        self.fees: dict[str, FeeSnapshot] = {}
        self.funding_next: dict[str, int] = {}
        self.funding_interval: dict[str, int] = {}
        self.funding_through: dict[str, int] = {}
        self.funding_unpriced: dict[str, int] = {}
        self.resting: Resting | None = None
        self.unhedged_since = 0
        self.hedge_remaining: tuple[str, Decimal] | None = None
        self.flatten_unhedged = False
        self.closed = False
        self.last_trade_id = {}
        self.quote_consumption = {}
        self.commit("created", {})

    def snapshot(self) -> dict:
        now = self.clock()
        marks = {}
        for symbol in self.signals.symbols:
            row = self.book.get(symbol, {})
            if (
                now - row.get("ticker_at", 0) <= 15_000
                and (mark := number(row.get("mark"))) is not None
            ):
                marks[symbol] = mark
        account = self.ledger.totals(marks)
        funding_due = self.pending_funding(now)
        for symbol in funding_due:
            account["legs"][symbol].update(funding=None, net=None)
        positions = [
            {"symbol": symbol, **row} for symbol, row in account["legs"].items()
        ]
        return {
            "id": self.id,
            "started": self.started,
            "strategy": self.strategy,
            "state": self.state,
            "reason": self.reason,
            "symbols": self.signals.symbols,
            "positions": positions,
            "fills": len(self.ledger.fills),
            "funding_postings": len(self.ledger.funding),
            "net": None if funding_due else account["net"],
            "equity": None if funding_due else account["equity"],
            "commission": account["commission"],
            "funding": None if funding_due else account["funding"],
            "pending_hedge": self.hedge_remaining,
            "funding_due": funding_due,
            "fees": {
                symbol: {
                    **vars(snapshot),
                    "stale": now - snapshot.observed > FEE_TTL_MS,
                }
                for symbol, snapshot in self.fees.items()
            },
            "resting": vars(self.resting) if self.resting else None,
            "capture": None,
        }

    def commit(self, kind: str, payload: dict) -> None:
        self.store.append(self.snapshot(), kind, payload)

    def change(self, state: str, reason: str) -> None:
        if (state, reason) != (self.state, self.reason):
            self.state, self.reason = state, reason
            self.commit("state", {"state": state, "reason": reason})

    async def refresh_funding_schedule(self, gate: GateRest) -> None:
        async def refresh(symbol: str) -> None:
            try:
                spec = await gate.contract(symbol)
                next_apply = int(spec["funding_next_apply"])
                interval = int(spec["funding_interval"])
            except (GateError, KeyError, TypeError, ValueError):
                return
            now = self.clock() // 1000
            if next_apply <= now or interval <= 0:
                return
            self.funding_interval[symbol] = interval
            previous = self.funding_next[symbol]
            # Keep a boundary that is already due until settled evidence arrives.
            if now < previous and previous != next_apply:
                self.funding_next[symbol] = next_apply
                payload = {"symbol": symbol, "next": next_apply, "interval": interval}
                self.commit("funding_schedule", payload)

        await asyncio.gather(*(refresh(symbol) for symbol in self.funding_next))

    async def sync_funding(self, gate: GateRest) -> None:
        now = self.clock() // 1000
        await asyncio.gather(
            *(
                self.sync_symbol_funding(gate, symbol, now)
                for symbol in self.funding_next
            )
        )

    async def sync_symbol_funding(self, gate: GateRest, symbol: str, now: int) -> None:
        origin = min(self.started // 1000 // STEP * STEP, self.funding_next[symbol])
        after = self.funding_through.get(symbol, origin - 1)
        if after >= now:
            return
        try:
            rows = await gate.funding(symbol, after + 1, now + 1)
        except GateError:
            return
        for row in sorted(rows, key=lambda item: int(item["t"])):
            actual = int(row["t"])
            due = actual // STEP * STEP
            if due <= self.funding_through.get(symbol, after) or actual > now:
                continue
            if actual - due > FUNDING_CLOCK_SKEW:
                continue
            forecast = self.funding_next[symbol]
            unresolved = self.funding_unpriced.get(symbol)
            if (unresolved is not None and unresolved < due) or (
                forecast < due and self.ledger.quantity_at(symbol, forecast)
            ):
                return
            rate = number(row.get("r"))
            self.funding_unpriced[symbol] = due
            try:
                marks = await gate.historical_candles(
                    symbol, "15m", due - STEP, due, mark=True
                )
            except GateError:
                return
            mark_row = next((row for row in marks if int(row["t"]) + STEP == due), None)
            mark = number(mark_row.get("c")) if mark_row else None
            if rate is None or mark is None or mark <= 0:
                return
            self.funding_unpriced.pop(symbol, None)
            self.funding_through[symbol] = due
            if self.funding_next[symbol] <= due:
                self.funding_next[symbol] = due + self.funding_interval[symbol]
            cash = self.ledger.settle(symbol, due, rate, mark)
            if cash is not None:
                settlement = {
                    "symbol": symbol,
                    "due": due,
                    "settled": actual,
                    "rate": rate,
                    "mark": mark,
                }
                self.commit("funding", {**settlement, "cash": cash})

    def pending_funding(self, now: int) -> list[str]:
        return [
            symbol
            for symbol, forecast in self.funding_next.items()
            if any(
                t is not None and t * 1000 <= now and self.ledger.quantity_at(symbol, t)
                for t in (forecast, self.funding_unpriced.get(symbol))
            )
        ]

    def coverage(self, now: int) -> str | None:
        for symbol in self.signals.symbols:
            fee = self.fees.get(symbol)
            if fee is None or now - fee.observed > FEE_TTL_MS:
                return f"Missing fresh account fee rate for {symbol}"
        pending = self.pending_funding(now)
        if pending:
            return f"Awaiting settled funding for {', '.join(pending)}"
        account = self.snapshot()
        if account["equity"] is None or account["equity"] < CAPITAL - Decimal(500):
            return "Adjusted equity unavailable or below the 500 USDT drawdown limit"
        return None

    def quote(
        self, symbol: str, side: Decimal, at: int
    ) -> tuple[Decimal, Decimal] | None:
        row = self.book.get(symbol, {})
        if (
            not 0 <= at - row.get("quote_at", 0) <= QUOTE_TTL_MS
            or row.get("quote_source") != "WebSocket"
        ):
            return None
        key = "ask" if side > 0 else "bid"
        price = number(row.get(key))
        size = number(row.get(f"{key}_size"))
        if not price or not size or min(price, size) <= 0:
            return None
        used_at, used = self.quote_consumption.get((symbol, key), (0, ZERO))
        available = size * self.specs[symbol].multiplier - (
            used if used_at == row["quote_at"] else ZERO
        )
        return (price, available) if available > 0 else None

    def fill(
        self,
        symbol: str,
        qty: Decimal,
        price: Decimal,
        at: int,
        group: str,
        *,
        maker: bool = False,
    ) -> None:
        fee = self.fees[symbol]
        side = "maker" if maker else "taker"
        fill = Fill(
            symbol,
            at,
            qty,
            price,
            fee.maker if maker else fee.taker,
            fee.observed,
            side,
            group,
        )
        self.ledger.fill(fill)
        self.commit("fill", fill.wire())

    def take(self, symbol: str, quantity: Decimal, group: str, now: int) -> Decimal:
        quote = self.quote(symbol, quantity, now)
        fee = self.fees.get(symbol)
        if quote is None or fee is None or now - fee.observed > FEE_TTL_MS:
            return quantity
        price, depth = quote
        qty = self.specs[symbol].size(
            min(depth, abs(quantity)).copy_sign(quantity) * price, price, symbol=symbol
        )
        if qty:
            level = (symbol, "ask" if quantity > 0 else "bid")
            observed = self.book[symbol]["quote_at"]
            last_seen, used = self.quote_consumption.get(level, (0, ZERO))
            self.quote_consumption[level] = (
                observed,
                (used if last_seen == observed else ZERO) + abs(qty),
            )
            self.fill(symbol, qty, price, now, group)
        return quantity - qty

    def manage_unhedged(self, now: int) -> None:
        if not self.hedge_remaining or self.closed:
            return
        symbol, quantity = self.hedge_remaining
        if not self.flatten_unhedged and now - self.unhedged_since < MAX_UNHEDGED_MS:
            remaining = self.take(symbol, quantity, "hedge-recovery", now)
            self.hedge_remaining = (symbol, remaining) if remaining else None
            return
        reason = (
            "Rebalance incomplete"
            if self.flatten_unhedged
            else "Hedge deadline elapsed"
        )
        self.cancel_resting(reason)
        for instrument, filled in list(self.ledger.quantity.items()):
            if filled:
                self.take(instrument, -filled, "exposure-reduction", now)
        if any(self.ledger.quantity.values()):
            if self.flatten_unhedged:
                self.hedge_remaining = next(
                    (instrument, -filled)
                    for instrument, filled in self.ledger.quantity.items()
                    if filled
                )
            self.change("degraded", f"{reason} · unconfirmed simulated exposure")
        else:
            self.hedge_remaining = None
            self.flatten_unhedged = False
            self.change("degraded", "Hedge failed · simulated positions reduced")

    def cancel_resting(self, reason: str) -> None:
        if self.resting:
            group = self.resting.group
            self.resting = None
            self.commit("cancel", {"group": group, "reason": reason})

    def on_trade(self, row: dict) -> None:
        order = self.resting
        if (
            not order
            or self.closed
            or row.get("contract") != order.symbol
            or self.hedge_remaining
        ):
            return
        try:
            trade_id = int(row["id"])
            trade_at = int(row["create_time_ms"])
        except (KeyError, ValueError, TypeError):
            return
        if trade_id <= self.last_trade_id.get(order.symbol, 0):
            return
        self.last_trade_id[order.symbol] = trade_id
        price, size = number(row.get("price")), number(row.get("size"))
        now = self.clock()
        if (
            not order.since <= trade_at <= now <= order.expires
            or now - trade_at > QUOTE_TTL_MS
            or price is None
            or not size
            or self.coverage(now)
        ):
            return
        if order.remaining > 0 and not (price < order.price and size < 0):
            return
        if order.remaining < 0 and not (price > order.price and size > 0):
            return
        spec = self.specs[order.symbol]
        observed = min(abs(size) * spec.multiplier, abs(order.remaining)).copy_sign(
            order.remaining
        )
        first = spec.size(observed * order.price, order.price, symbol=order.symbol)
        hedge_quote = self.quote(order.hedge, -first, now) if first else None
        if not first or hedge_quote is None:
            return
        hedge_price, _ = hedge_quote
        hedged = self.specs[order.hedge].size(
            abs(first) * order.hedge_per_base * hedge_price,
            hedge_price,
            symbol=order.hedge,
        )
        if not hedged:
            return
        if not any(self.ledger.quantity.values()):
            self.signals.acknowledge_entry(trade_at // 1000)
        order.remaining -= first
        self.fill(order.symbol, first, order.price, now, order.group, maker=True)
        remaining = self.take(order.hedge, hedged.copy_sign(-first), order.group, now)
        if remaining:
            self.hedge_remaining = (order.hedge, remaining)
            self.unhedged_since = now
            self.cancel_resting("Hedge incomplete")
            self.change("degraded", "Hedge incomplete · new entries paused")
        elif not order.remaining:
            self.resting = None
            self.commit("filled_order", {"group": order.group})

    def reduce_positions(
        self, reductions: dict[str, Decimal], group: str, now: int, *, flatten: bool
    ) -> bool:
        for symbol, quantity in reductions.items():
            remainder = self.take(symbol, quantity, group, now)
            if remainder:
                self.hedge_remaining = (symbol, remainder)
                self.unhedged_since = now
                self.flatten_unhedged = flatten
                self.change("degraded", "Incomplete reduction · new entries paused")
                return False
        return True

    def execute(
        self, signal, now: int, *, group: str | None = None, preflight: bool = True
    ) -> None:
        group = group or uuid.uuid4().hex[:12]
        details = {
            "group": group,
            "reason": signal.reason,
            "targets": signal.notionals,
        }
        self.commit("signal", details)
        self.cancel_resting("Strategy changed target")
        reductions = {}
        for symbol, quantity in list(self.ledger.quantity.items()):
            notional = signal.notionals.get(symbol, ZERO)
            if not quantity:
                continue
            quote = self.quote(symbol, -quantity, now)
            if (
                notional
                and notional * quantity > 0
                and quote
                and abs(quantity * quote[0] - notional)
                <= abs(notional) * Decimal("0.10")
            ):
                continue
            if (
                preflight
                and signal.notionals
                and (not quote or abs(quantity) > quote[1])
            ):
                self.commit(
                    "skip",
                    {
                        "group": group,
                        "reason": f"Insufficient depth to reduce {symbol}",
                    },
                )
                return
            reductions[symbol] = -quantity
        if not preflight and not self.reduce_positions(
            reductions, group, now, flatten=False
        ):
            return
        desired = {
            symbol: notional
            for symbol, notional in signal.notionals.items()
            if symbol in reductions or not self.ledger.quantity.get(symbol)
        }
        opportunities = {}
        for symbol, notional in desired.items():
            quote = self.quote(symbol, notional, now)
            if not quote:
                self.commit(
                    "skip",
                    {"group": group, "reason": f"Missing fresh depth for {symbol}"},
                )
                return
            price, depth = quote
            quantity = self.specs[symbol].size(notional, price, symbol=symbol)
            reduction = reductions.get(symbol, ZERO)
            reserved = (
                abs(reduction) if preflight and reduction * quantity > 0 else ZERO
            )
            if (
                not quantity
                or abs(quantity) + reserved > depth
                or abs(abs(quantity) * price - abs(notional))
                > abs(notional) * Decimal("0.10")
            ):
                self.commit(
                    "skip",
                    {
                        "group": group,
                        "reason": f"Minimum size, depth, or rounding constraint for {symbol}",
                    },
                )
                return
            opportunities[symbol] = quantity
        if preflight and not self.reduce_positions(
            reductions, group, now, flatten=True
        ):
            return
        if self.strategy == "pairs" and len(opportunities) == 2:
            first, hedge = self.signals.symbols
            qty = opportunities[first]
            passive = self.quote(first, -qty, now)
            if passive:
                self.resting = Resting(
                    first,
                    qty,
                    passive[0],
                    now,
                    now + 60_000,
                    group,
                    hedge,
                    abs(opportunities[hedge] / qty),
                )
                self.commit("resting", vars(self.resting))
            return
        for symbol, quantity in opportunities.items():
            remainder = self.take(symbol, quantity, group, now)
            if remainder:
                self.hedge_remaining = (symbol, remainder)
                self.unhedged_since = now
                self.flatten_unhedged = preflight
                self.change("degraded", "Rebalance incomplete · new entries paused")
                return

    def stop(self) -> None:
        self.closed = True
        self.cancel_resting("Operator stopped the run")
        self.change("stopped", "Simulated positions recorded at stop")
