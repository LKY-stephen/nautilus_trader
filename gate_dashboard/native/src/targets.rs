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
    identifiers::{InstrumentId, StrategyId},
    instruments::CryptoPerpetual,
    position::Position,
    types::{Price, Quantity},
};
use nautilus_trading::{
    nautilus_strategy,
    strategy::{Strategy, StrategyConfig, StrategyCore},
};
use pyo3::{exceptions::PyValueError, prelude::*};
use rust_decimal::Decimal;
use serde_json::Value;

use crate::venue::{self, NS};

type Prices = BTreeMap<String, String>;

#[derive(Debug)]
enum Action {
    Exit,
    Enter(OrderSide, Quantity),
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
    slip: Decimal,
    commands: Rc<RefCell<Commands>>,
    groups: BTreeMap<(InstrumentId, u64), u64>,
    reasons: BTreeMap<(InstrumentId, u64), String>,
    group: u64,
    last: Option<u64>,
}

fn invalid(err: anyhow::Error) -> PyErr {
    PyValueError::new_err(format!("{err:#}"))
}

impl TargetAccount {
    fn build(specs: Vec<(String, String)>, slippage: &str) -> Result<Self> {
        let slip = Decimal::from_str_exact(slippage)?;
        ensure!(
            (Decimal::ZERO..Decimal::ONE).contains(&slip),
            "Invalid slippage"
        );
        let mut instruments = BTreeMap::new();
        let mut fees = BTreeMap::new();
        for (payload, rate) in specs {
            let contract: CryptoPerpetual = serde_json::from_str(&payload)?;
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
        let mut engine = venue::engine(&contracts)?;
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
            slip,
            commands,
            groups: BTreeMap::new(),
            reasons: BTreeMap::new(),
            group: 0,
            last: None,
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
        venue::quote(
            instrument,
            Price::from_decimal(Decimal::from_str_exact(price)?)?,
            self.slip,
            time,
        )
    }

    fn rebalance(
        &mut self,
        time: u64,
        prices: Prices,
        targets: Prices,
        reason: &str,
    ) -> Result<Option<bool>> {
        ensure!(time < u64::MAX, "Timestamp out of range");
        let open = self.open();
        if open
            .keys()
            .chain(targets.keys())
            .any(|s| !prices.contains_key(s))
        {
            return Ok(None);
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
                return Ok(None);
            };
            if (qty.as_decimal() * i.multiplier.as_decimal() * price - target.abs()).abs()
                > target.abs() / Decimal::TEN
            {
                return Ok(None);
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
            self.reasons
                .insert((p.instrument_id, p.ts_opened.as_u64()), reason.to_string());
        }
        let entered = !entries.is_empty();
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
        let actual = self.open();
        ensure!(
            actual.len() == expected.len()
                && actual
                    .iter()
                    .all(|(symbol, p)| expected.get(symbol) == Some(&p.signed_qty)),
            "Incomplete portfolio rebalance"
        );
        Ok(Some(entered))
    }

    fn rows(&mut self) -> Result<String> {
        let cache = self.engine.kernel_mut().cache();
        let cache = cache.borrow();
        let mut positions = cache.position_snapshots(None, None);
        positions.extend(
            cache
                .positions_closed(None, None, None, None, None)
                .iter()
                .map(|p| (**p).clone()),
        );
        positions.sort_by_key(|p| (p.ts_closed, p.instrument_id));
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
        Ok(serde_json::to_string(&rows)?)
    }

    fn settlement(&mut self, time: u64, values: BTreeMap<String, (String, String)>) -> Result<()> {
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
    fn new(specs: Vec<(String, String)>, slippage: &str) -> PyResult<Self> {
        Self::build(specs, slippage).map_err(invalid)
    }

    fn apply(
        &mut self,
        time: u64,
        prices: Prices,
        targets: Prices,
        reason: &str,
    ) -> PyResult<Option<bool>> {
        self.rebalance(time, prices, targets, reason)
            .map_err(invalid)
    }

    fn opened(&mut self) -> BTreeMap<String, u64> {
        self.open()
            .into_iter()
            .map(|(s, p)| (s, p.ts_opened.as_u64() / NS))
            .collect()
    }

    fn holdings(&mut self) -> Vec<(String, String, String)> {
        self.open()
            .into_iter()
            .map(|(symbol, position)| {
                let quantity = position.signed_qty * position.multiplier.as_decimal();
                (
                    symbol,
                    quantity.to_string(),
                    position.avg_px_open.to_string(),
                )
            })
            .collect()
    }

    fn trades(&mut self) -> PyResult<String> {
        self.rows().map_err(invalid)
    }

    fn settle(&mut self, time: u64, values: BTreeMap<String, (String, String)>) -> PyResult<()> {
        self.settlement(time, values).map_err(invalid)
    }

    fn mark(&mut self, time: u64, prices: Prices) -> PyResult<String> {
        if !prices.is_empty() {
            let data = prices
                .iter()
                .map(|(symbol, price)| self.tick(symbol, price, time).map(Data::Quote))
                .collect::<Result<Vec<_>>>()
                .map_err(invalid)?;
            self.observe(time, data).map_err(invalid)?;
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
            return Err(PyValueError::new_err("Incomplete portfolio valuation"));
        }
        equity
            .get(&currency)
            .map(|m| m.as_decimal().normalize().to_string())
            .ok_or_else(|| PyValueError::new_err("No portfolio equity"))
    }

    fn finish(&mut self) -> PyResult<String> {
        if !self.open().is_empty() {
            return Err(PyValueError::new_err("Outstanding exposure"));
        }
        self.engine.end().map_err(invalid)?;
        let i = self
            .instruments
            .values()
            .next()
            .expect("Nonempty instruments");
        let balance = self
            .engine
            .kernel_mut()
            .cache()
            .borrow()
            .account_for_venue(&i.id.venue)
            .and_then(|account| account.balance_total(Some(i.settlement_currency)))
            .ok_or_else(|| PyValueError::new_err("Missing USDT balance"))?;
        Ok(balance.as_decimal().normalize().to_string())
    }

    fn dispose(&mut self) {
        self.engine.dispose();
    }
}
