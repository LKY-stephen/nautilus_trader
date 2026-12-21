"""Load operator-approved scripts and trusted local packages for paper execution."""

import hashlib
import importlib
import importlib.abc
import importlib.util
import inspect
import json
import re
import secrets
import sys
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, InvalidOperation, localcontext
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import Protocol

from .execution import CAPITAL, TargetStudy
from .history import MarketHistory
from .pair_inputs import bind_pair_reader
from .shadow import STOPPING, ShadowStore
from .shadow_recovery import check_recovery
from .spot_inputs import bind_spot_reader
from .strategy_uploads import UploadStore

API_VERSION = 1
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True, kw_only=True)
class StrategyParameter:
    """Define a string-valued form field and its allowed domain for both run modes."""

    label: str
    kind: str
    default: str | None
    choices: tuple[str, ...] = ()
    minimum: str | None = None
    maximum: str | None = None
    step: str | None = None

    def check(self, value: str) -> None:
        """Reject malformed domains and values before creating a run."""
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("Missing parameter label")
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError(f"Invalid value for {self.label}")
        if self.kind in ("integer", "decimal"):
            if self.choices:
                raise ValueError(f"Unexpected choices for {self.label}")
            pattern = (
                r"-?[0-9]+" if self.kind == "integer" else r"-?[0-9]+(?:\.[0-9]+)?"
            )

            def parse(raw: str) -> Decimal:
                if (
                    not isinstance(raw, str)
                    or len(raw) > 48
                    or not re.fullmatch(pattern, raw)
                ):
                    raise ValueError(f"Expected {self.kind} for {self.label}")
                return Decimal(raw)

            amount = parse(value)
            lower = parse(self.minimum) if self.minimum is not None else None
            upper = parse(self.maximum) if self.maximum is not None else None
            if (lower is not None and amount < lower) or (
                upper is not None and amount > upper
            ):
                raise ValueError(f"{self.label} is outside its allowed range")
            if self.step is not None:
                step = parse(self.step)
                with localcontext() as context:
                    context.prec = 100
                    if step <= 0 or (amount - (lower or 0)) % step:
                        raise ValueError(f"Invalid step for {self.label}")
            return

        if any(v is not None for v in (self.minimum, self.maximum, self.step)):
            raise ValueError(f"Unexpected numeric bounds for {self.label}")
        if self.kind == "choice":
            if (
                not isinstance(self.choices, tuple)
                or not all(
                    isinstance(c, str) and c.strip() and len(c) <= 256
                    for c in self.choices
                )
                or len(set(self.choices)) != len(self.choices)
                or value not in self.choices
            ):
                raise ValueError(f"Invalid choice for {self.label}")
        elif self.choices or self.kind not in ("boolean", "text"):
            raise ValueError(f"Invalid parameter type for {self.label}")
        elif self.kind == "boolean" and value not in ("true", "false"):
            raise ValueError(f"Expected true or false for {self.label}")


TRADING_FEE = StrategyParameter(
    label="Trading fee per side (bp)",
    kind="decimal",
    default=None,
    minimum="0",
    maximum="100",
    step="0.01",
)


@dataclass(frozen=True)
class BacktestRequest:
    """Replay a variant over [start, end) in UTC seconds using local market data."""

    variant: str
    scenario: str
    start: int
    end: int
    options: dict[str, str]
    data_root: Path
    history: MarketHistory | None = None


class PaperSession(Protocol):
    """A journal-backed, independently stoppable paper portfolio."""

    id: str
    started: int
    strategy: str
    state: str
    closed: bool

    def snapshot(self) -> dict: ...
    async def run(self) -> None: ...
    def stop(self) -> None: ...


