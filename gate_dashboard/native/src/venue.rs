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

//! Shared venue, sizing and closed-position projection for the historical strategies.

use anyhow::{Context, Result, ensure};
use nautilus_backtest::{
    config::{BacktestEngineConfig, SimulatedVenueConfig},
    engine::BacktestEngine,
};
use nautilus_execution::models::fee::{FeeModelAny, MakerTakerFeeModel};
use nautilus_model::{
    accounts::Account,
    data::QuoteTick,
    enums::{AccountType, BookType, OmsType, OrderSide, PositionAdjustmentType},
    fees::MakerTakerFeeRates,
    instruments::{CryptoPerpetual, Instrument, InstrumentAny},
    position::Position,
    types::{Money, Price, Quantity},
};
use rust_decimal::Decimal;
use serde_json::{Value, json};

pub const NS: u64 = 1_000_000_000;
pub const CAPITAL: u64 = 10_000;
pub const LEG_CAP: u64 = 1_000;

pub fn engine(
    contracts: &[(&CryptoPerpetual, Decimal)],
    capital: Decimal,
) -> Result<BacktestEngine> {
    let (instrument, _) = contracts.first().context("Missing Gate instruments")?;
    let currency = instrument.settlement_currency;
    let balance = Money::from_decimal(capital, currency)?;
    ensure!(
        capital > Decimal::ZERO && balance.as_decimal() == capital,
        "Invalid starting balance"
    );
    let venue = instrument.id.venue;
    let mut model = MakerTakerFeeModel::zero();
    for (contract, fee) in contracts {
        ensure!(
            contract.id.venue == venue
                && contract.settlement_currency == currency
                && currency.to_string() == "USDT"
                && !contract.is_inverse,
            "Expected a linear USDT perpetual"
        );
        ensure!(*fee >= Decimal::ZERO, "Invalid fee");
        model.set_override(contract.id, MakerTakerFeeRates::new(*fee, *fee));
    }
    let mut config = BacktestEngineConfig {
        bypass_logging: true,
        run_analysis: false,
        ..Default::default()
    };
    // Marks in this historical feed are settlement snapshots only. Prefer the
    // current executable quote for equity even after the first funding payment.
    config
        .portfolio
        .get_or_insert_with(Default::default)
        .use_mark_prices = false;
    let mut engine = BacktestEngine::new(config)?;
    engine.add_venue(
        SimulatedVenueConfig::builder()
            .venue(venue)
            .oms_type(OmsType::Netting)
            .account_type(AccountType::Margin)
            .book_type(BookType::L1_MBP)
            .starting_balances(vec![balance])
            .base_currency(currency)
            .fee_model(FeeModelAny::MakerTaker(model).into())
            .bar_execution(false)
            .trade_execution(false)
            .liquidity_consumption(true)
            .build()?,
    )?;

    for (contract, _) in contracts {
        engine.add_instrument(&InstrumentAny::CryptoPerpetual((*contract).clone()))?;
    }
    Ok(engine)
}

pub fn size(
    instrument: &CryptoPerpetual,
    price: Decimal,
    amount: Decimal,
) -> Result<Option<Quantity>> {
    ensure!(price > Decimal::ZERO, "Invalid sizing price");
    let max = instrument
        .max_quantity
        .context("Missing order maximum")?
        .as_decimal();
    let min = instrument
        .min_quantity
        .context("Missing order minimum")?
        .as_decimal();
    let cap = price
        .checked_mul(instrument.multiplier.as_decimal())
        .and_then(|unit| amount.checked_div(unit))
        .context("Invalid contract value")?;
    if cap < min {
        return Ok(None);
    }
    let quantity = instrument.try_make_qty_from_decimal(cap.min(max), Some(true))?;
    ensure!(
        quantity.as_decimal() * instrument.multiplier.as_decimal() * price <= amount,
        "Order exceeds notional cap"
    );
    Ok(Some(quantity))
}

// With bars alone there is no observed spread or depth. Publish a deterministic
// synthetic BBO, rounding each side outwards to the instrument price increment.
pub fn quote(
    instrument: &CryptoPerpetual,
    price: Price,
    slip: Decimal,
    time: u64,
) -> Result<QuoteTick> {
    ensure!(
        (price.as_decimal() % instrument.price_increment.as_decimal()).is_zero(),
        "Unrepresentable quote at {time}"
    );
    historical_quote(instrument, price, slip, time)
}

/// Values existing positions without offering liquidity at the minimum price.
pub(crate) fn valuation_quote(
    instrument: &CryptoPerpetual,
    mid: Decimal,
    slip: Decimal,
    time: u64,
) -> Result<QuoteTick> {
    let tick = instrument.price_increment.as_decimal();

    if mid == tick && slip > Decimal::ZERO && slip < Decimal::ONE {
        // At one tick any positive half-spread rounds the bid to zero and the ask
        // to two ticks. Keep the observed price for long valuation only.
        let empty = Quantity::zero(instrument.size_precision);
        return QuoteTick::new_checked(
            instrument.id,
            instrument.price_increment,
            Price::from_decimal_dp(tick * Decimal::TWO, instrument.price_precision)?,
            empty,
            empty,
            time.into(),
            time.into(),
        );
    }

    historical_quote(instrument, Price::from_decimal(mid)?, slip, time)
}

