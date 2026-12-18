"""Public strategy inputs for the desk's Rust Nautilus target executor."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Protocol

from .gate import FUNDING_CLOCK_SKEW, INTERVALS, GateError, number
from .native import embedded, manager
from .products import GateProduct, GateTerms, positive

if TYPE_CHECKING:
    from .strategy_imports import BacktestRequest

ZERO = Decimal(0)
CAPITAL = Decimal(manager().CAPITAL)
LEG_CAP = Decimal(manager().LEG_CAP)
SLIPPAGE = Decimal("0.0002")
STRESS_SLIPPAGE = Decimal("0.0015")
HOUR = INTERVALS["1h"]
DAY = 24 * HOUR
STEP = INTERVALS["15m"]
NS = 1_000_000_000


@dataclass(frozen=True, slots=True)
class MarketBar:
    open: Decimal
    close: Decimal
    high: Decimal | None = None
    low: Decimal | None = None
    volume: Decimal | None = None


@dataclass(frozen=True)
class Contract:
    """Gate linear perpetual terms, with quantities in contracts."""

    multiplier: Decimal
    minimum: Decimal
    maximum: Decimal
    taker: Decimal
    tick: Decimal | None = None
    fractional: bool = False

    @classmethod
    def parse(cls, payload: dict) -> "Contract":
        # Pre-catalog tape fixtures can lack a tick. Never infer one for a catalog.
        legacy = payload.get("order_price_round") is None
        spec = {**payload, "order_price_round": "1"} if legacy else payload
        try:
            terms = GateTerms.from_spec(GateProduct.FUTURES, spec)
            taker = positive(spec, "taker_fee_rate", allow_zero=True)
        except ValueError as exc:
            raise GateError(str(exc)) from exc
        return cls(
            terms.multiplier,
            terms.minimum,
            terms.maximum,
            taker,
            None if legacy else terms.tick,
            spec.get("enable_decimal") is True,
        )

    @classmethod
    def historical(cls, payload: dict) -> "Contract":
        """Use whole contracts when the archived decimal minimum was truncated to zero."""
        if (
            payload.get("enable_decimal") is True
            and number(payload.get("order_size_min")) == 0
        ):
            payload = {**payload, "order_size_min": "1", "enable_decimal": False}
        return cls.parse(payload)

    def to_spec(self) -> dict:
        return {
            "quanto_multiplier": self.multiplier,
            "order_size_min": self.minimum,
            "order_size_max": self.maximum,
            "taker_fee_rate": self.taker,
            "order_price_round": self.tick,
            "enable_decimal": self.fractional,
        }

    def size(
        self, notional: Decimal, price: Decimal, *, symbol: str = "BTC_USDT"
    ) -> Decimal:
        """Return signed underlying units using the same Rust sizing as a target order."""
        units = manager().underlying_size(
            _instrument(self, symbol), format(notional, "f"), format(price, "f")
        )
        return Decimal(units)


@lru_cache(maxsize=512)
def _instrument(contract: Contract, symbol: str):
    from .instruments import make_instrument

    spec = {"name": symbol, **contract.to_spec()}
    if contract.tick is None:
        spec["order_price_round"] = "0.00000001"
    instrument = make_instrument(spec, observed_ns=0)
    if embedded():
        return instrument
    return manager().import_perpetual(
        json.dumps(instrument.to_dict()), str(instrument.base_currency)
    )


@dataclass(frozen=True)
class Signal:
    """Signed USDT targets. An empty mapping closes all positions."""

    notionals: dict[str, Decimal]
    reason: str
    score: float | None = None


@dataclass(frozen=True)
class Weights:
    """Signed fractions of pre-trade equity, sized at the next eligible open."""

    weights: dict[str, Decimal]
    reason: str
    score: float | None = None


class Decisions(Protocol):
    def close(
        self,
        timestamp: int,
        frame: dict[str, MarketBar],
        *,
        active: bool,
        enabled: bool,
    ) -> Signal | Weights | None: ...


MarketData = dict[
    str, tuple[Contract, dict[int, MarketBar], dict[int, tuple[Decimal, Decimal]]]
]


@dataclass(frozen=True)
class TargetStudy:
    """One market data set and a fresh decision object per independent replay."""

    data: MarketData
    make_decisions: Callable[[], Decisions]
    step: int = STEP
    warmup: int = 3 * DAY
    stop_fraction: Decimal | None = None
    capital: Decimal = CAPITAL

    def __post_init__(self):
        _check_interval(self.step, self.warmup)
        if not self.data or not callable(self.make_decisions):
            raise ValueError("Expected market data and a decision factory")
        if (
            not isinstance(self.capital, Decimal)
            or not self.capital.is_finite()
            or self.capital <= 0
        ):
            raise ValueError("Expected a positive Decimal starting balance")
        if self.stop_fraction is not None and (
            not isinstance(self.stop_fraction, Decimal)
            or not self.stop_fraction.is_finite()
            or not 0 < self.stop_fraction <= 1
        ):
            raise ValueError("Expected a Decimal stop fraction in (0, 1]")


def _check_interval(step: int, warmup: int) -> None:
    if (
        type(step) is not int
        or step <= 0
        or (step != 30 and step % 60)
        or type(warmup) is not int
        or warmup < 0
        or warmup % step
    ):
        raise ValueError(
            "Expected 30-second or whole-minute candles and aligned warm-up"
        )


def first_open(start: int, step: int) -> int:
    return start + (-start % step)


def market_data(
    request: "BacktestRequest",
    symbols: tuple[str, ...],
    step: int = STEP,
    *,
    warmup: int = 3 * DAY,
) -> MarketData:
    """Load a common, continuous window of prices and scheduled settlements."""
    from .history import MarketHistory, MissingHistory, WindowChange
    from .scenarios import SettlementTimeError

    history = request.history
    if history is None:
        raise ValueError("Missing market history")
    interval = next((k for k, seconds in INTERVALS.items() if seconds == step), None)
    if interval is None or step > HOUR:
        raise ValueError("Use 5m, 15m or 1h bars with scheduled funding")
    _check_interval(step, warmup)
    if isinstance(history, MarketHistory):
        history.check_launch(symbols, request.start, step, warmup)
    first = first_open(request.start, step)
    warmup_start = first - warmup
    data = {}
    try:
        for symbol in symbols:
            contract = Contract.historical(history.contract(symbol))
            bars = history.bars(symbol, interval, start=warmup_start)
            data[symbol] = contract, bars, history.settlements(symbol, start=first)
    except (MissingHistory, SettlementTimeError) as exc:
        t = exc.t if isinstance(exc, MissingHistory) else exc.boundary
        if t is None or t // step * step <= first:
            raise
        # Drop the entire incomplete bucket. A fresh study also realigns plans,
        # terminal exits and both cost scenarios with the new exclusive end.
        raise WindowChange(request.start, t // step * step, str(exc)) from exc
    return data


def _targets(values: dict[str, Decimal]) -> dict[str, str]:
    if any(not isinstance(v, Decimal) or not v.is_finite() for v in values.values()):
        raise ValueError("Targets must be finite Decimals")
    return {s: format(v, "f") for s, v in values.items() if v}


def add_funding_details(result: dict, data: MarketData, start: int, end: int) -> None:
    """Pair native cash postings with the exact settlement observations used in replay."""
    paid = received = ZERO
    count = 0
    for trade in result["trades"]:
        symbol = trade["symbol"]
        funding = data[symbol][2]
        total = ZERO
        for posting in trade["funding_postings"]:
            t = posting["t"]
            if not start <= t < end or t not in funding:
                raise GateError(f"Missing funding observation for {symbol} at {t}")
            rate, mark = funding[t]
            posting.update(rate=format(rate, "f"), mark=format(mark, "f"))
            amount = Decimal(posting["amount"])
            total += amount
            count += 1
            if amount < 0:
                paid -= amount
            else:
                received += amount

        if total != Decimal(trade["funding"]):
            raise GateError(f"Funding postings do not reconcile for {symbol}")

    result.update(
        funding_observations=sum(
            1 for _, _, rates in data.values() for t in rates if start <= t < end
        ),
        funding_postings=count,
        funding_paid=str(paid),
        funding_received=str(received),
    )


def replay_targets(
    study: TargetStudy, start: int, end: int, slippage: Decimal = SLIPPAGE
) -> dict:
    """Run decisions on completed frames and return native fills and full equity marks."""
    first = first_open(start, study.step)
    if not isinstance(slippage, Decimal) or not slippage.is_finite():
        raise ValueError("Expected a finite Decimal for slippage")
    signals = study.make_decisions()
    acknowledge = getattr(signals, "acknowledge_entry", None)
    observe = getattr(signals, "observe_account", None)

    held: set[str] = set()
    pending: set[str] | None = None
    quiet_frames = []

    def account_mark(t: int, equity: str, accepted: str | None) -> None:
        nonlocal held, pending
        if accepted is not None and pending is not None:
            held = pending
        pending = None
        if observe is not None:
            observe(
                t, Decimal(equity), Decimal(accepted) if accepted is not None else None
            )

    decisions = []
    payments = {}
    for symbol, (_, _, funding) in study.data.items():
        for t, (rate, mark) in funding.items():
            if first <= t < end:
                # A confirmed late publication stays inside the first five-minute
                # candle. The native executor applies it after that candle's open.
                delayed = FUNDING_CLOCK_SKEW < t % HOUR < INTERVALS["5m"]
                if t % study.step > FUNDING_CLOCK_SKEW and not (
                    delayed and study.step >= INTERVALS["5m"]
                ):
                    raise GateError(f"Invalid settlement timestamp {t}")
                payments.setdefault(t, {})[symbol] = (
                    format(rate, "f"),
                    format(mark, "f"),
                )

    def frame_at(t):
        frame = {s: bars[t] for s, (_, bars, _) in study.data.items() if t in bars}
        # The venue treats a missing open as an atomic rebalance rejection.
        # An idle contract elsewhere in the universe must not block the book.
        exposed = held if pending is None else held | pending
        blocked = pending is not None and any(
            s in frame and frame[s].volume == 0 for s in exposed
        )
        if blocked and len(frame) == len(study.data):
            quiet_frames.append(t)
        # The first closing quote initializes the venue's cash account, including
        # studies with no eligible signal at the first open.
        marked = sorted(exposed) if exposed else list(frame)[:1]
        return (
            frame,
            {} if blocked else {s: format(bar.open, "f") for s, bar in frame.items()},
            # Both the old and the proposed book may need a closing mark, depending
            # on venue acceptance. Other contracts only need the decision frame.
            {s: format(frame[s].close, "f") for s in marked if s in frame},
        )

    def decide(t, frame, active, enabled, entered):
        nonlocal pending
        if entered and acknowledge is not None:
            acknowledge(t - study.step)
        action = signals.close(t, frame, active=active, enabled=enabled)
        if action is None or not enabled:
            return None
        weighted = isinstance(action, Weights)
        values = _targets(action.weights if weighted else action.notionals)
        if not values.keys() <= study.data.keys():
            raise ValueError("Unknown contract in portfolio targets")
        pending = set(values)
        decisions.append(
            {
                "t": t,
                "reason": action.reason,
                "score": action.score,
                "weights" if weighted else "targets": values,
            }
        )
        return values, action.reason, weighted

    specs = [
        (_instrument(contract, symbol), format(contract.taker, "f"))
        for symbol, (contract, _, _) in study.data.items()
    ]
    account = manager().TargetAccount(
        specs, format(slippage, "f"), format(study.capital, "f")
    )
    try:
        limit = study.stop_fraction
        result = json.loads(
            account.replay(
                (first, end, study.step, study.warmup),
                frame_at,
                decide,
                payments,
                None if limit is None else format(limit, "f"),
                account_mark,
            )
        )
    finally:
        account.dispose()
    add_funding_details(result, study.data, first, end)
    result["curve"][0]["t"] = start
    if quiet_frames:
        result["missing_frames"] -= len(quiet_frames)
        # The venue cancels any decision at the stopping close after decide()
        # returns. Its next frame has no pending order to reject.
        stop = min(result.get("drawdown_stop_at", end), result.get("depleted_at", end))
        rejected = sum(t < stop for t in quiet_frames)
        if rejected:
            result["quiet_skips"] = rejected
    return {
        **result,
        "first_eligible_open": first,
        "decisions": decisions,
        "engine": "NautilusTrader BacktestEngine",
        "fill_model": "Synthetic L1 at candle opens and closes with outward tick rounding",
        "report_version": 2,
        "slippage_rate": str(slippage),
    }
