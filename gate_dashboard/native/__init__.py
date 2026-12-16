"""Launch the downstream Rust desk with this Python environment's dependencies."""

import os
import sys
from functools import cache
from pathlib import Path


def embedded() -> bool:
    return "_gate_desk" in sys.builtin_module_names


def binary() -> Path:
    folder = Path(__file__).resolve().parent
    target = Path(os.environ.get("CARGO_TARGET_DIR", folder / "target"))
    name = "gate-desk.exe" if sys.platform == "win32" else "gate-desk"
    for profile in ("release", "debug"):
        executable = target / profile / name
        if executable.is_file():
            return executable.resolve()
    raise FileNotFoundError(
        "Build the Rust desk with cargo build --locked --manifest-path "
        "gate_dashboard/native/Cargo.toml"
    )


def launch(args: list[str], *, public: bool = False) -> None:
    root = Path(__file__).resolve().parents[2]
    paths = [str(root), str(root / "python"), *sys.path]
    env = worker_environment() if public else dict(os.environ)
    if public and "GATE_DASHBOARD_STATE" in os.environ:
        env["GATE_DASHBOARD_STATE"] = os.environ["GATE_DASHBOARD_STATE"]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
    exe = binary()
    os.execve(exe, [str(exe), *args], env)


def worker_environment() -> dict[str, str]:
    """Public workers must never inherit venue credentials from the desk."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GATE_")}


@cache
def manager():
    """Expose the same Rust comparison queue to embedded and standalone callers."""
    if embedded():
        import _gate_manager

        return _gate_manager

    from importlib.machinery import ExtensionFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    filename = {
        "win32": "gate_manager.dll",
        "darwin": "libgate_manager.dylib",
    }.get(sys.platform, "libgate_manager.so")
    loader = ExtensionFileLoader("_gate_manager", str(binary().with_name(filename)))
    spec = spec_from_loader(loader.name, loader)
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module
