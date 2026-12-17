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

//! Feed dated observations to Nautilus and project the resulting account into a desk report.

use std::{cell::RefCell, collections::BTreeMap, rc::Rc};

use anyhow::{Context, Result, ensure};
use gate_manager::venue::{self, NS};
use nautilus_backtest::engine::BacktestEngine;
use nautilus_core::UnixNanos;
use nautilus_model::{
    data::{Bar, Data, FundingRateUpdate, MarkPriceUpdate},
    enums::OrderSide,
    instruments::CryptoPerpetual,
};
use pyo3::{exceptions::PyValueError, prelude::*};
use rust_decimal::Decimal;
use serde_json::{Value, json};

use crate::strategy::Pullback;

pub(crate) use gate_manager::RSI_STEP as STEP;

#[derive(Debug, Default)]
pub(crate) struct Trace {
    pub(crate) blocks: u64,
    pub(crate) depleted_at: Option<u64>,
    pub(crate) exits: BTreeMap<UnixNanos, &'static str>,
    pub(crate) failure: Option<String>,
    curve: Vec<Value>,
}

impl Trace {
    pub(crate) fn sample(&mut self, t: u64, equity: Decimal, rsi: Option<f64>) {
        self.curve
            .push(json!({"t": t, "c": equity.to_string(), "rsi": rsi.map(|v| v.to_string())}));
    }
}

struct Replay {
    instrument: CryptoPerpetual,
    bars: Vec<Bar>,
    marks: Vec<MarkPriceUpdate>,
    rates: Vec<FundingRateUpdate>,
    start: u64,
    fee: Decimal,
    slip: Decimal,
}

impl Replay {
    fn run(self) -> Result<Value> {
        let Self {
            instrument,
            bars,
            marks,
            rates,
            start,
            fee,
            slip,
        } = self;
        ensure!(
            fee >= Decimal::ZERO && slip >= Decimal::ZERO && slip < Decimal::ONE,
            "Invalid trading costs"
        );
        let first = bars.first().context("No candle history")?;
        let bar_type = first.bar_type;
        let mut previous_close = first.open;
        let mut clock = first
            .ts_event
            .as_u64()
            .checked_sub(STEP * NS)
            .context("Invalid first bar")?;
        let end = bars.last().context("Missing final bar")?.ts_event.as_u64() / NS;
        ensure!(
            start < end && clock < start * NS && start.is_multiple_of(STEP),
            "Invalid replay window or missing warm-up"
        );
        let mut engine = venue::engine(&[(&instrument, fee)], Decimal::from(venue::CAPITAL))?;
        let trace = Rc::new(RefCell::new(Trace::default()));
        engine.add_strategy(Pullback::new(
            instrument.clone(),
            bar_type,
            start,
            end,
            trace.clone(),
        ))?;
        // Bound the expanded quote stream for multi-year scenarios on the NAS.
        const CHUNK: usize = 2_048;
        let mut data = Vec::with_capacity(CHUNK * 5);
        let mut settlements = BTreeMap::new();
        ensure!(marks.len() == rates.len(), "Missing settlement evidence");
        for (mark, rate) in marks.into_iter().zip(rates) {
            ensure!(
                mark.instrument_id == instrument.id
                    && rate.instrument_id == instrument.id
                    && mark.ts_event == rate.ts_event
                    && mark.value.as_decimal() > Decimal::ZERO
                    && rate.next_funding_ns == Some(mark.ts_event)
                    && mark.ts_init == mark.ts_event
                    && rate.ts_init == rate.ts_event
                    && (start * NS..end * NS).contains(&rate.ts_event.as_u64())
                    && settlements.insert(rate.ts_event, (mark, rate)).is_none(),
                "Invalid or duplicate settlement"
            );
        }
        let mut payments = settlements.into_iter().peekable();
        let count = bars.len();
        for (index, bar) in bars.into_iter().enumerate() {
            let traded = bar.volume.is_positive();
            ensure!(
                bar.instrument_id() == instrument.id
                    && bar.bar_type == bar_type
                    && Some(bar.ts_event.as_u64()) == clock.checked_add(STEP * NS)
                    && bar.ts_init == bar.ts_event
                    && (traded
                        || (bar.open == previous_close
                            && bar.high == previous_close
                            && bar.low == previous_close
                            && bar.close == previous_close))
                    && bar.low.as_decimal() > Decimal::ZERO,
                "Missing or invalid candle at {}",
                clock / NS
            );
            previous_close = bar.close;
            if clock >= start * NS && traded {
                data.push(Data::Quote(venue::quote(
                    &instrument,
                    bar.open,
                    slip,
                    clock + 1,
                )?));
                data.push(Data::Quote(venue::quote(
                    &instrument,
                    bar.low,
                    slip,
                    clock + 100 * NS,
                )?));
                data.push(Data::Quote(venue::quote(
                    &instrument,
                    bar.high,
                    slip,
                    clock + 200 * NS,
                )?));
            }
            // A quiet bar advances the indicators and funding clock. Only the
            // synthetic terminal liquidation can use a carried closing price.
            if clock >= start * NS && (traded || index + 1 == count) {
                data.push(Data::Quote(venue::quote(
                    &instrument,
                    bar.close,
                    slip,
                    clock + STEP * NS - 1,
                )?));
            }
            // A boundary and its completed bar must stay in the same batch.
            while let Some((_, (mark, rate))) = payments.next_if(|(time, _)| *time <= bar.ts_event)
            {
                data.push(Data::MarkPrice(mark));
                data.push(Data::FundingRate(rate));
            }
            clock += STEP * NS;
            data.push(Data::Bar(bar));
            let more = index + 1 < count;
            if !more || (index + 1).is_multiple_of(CHUNK) {
                engine.add_data(std::mem::take(&mut data), None, true, true)?;
                engine.run(None, None, None, more)?;
                engine.clear_data();
            }
        }
        let result = report(&mut engine, &instrument, &trace.borrow(), start, end);
        engine.dispose();
        result
    }
}

