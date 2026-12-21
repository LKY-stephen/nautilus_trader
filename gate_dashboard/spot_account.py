"""Four-hour paper accounting for the Gate matched hedge and directional spread."""

from copy import copy, deepcopy
from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from types import ModuleType, SimpleNamespace

from .execution import DAY, ZERO
from .spot_feed import STEP, Frame, Observation


def _floor(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _ceil(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


@dataclass
class _Leg:
    quantity: Decimal = ZERO
    mark: Decimal = ZERO
    net: Decimal = ZERO
    commission: Decimal = ZERO
    funding: Decimal = ZERO


class SpotAccount:
    """Keep spot, hedge futures and directional futures in separate paper books."""

    def __init__(self, module: ModuleType) -> None:
        self.module = module
        self.terms = {
            name: SimpleNamespace(
                **{key: Decimal(str(values[i])) for key, values in module.TERMS.items()}
            )
            for i, name in enumerate(module.NAMES)
        }
        costs = module.Test()
        self.slip = Decimal(str(costs.slip_bp)) / 10000
        self.fee = Decimal(str(costs.spot_bp)) / 10000
        self.cap = Decimal(str(costs.cap))
        self.legs: dict[str, _Leg] = {}
        self.hedge: dict[str, Decimal] = {}
        self.spread: dict[str, Decimal] = {}
        self.next_hedge = self.next_spread = 0
        self.fills = self.postings = self.last = 0

    def _equity(self, spread: bool) -> Decimal:
        initial = self.module.RISK_CAPITAL if spread else self.module.HEDGE_CAPITAL
        return Decimal(initial) + sum(
            (
                leg.net
                for key, leg in self.legs.items()
                if key.endswith(" spread perp") == spread
            ),
            ZERO,
        )

    def copy(self) -> "SpotAccount":
        """Stage a complete interval before committing either side of a hedge."""
        account = copy(self)
        account.legs = deepcopy(self.legs)
        account.hedge = self.hedge.copy()
        account.spread = self.spread.copy()
        return account

    def checkpoint(self) -> dict:
        """Return the marked books, locked quantities and future decision times."""
        return {
            "last": self.last,
            "next_hedge": self.next_hedge,
            "next_spread": self.next_spread,
            "hedge": self.hedge,
            "spread": self.spread,
            "legs": {name: asdict(leg) for name, leg in self.legs.items()},
            "fills": self.fills,
            "postings": self.postings,
        }

    def restore(self, saved: dict) -> None:
        """Reconcile the locked targets and paired legs before accepting another bar."""
        for name in ("last", "next_hedge", "next_spread", "fills", "postings"):
            value = saved[name]
            if type(value) is not int or value < 0:
                raise ValueError("Invalid Gate paper counter")
            setattr(self, name, value)

        if (
            self.last % STEP
            or self.next_hedge % DAY
            or self.next_spread % DAY
            or bool(self.last) != bool(self.next_hedge and self.next_spread)
            or (not self.last and (saved["legs"] or saved["hedge"] or saved["spread"]))
        ):
            raise ValueError("Invalid Gate paper schedule")
        self.hedge = {k: Decimal(v) for k, v in saved["hedge"].items()}
        self.spread = {k: Decimal(v) for k, v in saved["spread"].items()}
        for asset, qty in [*self.hedge.items(), *self.spread.items()]:
            if (
                asset not in self.terms
                or not qty.is_finite()
                or qty % self.terms[asset].lot
            ):
                raise ValueError("Invalid Gate paper target")

        if (
            any(q < 0 for q in self.hedge.values())
            or len(self.hedge) > self.module.HEDGE_RULE["slots"]
            or (self.last and self.spread.keys() != self.terms.keys())
        ):
            raise ValueError("Invalid Gate spot allocation")

        for key, values in saved["legs"].items():
            asset, _, side = key.partition("_USDT ")
            leg = _Leg(**{k: Decimal(v) for k, v in values.items()})

            if (
                asset not in self.terms
                or side not in ("spot", "hedge perp", "spread perp")
                or not all(v.is_finite() for v in vars(leg).values())
                or leg.mark <= 0
                or leg.commission < 0
                or leg.quantity % self.terms[asset].lot
                or (side == "spot" and (leg.quantity < 0 or leg.funding))
            ):
                raise ValueError("Invalid Gate paper position")
            self.legs[key] = leg

        for asset in self.terms:
            spot = self.legs.get(f"{asset}_USDT spot", _Leg())
            short = self.legs.get(f"{asset}_USDT hedge perp", _Leg())
            if spot.quantity != -short.quantity:
                raise ValueError("Unmatched Gate spot hedge")

    def _size_hedge(self, frame: Frame, alarm: bool) -> None:
        rule = self.module.HEDGE_RULE
        equity = self._equity(False)
        budget = Decimal(str(rule["budget"])) * equity
        desired = budget / rule["slots"]
        lower = desired * Decimal("0.65")
        upper = desired * Decimal("1.35")

        for asset in self.hedge:
            price = frame[asset].spot
            lot = self.terms[asset].lot
            held = self.legs.get(f"{asset}_USDT spot", _Leg()).quantity
            if not alarm and lower < held * price < upper:
                self.hedge[asset] = held
            else:
                self.hedge[asset] = _floor(desired / price, lot)

        total = sum(q * frame[a].spot for a, q in self.hedge.items())
        if total > Decimal("0.65") * equity:
            for asset, q in self.hedge.items():
                self.hedge[asset] = _floor(q * budget / total, self.terms[asset].lot)

    def _decide(self, frame: Frame, signals: tuple | None) -> None:
        day = self.last // DAY * DAY
        if day >= min(self.next_hedge, self.next_spread) and signals is None:
            raise ValueError("Missing Gate reset signal")
        rule = self.module.HEDGE_RULE
        names = self.module.NAMES
        gross = sum(
            leg.quantity * leg.mark
            for key, leg in self.legs.items()
            if key.endswith(" spot")
        )
        alarm = gross > Decimal("0.68") * self._equity(False)

        if day >= self.next_hedge:
            features, order, _ = signals

            for asset in list(self.hedge):
                i = names.index(asset)
                if (
                    features["carry21"][i] < -1
                    or features["activity"][i] < 0.65
                    or features["spot_vol"][i] < 10000
                ):
                    del self.hedge[asset]
            budget = Decimal(str(rule["budget"])) * self._equity(False)
            for i in order:
                if len(self.hedge) >= rule["slots"]:
                    break
                asset = names[i]
                if (
                    features["steady21"][i] > 0.65
                    and features["carry21"][i] > 0.35
                    and features["activity"][i] >= 0.85
                    and features["spot_vol"][i] >= 50000
                    and features["volume"][i] >= 50000
                    and frame[asset].spot * self.terms[asset].lot
                    < budget / rule["slots"] * Decimal("0.12")
                ):
                    self.hedge.setdefault(asset, ZERO)
            self.next_hedge = day + rule["interval"] * DAY
            self._size_hedge(frame, alarm)
        elif alarm:
            self._size_hedge(frame, True)

        if day >= self.next_spread:
            equity = self._equity(True)
            for asset, weight in zip(names, signals[2], strict=True):
                amount = Decimal(str(weight)) * equity
                qty = _floor(abs(amount) / frame[asset].close, self.terms[asset].lot)
                target = qty.copy_sign(amount)
                current = self.legs.get(f"{asset}_USDT spread perp", _Leg()).quantity
                # The uploaded rule only suppresses changes strictly below 15 percent
                if abs(current - target) < Decimal("0.15") * qty:
                    target = current
                self.spread[asset] = target
            self.next_spread = day + self.module.INTERVAL * DAY

    def _fill(
        self,
        key: str,
        qty: Decimal,
        mark: Decimal,
        price: Decimal,
        fee: Decimal,
        fills: list,
    ) -> None:
        leg = self.legs.setdefault(key, _Leg())
        leg.mark = mark
        leg.quantity += qty
        leg.net += qty * (mark - price) - fee
        leg.commission += fee
        self.fills += 1
        fills.append(
            {
                "symbol": key,
                "quantity": qty,
                "price": price,
                "fee": fee,
                "side": "buy" if qty > 0 else "sell",
            }
        )

    def _price(self, mark: Decimal, change: Decimal, tick: Decimal) -> Decimal:
        if change > 0:
            return _ceil(mark * (1 + self.slip), tick)
        return _floor(mark * (1 - self.slip), tick)

    def _pair(self, asset: str, delta: Decimal, bar: Observation, fills: list) -> None:
        spec = self.terms[asset]
        limit = self.cap * min(
            bar.spot_volume / bar.spot * (1 - self.fee), bar.volume / bar.close
        )

        if delta > 0:
            gross = sum(
                leg.quantity * leg.mark
                for k, leg in self.legs.items()
                if k.endswith(" spot")
            )
            available = Decimal("0.7") * self._equity(False) - gross
            limit = min(limit, max(ZERO, available / bar.spot))
        qty = min(abs(delta), _floor(limit, spec.lot))
        if 0 < (abs(delta) - qty) * bar.spot < spec.minval:
            qty -= _ceil(spec.minval / bar.spot, spec.lot)

        if qty <= 0:
            return

        spot = self._price(bar.spot, delta, spec.spot_tick)
        perp = self._price(bar.close, -delta, spec.tick)
        order = _ceil(qty / (1 - self.fee), spec.step) if delta > 0 else qty

        if (
            min(spot, perp) <= 0
            or qty < spec.minq
            or order > spec.maxq
            or not spec.minval <= order * spot <= spec.maxval
            or order * bar.spot > self.cap * bar.spot_volume
            or qty * bar.close > self.cap * bar.volume
        ):
            return

        # A buy pays its fee in base units. Only the net units hedge the short.
        fee = (order - qty) * spot if delta > 0 else qty * spot * self.fee
        change = qty.copy_sign(delta)
        self._fill(f"{asset}_USDT spot", change, bar.spot, spot, fee, fills)
        fills[-1]["order_quantity"] = order
        self._fill(
            f"{asset}_USDT hedge perp",
            -change,
            bar.close,
            perp,
            qty * perp * spec.fee,
            fills,
        )

    def _execute(self, frame: Frame, fills: list) -> None:
        # Sell before buying to release collateral. Retry unfilled quantities next bar.
        changes = {
            a: self.hedge.get(a, ZERO)
            - self.legs.get(f"{a}_USDT spot", _Leg()).quantity
            for a in self.module.NAMES
        }

        for asset in sorted(changes, key=changes.get):
            if changes[asset]:
                self._pair(asset, changes[asset], frame[asset], fills)

        for asset, target in self.spread.items():
            key = f"{asset}_USDT spread perp"
            delta = target - self.legs.get(key, _Leg()).quantity
            spec = self.terms[asset]
            bar = frame[asset]
            price = self._price(bar.close, delta, spec.tick)

            if (
                price > 0
                and spec.minq <= abs(delta) <= spec.maxq
                and abs(delta) * price <= self.cap * bar.volume
            ):
                self._fill(
                    key, delta, bar.close, price, abs(delta) * price * spec.fee, fills
                )

    def _mark(self, frame: Frame, settlements: list) -> None:
        for key, leg in self.legs.items():
            bar = frame[key.partition("_USDT")[0]]
            spot = key.endswith(" spot")
            mark = bar.spot if spot else bar.close
            leg.net += leg.quantity * (mark - leg.mark)
            leg.mark = mark
            if not spot and leg.quantity:
                for t, rate, price in bar.payments:
                    cash = -leg.quantity * rate * price
                    leg.funding += cash
                    leg.net += cash
                    self.postings += 1
                    settlements.append(
                        {
                            "symbol": key,
                            "t": t,
                            "rate": rate,
                            "mark": price,
                            "cash": cash,
                        }
                    )

    def _check_margin(self, frame: Frame, *, intrabar: bool) -> None:
        hedge, spread = self._equity(False), self._equity(True)

        for key, leg in self.legs.items():
            bar = frame[key.partition("_USDT")[0]]
            qty = leg.quantity
            if key.endswith(" spot"):
                hedge -= qty * bar.spot
            elif key.endswith(" hedge perp"):
                hedge -= abs(qty) * bar.close * Decimal("0.20")
                if intrabar:
                    hedge -= abs(qty) * (bar.high - bar.close) * Decimal("1.20")
            else:
                spread -= (
                    abs(qty) * (bar.high if intrabar else bar.close) * Decimal("0.20")
                )

                if intrabar:
                    spread += qty * ((bar.low if qty > 0 else bar.high) - bar.close)

        if min(hedge, spread) <= 0:
            raise ValueError("Insufficient collateral in the Gate paper account")

    def advance(
        self, close: int, frame: Frame, signals: tuple | None, *, trade: bool
    ) -> dict:
        """Settle existing quantities, execute prior targets, then lock the next targets."""
        if (
            close <= 0
            or close % STEP
            or (self.last and close != self.last + STEP)
            or frame.keys() != self.terms.keys()
            or (not self.last and signals is None)
        ):
            raise ValueError("Unexpected Gate paper interval")

        event = {"close_t": close, "fills": [], "settlements": []}
        with localcontext() as context:
            context.prec = 100
            self._mark(frame, event["settlements"])
            self._check_margin(frame, intrabar=True)
            if trade and self.last:
                self._execute(frame, event["fills"])
                self._check_margin(frame, intrabar=False)
            self.last = close

            if signals is not None or trade:
                self._decide(frame, signals)

            if signals is not None:
                event.update(hedge=self.hedge.copy(), spread=self.spread.copy())
        return event

    def snapshot(self) -> dict:
        """Return signed quantities and marked results in the dashboard's leg format."""
        with localcontext() as context:
            context.prec = 100
            net = sum((leg.net for leg in self.legs.values()), ZERO)

            return {
                "symbols": list(self.legs),
                "positions": [
                    {"symbol": key, **asdict(leg)} for key, leg in self.legs.items()
                ],
                "fees": {
                    key: {
                        "taker": self.fee
                        if key.endswith(" spot")
                        else self.terms[key.partition("_USDT")[0]].fee
                    }
                    for key in self.legs
                },
                "net": net,
                "equity": self.module.CAPITAL + net,
                "commission": sum((leg.commission for leg in self.legs.values()), ZERO),
                "funding": sum((leg.funding for leg in self.legs.values()), ZERO),
                "fills": self.fills,
                "funding_postings": self.postings,
            }
