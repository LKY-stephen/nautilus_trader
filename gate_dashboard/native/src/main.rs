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

//! Runs Gate desk workers with the checkout's NautilusTrader runtime.

mod replay;
mod strategy;

use std::{env, process::ExitCode};

use pyo3::{
    exceptions::{PySystemExit, PyValueError},
    prelude::*,
    types::PyDict,
};

#[pymodule]
fn _gate_desk(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("version", nautilus_core::consts::NAUTILUS_VERSION)?;
    module.add_function(wrap_pyfunction!(replay::replay, module)?)?;
    Ok(())
}

fn run(py: Python<'_>) -> PyResult<()> {
    let bindings = py.import("_libnautilus")?;
    bindings.add_wrapped(pyo3::wrap_pymodule!(nautilus_sandbox::python::sandbox))?;
    let sys = py.import("sys")?;
    sys.getattr("modules")?.set_item(
        "nautilus_trader._libnautilus.sandbox",
        bindings.getattr("sandbox")?,
    )?;
    // Installed distribution metadata may describe an unrelated wheel.
    py.import("nautilus_trader")?
        .setattr("__version__", nautilus_core::consts::NAUTILUS_VERSION)?;
    let mut args = env::args_os().skip(1);
    if args.next().as_deref() != Some("-m".as_ref()) {
        return Err(PyValueError::new_err("Expected -m MODULE [ARGS]"));
    }
    let argv: Vec<_> = args.collect();
    let name = argv
        .first()
        .ok_or_else(|| PyValueError::new_err("Missing module"))?;
    sys.setattr("argv", &argv)?;
    sys.setattr("executable", env::current_exe()?)?;
    let kwargs = PyDict::new(py);
    kwargs.set_item("run_name", "__main__")?;
    kwargs.set_item("alter_sys", true)?;
    py.import("runpy")?
        .call_method("run_module", (name,), Some(&kwargs))?;
    Ok(())
}

fn main() -> ExitCode {
    nautilus_pyo3::register_embedded_module();
    gate_manager::register();
    pyo3::append_to_inittab!(_gate_desk);
    Python::initialize();
    Python::attach(|py| {
        let status = match run(py) {
            Ok(()) => ExitCode::SUCCESS,
            Err(err) if err.is_instance_of::<PySystemExit>(py) => {
                let code = err
                    .value(py)
                    .getattr("code")
                    .and_then(|obj| obj.extract::<Option<u8>>());
                match code {
                    Ok(value) => ExitCode::from(value.unwrap_or(0)),
                    Err(_) => {
                        eprintln!("{err}");
                        ExitCode::FAILURE
                    }
                }
            }
            Err(err) => {
                err.print(py);
                ExitCode::FAILURE
            }
        };
        if let Ok(sys) = py.import("sys") {
            for stream in ["stdout", "stderr"] {
                if sys
                    .getattr(stream)
                    .and_then(|s| s.call_method0("flush"))
                    .is_err()
                {
                    return ExitCode::FAILURE;
                }
            }
        }
        status
    })
}
