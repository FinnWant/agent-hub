"""Periodic background jobs: schedules, following pull requests, taking issues.

Each job runs every `interval` seconds once Kiln has started, never two rounds of one job at
once, and a failing round is logged and tried again at the next interval.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass
class Job:
    name: str
    interval: float
    fn: Callable[[], Awaitable[None]]
    first_delay: float = 5.0


class Jobs:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def add(self, name: str, interval: float, fn: Callable[[], Awaitable[None]], first_delay: float = 5.0) -> None:
        """Register a job; it starts with `start()` (or now, if the jobs are running already)."""
        self.jobs[name] = Job(name, interval, fn, first_delay)
        if self._tasks:
            self._tasks[name] = asyncio.create_task(self._loop(self.jobs[name]))

    def start(self) -> None:
        for job in self.jobs.values():
            if job.name not in self._tasks:
                self._tasks[job.name] = asyncio.create_task(self._loop(job))

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def run_now(self, name: str) -> None:
        """One round of a job, outside its schedule (tests, or a "check now" button)."""
        await self.jobs[name].fn()

    async def _loop(self, job: Job) -> None:
        await asyncio.sleep(job.first_delay)
        while True:
            try:
                await job.fn()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  (try again next round)
                log.exception("background job %s failed", job.name)
            await asyncio.sleep(job.interval)
