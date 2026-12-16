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
    cursor: usize,
    stopping: bool,
}

#[pymethods]
impl Comparison {
    #[new]
    fn new(id: String, created: u64, scenario: String, plans: Vec<Plan>) -> PyResult<Self> {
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
            cursor: 0,
            stopping: false,
        })
    }

    fn next_run(&mut self) -> PyResult<Option<Vec<String>>> {
        if self.stopping || self.cursor == self.items.len() {
            return Ok(None);
        }
        let item = &mut self.items[self.cursor];
        if !matches!(item.status, Status::Queued) {
            return Err(PyValueError::new_err("Worker already assigned"));
        }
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
        self.finish(Status::Completed(row.unbind()))
    }

    fn fail(&mut self, reason: String) -> PyResult<()> {
        self.finish(Status::Failed(reason))
    }

    fn stop(&mut self) {
        self.stopping = true;
        for item in &mut self.items[self.cursor..] {
            if matches!(item.status, Status::Queued) {
                item.status = Status::Stopped;
            }
        }
    }

    fn stopped(&mut self) -> PyResult<()> {
        self.stop();
        self.finish(Status::Stopped)
    }

    fn snapshot<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let batch = PyDict::new(py);
        batch.set_item("id", &self.id)?;
        batch.set_item("created", self.created)?;
        batch.set_item("scenario", &self.scenario)?;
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
        let state = if self.stopping {
            "stopped"
        } else if self.cursor < self.items.len() {
            "running"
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
    fn finish(&mut self, status: Status) -> PyResult<()> {
        let item = self
            .items
            .get_mut(self.cursor)
            .filter(|item| matches!(item.status, Status::Running))
            .ok_or_else(|| PyValueError::new_err("No run in progress"))?;
        item.status = status;
        self.cursor += 1;
        Ok(())
    }
}

/// Number of completed ranges used by the pullback entry guard.
pub const RISK_WINDOW: usize = 24;

/// Compare the current range with the preceding observations only.
pub fn volatile(range: Decimal, history: impl ExactSizeIterator<Item = Decimal>) -> bool {
    history.len() < RISK_WINDOW
        || range
            > Decimal::new(3, 3)
                .max(history.sum::<Decimal>() * Decimal::from(3) / Decimal::from(RISK_WINDOW))
}

#[pyfunction]
fn shock(range: &str, history: Vec<String>) -> PyResult<bool> {
    let parse = |text: &str| {
        Decimal::from_str_exact(text).map_err(|e| PyValueError::new_err(e.to_string()))
    };
    let values = history
        .iter()
        .rev()
        .take(RISK_WINDOW)
        .map(|s| parse(s))
        .collect::<PyResult<Vec<_>>>()?;
    Ok(volatile(parse(range)?, values.into_iter()))
}

#[pymodule]
fn _gate_manager(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(shock, module)?)?;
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
    use rstest::rstest;

    use super::*;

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
            let mut queue = Comparison::new("id".into(), 1, "14d".into(), plans).unwrap();
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "a");
            assert!(queue.next_run().is_err());
            queue.fail("lost worker".to_owned()).unwrap();
            assert_eq!(queue.next_run().unwrap().unwrap()[0], "b");
            queue.stopped().unwrap();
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

    #[rstest]
    fn test_spread_rounds_outward() {
        use nautilus_model::{instruments::CryptoPerpetual, types::Price};
        let contract: CryptoPerpetual = serde_json::from_str(
            r#"{
            "id":"BTC_USDT-PERP.GATE_IO","raw_symbol":"BTC_USDT","base_currency":"BTC",
            "quote_currency":"USDT","settlement_currency":"USDT","is_inverse":false,
            "price_precision":1,"size_precision":0,"price_increment":"0.1","size_increment":"1",
            "margin_init":"0","margin_maint":"0","multiplier":"0.01","lot_size":"1",
            "max_quantity":"5000","min_quantity":"1","ts_event":1,"ts_init":1
        }"#,
        )
        .unwrap();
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
