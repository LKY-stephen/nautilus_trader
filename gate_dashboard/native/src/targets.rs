// -------------------------------------------------------------------------------------------------
//  Copyright (C) 2015-2026 Nautech Systems Pty Ltd. All rights reserved.
//  https://nautechsystems.io
//
//  Licensed under the GNU Lesser General Public License Version 3.0 (the "License");
//  You may not use this file except in compliance with the License.
//  You may obtain a copy of the License at https://www.gnu.org/licenses/lgpl-3.0.en.html
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
// -------------------------------------------------------------------------------------------------

//! Replay signed notional targets using a streaming Nautilus venue. No parallel balance book.

use std::{cell::RefCell, collections::BTreeMap, rc::Rc};

use anyhow::{Context, Result, ensure};
use nautilus_backtest::engine::BacktestEngine;
use nautilus_common::actor::DataActor;
use nautilus_model::{
    accounts::Account,
    data::{Data, FundingRateUpdate, MarkPriceUpdate, QuoteTick},
    enums::OrderSide,
    events::{OrderDenied, OrderRejected},
    fees::calculate_maker_taker_commission,
    identifiers::{InstrumentId, StrategyId},
    instruments::{CryptoPerpetual, InstrumentAny},
    position::Position,
    types::{Price, Quantity},
};
use nautilus_trading::{
    nautilus_strategy,
    strategy::{Strategy, StrategyConfig, StrategyCore},
};
use pyo3::{exceptions::PyValueError, prelude::*};
use rust_decimal::Decimal;
use serde_json::{Value, json};

use crate::venue::{self, NS};

type Prices = BTreeMap<String, String>;
type Payments = BTreeMap<String, (String, String)>;
type Decision = (Prices, String, bool);
type Frame = (Py<PyAny>, Prices, Prices);

/// Both books iterate in symbol order. A partial or missing hedge must fail
/// on this open, before a later quote could mask the discrepancy.
fn verify_fills(
    expected: BTreeMap<String, Decimal>,
    filled: impl Iterator<Item = (String, Decimal)>,
) -> Result<()> {
    ensure!(filled.eq(expected), "Incomplete portfolio rebalance");
    Ok(())
}

#[derive(Debug)]
enum Action {
    Exit,
    Enter(OrderSide, Quantity),
}

#[derive(Debug)]
enum Rebalance {
    Accepted { entered: bool },
    SizeRejected,
    InsufficientBalance,
}

#[derive(Debug, Default)]
struct Commands {
    actions: BTreeMap<InstrumentId, Action>,
    failure: Option<String>,
}

#[derive(Debug)]
struct Targets {
    core: StrategyCore,
    symbols: Vec<InstrumentId>,
    commands: Rc<RefCell<Commands>>,
}

nautilus_strategy!(Targets, {
    fn on_order_denied(&mut self, event: OrderDenied) {
        self.commands.borrow_mut().failure = Some(event.reason.to_string());
    }

    fn on_order_rejected(&mut self, event: OrderRejected) {
        self.commands.borrow_mut().failure = Some(event.reason.to_string());
    }
});

impl DataActor for Targets {
    fn on_start(&mut self) -> Result<()> {
        for id in self.symbols.clone() {
            self.subscribe_quotes(id, None, None);
        }
        Ok(())
    }

    fn on_quote(&mut self, quote: &QuoteTick) -> Result<()> {
        let id = quote.instrument_id;
        let action = self.commands.borrow_mut().actions.remove(&id);
        match action {
            Some(Action::Exit) => {
                self.close_all_positions(id, None, None, None, None, Some(true), None, None)
            }
            Some(Action::Enter(side, qty)) => {
                let order = self
                    .order()
                    .market(id, side, qty, None, None, None, None, None, None, None);
                self.submit_order(order, None, None, None)
            }
            None => Ok(()),
        }
    }
}

#[pyclass(unsendable, module = "_gate_manager")]
pub(crate) struct TargetAccount {
    engine: BacktestEngine,
    instruments: BTreeMap<String, CryptoPerpetual>,
    fees: BTreeMap<String, Decimal>,
    slip: Decimal,
    capital: Decimal,
    commands: Rc<RefCell<Commands>>,
    groups: BTreeMap<(InstrumentId, u64), u64>,
    reasons: BTreeMap<(InstrumentId, u64), String>,
    group: u64,
    last: Option<u64>,
    valuation_only_marks: u64,
}

