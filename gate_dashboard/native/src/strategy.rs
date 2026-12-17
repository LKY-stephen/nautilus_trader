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

//! Decisions for the five-minute Gate pullback. Only the venue may fill an order.

use std::{cell::RefCell, collections::VecDeque, rc::Rc};

use anyhow::{Context, Result, ensure};
use nautilus_common::actor::DataActor;
use nautilus_indicators::momentum::rsi::RelativeStrengthIndex;
use nautilus_model::{
    accounts::Account,
    data::{Bar, BarType, QuoteTick},
    enums::OrderSide,
    events::{OrderDenied, OrderRejected, PositionClosed},
    identifiers::StrategyId,
    instruments::CryptoPerpetual,
};
use nautilus_trading::{
    nautilus_strategy,
    strategy::{Strategy, StrategyConfig, StrategyCore},
};
use rust_decimal::Decimal;

use crate::replay::{STEP, Trace};
use gate_manager::venue::{self, NS};

const HOUR: u64 = 3600;
const LOOKBACK: usize = 14;
const WINDOW: usize = 24;

/// Compare the current range with the preceding observations only.
fn volatile(range: Decimal, history: impl ExactSizeIterator<Item = Decimal>) -> bool {
    history.len() < WINDOW
        || range
            > Decimal::new(3, 3)
                .max(history.sum::<Decimal>() * Decimal::from(3) / Decimal::from(WINDOW))
}

#[derive(Debug)]
pub(crate) struct Pullback {
    core: StrategyCore,
    instrument: CryptoPerpetual,
    bar_type: BarType,
    start: u64,
    end: u64,
    scalp: RelativeStrengthIndex,
    trend: RelativeStrengthIndex,
    ranges: VecDeque<Decimal>,
    shock_until: u64,
    entry: Option<(OrderSide, Decimal, u64)>,
    exit: Option<&'static str>,
    check_balance: bool,
    trace: Rc<RefCell<Trace>>,
}

impl Pullback {
    pub(crate) fn new(
        instrument: CryptoPerpetual,
        bar_type: BarType,
        start: u64,
        end: u64,
        trace: Rc<RefCell<Trace>>,
    ) -> Self {
        Self {
            core: StrategyCore::new(StrategyConfig {
                strategy_id: Some(StrategyId::from("GATE_RSI-001")),
                order_id_tag: Some("001".to_owned()),
                ..Default::default()
            }),
            instrument,
            bar_type,
            start,
            end,
            scalp: RelativeStrengthIndex::new(LOOKBACK, None),
            trend: RelativeStrengthIndex::new(LOOKBACK, None),
            ranges: VecDeque::with_capacity(WINDOW),
            shock_until: 0,
            entry: None,
            exit: None,
            check_balance: false,
            trace,
        }
    }

    fn sample(&self, t: u64) -> Result<()> {
        let id = self
            .cache()
            .account_id(&self.instrument.id.venue)
            .context("Missing Gate account")?;
        let snapshot = self
            .portfolio()
            .build_snapshot(&id)
            .context("Missing portfolio snapshot")?;
        ensure!(
            !snapshot.is_stale && snapshot.unpriced_instruments.is_empty(),
            "Incomplete portfolio valuation at {t}"
        );
        let equity = snapshot
            .total_equity
            .iter()
            .find(|m| m.currency == self.instrument.settlement_currency)
            .context("Missing USDT equity")?
            .as_decimal();
        self.trace.borrow_mut().sample(
            t,
            equity,
            self.trend.initialized.then_some(self.trend.value),
        );
        Ok(())
    }

    fn enter(&mut self, quote: &QuoteTick, side: OrderSide, close: Decimal) -> Result<()> {
        let bid = quote.bid_price.as_decimal();
        let ask = quote.ask_price.as_decimal();
        let mid = (bid + ask) / Decimal::TWO;
        if (mid - close).abs() > close * Decimal::new(3, 3) {
            self.trace.borrow_mut().blocks += 1;
            return Ok(());
        }
        let price = if side == OrderSide::Buy { ask } else { bid };
        let Some(quantity) = venue::size(&self.instrument, price, Decimal::from(venue::LEG_CAP))?
        else {
            return Ok(());
        };
        let order = self.order().market(
            self.instrument.id,
            side,
            quantity,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        );
        self.submit_order(order, None, None, None)
    }
}

nautilus_strategy!(Pullback, {
    fn on_position_closed(&mut self, _event: PositionClosed) {
        self.check_balance = true;
    }

    fn on_order_denied(&mut self, event: OrderDenied) {
        self.trace.borrow_mut().failure = Some(event.reason.to_string());
    }

    fn on_order_rejected(&mut self, event: OrderRejected) {
        self.trace.borrow_mut().failure = Some(event.reason.to_string());
    }
});