@dataclass(frozen=True)
class StrategyPlugin:
    """Provide a versioned strategy factory, offline checks and optional research views."""

    api_version: int
    name: str
    variants: dict[str, str]
    create: Callable[[str, ShadowStore], PaperSession] | None
    validate: Callable[[], None]
    view: Path | None = None
    reports: dict[str, Path] = field(default_factory=dict)
    metrics: Callable[[ShadowStore, str, str, dict | None], dict | None] | None = None
    create_configured: (
        Callable[[str, ShadowStore, dict[str, str]], PaperSession] | None
    ) = None
    backtest: Callable[[BacktestRequest], dict] | None = None
    parameters: dict[str, StrategyParameter] | None = None

    # Version 2 selects native execution. A plugin never supplies its fills.
    native_strategy: str | None = None
    source_id: str = field(default="", repr=False, compare=False)
    study: Callable[[BacktestRequest], TargetStudy] | None = None
    variant_defaults: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def native(
        cls, name: str, strategy: str, variants: dict[str, str]
    ) -> "StrategyPlugin":
        """Register engine-owned execution without any plugin fill or account hooks."""
        return cls(
            api_version=2,
            name=name,
            variants=variants,
            create=None,
            validate=lambda: None,
            native_strategy=strategy,
            parameters={
                "trading_fee_bp": TRADING_FEE,
                "slippage_bp": StrategyParameter(
                    label="Synthetic half-spread (bp)",
                    kind="decimal",
                    default="2",
                    minimum="0",
                    maximum="50",
                    step="0.1",
                ),
            },
        )

    @classmethod
    def targets(
        cls,
        name: str,
        variants: dict[str, str],
        study: Callable[[BacktestRequest], TargetStudy],
        *,
        parameters: dict[str, StrategyParameter] | None = None,
        validate: Callable[[], None] | None = None,
    ) -> "StrategyPlugin":
        """Register a Python decision factory with the desk's Rust target strategy."""
        native = cls.native(name, "targets", variants)
        for key in native.parameters:
            if key in (parameters or {}):
                raise ValueError(f"The desk supplies {key}")
        return replace(
            native,
            study=study,
            parameters={**native.parameters, **(parameters or {})},
            validate=validate or native.validate,
        )

    @property
    def supports_backtest(self) -> bool:
        return self.native_strategy is not None or self.backtest is not None

    def resolve_options(
        self, options: dict[str, str], *, variant: str | None = None
    ) -> dict[str, str]:
        """Apply declared defaults and enforce the same constraints in both workers."""
        if not isinstance(options, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in options.items()
        ):
            raise ValueError("Expected string strategy options")
        if variant is not None:
            if variant not in self.variants:
                raise ValueError("Unknown strategy variant")
            options = {**self.variant_defaults.get(variant, {}), **options}
        if self.parameters is None:
            # Version 1 custom views validate their own options in the factory
            return options.copy()
        if not isinstance(self.parameters, dict):
            raise TypeError("Expected a dictionary of strategy parameters")
        if options.keys() - self.parameters.keys():
            raise ValueError("Unknown strategy parameter")
        resolved = {}
        for key, parameter in self.parameters.items():
            if not isinstance(key, str) or not IDENTIFIER.fullmatch(key):
                raise ValueError("Invalid strategy parameter name")
            if not isinstance(parameter, StrategyParameter):
                raise TypeError(f"Invalid parameter definition for {key}")
            value = options.get(key, parameter.default)
            if value is None:
                # Only the fee has a per-contract default resolved at execution
                if key == "trading_fee_bp" and parameter == TRADING_FEE:
                    continue
                raise ValueError(f"Missing default for {key}")
            parameter.check(value)
            resolved[key] = value
        return resolved