fn invalid(err: anyhow::Error) -> PyErr {
    PyValueError::new_err(format!("{err:#}"))
}

impl TargetAccount {
    fn build(
        specs: Vec<(CryptoPerpetual, String)>,
        slippage: &str,
        capital: Option<&str>,
    ) -> Result<Self> {
        let slip = Decimal::from_str_exact(slippage)?;
        ensure!(
            (Decimal::ZERO..Decimal::ONE).contains(&slip),
            "Invalid slippage"
        );
        let mut instruments = BTreeMap::new();
        let mut fees = BTreeMap::new();
        for (contract, rate) in specs {
            let symbol = contract.raw_symbol.to_string();
            fees.insert(symbol.clone(), Decimal::from_str_exact(&rate)?);
            ensure!(
                instruments.insert(symbol, contract).is_none(),
                "Duplicate contract"
            );
        }
        let contracts: Vec<_> = instruments
            .iter()
            .map(|(symbol, i)| (i, fees[symbol]))
            .collect();
        let capital = capital
            .map(Decimal::from_str_exact)
            .transpose()?
            .unwrap_or_else(|| Decimal::from(venue::CAPITAL));
        let mut engine = venue::engine(&contracts, capital)?;
        let commands = Rc::new(RefCell::new(Commands::default()));
        engine.add_strategy(Targets {
            core: StrategyCore::new(StrategyConfig {
                strategy_id: Some(StrategyId::from("GATE_TARGETS-001")),
                order_id_tag: Some("001".to_string()),
                ..Default::default()
            }),
            commands: commands.clone(),
            symbols: instruments.values().map(|i| i.id).collect(),
        })?;
        Ok(Self {
            engine,
            instruments,
            fees,
            slip,
            capital,
            commands,
            groups: BTreeMap::new(),
            reasons: BTreeMap::new(),
            group: 0,
            last: None,
            valuation_only_marks: 0,
        })
    }

    fn observe(&mut self, time: u64, data: Vec<Data>) -> Result<()> {
        ensure!(
            self.last.is_none_or(|previous| previous < time),
            "Non-increasing market timestamp"
        );
        self.last = Some(time);
        self.engine.clear_data();
        self.engine.add_data(data, None, true, true)?;
        self.engine.run(None, None, None, true)?;
        let commands = self.commands.borrow();
        if let Some(error) = &commands.failure {
            anyhow::bail!("Order failed: {error}");
        }
        ensure!(commands.actions.is_empty(), "Unobserved order quote");
        let cache = self.engine.kernel_mut().cache();
        let cache = cache.borrow();
        ensure!(
            cache.orders_open_count(None, None, None, None, None) == 0
                && cache.orders_inflight_count(None, None, None, None, None) == 0,
            "Outstanding order after rebalance"
        );
        Ok(())
    }

    fn open(&mut self) -> BTreeMap<String, Position> {
        self.engine
            .kernel_mut()
            .cache()
            .borrow()
            .positions_open(None, None, None, None, None)
            .into_iter()
            .map(|p| (self.name(p.instrument_id), (*p).clone()))
            .collect()
    }

    fn name(&self, id: InstrumentId) -> String {
        self.instruments
            .values()
            .find(|i| i.id == id)
            .expect("Registered instrument")
            .raw_symbol
            .to_string()
    }

    fn tick(&self, symbol: &str, price: &str, time: u64) -> Result<QuoteTick> {
        let instrument = self
            .instruments
            .get(symbol)
            .context("Unknown Gate contract")?;
        venue::historical_quote(
            instrument,
            Price::from_decimal(Decimal::from_str_exact(price)?)?,
            self.slip,
            time,
        )
    }