impl DataActor for Pullback {
    fn on_start(&mut self) -> Result<()> {
        self.subscribe_bars(self.bar_type, None, None);
        self.subscribe_quotes(self.instrument.id, None, None);
        Ok(())
    }

    fn on_bar(&mut self, bar: &Bar) -> Result<()> {
        let t = bar.ts_event.as_u64() / NS;
        let previous = self.scalp.initialized.then_some(self.scalp.value);
        self.scalp.update_raw(bar.close.as_f64());
        if t.is_multiple_of(HOUR) {
            self.trend.update_raw(bar.close.as_f64());
        }
        let range = (bar.high.as_decimal() - bar.low.as_decimal()) / bar.open.as_decimal();
        let volatile = volatile(range, self.ranges.iter().copied());
        if self.ranges.len() == WINDOW {
            self.ranges.pop_front();
        }
        self.ranges.push_back(range);
        if volatile {
            self.shock_until = t + 3 * STEP;
        }
        if t < self.start {
            return Ok(());
        }
        self.sample(t)?;
        if self.trace.borrow().depleted_at.is_some() {
            return Ok(());
        }
        if self.check_balance {
            self.check_balance = false;
            let balance = self
                .cache()
                .account_for_venue(&self.instrument.id.venue)
                .and_then(|account| {
                    account.balance_total(Some(self.instrument.settlement_currency))
                })
                .context("Missing USDT balance")?;
            if balance.as_decimal() <= Decimal::ZERO {
                self.trace.borrow_mut().depleted_at = Some(t);
                return Ok(());
            }
        }
        if !self.trend.initialized || t >= self.end {
            return Ok(());
        }
        let trend = self.trend.value;
        let positions =
            self.cache()
                .positions_open(None, Some(&self.instrument.id), None, None, None);
        if let Some(position) = positions.first() {
            if volatile {
                self.exit = Some("Volatility exit");
            } else if (position.is_long() && trend < 55.0) || (position.is_short() && trend > 45.0)
            {
                self.exit = Some("Trend exit");
            }
        } else if let Some(prev) = previous {
            let side = if trend >= 55.0 && prev <= 45.0 && self.scalp.value > 45.0 {
                OrderSide::Buy
            } else if trend <= 45.0 && prev >= 55.0 && self.scalp.value < 55.0 {
                OrderSide::Sell
            } else {
                return Ok(());
            };
            if t < self.shock_until {
                self.trace.borrow_mut().blocks += 1;
            } else {
                self.entry = Some((side, bar.close.as_decimal(), t));
            }
        }
        Ok(())
    }

    fn on_quote(&mut self, quote: &QuoteTick) -> Result<()> {
        let now = quote.ts_event.as_u64();
        if now < self.start * NS {
            return Ok(());
        }
        let entry = self.entry.take();
        let positions =
            self.cache()
                .positions_open(None, Some(&self.instrument.id), None, None, None);
        let Some(position) = positions.first() else {
            if let Some((side, close, decision)) = entry
                && now > decision * NS
                && now < (decision + STEP) * NS
                && now + 1 < self.end * NS
            {
                self.enter(quote, side, close)?;
            }
            return Ok(());
        };
        let open = position.avg_px_open;
        let change = if position.is_long() {
            quote.bid_price.as_decimal() - open
        } else {
            open - quote.ask_price.as_decimal()
        };
        let opened = position.ts_opened.as_u64() / NS;
        let reason = if let Some(reason) = self.exit.take() {
            reason
        } else if change <= -open * Decimal::new(3, 3) {
            "Stop"
        } else if change >= open * Decimal::new(45, 4) {
            "Target"
        } else if now + 1 >= self.end * NS {
            "End of data"
        } else if now + 1 >= (opened + 6 * STEP) * NS {
            "Time limit"
        } else {
            return Ok(());
        };
        self.trace
            .borrow_mut()
            .exits
            .insert(position.ts_opened, reason);
        self.close_position(position, None, None, None, Some(true), None, None)
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::*;

    #[rstest]
    fn test_shock_filter_uses_only_previous_ranges() {
        let quiet = Decimal::new(2, 3);
        let ranges = [quiet; 24];
        assert!(volatile(quiet, ranges[..23].iter().copied()));
        assert!(!volatile(quiet, ranges.into_iter()));
        assert!(volatile(Decimal::new(4, 2), ranges.into_iter()));
    }
}
