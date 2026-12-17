"""Exercise journal recovery for the standalone BTC/ETH paper accounts."""

import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from gate_dashboard.shadow import ShadowStore
from gate_dashboard.shadow_recovery import checkpoint_for, restore_account
from gate_dashboard.tests.test_strategy_imports import ExampleSession, example

MIDNIGHT = 1782864000
DAY = 86400

KEYS = (
    "btc_eth_option_curvature",
    "btc_eth_option_depth",
    "btc_eth_funding_differential",
)


class _Book:
    def __init__(self) -> None:
        self.equity = Decimal(1000)
        self.risk = SimpleNamespace(peak=self.equity, worst=Decimal(0), hit_at=None)
        self.qty = {}
        self.prices = {}
        self.entry = None
        self.trades = []
        self.volume = self.fees = self.funding = Decimal(0)
        self.fills = self.postings = 0


class PaperSession(ExampleSession):
    """Represent the exported v1 book layout without loading an external plugin."""

    def __init__(self, key: str, store: ShadowStore) -> None:
        self.book = _Book()
        self.day = MIDNIGHT
        self.pending = None
        super().__init__(key, store)

    def snapshot(self) -> dict:
        book = self.book

        return {
            **super().snapshot(),
            "positions": [
                {"symbol": s, "quantity": q, "mark": book.prices[s]}
                for s, q in book.qty.items()
            ],
            "equity": book.equity,
            "net": book.equity - 1000,
            "commission": book.fees,
            "funding": book.funding,
            "fills": book.fills,
            "funding_postings": book.postings,
            "peak_equity": book.risk.peak,
            "worst_drawdown_pct": book.risk.worst,
            "last_exit": book.trades[-1] if book.trades else None,
        }


class TestPairRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "runs.db"
        self.store = ShadowStore(self.path)
        self.plugin = replace(
            example(),
            variants={key: key for key in KEYS},
            create=PaperSession,
            source_id="paper/revision",
        )

    def test_reopen_preserves_the_locked_target_and_prior_book_for_funding(
        self,
    ) -> None:
        for key in KEYS:
            with self.subTest(key=key):
                run = PaperSession(key, self.store)
                self.store.record_settings(
                    run.snapshot(), {}, checkpoint_for(run, self.plugin, {})
                )
                b = run.book
                run.day += DAY
                b.prices = {"BTCUSDT": Decimal("50000.1"), "ETHUSDT": Decimal(2000)}
                b.qty = {"BTCUSDT": Decimal("-0.01"), "ETHUSDT": Decimal("0.5")}

                b.entry = (
                    MIDNIGHT + 300,
                    Decimal(1001),
                    Decimal("1.5"),
                    Decimal(0),
                    Decimal(2000),
                )

                b.equity = Decimal("1002.1234567890123456789")

                b.fees, b.funding, b.volume = (
                    Decimal("2.5"),
                    Decimal("-0.3"),
                    Decimal("3500.001"),
                )

                b.postings, b.fills = 2, 6
                b.risk.peak, b.risk.worst = Decimal("1004.50"), Decimal("0.51")

                b.trades = [
                    {
                        "reason": "Direction change",
                        "opened": MIDNIGHT - DAY + 300,
                        "closed": MIDNIGHT + 300,
                        "net": Decimal(1),
                        "fee": Decimal("1.5"),
                        "funding": Decimal(0),
                        "volume": Decimal(2000),
                    }
                ]

                run.pending = {"BTCUSDT": Decimal("0.009"), "ETHUSDT": Decimal("-0.49")}
                self.store.append(run.snapshot(), "signal", {"quantity": run.pending})

                reopened = ShadowStore(self.path)
                saved, checkpoint = reopened.recovery(key, run.id)
                self.assertIsNotNone(checkpoint)
                with reopened.restoring():
                    fresh = PaperSession(key, reopened)
                    restore_account(fresh, self.plugin, reopened, saved, checkpoint)
                self.assertEqual(fresh.day, MIDNIGHT + DAY)
                self.assertEqual(fresh.pending, run.pending)
                self.assertEqual(vars(fresh.book), vars(b))
                self.assertEqual(len(reopened.runs(key)), 1)

    def test_suspend_distinguishes_waiting_for_a_signal_from_a_locked_exit(
        self,
    ) -> None:
        for key, pending in zip(KEYS[:2], (None, {}), strict=True):
            with self.subTest(pending=pending):
                run = PaperSession(key, self.store)
                self.store.record_settings(
                    run.snapshot(), {}, checkpoint_for(run, self.plugin, {})
                )
                run.pending = pending
                self.store.suspend(run)
                reopened = ShadowStore(self.path)
                saved, checkpoint = reopened.recovery(key, run.id)
                with reopened.restoring():
                    fresh = PaperSession(key, reopened)
                    fresh.day += DAY
                    restore_account(fresh, self.plugin, reopened, saved, checkpoint)
                self.assertEqual(fresh.day, MIDNIGHT)
                self.assertEqual(fresh.pending, pending)

    def test_incomplete_target_cannot_resume_despite_a_matching_public_snapshot(
        self,
    ) -> None:
        run = PaperSession(KEYS[0], self.store)
        run.pending = {"BTCUSDT": Decimal("-0.01")}
        self.store.record_settings(
            run.snapshot(), {}, checkpoint_for(run, self.plugin, {})
        )
        saved, checkpoint = self.store.recovery(run.strategy, run.id)
        with self.store.restoring():
            fresh = PaperSession(run.strategy, self.store)
            with self.assertRaises(ValueError):
                restore_account(fresh, self.plugin, self.store, saved, checkpoint)

    def test_unrecognized_pair_plugin_has_no_implicit_recovery(self) -> None:
        run = PaperSession("btc_eth_other", self.store)
        self.assertIsNone(checkpoint_for(run, self.plugin, {}))

    def test_exit_history_must_agree_with_the_recorded_account(self) -> None:
        run = PaperSession(KEYS[1], self.store)
        self.store.record_settings(
            run.snapshot(), {}, checkpoint_for(run, self.plugin, {})
        )
        saved, checkpoint = self.store.recovery(run.strategy, run.id)
        saved["last_exit"] = {"reason": "Stop loss", "closed": MIDNIGHT - DAY + 300}
        with self.store.restoring():
            fresh = PaperSession(run.strategy, self.store)
            with self.assertRaises(ValueError):
                restore_account(fresh, self.plugin, self.store, saved, checkpoint)