    // The free balance excludes gains on legs we keep. Realizing a loss on
    // another leg can leave no cash for a replacement even with positive equity.
    fn can_fund(
        &self,
        time: u64,
        prices: &Prices,
        open: &BTreeMap<String, Position>,
        exits: &BTreeMap<String, Action>,
        entries: &BTreeMap<String, Action>,
    ) -> Result<bool> {
        let instrument = self.instruments.values().next().context("No instruments")?;
        let cache = self.engine.kernel().cache();
        let mut free = cache
            .borrow()
            .account_for_venue(&instrument.id.venue)
            .context("Missing Gate account")?
            .balance_free(Some(instrument.settlement_currency))
            .context("Missing USDT balance")?
            .as_decimal();
        for (symbol, action) in exits.iter().chain(entries) {
            let quote = self.tick(symbol, &prices[symbol], time)?;
            let (qty, price) = match action {
                Action::Exit => {
                    let position = &open[symbol];
                    let price = if position.signed_qty > Decimal::ZERO {
                        quote.bid_price
                    } else {
                        quote.ask_price
                    };
                    free += position.unrealized_pnl(price)?.as_decimal();
                    (position.quantity, price)
                }
                Action::Enter(OrderSide::Buy, qty) => (*qty, quote.ask_price),
                Action::Enter(_, qty) => (*qty, quote.bid_price),
            };
            let contract = InstrumentAny::CryptoPerpetual(self.instruments[symbol].clone());
            free -= calculate_maker_taker_commission(
                &contract,
                qty,
                price,
                self.fees[symbol],
                Some(false),
            )?
            .as_decimal();
        }
        Ok(free >= Decimal::ZERO)
    }

    fn rebalance(
        &mut self,
        time: u64,
        prices: Prices,
        targets: Prices,
        reason: &str,
    ) -> Result<Rebalance> {
        ensure!(time < u64::MAX, "Timestamp out of range");
        let open = self.open();
        if open
            .keys()
            .chain(targets.keys())
            .any(|s| !prices.contains_key(s))
        {
            anyhow::bail!("Missing execution price for open or requested exposure");
        }
        let mut expected = BTreeMap::new();
        let mut entries = BTreeMap::new();
        let mut exits = BTreeMap::new();
        // Validate every leg before any order can reach the risk engine.
        for (symbol, amount) in &targets {
            let target = Decimal::from_str_exact(amount)?;
            let quote = self.tick(symbol, &prices[symbol], time)?;
            let i = &self.instruments[symbol];
            let (side, price) = if target > Decimal::ZERO {
                (OrderSide::Buy, quote.ask_price.as_decimal())
            } else {
                (OrderSide::Sell, quote.bid_price.as_decimal())
            };
            let Some(qty) = venue::size(i, price, target.abs())? else {
                return Ok(Rebalance::SizeRejected);
            };
            if (qty.as_decimal() * i.multiplier.as_decimal() * price - target.abs()).abs()
                > target.abs() / Decimal::TEN
            {
                return Ok(Rebalance::SizeRejected);
            }
            expected.insert(
                symbol.clone(),
                if side == OrderSide::Buy {
                    qty.as_decimal()
                } else {
                    -qty.as_decimal()
                },
            );
            entries.insert(symbol.clone(), Action::Enter(side, qty));
        }
        for (symbol, p) in &open {
            if let Some(value) = targets.get(symbol) {
                let target = Decimal::from_str_exact(value)?;
                let exposure = p.signed_qty
                    * p.multiplier.as_decimal()
                    * Decimal::from_str_exact(&prices[symbol])?;
                if exposure.is_sign_positive() == target.is_sign_positive()
                    && (exposure - target).abs() <= target.abs() / Decimal::TEN
                {
                    expected.insert(symbol.clone(), p.signed_qty);
                    entries.remove(symbol);
                    continue;
                }
            }
            exits.insert(symbol.clone(), Action::Exit);
        }
        let entered = !entries.is_empty();
        if entered && !self.can_fund(time, &prices, &open, &exits, &entries)? {
            return Ok(Rebalance::InsufficientBalance);
        }
        for symbol in exits.keys() {
            let p = &open[symbol];
            self.reasons
                .insert((p.instrument_id, p.ts_opened.as_u64()), reason.to_string());
        }
        if entered {
            self.group += 1;
        }
        for (at, plan) in [(time, exits), (time + 1, entries)] {
            if plan.is_empty() {
                continue;
            }
            let mut data = Vec::with_capacity(plan.len());
            for (symbol, action) in plan {
                let quote = self.tick(&symbol, &prices[&symbol], at)?;
                if matches!(action, Action::Enter(..)) {
                    self.groups.insert((quote.instrument_id, at), self.group);
                }
                self.commands
                    .borrow_mut()
                    .actions
                    .insert(quote.instrument_id, action);
                data.push(Data::Quote(quote));
            }
            self.observe(at, data)?;
        }
        let filled = self
            .open()
            .into_iter()
            .map(|(symbol, p)| (symbol, p.signed_qty));
        verify_fills(expected, filled)?;
        Ok(Rebalance::Accepted { entered })
    }

