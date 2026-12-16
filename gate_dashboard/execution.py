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


@dataclass(frozen=True)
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
    """Load complete traded candles and scheduled settlements for a desk study."""
    history = request.history
    if history is None:
        raise ValueError("Missing market history")
    interval = next((k for k, seconds in INTERVALS.items() if seconds == step), None)
    if interval is None or step > HOUR:
        raise ValueError("Use 5m, 15m or 1h bars with scheduled funding")
    _check_interval(step, warmup)
    first = first_open(request.start, step)
    warmup_start = first - warmup
    data = {}
    for symbol in symbols:
        contract = Contract.historical(history.contract(symbol))
        bars = history.bars(symbol, interval, start=warmup_start)
        data[symbol] = contract, bars, history.settlements(symbol, start=first)
    return data


def _targets(values: dict[str, Decimal]) -> dict[str, str]:
    if any(not isinstance(v, Decimal) or not v.is_finite() for v in values.values()):
        raise ValueError("Targets must be finite Decimals")
    return {s: format(v, "f") for s, v in values.items() if v}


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

    def account_mark(t: int, equity: str, accepted: str | None) -> None:
        observe(t, Decimal(equity), Decimal(accepted) if accepted is not None else None)

    decisions = []
    payments = {}
    for symbol, (_, _, funding) in study.data.items():
        for t, (rate, mark) in funding.items():
            if first <= t < end:
                if t % study.step > FUNDING_CLOCK_SKEW:
                    raise GateError(f"Invalid settlement timestamp {t}")
                payments.setdefault(t, {})[symbol] = (
                    format(rate, "f"),
                    format(mark, "f"),
                )

    def frame_at(t):
        frame = {s: bars[t] for s, (_, bars, _) in study.data.items() if t in bars}
        return (
            frame,
            {s: format(bar.open, "f") for s, bar in frame.items()},
            {s: format(bar.close, "f") for s, bar in frame.items()},
        )

    def decide(t, frame, active, enabled, entered):
        if entered and acknowledge is not None:
            acknowledge(t - study.step)
        action = signals.close(t, frame, active=active, enabled=enabled)
        if action is None or not enabled:
            return None
        weighted = isinstance(action, Weights)
        values = _targets(action.weights if weighted else action.notionals)
        if not values.keys() <= study.data.keys():
            raise ValueError("Unknown contract in portfolio targets")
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
                account_mark if observe is not None else None,
            )
        )
    finally:
        account.dispose()
    result["curve"][0]["t"] = start
    return {
        **result,
        "first_eligible_open": first,
        "decisions": decisions,
        "engine": "NautilusTrader BacktestEngine",
        "fill_model": "Synthetic L1 at candle opens and closes with outward tick rounding",
        "report_version": 2,
        "slippage_rate": str(slippage),
    }
