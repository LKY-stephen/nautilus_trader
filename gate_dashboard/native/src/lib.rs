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

//! Own the ordered comparison queue. Python handles asynchronous pipes and SQLite I/O.

mod targets;
pub mod venue;

use nautilus_model::{instruments::CryptoPerpetual, types::Currency};
use rust_decimal::Decimal;
use std::collections::{HashMap, HashSet};

use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyDict, PyList},
};

type Plan = (Vec<String>, String, HashMap<String, String>);

#[derive(Debug)]
enum Status {
    Queued,
    Running,
    Completed(Py<PyDict>),
    Failed(String),
    Stopped,
}

#[derive(Debug)]
struct Item {
    args: Vec<String>,
    label: String,
    options: HashMap<String, String>,
    status: Status,
}

#[pyclass(module = "_gate_manager")]
struct Comparison {
    id: String,
    created: u64,
    scenario: String,
    items: Vec<Item>,
    workers: usize,
    stopping: bool,
}

#[pymethods]
impl Comparison {
    #[new]
    #[pyo3(signature = (id, created, scenario, plans, workers=1))]
    fn new(
        id: String,
        created: u64,
        scenario: String,
        plans: Vec<Plan>,
        workers: usize,
    ) -> PyResult<Self> {
        if workers == 0 {
            return Err(PyValueError::new_err("Expected at least one worker"));
        }
        let mut seen = HashSet::new();
        let mut items = Vec::with_capacity(plans.len());
        for (args, label, options) in plans {
            if args.get(1) != Some(&scenario) || args[0].is_empty() || !seen.insert(args[0].clone())
            {
                return Err(PyValueError::new_err(
                    "Duplicate variant or invalid scenario",
                ));
            }
            items.push(Item {
                args,
                label,
                options,
                status: Status::Queued,
            });
        }
        if items.is_empty() {
            return Err(PyValueError::new_err("Empty comparison"));
        }
        Ok(Self {
            id,
            created,
            scenario,
            items,
            workers,
            stopping: false,
        })
    }

    fn next_run(&mut self) -> PyResult<Option<Vec<String>>> {
        if self.stopping {
            return Ok(None);
        }
        let running = self
            .items
            .iter()
            .filter(|item| matches!(item.status, Status::Running))
            .count();
        if running >= self.workers {
            return Err(PyValueError::new_err("Worker already assigned"));
        }
        let Some(item) = self
            .items
            .iter_mut()
            .find(|item| matches!(item.status, Status::Queued))
        else {
            return Ok(None);
        };
        item.status = Status::Running;
        Ok(Some(item.args.clone()))
    }

    fn complete(&mut self, report: &Bound<'_, PyDict>) -> PyResult<()> {
        // Store only the summary. Reports can contain many years of positions.
        let row = PyDict::new(report.py());
        for key in ["id", "net", "drawdown", "trade_count"] {
            row.set_item(key, report.as_any().get_item(key)?)?;
        }
        let performance = report.as_any().get_item("performance")?;
        row.set_item("return", performance.get_item("return")?)?;
        row.set_item("performance", performance.cast::<PyDict>()?.copy()?)?;
        if let Some(value) = report.get_item("drawdown_stop_at")?
            && !value.is_none()
        {
            row.set_item("drawdown_stop_at", value)?;
        }
        let strategy = report.as_any().get_item("strategy")?.extract::<String>()?;
        self.finish(&strategy, Status::Completed(row.unbind()))
    }

    fn fail(&mut self, strategy: &str, reason: String) -> PyResult<()> {
        self.finish(strategy, Status::Failed(reason))
    }

    fn stop(&mut self) {
        self.stopping = true;
        for item in &mut self.items {
            if matches!(item.status, Status::Queued) {
                item.status = Status::Stopped;
            }
        }
    }

    fn stopped(&mut self, strategy: &str) -> PyResult<()> {
        self.stop();
        self.finish(strategy, Status::Stopped)
    }

    fn snapshot<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let batch = PyDict::new(py);
        batch.set_item("id", &self.id)?;
        batch.set_item("created", self.created)?;
        batch.set_item("scenario", &self.scenario)?;
        batch.set_item("workers", self.workers)?;
        let items = PyList::empty(py);
        for item in &self.items {
            let row = PyDict::new(py);
            row.set_item("strategy", &item.args[0])?;
            row.set_item("symbol", &item.label)?;
            row.set_item("options", &item.options)?;
            let state = match &item.status {
                Status::Queued => "queued",
                Status::Running => "running",
                Status::Completed(summary) => {
                    row.update(summary.bind(py).as_mapping())?;
                    "completed"
                }
                Status::Failed(reason) => {
                    row.set_item("error", reason)?;
                    "failed"
                }
                Status::Stopped => "stopped",
            };
            row.set_item("state", state)?;
            items.append(row)?;
        }
        batch.set_item("items", items)?;
        let state = if self
            .items
            .iter()
            .any(|item| matches!(item.status, Status::Running | Status::Queued))
        {
            "running"
        } else if self.stopping {
            "stopped"
        } else if self
            .items
            .iter()
            .all(|i| matches!(i.status, Status::Failed(_)))
        {
            "failed"
        } else {
            "completed"
        };
        batch.set_item("state", state)?;
        Ok(batch)
    }
}