    fn snapshot(&mut self, time: u64) -> Value {
        let positions = self
            .open()
            .into_iter()
            .map(|(symbol, position)| {
                let quantity = position.signed_qty * position.multiplier.as_decimal();
                json!({
                    "symbol": symbol,
                    "quantity": quantity.to_string(),
                    "price": position.avg_px_open.to_string(),
                })
            })
            .collect::<Vec<_>>();
        json!({"t":time, "positions":positions})
    }

    fn mark(&mut self, time: u64, prices: &Prices) -> Result<Decimal> {
        // A decision frame can contain idle contracts with no executable bid.
        // Value only actual positions, including the old book after a rejected order.
        let cache = self.engine.kernel().cache();
        let mut data = Vec::new();

        for position in cache
            .borrow()
            .positions_open_refs(None, None, None, None, None)
        {
            let symbol = self.name(position.instrument_id);
            let price = prices
                .get(&symbol)
                .with_context(|| format!("missing price for open {symbol} at {time}"))?;
            let quote = venue::valuation_quote(
                &self.instruments[&symbol],
                Decimal::from_str_exact(price)?,
                self.slip,
                time,
            )?;

            if quote.bid_size.is_zero() {
                self.valuation_only_marks += 1;
            }
            data.push(Data::Quote(quote));
        }

        if !data.is_empty() {
            self.observe(time, data)?;
        }

        let i = self
            .instruments
            .values()
            .next()
            .expect("Nonempty instruments");
        let venue = i.id.venue;
        let currency = i.settlement_currency;
        let mut portfolio = self.engine.kernel_mut().portfolio.borrow_mut();
        let equity = portfolio.equity(&venue, None);
        if !portfolio.missing_price_instruments(&venue, None).is_empty() {
            anyhow::bail!("Incomplete portfolio valuation");
        }
        equity
            .get(&currency)
            .map(|m| m.as_decimal())
            .context("No portfolio equity")
    }

    fn end(&mut self) -> Result<(Decimal, Vec<Position>)> {
        self.engine.end()?;
        let instrument = self
            .instruments
            .values()
            .next()
            .context("Missing instruments")?;
        venue::final_account(&mut self.engine, instrument, self.capital)
    }

    fn rows(&self, positions: Vec<Position>) -> Result<Vec<Value>> {
        let mut rows = Vec::with_capacity(positions.len());
        for p in positions {
            let key = (p.instrument_id, p.ts_opened.as_u64());
            let reason = self.reasons.get(&key).context("Missing exit reason")?;
            let mut row = venue::trade(&p, &self.name(p.instrument_id), reason)?;
            row["group"] = Value::from(*self.groups.get(&key).context("Missing entry group")?);
            // Closing observations are stamped immediately before the next boundary.
            if let Some(t) = p.ts_closed
                && t.as_u64() % NS > NS - 10
            {
                row["closed"] = Value::from(t.as_u64() / NS + 1);
            }
            rows.push(row);
        }
        Ok(rows)
    }

    fn settlement(&mut self, time: u64, values: Payments) -> Result<()> {
        let mut data = vec![];
        let ts = time.into();
        for (symbol, (rate, mark)) in values {
            let id = self
                .instruments
                .get(&symbol)
                .context("Unknown contract")?
                .id;
            let mark = Decimal::from_str_exact(&mark)?;
            ensure!(mark > Decimal::ZERO, "Invalid settlement mark");
            data.push(Data::MarkPrice(MarkPriceUpdate::new(
                id,
                Price::from_decimal(mark)?,
                ts,
                ts,
            )));
            data.push(Data::FundingRate(FundingRateUpdate::new(
                id,
                Decimal::from_str_exact(&rate)?,
                None,
                Some(ts),
                ts,
                ts,
            )));
        }
        self.observe(time, data)
    }
}

