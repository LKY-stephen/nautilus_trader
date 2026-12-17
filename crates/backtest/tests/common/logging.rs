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

use std::process::Command;

use log::{Level, LevelFilter, Log, Metadata, Record};
use parking_lot::Mutex;

// Both the logger registration and the shutdown-on-error trigger are process-wide.
// Only the child runs the test body, leaving the other engines in the parent untouched.
pub(super) fn run_in_isolated_process() -> bool {
    const CHILD: &str = "NAUTILUS_BACKTEST_LOG_CHILD";
    let thread = std::thread::current();
    let name = thread.name().expect("test thread must be named");

    if std::env::var(CHILD).as_deref() == Ok(name) {
        return false;
    }

    let output = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", name])
        .env(CHILD, name)
        .output()
        .expect("failed to start isolated logging test");
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        output.status.success() && stdout.contains("test result: ok. 1 passed; 0 failed;"),
        "isolated test {name} failed or did not run ({})\n{stdout}\n{}",
        output.status,
        String::from_utf8_lossy(&output.stderr),
    );
    true
}

pub(super) struct CapturingLogger {
    messages: Mutex<Vec<(Level, String)>>,
}

impl CapturingLogger {
    pub(super) fn install() -> &'static Self {
        static LOGGER: CapturingLogger = CapturingLogger {
            messages: Mutex::new(Vec::new()),
        };
        log::set_logger(&LOGGER).expect("isolated test must own the logger");
        log::set_max_level(LevelFilter::Warn);
        &LOGGER
    }

    pub(super) fn messages(&self) -> Vec<(Level, String)> {
        self.messages.lock().clone()
    }
}

impl Log for CapturingLogger {
    fn enabled(&self, metadata: &Metadata<'_>) -> bool {
        metadata.level() <= Level::Warn
    }

    fn log(&self, record: &Record<'_>) {
        if self.enabled(record.metadata()) {
            self.messages
                .lock()
                .push((record.level(), record.args().to_string()));
        }
    }

    fn flush(&self) {}
}