impl Comparison {
    fn finish(&mut self, strategy: &str, status: Status) -> PyResult<()> {
        let item = self
            .items
            .iter_mut()
            .find(|item| item.args[0] == strategy && matches!(item.status, Status::Running))
            .ok_or_else(|| PyValueError::new_err("No run in progress"))?;
        item.status = status;
        Ok(())
    }
}

/// Duration of a pullback bar in seconds.
pub const RSI_STEP: u64 = 300;

/// Standalone scripts can have a different Nautilus extension loaded. Recreate
/// the instrument once in this runtime without crossing PyO3 type registries.
#[pyfunction]
fn import_perpetual(payload: &str, base: &str) -> PyResult<CryptoPerpetual> {
    if base.is_empty() || !base.chars().all(char::is_alphanumeric) {
        return Err(PyValueError::new_err("Invalid Gate base currency"));
    }
    let currency = Currency::get_or_create_crypto(base);
    let contract: CryptoPerpetual =
        serde_json::from_str(payload).map_err(|err| PyValueError::new_err(err.to_string()))?;
    if currency != contract.base_currency {
        return Err(PyValueError::new_err("Gate base currency mismatch"));
    }
    Ok(contract)
}

/// Return signed underlying units for tape consumers using the venue's sizing rules.
#[pyfunction]
fn underlying_size(instrument: CryptoPerpetual, notional: &str, price: &str) -> PyResult<String> {
    let calculate = || -> anyhow::Result<Decimal> {
        let amount = Decimal::from_str_exact(notional)?;
        let price = Decimal::from_str_exact(price)?;
        let Some(size) = venue::size(&instrument, price, amount.abs())? else {
            return Ok(Decimal::ZERO);
        };
        let units = size.as_decimal() * instrument.multiplier.as_decimal();
        Ok(if amount.is_sign_negative() {
            -units
        } else {
            units
        })
    };
    calculate()
        .map(|v| v.to_string())
        .map_err(|err| PyValueError::new_err(err.to_string()))
}

#[pymodule]
fn _gate_manager(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("version", nautilus_core::consts::NAUTILUS_VERSION)?;
    module.add("CAPITAL", venue::CAPITAL)?;
    module.add("LEG_CAP", venue::LEG_CAP)?;
    module.add("RSI_STEP", RSI_STEP)?;
    module.add_function(wrap_pyfunction!(import_perpetual, module)?)?;
    module.add_function(wrap_pyfunction!(underlying_size, module)?)?;
    module.add_class::<Comparison>()?;
    module.add_class::<targets::TargetAccount>()
}

/// Register the same manager used by standalone Python clients.
///
/// Call before initializing the interpreter.
pub fn register() {
    pyo3::append_to_inittab!(_gate_manager);
}

#[cfg(test)]
mod tests {
    use nautilus_model::types::{Price, Quantity};
    use rstest::{fixture, rstest};

    use super::*;