#[pymethods]
impl TargetAccount {
    #[new]
    #[pyo3(signature = (specs, slippage, capital=None))]
    fn new(
        specs: Vec<(CryptoPerpetual, String)>,
        slippage: &str,
        capital: Option<&str>,
    ) -> PyResult<Self> {
        Self::build(specs, slippage, capital).map_err(invalid)
    }

    /// Drive one isolated venue. Only closed-frame observations reach the decision function.
    #[pyo3(signature = (window, frame_at, decide, payments, stop_fraction, observe=None))]
    fn replay(
        &mut self,
        window: (u64, u64, u64, u64),
        frame_at: &Bound<'_, PyAny>,
        decide: &Bound<'_, PyAny>,
        mut payments: BTreeMap<u64, Payments>,
        stop_fraction: Option<&str>,
        observe: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<String> {
        let (start, end, step, warmup) = window;
        if step == 0
            || start >= end
            || end > u64::MAX / NS
            || warmup > i64::MAX as u64
            || !start.is_multiple_of(step)
            || !end.is_multiple_of(step)
            || !warmup.is_multiple_of(step)
        {
            return Err(PyValueError::new_err("Invalid target replay window"));
        }
        let decimal = |value: &str| {
            Decimal::from_str_exact(value).map_err(|e| PyValueError::new_err(e.to_string()))
        };
        let limit = stop_fraction.map(decimal).transpose()?;
        if limit.is_some_and(|v| v <= Decimal::ZERO || v > Decimal::ONE) {
            return Err(PyValueError::new_err("Invalid drawdown stop"));
        }

        // Initialize the cash account without manufacturing a quote for an idle contract
        self.engine
            .run(Some((start * NS).into()), None, None, true)
            .map_err(invalid)?;

        let mut peak = self.capital;
        let mut curve = vec![json!({"t":start,"c":peak.to_string()})];
        let mut snapshots = Vec::new();
        let mut pending: Option<Decision> = None;
        let mut stopped = None;
        let mut depleted = None;
        let mut missing = 0;
        let mut skipped = 0;
        let mut size_skips = 0;
        let mut balance_skips = 0;
        for t in (start as i64 - warmup as i64..end as i64).step_by(step as usize) {
            let (frame, opens, closes): Frame = frame_at.call1((t,))?.extract()?;
            let closed = t + step as i64;
            let mut entered = false;
            let mut accepted_equity = None;
            let trading = t >= start as i64;
            if trading {
                let time = t as u64 * NS;
                // Settle the old position before a prior decision can reach this open.
                if let Some(values) = payments.remove(&(t as u64)) {
                    self.settlement(time, values).map_err(invalid)?;
                }
                if opens.len() != self.instruments.len() {
                    missing += 1;
                    skipped += i32::from(pending.is_some());
                } else if let Some((mut targets, reason, weights)) = pending.take() {
                    // Only an accepted order can reset a strategy's exit reference
                    let mut before = None;
                    if observe.is_some() || (weights && !targets.is_empty()) {
                        let equity = self.mark(time + 1, &opens).map_err(invalid)?;
                        before = Some(equity);
                        if equity <= Decimal::ZERO {
                            targets.clear();
                            depleted = Some(t);
                        }
                        if weights {
                            for amount in targets.values_mut() {
                                *amount = decimal(amount)?
                                    .checked_mul(equity)
                                    .ok_or_else(|| PyValueError::new_err("Invalid target weight"))?
                                    .to_string();
                            }
                        }
                    }
                    match self
                        .rebalance(time + 2, opens, targets, &reason)
                        .map_err(invalid)?
                    {
                        Rebalance::SizeRejected => {
                            skipped += 1;
                            size_skips += 1;
                        }
                        Rebalance::InsufficientBalance => {
                            skipped += 1;
                            balance_skips += 1;
                        }
                        Rebalance::Accepted { entered: entry } => {
                            entered = entry;
                            accepted_equity = before;
                            snapshots.push(self.snapshot(t as u64));
                        }
                    }
                }
                // Older archives may carry a publication time inside the candle.
                while payments
                    .first_key_value()
                    .is_some_and(|(due, _)| *due < closed as u64)
                {
                    let (due, values) = payments.pop_first().expect("Checked nonempty");
                    self.settlement(due * NS, values).map_err(invalid)?;
                }
            }
            let active = trading
                && self
                    .engine
                    .kernel_mut()
                    .cache()
                    .borrow()
                    .positions_open_count(None, None, None, None, None)
                    > 0;
            let enabled = closed >= start as i64 && stopped.is_none() && depleted.is_none();
            let mark = if trading {
                let at = closed as u64 * NS;
                let equity = self.mark(at - 10, &closes).map_err(invalid)?;
                if let Some(observer) = observe {
                    observer.call1((
                        closed,
                        equity.to_string(),
                        accepted_equity.map(|value| value.to_string()),
                    ))?;
                }
                Some((at, equity))
            } else {
                None
            };
            let decision = decide.call1((closed, frame, active, enabled, entered))?;
            pending = if enabled { decision.extract()? } else { None };
            let Some((at, mut equity)) = mark else {
                continue;
            };
            peak = peak.max(equity);
            let reason = if equity <= Decimal::ZERO && depleted.is_none() {
                depleted = Some(closed);
                Some("Capital exhausted")
            } else if stopped.is_none() && limit.is_some_and(|v| peak - equity >= peak * v) {
                stopped = Some(closed);
                Some("Drawdown stop")
            } else if closed as u64 == end {
                Some("End of data")
            } else {
                None
            };
            if let Some(reason) = reason {
                pending = None;
                if active {
                    self.rebalance(at - 4, closes, Prices::new(), reason)
                        .map_err(invalid)?;
                    snapshots.push(self.snapshot(closed as u64));
                    equity = self.mark(at - 1, &Prices::new()).map_err(invalid)?;
                }
            }
            curve.push(json!({"t":closed,"c":equity.normalize().to_string()}));
        }
        let (final_balance, positions) = self.end().map_err(invalid)?;
        let balance = final_balance.normalize().to_string();
        if !payments.is_empty() || curve.last().is_none_or(|row| row["c"] != balance) {
            return Err(PyValueError::new_err(
                "Incomplete funding or unreconciled final balance",
            ));
        }
        let mut result = json!({
            "curve":curve, "trades":self.rows(positions).map_err(invalid)?,
            "position_snapshots":snapshots, "skipped":skipped, "missing_frames":missing,
        });
        if size_skips > 0 {
            result["size_skips"] = json!(size_skips);
        }
        if balance_skips > 0 {
            result["balance_skips"] = json!(balance_skips);
        }
        if self.valuation_only_marks > 0 {
            result["valuation_only_marks"] = json!(self.valuation_only_marks);
        }
        if let Some(time) = depleted {
            result["depleted_at"] = json!(time);
        }
        if let Some(time) = stopped {
            result["drawdown_stop_at"] = json!(time);
        }
        Ok(result.to_string())
    }

    fn dispose(&mut self) {
        self.engine.dispose();
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::*;

    #[rstest]
    #[case::complete(Some(-20), true)]
    #[case::partial(Some(-19), false)]
    #[case::wrong_direction(Some(20), false)]
    #[case::unhedged_at_deadline(None, false)]
    fn test_hedge_at_matching_deadline(#[case] hedge: Option<i32>, #[case] complete: bool) {
        let expected = BTreeMap::from([
            ("BTC_USDT".to_owned(), Decimal::ONE),
            ("ETH_USDT".to_owned(), Decimal::from(-20)),
        ]);
        let mut filled = BTreeMap::from([("BTC_USDT".to_owned(), Decimal::ONE)]);
        if let Some(qty) = hedge {
            filled.insert("ETH_USDT".to_owned(), Decimal::from(qty));
        }
        assert_eq!(verify_fills(expected, filled.into_iter()).is_ok(), complete);
    }
}
