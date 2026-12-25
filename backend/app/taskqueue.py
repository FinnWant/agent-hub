"""Tasks queued per sandbox: the next one starts when the current run ends.

A task becomes an ordinary run (RunManager.create), fresh from the base branch or continuing the
run before it. While the sandbox's Claude account is at its usage limit, tasks wait for the reset.
The queue pauses itself, with a note saying why, when a run doesn't succeed (or
its checks fail) or the next task can't start, so a bad run doesn't set off a chain of them; the
owner resumes it.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
from typing import TYPE_CHECKING, Any

from .db import Run
from .runners import RunError, check_choice
from .sandboxes import InvalidTransition, NotFound, SandboxError

if TYPE_CHECKING:
    from .runs import RunManager

MAX_QUEUED = 20

ENDED = {"failed": "failed", "cancelled": "was cancelled", "timed_out": "hit its time limit"}


class TaskQueue:
    def __init__(self, manager: RunManager) -> None:
        self.m = manager
        self._lock = threading.Lock()

    @property
    def db(self):
        return self.m.db

    def view(self, sandbox_id: str) -> dict[str, Any]:
        sb = self.m.sandboxes.get(sandbox_id)
        from .uploads import public

        items = [{**t, "attachments": [public(u) for u in self.db.task_uploads(t["id"])]}
                 for t in self.db.queued_tasks(sandbox_id)]
        return {"paused": sb.queue_paused, "note": sb.queue_note, "items": items}

    def add(self, sandbox_id: str, *, prompt: str, runner: str, timeout: int | None, max_turns: int | None,
            continue_previous: bool, ip: str, attachments: list[str] | None = None, model: str | None = None,
            effort: str | None = None, mode: str | None = None, source: str | None = None,
            continue_from: str | None = None, push_to: str | None = None,
            attempts: int | None = None, models: list[str | None] | None = None,
            fresh: bool = False, playbook_id: str | None = None) -> dict[str, Any]:
        """Queue a task. Besides the owner's own: schedules, issues and pull request fixes queue
        theirs with a `source`; `continue_from` continues that run, `push_to` see RunManager.create.
        `attempts` > 1 starts that many attempts (attempts.py), with `models`, one each, if given.
        `fresh`: start from the base branch, not the latest work; `playbook_id`: the prompt's playbook."""
        sb = self.m.sandboxes.get(sandbox_id)
        if playbook_id is not None:
            self.m.playbooks.get(playbook_id)
        if runner not in self.m.runners:
            raise SandboxError(f"Unknown runner {runner!r}")
        try:
            model, effort = check_choice(model, effort)
        except RunError as e:
            raise InvalidTransition(str(e)) from e
        if mode not in (None, "single", "mission"):
            raise InvalidTransition("Unknown mode")
        if attempts is not None and attempts > 1:
            models = self.m.attempts.check(sb, attempts, models, mission=mode == "mission",
                                           continuing=continue_previous or continue_from is not None)
        elif models:
            raise InvalidTransition("Models per attempt need more than one attempt")
        if len(self.db.queued_tasks(sandbox_id)) >= MAX_QUEUED:
            raise InvalidTransition(f"The queue holds at most {MAX_QUEUED} tasks")
        tid = secrets.token_hex(6)
        if attachments:
            self.m.uploads.reserve(attachments, task_id=tid)
        self.db.insert_queued_task({"id": tid, "sandbox_id": sandbox_id, "prompt": prompt, "runner": runner,
                                    "timeout": timeout, "max_turns": max_turns,
                                    "continue_previous": int(continue_previous), "model": model, "effort": effort,
                                    "mode": None if mode == "single" else mode, "source": source,
                                    "continue_from": continue_from, "push_to": push_to, "attempts": attempts,
                                    "fresh": int(fresh), "playbook_id": playbook_id})
        if attempts is not None and attempts > 1 and models and any(models):
            self.m.attempts.remember_models(tid, models)
        self.db.audit(ip, "queue.add", sandbox_id, detail={"task": tid, "prompt": prompt[:200]})
        return self.view(sandbox_id)

    def remove(self, sandbox_id: str, task_id: str, ip: str) -> dict[str, Any]:
        if not self.db.delete_queued_task(task_id, sandbox_id):
            raise NotFound("No such task in this sandbox's queue")
        self.m.uploads.release_task(task_id)
        self.m.attempts.forget_task(task_id)
        self.db.audit(ip, "queue.remove", sandbox_id, detail={"task": task_id})
        return self.view(sandbox_id)

    def move(self, sandbox_id: str, task_id: str, offset: int) -> dict[str, Any]:
        items = self.db.queued_tasks(sandbox_id)
        i = next((n for n, t in enumerate(items) if t["id"] == task_id), None)
        if i is None:
            raise NotFound("No such task in this sandbox's queue")
        j = max(0, min(len(items) - 1, i + offset))
        items.insert(j, items.pop(i))
        for n, t in enumerate(items):
            if t["position"] != n + 1:
                self.db.set_queued_position(t["id"], n + 1)
        return self.view(sandbox_id)

    def set_paused(self, sandbox_id: str, paused: bool, ip: str) -> None:
        sb = self.m.sandboxes.get(sandbox_id)
        self.db.update_sandbox(sb, queue_paused=paused, queue_note=None)
        self.db.audit(ip, "queue.pause" if paused else "queue.resume", sandbox_id)

    def _pause(self, sandbox_id: str, note: str) -> None:
        sb = self.db.get_sandbox(sandbox_id)
        if sb:
            self.db.update_sandbox(sb, queue_paused=True, queue_note=note[:500])
            self.db.audit("system", "queue.pause", sandbox_id, detail={"note": note[:200]})

    async def after_run(self, run: Run) -> None:
        """A run ended: start the next task, or pause the queue if the run went wrong."""
        if not self.db.queued_tasks(run.sandbox_id):
            return
        if run.id in self.m.lanes.lane_stopped:  # its continuation is queued; it starts at the reset
            self.m.lanes.lane_stopped.discard(run.id)
            await self.kick(run.sandbox_id)
            return
        if run.state != "succeeded":
            self._pause(run.sandbox_id, f"Paused: run {run.id} {ENDED.get(run.state, run.state)}")
            return
        if run.verify == "failed":
            self._pause(run.sandbox_id, f"Paused: run {run.id} finished, but its checks fail")
            return
        await self.kick(run.sandbox_id)

    async def kick(self, sandbox_id: str) -> Run | None:
        """Start the next queued task if the sandbox is free. Call from the event loop."""
        run = await asyncio.to_thread(self._take, sandbox_id)
        if run is not None:
            self.m.launch(run)
        return run

    def _take(self, sandbox_id: str) -> Run | None:
        with self._lock:
            sb = self.db.get_sandbox(sandbox_id)
            if sb is None or sb.queue_paused or sb.state != "running" or self.m.active_for(sandbox_id):
                return None
            items = self.db.queued_tasks(sandbox_id)
            if not items:
                return None
            task = items[0]
            if task["runner"] == "claude-code" and self.m.lanes.limited_until(self.m.lanes.account_of(sb)):
                return None  # the account is at its usage limit: wait for the reset (accounts.Lanes)
            parent = None
            if task.get("continue_from"):
                parent = self.db.get_run(task["continue_from"])
                if parent is None or parent.sandbox_id != sandbox_id:
                    self.db.delete_queued_task(task["id"])
                    self._pause(sandbox_id, "Paused: the next task continued a run that no longer exists; it was removed")
                    return None
            elif task["continue_previous"]:
                last = self.db.list_runs(sandbox_id=sandbox_id, limit=1)
                parent = last[0] if last else None
                if parent is None:
                    self._pause(sandbox_id, "Paused: the next task continues the previous run, but there is none")
                    return None
            if (task.get("attempts") or 1) > 1:
                return self._take_attempts(sandbox_id, task, parent)
            try:
                run = self.m.create(sandbox_id=sandbox_id, prompt=task["prompt"], runner=task["runner"],
                                    timeout=task["timeout"], max_turns=task["max_turns"], ip="queue",
                                    continue_from=parent.id if parent else None, from_task=task["id"],
                                    # an issue's pull request carries only its own work
                                    fresh=(task.get("source") or "").startswith("issue:"),
                                    mission=task.get("mode") == "mission" and parent is None,
                                    model=task.get("model"), effort=task.get("effort"),
                                    source=task.get("source") or "queue", push_to=task.get("push_to"),
                                    fresh=bool(task.get("fresh")), playbook_id=task.get("playbook_id"))
            except SandboxError as e:
                reasons = getattr(e, "reasons", None)
                self._pause(sandbox_id, f"Paused: couldn't start the next task: {' '.join(reasons) if reasons else e}")
                return None
            self.db.delete_queued_task(task["id"])
            self.m._sys(run, "Started from the queue")
            return run

    def _take_attempts(self, sandbox_id: str, task: dict[str, Any], parent: Run | None) -> Run | None:
        """The next task asks for attempts: start them as a group (with the queue's lock held)."""
        try:
            run = self.m.attempts.create(
                sandbox_id=sandbox_id, prompt=task["prompt"], runner=task["runner"], count=task["attempts"],
                models=self.m.attempts.task_models(task["id"]), timeout=task["timeout"], max_turns=task["max_turns"],
                ip="queue", model=task.get("model"), effort=task.get("effort"), from_task=task["id"],
                source=task.get("source") or "queue", mission=task.get("mode") == "mission",
                continuing=parent is not None, fresh=bool(task.get("fresh")), playbook_id=task.get("playbook_id"))
        except SandboxError as e:
            reasons = getattr(e, "reasons", None)
            self._pause(sandbox_id, f"Paused: couldn't start the next task: {' '.join(reasons) if reasons else e}")
            return None
        self.db.delete_queued_task(task["id"])
        self.m.attempts.forget_task(task["id"])
        self.m._sys(run, "Started from the queue")
        return run

    async def kick_all(self) -> None:
        """At startup: start queued work in sandboxes that have no run going."""
        for sb in self.db.list_sandboxes():
            if not sb.queue_paused and self.db.queued_tasks(sb.id):
                await self.kick(sb.id)
