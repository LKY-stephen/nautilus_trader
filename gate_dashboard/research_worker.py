"""Supervise one cancellable public-data worker without inheriting venue credentials."""

import asyncio
import contextlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .gate import GateError
from .scenarios import SCENARIOS
from .shadow import ShadowStore


class BacktestBusy(ValueError):
    """The worker is already executing a different strategy or window."""


@dataclass
class BacktestJob:
    config: tuple[str, ...]
    task: asyncio.Task | None = None
    process: asyncio.subprocess.Process | None = None
    canceled: bool = False


class ResearchWorker:
    def __init__(self, store: ShadowStore) -> None:
        self.store = store
        self.job: BacktestJob | None = None
        self.state = "idle"

    def status(self) -> dict:
        return {
            "state": self.state,
            "strategy": self.job.config[0]
            if self.job and not self.job.task.done()
            else None,
        }

    async def run(
        self,
        strategy: str,
        period: str,
        *,
        root: Path | None,
        package: str,
        options: dict[str, str] | None = None,
    ) -> dict:
        if period not in SCENARIOS:
            raise ValueError("Unknown backtest scenario")
        source = ("--strategy-root", str(root)) if root is not None else ("--uploaded",)
        config = (
            strategy,
            period,
            *source,
            "--package",
            package,
            "--options",
            json.dumps(options or {}, sort_keys=True),
        )
        if self.job and not self.job.task.done():
            if self.job.config != config:
                raise BacktestBusy("A different backtest is running")
        else:
            job = self.job = BacktestJob(config)
            self.state = "starting"
            task = job.task = asyncio.create_task(self._run(job))
            task.add_done_callback(self._observe)
        return await asyncio.shield(self.job.task)

    @staticmethod
    def _observe(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    async def stop(self) -> None:
        job = self.job
        if job and not job.task.done():
            job.canceled = True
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
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("GATE_")
        }
        try:
            job.process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "gate_dashboard.backtest_worker",
                *job.config,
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
            result = await asyncio.to_thread(
                self.store.record_backtest, message["result"]
            )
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