/// Preserves the observed midpoint when an older candle predates a tick change.
/// Only the synthetic executable prices have to lie on the catalog grid.
pub fn historical_quote(
    instrument: &CryptoPerpetual,
    price: Price,
    slip: Decimal,
    time: u64,
) -> Result<QuoteTick> {
    let tick = instrument.price_increment.as_decimal();
    let mid = price.as_decimal();
    let offset = mid * slip;
    let bid = ((mid - offset) / tick).floor() * tick;
    let ask = ((mid + offset) / tick).ceil() * tick;
    ensure!(
        bid > Decimal::ZERO && bid <= mid && ask >= mid,
        "Unrepresentable quote at {time} for {} (mid {mid}, tick {tick}, bid {bid}, ask {ask})",
        instrument.raw_symbol
    );
    // A whole-number limit can have less precision than the contract step.
    // The matching engine requires both quote sizes at instrument precision.
    let limit = instrument
        .max_quantity
        .context("Missing quote size")?
        .as_decimal();
    let size = Quantity::from_decimal_dp(limit, instrument.size_precision)?;
    ensure!(size.as_decimal() == limit, "Unrepresentable quote size");
    QuoteTick::new_checked(
        instrument.id,
        Price::from_decimal_dp(bid, instrument.price_precision)?,
        Price::from_decimal_dp(ask, instrument.price_precision)?,
        size,
        size,
        time.into(),
        time.into(),
    )
}

/// Include snapshots of earlier netting cycles as well as the last closed position.
pub fn closed_positions(engine: &mut BacktestEngine) -> Vec<Position> {
    let cache = engine.kernel_mut().cache();
    let cache = cache.borrow();
    let mut positions = cache.position_snapshots(None, None);
    positions.extend(
        cache
            .positions_closed(None, None, None, None, None)
            .into_iter()
            .map(|p| (*p).clone()),
    );
    positions.sort_by_key(|p| (p.ts_closed, p.instrument_id));
    positions
}

/// Reconcile the native account before publishing any base or stress result.
pub fn final_account(
    engine: &mut BacktestEngine,
    instrument: &CryptoPerpetual,
    capital: Decimal,
) -> Result<(Decimal, Vec<Position>)> {
    let positions = closed_positions(engine);
    let cache = engine.kernel_mut().cache();
    let cache = cache.borrow();
    ensure!(
        cache.positions_open_count(None, None, None, None, None) == 0
            && cache.orders_open_count(None, None, None, None, None) == 0
            && cache.orders_inflight_count(None, None, None, None, None) == 0,
        "Incomplete run with outstanding risk"
    );
    let balance = cache
        .account_for_venue(&instrument.id.venue)
        .context("Missing Gate account")?
        .balance_total(Some(instrument.settlement_currency))
        .context("Missing USDT balance")?
        .as_decimal();
    let mut realized = Decimal::ZERO;
    for position in &positions {
        realized += position
            .realized_pnl
            .context("Missing realized P&L")?
            .as_decimal();
    }
    ensure!(
        realized == balance - capital,
        "Venue balance and positions disagree"
    );
    Ok((balance, positions))
}

pub fn trade(position: &Position, symbol: &str, reason: &str) -> Result<Value> {
    let opened = position.ts_opened.as_u64() / NS;
    let closed = position.ts_closed.context("Position not closed")?.as_u64() / NS;
    let long = position.entry == OrderSide::Buy;
    let fee = position
        .commissions
        .values()
        .map(|m| m.as_decimal())
        .sum::<Decimal>();
    let mut funding = Decimal::ZERO;
    let mut adjustments = Vec::new();
    for event in &position.adjustments {
        if event.adjustment_type == PositionAdjustmentType::Funding {
            let amount = event
                .pnl_change
                .context("Missing funding amount")?
                .as_decimal();
            funding += amount;
            adjustments
                .push(json!({"t": event.ts_event.as_u64()/NS, "amount": amount.to_string()}));
        }
    }
    let net = position
        .realized_pnl
        .context("Missing realized P&L")?
        .as_decimal();
    let quantity = position.peak_qty.as_decimal() * position.multiplier.as_decimal();
    let price = position.avg_px_open;
    let exit = position.avg_px_close.context("Missing closing price")?;
    Ok(json!({
        "symbol":symbol, "side": if long {"Long"} else {"Short"}, "reason":reason,
        "opened":opened, "closed":closed, "quantity":quantity.to_string(),
        "contracts":position.peak_qty.to_string(), "entry":price.to_string(), "exit":exit.to_string(),
        "gross": (net + fee - funding).to_string(), "net": net.to_string(),
        "fee": fee.to_string(), "funding": funding.to_string(), "funding_postings": adjustments,
        "volume": ((price+exit)*quantity).to_string(),
    }))
}