def _check_snapshot(run: PaperSession, key: str) -> None:
    snapshot = run.snapshot()
    json.dumps(snapshot, default=str, allow_nan=False)
    if not isinstance(snapshot, dict):
        raise TypeError("Expected a snapshot dictionary")
    if (
        not isinstance(run.id, str)
        or not run.id
        or type(run.started) is not int
        or run.started <= 0
    ):
        raise ValueError("Missing session ID or start time")
    if run.strategy != key or any(
        snapshot.get(k) != getattr(run, k)
        for k in ("id", "strategy", "started", "state")
    ):
        raise ValueError("Snapshot identity disagrees with the session")
    if not isinstance(snapshot.get("positions"), list) or not isinstance(
        snapshot.get("symbols"), (list, tuple)
    ):
        raise TypeError("Expected position and symbol lists")
    if (
        not isinstance(snapshot.get("fees"), dict)
        or not {
            "net",
            "funding",
            "commission",
            "equity",
            "fills",
            "funding_postings",
            "reason",
        }
        <= snapshot.keys()
    ):
        raise ValueError("Incomplete account snapshot")
    if not isinstance(run.state, str) or not run.state or type(run.closed) is not bool:
        raise ValueError("Invalid session state")
    if not isinstance(snapshot["reason"], str) or not all(
        isinstance(s, str) and s for s in snapshot["symbols"]
    ):
        raise ValueError("Expected text symbols and status")
    try:
        for field_name in ("net", "funding", "commission", "equity"):
            if not Decimal(str(snapshot[field_name])).is_finite():
                raise ValueError("Expected finite account values")
    except InvalidOperation as exc:
        raise ValueError("Expected numeric account values") from exc
    if (
        any(
            type(snapshot[k]) is not int or snapshot[k] != 0
            for k in ("fills", "funding_postings")
        )
        or snapshot["positions"]
    ):
        raise ValueError("A fresh session must be flat")


def check_plugin(plugin: StrategyPlugin, reserved: set[str]) -> None:
    """Check every factory against an isolated journal without starting a market feed."""
    if (
        not isinstance(plugin, StrategyPlugin)
        or type(plugin.api_version) is not int
        or (plugin.api_version, plugin.native_strategy)
        not in (
            (API_VERSION, None),
            (2, "rsi_pullback"),
            (2, "portfolio"),
            (2, "targets"),
        )
        or (plugin.study is not None) != (plugin.native_strategy == "targets")
    ):
        raise ValueError("Unsupported strategy interface version")
    if (
        not isinstance(plugin.name, str)
        or not plugin.name.strip()
        or not isinstance(plugin.variants, dict)
        or not plugin.variants
    ):
        raise ValueError("A strategy must supply a name and at least one variant")
    for key, label in plugin.variants.items():
        if not isinstance(key, str) or not IDENTIFIER.fullmatch(key) or key in reserved:
            raise ValueError("Invalid or duplicate strategy identifier")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("Missing strategy label")
    if plugin.view is not None and (
        plugin.view.suffix != ".js" or not plugin.view.is_file()
    ):
        raise ValueError("Dashboard script is missing")
    for name, path in plugin.reports.items():
        if (
            not re.fullmatch(r"[a-z][a-z_0-9]*\.(csv|json)", name)
            or path.suffix != Path(name).suffix
            or not path.is_file()
        ):
            raise ValueError("Invalid or missing strategy report")
    if not isinstance(plugin.variant_defaults, dict) or (
        plugin.variant_defaults.keys() - plugin.variants.keys()
    ):
        raise ValueError("Defaults must refer to declared strategy variants")
    if plugin.variant_defaults and plugin.parameters is None:
        raise ValueError("Variant defaults require declared parameters")
    for values in plugin.variant_defaults.values():
        plugin.resolve_options(values)
    defaults = plugin.resolve_options({})
    if inspect.iscoroutinefunction(plugin.validate) or plugin.validate() is not None:
        raise ValueError("Offline validation must succeed synchronously")
    if plugin.native_strategy is not None:
        from .native import embedded
        from .portfolio import UNIVERSES

        allowed = (
            {"rsi_pullback"}
            if plugin.native_strategy == "rsi_pullback"
            else set(UNIVERSES)
        )
        if plugin.study is None and not plugin.variants.keys() <= allowed:
            raise ValueError("Unknown native strategy variant")
        if not embedded():
            raise ValueError("This strategy requires the Rust desk")
        if any(
            f is not None
            for f in (plugin.create, plugin.backtest, plugin.create_configured)
        ):
            raise ValueError("Native strategies cannot supply an execution function")
        if plugin.study is not None:
            if any(
                test(plugin.study)
                for test in (
                    inspect.iscoroutinefunction,
                    inspect.isasyncgenfunction,
                    inspect.isgeneratorfunction,
                )
            ):
                raise ValueError("Expected a synchronous target study factory")
            inspect.signature(plugin.study).bind(None)
        if "slippage_bp" not in defaults or (
            plugin.study is None and len(defaults) != 1
        ):
            raise ValueError("Expected the slippage_bp parameter")
        return
    if plugin.create is None:
        raise ValueError("Version 1 requires a paper session factory")
    if (
        defaults or any(plugin.variant_defaults.values())
    ) and plugin.create_configured is None:
        raise ValueError("Declared parameters require a configured session factory")
    if inspect.iscoroutinefunction(plugin.create):
        raise ValueError("Expected a synchronous paper session factory")
    if plugin.backtest is not None:
        if (
            inspect.iscoroutinefunction(plugin.backtest)
            or inspect.isgeneratorfunction(plugin.backtest)
            or inspect.isasyncgenfunction(plugin.backtest)
        ):
            raise ValueError("Expected a synchronous backtest function")
        inspect.signature(plugin.backtest).bind(None)
    if plugin.metrics is not None:
        if inspect.iscoroutinefunction(plugin.metrics):
            raise ValueError("Expected synchronous portfolio statistics")
        inspect.signature(plugin.metrics).bind(None, "shadow", "id", None)
    _check_sessions(plugin.variants, plugin.create)
    configured = plugin.create_configured
    if configured is not None:
        if inspect.iscoroutinefunction(configured):
            raise ValueError("Expected a synchronous configured session factory")
        _check_sessions(
            plugin.variants,
            lambda key, store: configured(
                key, store, plugin.resolve_options({}, variant=key)
            ),
        )