    #[rstest]
    fn test_comparison_matches_out_of_order_results_to_running_variants() {
        Python::initialize();
        Python::attach(|py| {
            let plans = ["a", "b", "c"]
                .into_iter()
                .map(|name| {
                    (
                        vec![name.to_owned(), "1y".to_owned()],
                        name.to_owned(),
                        HashMap::new(),
                    )
                })
                .collect();
            let mut queue = Comparison::new("id".into(), 1, "1y".into(), plans, 2).unwrap();
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "a");
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "b");
            assert!(queue.next_run().is_err());
            assert!(queue.fail("c", "unassigned".into()).is_err());
            queue.fail("b", "bad input".into()).unwrap();
            assert!(queue.fail("b", "duplicate".into()).is_err());
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "c");
            queue.stopped("c").unwrap();
            assert!(queue.next_run().unwrap().is_none());
            let snapshot = queue.snapshot(py).unwrap();
            assert_eq!(
                snapshot
                    .as_any()
                    .get_item("state")
                    .unwrap()
                    .extract::<String>()
                    .unwrap(),
                "running"
            );
            queue.stopped("a").unwrap();
            assert!(matches!(queue.items[0].status, Status::Stopped));
            assert!(matches!(queue.items[1].status, Status::Failed(_)));
            assert!(matches!(queue.items[2].status, Status::Stopped));
        });
    }

    #[rstest]
    fn test_cancel_does_not_restart_or_skip_active_run() {
        Python::initialize();
        Python::attach(|py| {
            let plans = ["a", "b", "c"]
                .into_iter()
                .map(|name| {
                    (
                        vec![name.to_owned(), "14d".to_owned()],
                        name.to_owned(),
                        HashMap::new(),
                    )
                })
                .collect();
            let mut queue = Comparison::new("id".into(), 1, "14d".into(), plans, 1).unwrap();
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "a");
            assert!(queue.next_run().is_err());
            queue.fail("a", "lost worker".to_owned()).unwrap();
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "b");
            queue.stopped("b").unwrap();
            assert!(queue.next_run().unwrap().is_none());
            let snapshot = queue.snapshot(py).unwrap();
            assert_eq!(
                snapshot
                    .get_item("state")
                    .unwrap()
                    .unwrap()
                    .extract::<String>()
                    .unwrap(),
                "stopped"
            );
            assert!(matches!(queue.items[0].status, Status::Failed(_)));
            assert!(matches!(queue.items[2].status, Status::Stopped));
        });
    }

    #[fixture]
    fn contract() -> CryptoPerpetual {
        serde_json::from_str(
            r#"{
            "id":"BTC_USDT-PERP.GATE_IO","raw_symbol":"BTC_USDT","base_currency":"BTC",
            "quote_currency":"USDT","settlement_currency":"USDT","is_inverse":false,
            "price_precision":1,"size_precision":0,"price_increment":"0.1","size_increment":"1",
            "margin_init":"0","margin_maint":"0","multiplier":"0.01","lot_size":"1",
            "max_quantity":"5000","min_quantity":"1","ts_event":1,"ts_init":1
        }"#,
        )
        .unwrap()
    }

    #[rstest]
    fn test_quote_depth_and_sizing_respect_fractional_step(mut contract: CryptoPerpetual) {
        contract.size_increment = Quantity::from("0.1");
        contract.min_quantity = Some(contract.size_increment);
        contract.size_precision = 1;
        let quote = venue::quote(&contract, Price::from("100.0"), Decimal::ZERO, 1).unwrap();
        assert_eq!(quote.ask_size.precision, 1);
        assert_eq!(quote.bid_size.precision, 1);
        assert_eq!(quote.ask_size.as_decimal(), Decimal::from(5000));
        assert_eq!(
            underlying_size(contract.clone(), "-0.59", "100")
                .unwrap()
                .parse::<Decimal>()
                .unwrap(),
            Decimal::new(-5, 3)
        );
        assert!(underlying_size(contract, "1", "0").is_err());
    }

    #[rstest]
    #[case("100.01", "0", "100.0", "100.1")]
    #[case("100.01", "0.0002", "99.9", "100.1")]
    #[case("100.09", "0.0002", "100.0", "100.2")]
    fn test_historical_prices_between_current_ticks(
        contract: CryptoPerpetual,
        #[case] mid: &str,
        #[case] slip: &str,
        #[case] bid: &str,
        #[case] ask: &str,
    ) {
        let quote = venue::historical_quote(
            &contract,
            Price::from(mid),
            Decimal::from_str_exact(slip).unwrap(),
            1,
        )
        .unwrap();

        assert_eq!(quote.bid_price, Price::from(bid));
        assert_eq!(quote.ask_price, Price::from(ask));
        assert!(venue::historical_quote(&contract, Price::from("0.01"), Decimal::ZERO, 1).is_err());
    }

    #[rstest]
    fn test_one_tick_valuation_has_no_executable_depth(contract: CryptoPerpetual) {
        let tick = contract.price_increment;
        let slip = Decimal::new(2, 4);
        let mark = venue::valuation_quote(&contract, tick.as_decimal(), slip, 1).unwrap();

        assert_eq!(mark.bid_price, tick);
        assert_eq!(mark.ask_price, Price::from("0.2"));
        assert!(mark.bid_size.is_zero() && mark.ask_size.is_zero());
        assert!(venue::historical_quote(&contract, tick, slip, 1).is_err());
        assert!(venue::valuation_quote(&contract, Decimal::new(9, 2), slip, 1).is_err());
    }

    #[rstest]
    fn test_spread_rounds_outward(contract: CryptoPerpetual) {
        let quote = venue::quote(&contract, Price::from("100.0"), Decimal::new(2, 4), 1).unwrap();
        assert_eq!(quote.ask_price, Price::from("100.1"));
        assert_eq!(quote.bid_price, Price::from("99.9"));
        assert_eq!(
            venue::size(&contract, quote.ask_price.as_decimal(), Decimal::from(1000))
                .unwrap()
                .unwrap()
                .as_decimal(),
            Decimal::from(999)
        );
        assert!(venue::quote(&contract, Price::from("100.01"), Decimal::ZERO, 1).is_err());
    }
}