fn report(
    engine: &mut BacktestEngine,
    instrument: &CryptoPerpetual,
    trace: &Trace,
    start: u64,
    end: u64,
) -> Result<Value> {
    if let Some(reason) = &trace.failure {
        anyhow::bail!("Order failed: {reason}");
    }
    let (balance, positions) =
        venue::final_account(engine, instrument, Decimal::from(venue::CAPITAL))?;
    let mut trades = vec![];
    let mut snapshots = BTreeMap::new();
    let symbol = instrument.raw_symbol.to_string();
    for position in positions {
        let opened = position.ts_opened.as_u64() / NS;
        let closed = position.ts_closed.context("Position not closed")?.as_u64() / NS;
        let long = position.entry == OrderSide::Buy;
        let quantity = position.peak_qty.as_decimal() * position.multiplier.as_decimal();
        let price = position.avg_px_open;
        let reason = trace
            .exits
            .get(&position.ts_opened)
            .context("Missing exit decision")?;
        trades.push(venue::trade(&position, &symbol, reason)?);
        snapshots.insert(opened, json!([{"symbol":symbol,"quantity":if long {quantity.to_string()} else {(-quantity).to_string()},"price":price.to_string()}]));
        snapshots.insert(closed, json!([]));
    }
    ensure!(
        trace.curve.first().is_some_and(|row| row["t"] == start)
            && trace
                .curve
                .last()
                .is_some_and(|row| row["t"] == end && row["c"] == balance.to_string()),
        "Incomplete portfolio snapshots"
    );
    let holdings: Vec<_> = snapshots
        .into_iter()
        .map(|(t, rows)| json!({"t": t, "positions": rows}))
        .collect();
    Ok(json!({
        "curve":trace.curve, "trades":trades,"shock_blocks":trace.blocks, "depleted_at":trace.depleted_at,
        "position_snapshots":holdings, "trend_rsi":trace.curve.last().map(|row| &row["rsi"]),
        "engine":"NautilusTrader BacktestEngine", "report_version":2,
        "fill_model":"Synthetic L1 open-low-high-close, one maximum order per side, outward tick rounding",
    }))
}

#[pyfunction]
pub(crate) fn replay(
    instrument: CryptoPerpetual,
    bars: Vec<Bar>,
    marks: Vec<MarkPriceUpdate>,
    rates: Vec<FundingRateUpdate>,
    start: u64,
    fee: &str,
    slip: &str,
) -> PyResult<String> {
    let request = Replay {
        instrument,
        bars,
        marks,
        rates,
        start,
        fee: Decimal::from_str_exact(fee).map_err(|e| PyValueError::new_err(e.to_string()))?,
        slip: Decimal::from_str_exact(slip).map_err(|e| PyValueError::new_err(e.to_string()))?,
    };
    request
        .run()
        .map(|value| value.to_string())
        .map_err(|e| PyValueError::new_err(format!("{e:#}")))
}