def _check_sessions(
    variants: dict[str, str], create: Callable[[str, ShadowStore], PaperSession]
) -> None:
    """Check the lifecycle of each factory against a separate temporary store."""
    with TemporaryDirectory() as directory:
        store = ShadowStore(Path(directory) / "validation.sqlite3")
        seen = set()
        for key in variants:
            run = create(key, store)
            if not inspect.iscoroutinefunction(run.run) or inspect.iscoroutinefunction(
                run.stop
            ):
                raise ValueError("Expected async run() and synchronous stop()")
            inspect.signature(run.run).bind()
            try:
                if run.closed or run.state in STOPPING or run.id in seen:
                    raise ValueError("Expected a new, ready session")
                seen.add(run.id)
                _check_snapshot(run, key)
                check_recovery(run)
                if not store.events(run.id):
                    raise ValueError("Missing initial session journal entry")
                identity = run.id, run.started
            finally:
                run.stop()
            _check_snapshot(run, key)
            if (run.id, run.started) != identity:
                raise ValueError("Session identity changed on stop")
            if (
                not run.closed
                or run.state != "stopped"
                or len(store.events(run.id)) < 2
            ):
                raise ValueError("Session did not stop and journal its state")
            if not any(
                row["id"] == run.id and row["state"] == "stopped"
                for row in store.runs()
            ):
                raise ValueError("Final snapshot missing from the journal")


def upload_name(filename: str) -> str:
    """Keep the original display name and use the normal package ID rules for routing."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}\.py", filename):
        raise ValueError(
            "Choose a .py file starting with a letter. Use up to 64 letters, digits, "
            "underscores or hyphens before the extension."
        )
    return filename[:-3].lower().replace("-", "_")


class _ScriptLoader(importlib.abc.InspectLoader):
    """Supply source from the private script store to Python's standard module loader."""

    def __init__(self, source: str) -> None:
        self.source = source

    def get_source(self, fullname: str) -> str:
        return self.source


def _build_plugin(module: ModuleType) -> StrategyPlugin:
    factory = getattr(module, "build_strategy", None)
    if not callable(factory) or inspect.iscoroutinefunction(factory):
        raise ValueError("Define a synchronous build_strategy() function")
    plugin = factory()
    if isinstance(plugin, StrategyPlugin) and plugin.api_version == API_VERSION:
        bind_pair_reader(module, plugin.variants)
        if bind_spot_reader(module):
            from .spot_shadow import SpotSession

            name = plugin.name.removesuffix(" (Backtest only)")
            plugin = replace(
                plugin,
                name=name,
                variants=dict.fromkeys(plugin.variants, name),
                create=partial(SpotSession, module),
            )

    # Apply the desk default before validation so both workers and the forms agree
    if not isinstance(plugin, StrategyPlugin) or not isinstance(
        plugin.parameters, dict
    ):
        return plugin

    capital = plugin.parameters.get("capital_usdt")
    if (
        not isinstance(capital, StrategyParameter)
        or capital.kind not in ("decimal", "integer")
        or capital.default is None
    ):
        return plugin

    capital.check(capital.default)
    amount = str(CAPITAL)
    try:
        capital.check(amount)
    except ValueError:
        # Keep the declared default when the strategy restricts the account size
        return plugin

    fields = {**plugin.parameters, "capital_usdt": replace(capital, default=amount)}
    return replace(plugin, parameters=fields)


