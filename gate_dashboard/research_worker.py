"""Supervise one cancellable public-data worker without inheriting venue credentials."""

import asyncio
import contextlib
import json
import logging
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from .gate import GateError, current_ms
from .native import manager, worker_environment
from .scenarios import MARKET, NATIVE_SCENARIOS
from .shadow import ShadowStore

LOG = logging.getLogger(__name__)


class BacktestBusy(ValueError):
    """The worker is already executing a different strategy or window."""


@dataclass(frozen=True)
class BacktestSpec:
    strategy: str
    package: str
    root: Path | None
    options: dict[str, str]
    source_id: str = ""

    def arguments(self, period: str) -> tuple[str, ...]:
        source = (
            ("--strategy-root", str(self.root))
            if self.root is not None
            else ("--uploaded",)
        )
        return (
            self.strategy,
            period,
            *source,
            "--package",
            self.package,
            *(("--source-id", self.source_id) if self.source_id else ()),
            "--options",
            json.dumps(self.options, sort_keys=True),
        )


@dataclass
class BacktestJob:
    config: tuple[str, ...]
    batch: dict | None = None
    queue: object | None = None
    task: asyncio.Task | None = None
    process: asyncio.subprocess.Process | None = None
    canceled: bool = False


class ResearchWorker:
    def __init__(self, store: ShadowStore) -> None:
        self.store = store
        self.job: BacktestJob | None = None
        self.state = "idle"

    def status(self) -> dict:
        active = self.job and not self.job.task.done()
        batch = self.job.batch if active else None
        status = {
            "state": self.state,
            "strategy": self.job.config[0] if active else None,
        }
        if batch:
            status.update(
                batch_id=batch["id"],
                scenario=batch["scenario"],
                queued=[
                    item["strategy"]
                    for item in batch["items"]
                    if item["state"] == "queued"
                ],
            )
        return status

    async def run(
        self,
        strategy: str,
        period: str,
        *,
        root: Path | None,
        package: str,
        options: dict[str, str] | None = None,
        source_id: str = "",
    ) -> dict:
        if period not in NATIVE_SCENARIOS:
            raise ValueError("Unknown backtest scenario")
        config = BacktestSpec(
            strategy, package, root, options or {}, source_id
        ).arguments(period)
        if self.job and not self.job.task.done():
            if self.job.batch or self.job.config != config:
                raise BacktestBusy("A different backtest is running")
        else:
            job = self.job = BacktestJob(config)
            self.state = "starting"
            task = job.task = asyncio.create_task(self._run(job))
            task.add_done_callback(self._observe)
        return await asyncio.shield(self.job.task)

    def start_batch(self, period: str, plans: list[tuple[BacktestSpec, str]]) -> dict:
        """Reserve the worker for one scenario, including gaps between subprocesses."""
        if self.job and not self.job.task.done():
            raise BacktestBusy("A different backtest is running")
        if period not in NATIVE_SCENARIOS or not plans:
            raise ValueError("Choose a scenario with at least one backtest strategy")
        configs = [
            (spec.arguments(period), label, spec.options) for spec, label in plans
        ]
        queue = manager().Comparison(uuid.uuid4().hex, current_ms(), period, configs)
        job = self.job = BacktestJob(configs[0][0], batch=queue.snapshot(), queue=queue)
        self.state = "starting"
        job.task = asyncio.create_task(self._run_batch(job))
        job.task.add_done_callback(self._observe)
        return job.batch

    async def batches(self, period: str) -> list[dict]:
        saved = await asyncio.to_thread(self.store.batches, period)
        # Include the latest run even during the handoff to persistent storage.
        current = self.job.batch if self.job else None
        for row in saved:
            if row["state"] == "running" and (
                not current or row["id"] != current["id"]
            ):
                # A new manager never resumes work from an earlier process.
                row["state"] = "interrupted"
                for item in row["items"]:
                    if item["state"] in {"running", "queued"}:
                        item["state"] = "interrupted"
        if current and current["scenario"] == period:
            return [current, *(row for row in saved if row["id"] != current["id"])]
        return saved

    async def _run_batch(self, job: BacktestJob) -> None:
        queue = job.queue
        while config := queue.next_run():
            job.config = tuple(config)
            self.state = "starting"
            await self._checkpoint(job)
            report = None
            try:
                if job.canceled:
                    raise BacktestBusy("Backtest canceled")
                result = await self._run(job)
                queue.complete(result)
                report = result
            except BacktestBusy:
                queue.stopped()
            except (GateError, ValueError, OSError) as exc:
                queue.fail(str(exc) or type(exc).__name__)
            except Exception:
                LOG.exception("Backtest failed for %s", config[0])
                queue.fail("Unexpected backtest failure")
            finally:
                job.process = None
            self.state = "stopping" if job.canceled else "running"
            await self._checkpoint(job, report)
        if job.canceled and job.batch["state"] != "stopped":
            await self._checkpoint(job)
        self.state = job.batch["state"]

    async def _checkpoint(self, job: BacktestJob, report: dict | None = None) -> None:
        snapshot = job.queue.snapshot()
        try:
            await asyncio.to_thread(self.store.record_batch, snapshot, report)
        except Exception:
            LOG.exception("Failed to save backtest comparison")
            batch = job.batch
            batch["error"] = "Comparison could not be saved. Check individual runs."
            batch["state"] = self.state = "failed"
            for item in batch["items"]:
                if item["state"] in {"running", "queued"}:
                    item["state"] = "stopped"
            raise
        job.batch = snapshot

    @staticmethod
    def _observe(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    async def stop(self) -> None:
        job = self.job
        if job and not job.task.done():
            job.canceled = True
            if job.queue is not None:
                job.queue.stop()
            self.state = "stopping"
            if job.process and job.process.returncode is None:
                self._terminate(job.process)
            await asyncio.gather(asyncio.shield(job.task), return_exceptions=True)

    @staticmethod
    def _terminate(process: asyncio.subprocess.Process, *, kill: bool = False) -> None:
        with contextlib.suppress(ProcessLookupError):
            if kill:
                process.kill()
            else:
                process.terminate()

    async def _run(self, job: BacktestJob) -> dict:
        env = worker_environment()
        try:
            job.process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "gate_dashboard.backtest_worker",
                *job.config,
                "--market",
                str(MARKET),
                "--history-db",
                str(self.store.path.parent / "history.sqlite3"),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=None,
            )
            if job.canceled:
                self._terminate(job.process)
            else:
                self.state = "running"
            output, _ = await asyncio.wait_for(job.process.communicate(), 900)
            if job.canceled:
                self.state = "stopped"
                raise BacktestBusy("Backtest canceled")
            if job.process.returncode:
                raise GateError(
                    f"Backtest worker exited with code {job.process.returncode}"
                )
            message = json.loads(output)
            if "invalid" in message:
                self.state = "failed"
                raise ValueError(message["invalid"])
            if "error" in message:
                raise GateError(message["error"])
            report = message["result"]
            if job.batch:
                return {**report, "batch_id": job.batch["id"], "id": uuid.uuid4().hex}
            result = await asyncio.to_thread(self.store.record_backtest, report)
            self.state = "completed"
            return result
        except TimeoutError as exc:
            self.state = "failed"
            raise GateError("Backtest timed out") from exc
        except (GateError, OSError, json.JSONDecodeError, KeyError):
            self.state = "failed"
            raise
        finally:
            if job.process and job.process.returncode is None:
                self._terminate(job.process, kill=True)
                await job.process.wait()
