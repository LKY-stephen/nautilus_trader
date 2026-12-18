"""Supervise one cancellable backtest or comparison without passing venue credentials."""

import asyncio
import contextlib
import json
import logging
import os
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from .gate import GateError, current_ms
from .native import manager, worker_environment
from .scenarios import MARKET, NATIVE_SCENARIOS
from .shadow import ShadowStore

LOG = logging.getLogger(__name__)
MAX_WORKERS = min(16, max(2, os.process_cpu_count() or 2))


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
    processes: dict[str, asyncio.subprocess.Process] = field(default_factory=dict)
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
            running = [
                item["strategy"]
                for item in batch["items"]
                if item["state"] == "running"
            ]
            status.update(
                batch_id=batch["id"],
                scenario=batch["scenario"],
                workers=batch["workers"],
                strategy=running[0] if running else None,
                running=running,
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

    def start_batch(
        self, period: str, plans: list[tuple[BacktestSpec, str]], *, workers: int = 1
    ) -> dict:
        """Reserve the desk for one scenario, including gaps between subprocesses."""
        if self.job and not self.job.task.done():
            raise BacktestBusy("A different backtest is running")
        if period not in NATIVE_SCENARIOS or not plans:
            raise ValueError("Choose a scenario with at least one backtest strategy")
        if not 1 <= workers <= MAX_WORKERS:
            raise ValueError(f"Choose between 1 and {MAX_WORKERS} parallel strategies")
        configs = [
            (spec.arguments(period), label, spec.options) for spec, label in plans
        ]
        queue = manager().Comparison(
            uuid.uuid4().hex, current_ms(), period, configs, min(workers, len(plans))
        )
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
        workers = job.batch["workers"]
        try:
            directory = (
                TemporaryDirectory(prefix="backtest-", dir=self.store.path.parent)
                if workers > 1
                else contextlib.nullcontext()
            )
            with directory as shared:
                await self._compare(job, workers, shared)
        except Exception:
            LOG.exception("Failed to run backtest comparison")
            # Only expose results from the last successful checkpoint
            batch = job.batch
            batch["error"] = "Comparison failed. Check storage and individual runs."
            batch["state"] = self.state = "failed"
            for item in batch["items"]:
                if item["state"] in {"running", "queued"}:
                    item["state"] = "stopped"
            raise
        self.state = job.batch["state"]

    async def _compare(
        self, job: BacktestJob, workers: int, shared: str | None
    ) -> None:
        # Only this task updates the queue and commits reports. A faster strategy
        # can release its slot without overwriting another strategy's checkpoint.
        queue = job.queue
        active = {}
        try:
            while True:
                pending = []
                while len(active) + len(pending) < workers and (
                    config := queue.next_run()
                ):
                    pending.append(tuple(config))
                if pending:
                    await self._checkpoint(job)
                    for config in pending:
                        task = asyncio.create_task(self._replay(job, config, shared))
                        active[task] = config[0]
                if not active:
                    break
                done, _ = await asyncio.wait(
                    active, return_when=asyncio.FIRST_COMPLETED
                )
                while done:
                    task = done.pop()
                    strategy = active.pop(task)
                    await self._checkpoint(job, self._finish(job, strategy, task))
            if job.canceled and job.batch["state"] != "stopped":
                await self._checkpoint(job)
        finally:
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    @staticmethod
    def _finish(job: BacktestJob, strategy: str, task: asyncio.Task) -> dict | None:
        try:
            report = task.result()
            if (
                report.get("strategy") != strategy
                or report.get("scenario") != job.batch["scenario"]
            ):
                raise ValueError("Worker returned a different strategy or scenario")
            report.update(batch_id=job.batch["id"], id=uuid.uuid4().hex)
            job.queue.complete(report)
            return report
        except BacktestBusy:
            job.queue.stopped(strategy)
        except (GateError, ValueError, OSError) as exc:
            job.queue.fail(strategy, str(exc) or type(exc).__name__)
        except Exception:
            LOG.exception("Backtest failed for %s", strategy)
            job.queue.fail(strategy, "Unexpected backtest failure")
        return None

    async def _checkpoint(self, job: BacktestJob, report: dict | None = None) -> None:
        snapshot = job.queue.snapshot()
        await asyncio.to_thread(self.store.record_batch, snapshot, report)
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
            for process in job.processes.values():
                if process.returncode is None:
                    self._terminate(process)
            if job.processes:
                await asyncio.wait([job.task], timeout=5)
                for process in job.processes.values():
                    if process.returncode is None:
                        self._terminate(process, kill=True)
            await asyncio.gather(asyncio.shield(job.task), return_exceptions=True)

    @staticmethod
    def _terminate(process: asyncio.subprocess.Process, *, kill: bool = False) -> None:
        with contextlib.suppress(ProcessLookupError):
            if kill:
                process.kill()
            else:
                process.terminate()

    async def _run(self, job: BacktestJob) -> dict:
        try:
            report = await self._replay(job, job.config, None)
            result = await asyncio.to_thread(self.store.record_backtest, report)
            self.state = "completed"
            return result
        except BacktestBusy:
            self.state = "stopped"
            raise
        except Exception:
            self.state = "failed"
            raise

    async def _replay(
        self, job: BacktestJob, config: tuple[str, ...], shared: str | None
    ) -> dict:
        if job.canceled:
            raise BacktestBusy("Backtest canceled")
        env = worker_environment()
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "gate_dashboard.backtest_worker",
            *config,
            "--market",
            str(MARKET),
            "--history-db",
            str(self.store.path.parent / "history.sqlite3"),
            *(("--shared-history", shared) if shared else ()),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=None,
        )
        job.processes[config[0]] = process
        try:
            if job.canceled:
                self._terminate(process)
            else:
                self.state = "running"
            output, _ = await asyncio.wait_for(process.communicate(), 900)
            if job.canceled:
                raise BacktestBusy("Backtest canceled")
            if process.returncode:
                raise GateError(
                    f"Backtest worker exited with code {process.returncode}"
                )
            message = json.loads(output)
            if "invalid" in message:
                raise ValueError(message["invalid"])
            if "error" in message:
                raise GateError(message["error"])
            return message["result"]
        except TimeoutError as exc:
            raise GateError("Backtest timed out") from exc
        finally:
            if process.returncode is None:
                self._terminate(process, kill=True)
                await process.communicate()
            job.processes.pop(config[0])