def _uploaded_plugin(name: str, source: str) -> StrategyPlugin:
    """Run one approved, self-contained module without adding an import search path."""
    loader = _ScriptLoader(source)
    key = f"_gate_upload_{name}_{id(loader)}"
    spec = importlib.util.spec_from_loader(key, loader, is_package=False)
    if spec is None:
        raise ValueError("Unable to load the Python module")
    module = importlib.util.module_from_spec(spec)
    # Decorators such as dataclass resolve annotations through the module registry.
    sys.modules[key] = module
    try:
        loader.exec_module(module)
        plugin = _build_plugin(module)
    except SyntaxError as exc:
        raise ValueError(f"Line {exc.lineno}: {exc.msg}") from exc
    except ModuleNotFoundError as exc:
        raise ValueError(
            f"Module {exc.name!r} is missing on the dashboard server"
        ) from exc
    finally:
        sys.modules.pop(key, None)
    if isinstance(plugin, StrategyPlugin) and (plugin.view or plugin.reports):
        raise ValueError("Use a repository for strategies with views or report files")
    return plugin


class StrategyRegistry:
    """Combine allowlisted repository packages with approved browser uploads."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root.expanduser().resolve() if root else None
        self.config = {}
        self.uploads: UploadStore | None = None
        self.loaded: dict[str, StrategyPlugin] = {}
        self.checked: dict[str, StrategyPlugin] = {}
        self.errors: dict[str, str] = {}
        if self.root:
            manifest = self.root / "strategies" / "dashboard.toml"
            with manifest.open("rb") as stream:
                self.config = tomllib.load(stream)["plugins"]
            if not isinstance(self.config, dict) or not self.config:
                raise ValueError("No strategy packages configured")
            for name, options in self.config.items():
                if (
                    not IDENTIFIER.fullmatch(name)
                    or not isinstance(options, dict)
                    or set(options) != {"enabled"}
                    or type(options["enabled"]) is not bool
                ):
                    raise ValueError(
                        "Use [plugins.name] with a boolean enabled setting"
                    )

    def _module(self, name: str):
        """Resolve one allowlisted file or package without executing a shadowing module."""
        if self.root is None or name not in self.config:
            raise ValueError("Strategy package is not configured")
        folder = self.root / "strategies"
        single = folder / f"{name}.py"
        package = folder / name / "plugin.py"
        if single.is_file() == package.is_file():
            raise ValueError("Provide exactly one strategy file or package per name")
        path = single if single.is_file() else package
        if path.resolve() != path:
            raise ValueError("Expected a regular file in the strategy folder")
        root = str(self.root)
        if root not in sys.path:
            sys.path.insert(0, root)

        # Verify the parent before Python imports it, including a cached namespace package.
        parent = importlib.util.find_spec("strategies")
        if (
            not parent
            or folder
            not in {Path(p).resolve() for p in parent.submodule_search_locations or ()}
            or (
                parent.origin
                and Path(parent.origin).resolve() != folder / "__init__.py"
            )
        ):
            raise ValueError(
                "Strategy package resolved outside the configured workspace"
            )
        module_name = f"strategies.{name}"
        modules = [(module_name, single)]
        if path == package:
            modules = [
                (module_name, package.parent / "__init__.py"),
                (f"{module_name}.plugin", package),
            ]
        for module_name, expected in modules:
            spec = importlib.util.find_spec(module_name)
            if not spec or not spec.origin or Path(spec.origin).resolve() != expected:
                raise ValueError(
                    "Strategy package resolved outside the configured workspace"
                )
        return importlib.import_module(module_name)

    def attach_uploads(self, store: UploadStore) -> list[str]:
        """List saved scripts without running any of them or shadowing repository files."""
        self.uploads = store
        enabled = []
        for name, filename, active in store.catalog():
            if name in self.config or upload_name(filename) != name:
                continue
            self.register_upload(name, filename)
            if active:
                enabled.append(name)
        return enabled

    def register_upload(self, name: str, filename: str) -> None:
        """Invalidate dialogs opened before a replacement or reimport of a deleted file."""
        self.config[name] = {"upload": filename, "revision": secrets.token_hex(16)}

    def validate(self, name: str) -> StrategyPlugin:
        """Load a trusted factory and run the same offline checks for both sources."""
        if self.uploads and "upload" in self.config.get(name, {}):
            return self.validate_upload(name, self.uploads.source(name))
        module = self._module(name)
        source = Path(module.__file__).read_bytes()
        return self._check(name, _build_plugin(module), source)

    def validate_upload(self, name: str, source: str) -> StrategyPlugin:
        """Check a candidate before registering or saving it."""
        try:
            return self._check(name, _uploaded_plugin(name, source), source.encode())
        except SystemExit as exc:
            raise ValueError("The script tried to exit during validation") from exc

    def _check(
        self, name: str, plugin: StrategyPlugin, source: bytes
    ) -> StrategyPlugin:
        reserved = set()
        for other, current in self.loaded.items():
            if other != name:
                reserved.update(current.variants)
        check_plugin(plugin, reserved)
        if plugin.native_strategy == "portfolio":
            # Previously uploaded gate_portfolio.py files used this registration.
            from .portfolio import study

            plugin = replace(plugin, native_strategy="targets", study=study)
        return replace(plugin, source_id=f"{name}/{hashlib.sha256(source).hexdigest()}")

    def activate(self, name: str) -> None:
        """Keep existing registrations intact on every validation failure."""
        try:
            plugin = self.validate(name)
        except Exception as exc:
            if name in self.config:
                self.errors[name] = (
                    str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                )
            raise
        self.loaded[name] = plugin
        self.checked[name] = plugin
        self.errors.pop(name, None)

    def owner(self, variant: str) -> StrategyPlugin | None:
        return next((p for p in self.loaded.values() if variant in p.variants), None)

    def for_run(self, variant: str) -> tuple[str, StrategyPlugin]:
        """Block new runs after a failed validation without disabling stop controls."""
        for name, plugin in self.loaded.items():
            if variant in plugin.variants:
                if name in self.errors:
                    raise ValueError(
                        "Revalidate the strategy before starting a new run"
                    )
                return name, plugin
        raise ValueError("Choose an imported strategy")

    def paper(self, variant: str) -> StrategyPlugin:
        """Resolve an active strategy that can safely run a paper session."""
        _, plugin = self.for_run(variant)
        if plugin.create is None:
            raise ValueError(
                "Shadow is unavailable until funding settlement is supported"
            )
        return plugin

    def catalog(self) -> list[dict]:
        rows = []
        for k, settings in self.config.items():
            plugin = self.loaded.get(k) or self.checked.get(k)
            upload = settings.get("upload")
            rows.append(
                {
                    "id": k,
                    "uploaded": bool(upload),
                    "revision": settings.get("revision"),
                    "source": upload
                    or (
                        f"{k}.py"
                        if (self.root / "strategies" / f"{k}.py").is_file()
                        else f"{k}/plugin.py"
                    ),
                    "name": plugin.name if plugin else k,
                    "loaded": k in self.loaded,
                    "validated": plugin is not None and k not in self.errors,
                    "backtest": plugin is not None and plugin.supports_backtest,
                    "shadow": plugin is not None and plugin.create is not None,
                    "api_version": plugin.api_version if plugin else None,
                    "error": self.errors.get(k),
                    "variants": plugin.variants if plugin else {},
                    "variant_defaults": plugin.variant_defaults if plugin else {},
                    "parameters": {
                        key: asdict(value)
                        for key, value in (plugin.parameters or {}).items()
                    }
                    if plugin
                    else {},
                }
            )
        return rows
