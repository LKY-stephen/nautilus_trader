"""Durable testnet identity mapping and ambiguous submission recovery."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path


class JournalConflict(ValueError):
    """A repeated or unresolved operation bars a new submission."""


@contextmanager
def exclusive_lease(path: Path, conflict: str) -> Iterator[None]:
    with closing(sqlite3.connect(path, timeout=0.2)) as lease:
        try:
            lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise JournalConflict(conflict) from exc
        yield


@contextmanager
def claim_testnet_account(
    journal: Path, user_id: str, registry: Path
) -> Iterator[None]:
    """Serialize local workers by authenticated account and preserve pending orders."""
    identity = hashlib.sha256(f"gate-testnet-usdt:{user_id}".encode()).hexdigest()
    registry.mkdir(parents=True, exist_ok=True)
    journal = journal.resolve()
    journal.parent.mkdir(parents=True, exist_ok=True)
    account_lock = registry / f"{identity}.lease.sqlite3"
    address = registry / f"{identity}.sqlite3"
    with (
        exclusive_lease(
            account_lock, "A testnet worker already owns this Gate account"
        ),
        exclusive_lease(
            journal.with_suffix(".lease.sqlite3"),
            "A testnet worker already owns this account journal",
        ),
        closing(sqlite3.connect(address)) as binding,
    ):
        with binding:
            binding.execute("""
                CREATE TABLE IF NOT EXISTS account_journal (
                    id INTEGER PRIMARY KEY CHECK (id = 1), path TEXT NOT NULL
                )
            """)
            row = binding.execute(
                "SELECT path FROM account_journal WHERE id = 1"
            ).fetchone()
            if (
                row
                and (previous := Path(row[0])) != journal
                and (not previous.is_file() or OrderJournal(previous).has_pending())
            ):
                raise JournalConflict(
                    "Use the earlier testnet account journal to reconcile pending orders"
                )
            OrderJournal(journal).bind_identity(identity)
            binding.execute(
                "INSERT OR REPLACE INTO account_journal (id, path) VALUES (1, ?)",
                (str(journal),),
            )
        yield


class OrderJournal:
    """Reserve order identity before allowing a single wire submission."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS gate_test_orders (
                    account TEXT NOT NULL, client_id TEXT NOT NULL, reference TEXT NOT NULL,
                    symbol TEXT NOT NULL, venue_id TEXT, state TEXT NOT NULL,
                    PRIMARY KEY (account, client_id), UNIQUE (account, reference), UNIQUE (account, venue_id)
                )
            """)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS gate_test_order_reports (
                    account TEXT NOT NULL, venue_id TEXT NOT NULL, at INTEGER NOT NULL,
                    terminal INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (account, venue_id)
                );
                CREATE TABLE IF NOT EXISTS gate_test_fills (
                    account TEXT NOT NULL, venue_id TEXT NOT NULL, trade_id TEXT NOT NULL,
                    payload TEXT NOT NULL, at INTEGER NOT NULL,
                    PRIMARY KEY (account, venue_id, trade_id)
                );
                CREATE TABLE IF NOT EXISTS gate_test_report_queue (
                    account TEXT NOT NULL, venue_id TEXT NOT NULL,
                    PRIMARY KEY (account, venue_id)
                );
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    def bind_identity(self, identity: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS gate_test_identity (
                    id INTEGER PRIMARY KEY CHECK (id = 1), identity TEXT NOT NULL
                )
            """)
            row = conn.execute(
                "SELECT identity FROM gate_test_identity WHERE id = 1"
            ).fetchone()
            if row and row["identity"] != identity:
                raise JournalConflict(
                    "This testnet journal belongs to a different Gate account"
                )
            if row is None:
                conn.execute(
                    "INSERT INTO gate_test_identity VALUES (1, ?)", (identity,)
                )

    def has_pending(self) -> bool:
        with closing(self._connect()) as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM gate_test_orders WHERE state='pending' LIMIT 1"
                ).fetchone()
                is not None
            )

    def outstanding_reports(self, account: str) -> dict[str, str]:
        with closing(self._connect()) as conn:
            return {
                row["venue_id"]: row["symbol"]
                for row in conn.execute(
                    """
                    SELECT o.venue_id, o.symbol
                    FROM gate_test_orders o
                    JOIN gate_test_report_queue q
                        ON q.account = o.account AND q.venue_id = o.venue_id
                    WHERE o.account = ?
                    """,
                    (account,),
                )
            }

    def legacy_report_ids(self, account: str) -> set[str]:
        with closing(self._connect()) as conn:
            return {
                row["venue_id"]
                for row in conn.execute(
                    """
                    SELECT o.venue_id FROM gate_test_orders o
                    LEFT JOIN gate_test_report_queue q
                        ON q.account = o.account AND q.venue_id = o.venue_id
                    LEFT JOIN gate_test_order_reports r
                        ON r.account = o.account AND r.venue_id = o.venue_id
                    WHERE o.account = ? AND o.state = 'confirmed'
                        AND q.venue_id IS NULL AND r.venue_id IS NULL
                    """,
                    (account,),
                )
            }

    def record_report(self, account: str, order: dict, fills: list[dict]) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute(
                "SELECT at, terminal, payload FROM gate_test_order_reports WHERE account=? AND venue_id=?",
                (account, order["id"]),
            ).fetchone()
            if prior:
                if order["at"] < prior["at"] or (prior["terminal"] and order["open"]):
                    return
                if Decimal(order["filled"]) < Decimal(
                    json.loads(prior["payload"])["filled"]
                ):
                    raise JournalConflict(
                        "Gate regressed on previously reconciled testnet fills"
                    )
            conn.execute(
                """
                INSERT INTO gate_test_order_reports VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (account, venue_id) DO UPDATE SET
                    at = excluded.at, terminal = excluded.terminal, payload = excluded.payload
                """,
                (
                    account,
                    order["id"],
                    order["at"],
                    not order["open"],
                    json.dumps(order),
                ),
            )
            for fill in fills:
                encoded = json.dumps(fill, sort_keys=True)
                key = (account, order["id"], fill["id"])
                row = conn.execute(
                    "SELECT payload FROM gate_test_fills WHERE account=? AND venue_id=? AND trade_id=?",
                    key,
                ).fetchone()
                if row and row["payload"] != encoded:
                    raise JournalConflict(
                        "Gate changed a previously reconciled testnet fill"
                    )
                if row is None:
                    conn.execute(
                        "INSERT INTO gate_test_fills VALUES (?, ?, ?, ?, ?)",
                        (*key, encoded, fill["at"]),
                    )
            if not order["open"]:
                conn.execute(
                    "DELETE FROM gate_test_report_queue WHERE account=? AND venue_id=?",
                    (account, order["id"]),
                )

    @staticmethod
    def recent_reports(path: Path) -> dict:
        result = {"orders": [], "fills": []}
        if not path.is_file():
            return result
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            for name, table, query in (
                (
                    "orders",
                    "gate_test_order_reports",
                    "SELECT payload FROM gate_test_order_reports ORDER BY at DESC, venue_id DESC LIMIT 30",
                ),
                (
                    "fills",
                    "gate_test_fills",
                    "SELECT payload FROM gate_test_fills ORDER BY at DESC, trade_id DESC LIMIT 30",
                ),
            ):
                if table in tables:
                    result[name] = [json.loads(row[0]) for row in conn.execute(query)]
        return result

    def reserve(self, account: str, client_id: str, symbol: str) -> str:
        digest = hashlib.sha256(f"{account}\n{client_id}".encode()).hexdigest()
        reference = f"t-{digest[:28]}"
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            has_pending = conn.execute(
                "SELECT 1 FROM gate_test_orders WHERE account=? AND state='pending' LIMIT 1",
                (account,),
            ).fetchone()
            exists = conn.execute(
                "SELECT 1 FROM gate_test_orders WHERE account=? AND client_id=?",
                (account, client_id),
            ).fetchone()
            if exists:
                raise JournalConflict(
                    "This order identity already exists in the testnet journal"
                )
            if has_pending:
                raise JournalConflict(
                    "An earlier testnet submission still needs reconciliation"
                )
            conn.execute(
                "INSERT INTO gate_test_orders VALUES (?,?,?,?,NULL,'pending')",
                (account, client_id, reference, symbol),
            )
        return reference

    def confirm(self, account: str, client_id: str, venue_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            updated = conn.execute(
                """
                UPDATE gate_test_orders SET venue_id=?,state='confirmed'
                WHERE account=? AND client_id=? AND (state='pending' OR venue_id=?)
            """,
                (venue_id, account, client_id, venue_id),
            )
            if updated.rowcount != 1:
                raise JournalConflict(
                    "Gate order confirmation disagrees with the journal"
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO gate_test_report_queue (account, venue_id)
                SELECT ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM gate_test_order_reports
                    WHERE account=? AND venue_id=? AND terminal=1
                )
                """,
                (account, venue_id, account, venue_id),
            )

    def reject(self, account: str, client_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE gate_test_orders SET state='rejected'
                WHERE account=? AND client_id=? AND state='pending'
            """,
                (account, client_id),
            )

    def find(
        self,
        account: str,
        *,
        client_id: str | None = None,
        reference: str | None = None,
        venue_id: str | None = None,
        symbol: str | None = None,
    ) -> dict | None:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM gate_test_orders WHERE account=? AND
                (client_id=? OR reference=? OR venue_id=?)
            """,
                (account, client_id, reference, venue_id),
            ).fetchall()
        if not rows:
            return None
        supplied = {
            "client_id": client_id,
            "reference": reference,
            "venue_id": venue_id,
            "symbol": symbol,
        }
        if len(rows) != 1 or any(
            value is not None and rows[0][key] != value
            for key, value in supplied.items()
        ):
            raise JournalConflict("Gate order identifiers disagree with the journal")
        return dict(rows[0])

    def unresolved(self, account: str) -> list[dict]:
        with closing(self._connect()) as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM gate_test_orders WHERE account=? AND state='pending' ORDER BY rowid",
                    (account,),
                )
            ]
