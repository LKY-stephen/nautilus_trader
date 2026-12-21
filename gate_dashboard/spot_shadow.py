"""Run Gate spot hedges and directional spreads on a shared public candle feed."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import ModuleType

import httpx

from .execution import DAY
from .gate import GateError, GateRest, current_ms
from .shadow import ShadowStore
from .spot_account import SpotAccount
from .spot_feed import FIVE, STEP, SpotFeed


class SpotSession:
    """Apply each synchronized four-hour close to one recoverable paper account."""

    def __init__(self, module: ModuleType, variant: str, store: ShadowStore) -> None:
        if variant != module.STRATEGY_ID.lower():
            raise ValueError("Unknown Gate spread variant")
        self.id = uuid.uuid4().hex
        self.strategy = variant
        self.started = current_ms()
        self.store = store
        self.book = SpotAccount(module)
        self.market = {}
        self.state = "starting"
        self.reason = "Loading closed Gate spot and perpetual candles"
        self.closed = False
        self.feed: SpotFeed | None = None
        self._stop = asyncio.Event()
        self._pending = None
        self._online = self.started
        self.store.append(self.snapshot(), "start", {})

    def snapshot(self) -> dict:
        """Show synchronized spot and perpetual prices alongside the marked positions."""
        return {
            "id": self.id,
            "strategy": self.strategy,
            "started": self.started,
            "state": self.state,
            "reason": self.reason,
            "spot_market": self.market,
            "close_t": self.book.last,
            "next_hedge": self.book.next_hedge,
            "next_spread": self.book.next_spread,
            **self.book.snapshot(),
        }

    def checkpoint(self) -> dict:
        """Persist the last applied close together with both books and pending targets."""
        return {"book": self.book.checkpoint(), "market": self.market}

    def restore(self, state: dict) -> None:
        """Keep the session flat until the original checkpoint has been reconciled."""
        self.book.restore(state["book"])
        self.market = state["market"]

        if self.book.last * 1000 > current_ms():
            raise ValueError("Future Gate paper checkpoint")

    async def _update(self, feed: SpotFeed, end: int) -> None:
        module = self.book.module
        history = await feed.history(module, end, self.book.last)
        day = end // DAY * DAY
        signals = None

        if day >= min(self.book.next_hedge, self.book.next_spread):
            signals = await asyncio.to_thread(history.signals, module, day)
        now = current_ms()
        if self.closed or now // (STEP * 1000) * STEP != end:
            return

        # Catch up marks and settlements after downtime without inventing past fills
        first = self.book.last + STEP if self.book.last else end
        for close in range(first, end + 1, STEP):
            frame = history.frames[close]
            trade = (
                bool(self.book.last)
                and self._online < close * 1000 <= now < (close + FIVE) * 1000
            )
            account = self.book.copy()
            try:
                event = account.advance(
                    close, frame, signals if close == end else None, trade=trade
                )
            except (ValueError, ArithmeticError) as e:
                self.state, self.closed, self.reason = "failed", True, str(e)
                self.store.append(
                    self.snapshot(), "failed", {"reason": self.reason, "close_t": close}
                )
                return
            self.book = account
            self.market = {
                f"{a}_USDT": {
                    "spot": format(bar.spot, "f"),
                    "perpetual": format(bar.close, "f"),
                    "turnover": format(bar.spot_volume, "f"),
                }
                for a, bar in frame.items()
            }
            self.state = "running"
            stamp = datetime.fromtimestamp(close, UTC)
            self.reason = (
                f"{len(frame)} Gate pairs · Last 4h close {stamp:%Y-%m-%d %H:%M} UTC"
            )
            event["reason"] = f"{self.reason} · {len(event['fills'])} fills"
            if not trade:
                event["reason"] += " · Prices and funding only"
            self.store.append(self.snapshot(), "spot_bar", event)

    async def _watch(self, feed: SpotFeed) -> None:
        self._online = current_ms()

        while not self.closed:
            end = current_ms() // (STEP * 1000) * STEP
            delay = 60

            if end > self.book.last:
                self._pending = asyncio.create_task(self._update(feed, end))
                try:
                    await self._pending
                except asyncio.CancelledError:
                    if self.closed:
                        return
                    raise
                except (GateError, ValueError, OSError) as e:
                    reason = str(e)
                    if (self.state, self.reason) != ("waiting", reason):
                        self.state, self.reason = "waiting", reason
                        self.store.append(
                            self.snapshot(), "waiting", {"reason": reason}
                        )
                finally:
                    self._pending = None

            if self.closed:
                return

            if self.book.last == end:
                delay = max(1, end + STEP + 3 - current_ms() // 1000)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def run(self) -> None:
        """Start public reads only once the dashboard starts the session."""
        if self.feed is not None:
            await self._watch(self.feed)
        elif not self.closed:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                await self._watch(SpotFeed(GateRest(client)))

    def stop(self) -> None:
        """End the run at its last verified mark without manufacturing exit prices."""
        if not self.closed:
            self.closed = True
            self._stop.set()

            if self._pending is not None:
                self._pending.cancel()
            self.state = "stopped"
            self.reason = "Paper account stopped at its last verified close"
            self.store.append(self.snapshot(), "stop", {"reason": self.reason})
