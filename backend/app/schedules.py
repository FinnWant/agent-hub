"""Scheduled tasks: a prompt or a playbook queued in a sandbox on a cron schedule.

A background job looks every 30 seconds for schedules that are due and queues their task
(TaskQueue.add with source "schedule:<id>"), which starts at once if the sandbox is free.
- Each due time is claimed by moving `next_at` on with a compare-and-set, so it queues once.
- Never piling up: while the schedule's previous task is still queued or running, a due time is
  skipped and the schedule says so.
- Times missed while Kiln was down run once when it's back, however many there were; the next
  time is always worked out from now.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from . import cron
from .runners import RunError, check_choice
from .sandboxes import InvalidTransition, NotFound, SandboxError

if TYPE_CHECKING:
    from .runs import RunManager

log = logging.getLogger(__name__)

TICK = 30
LATE = 90  # seconds past a due time that count as missed, not just a slow round
STARTS = ("latest", "fresh", "continue")
ID_RE = re.compile(r"^[0-9a-f]{12}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id              TEXT PRIMARY KEY,
    sandbox_id      TEXT NOT NULL,
    name            TEXT,                  -- NULL: from the prompt or playbook
    prompt          TEXT,                  -- a prompt, or a playbook and its input
    playbook_id     TEXT,
    playbook_input  TEXT,
    cron            TEXT NOT NULL,
    tz              TEXT NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'single',
    model           TEXT,
    effort          TEXT,
    start           TEXT NOT NULL DEFAULT 'latest',  -- latest work | fresh from the base | continue the last run
    enabled         INTEGER NOT NULL DEFAULT 1,
    next_at         REAL,                  -- NULL while disabled
    last_fired_at   REAL,
    note            TEXT,                  -- what happened at the latest due time, if worth saying
    note_at         REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(enabled, next_at);
"""


def source_of(schedule_id: str) -> str:
    return f"schedule:{schedule_id}"


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


class Schedules:
    def __init__(self, manager: RunManager) -> None:
        self.m = manager
        manager.db.ensure(SCHEMA)
        manager.jobs.add("schedules", TICK, self.tick)

    @property
    def db(self):
        return self.m.db

    def _row(self, schedule_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM schedules WHERE id = ?", (schedule_id,)) \
            if ID_RE.match(schedule_id or "") else None
        if row is None:
            raise NotFound("No such schedule")
        return row

    def _next(self, expr: str, tz: str, after: float) -> float:
        return cron.next_after(cron.parse(expr), _utc(after), cron.zone(tz)).timestamp()

    def preview(self, expr: str, tz: str, n: int = 3) -> dict[str, Any]:
        """What the editor shows while typing: the schedule in words and its next times."""
        try:
            c, z = cron.parse(expr), cron.zone(tz)
            times = cron.upcoming(c, datetime.now(timezone.utc), z, n)
        except cron.CronError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "expr": c.expr, "description": cron.describe(c),
                "next": [{"at": t.timestamp(), "label": cron.label(t, z)} for t in times]}

    def _check(self, f: dict[str, Any]) -> dict[str, Any]:
        sb = self.m.sandboxes.get(f["sandbox_id"])
        prompt = (f.get("prompt") or "").strip() or None
        playbook_id = f.get("playbook_id") or None
        if bool(prompt) == bool(playbook_id):
            raise InvalidTransition("Give the schedule either a prompt or a playbook")
        given = (f.get("playbook_input") or "").strip() or None
        if playbook_id:
            from .playbooks import render

            render(self.m.playbooks.get(playbook_id), given)  # it needs its input
        try:
            c = cron.parse(f.get("cron") or "")
            tz = f.get("tz") or cron.local_zone()
            cron.zone(tz)
            cron.next_after(c, datetime.now(timezone.utc), cron.zone(tz))
        except cron.CronError as e:
            raise InvalidTransition(str(e)) from e
        if f.get("mode", "single") not in ("single", "mission"):
            raise InvalidTransition("Unknown mode")
        if f.get("start", "latest") not in STARTS:
            raise InvalidTransition("Unknown start: latest, fresh or continue")
        try:
            model, effort = check_choice(f.get("model"), f.get("effort"))
        except RunError as e:
            raise InvalidTransition(str(e)) from e
        name = " ".join((f.get("name") or "").split())[:80] or None
        return {"sandbox_id": sb.id, "name": name, "prompt": prompt, "playbook_id": playbook_id,
                "playbook_input": given if playbook_id else None, "cron": c.expr, "tz": tz,
                "mode": f.get("mode") or "single", "model": model, "effort": effort,
                "start": f.get("start") or "latest", "enabled": int(bool(f.get("enabled", True)))}

    def create(self, fields: dict[str, Any], ip: str) -> dict[str, Any]:
        row = self._check(fields)
        now = time.time()
        row.update(id=secrets.token_hex(6), created_at=now, updated_at=now,
                   next_at=self._next(row["cron"], row["tz"], now) if row["enabled"] else None)
        self.db.execute(f"INSERT INTO schedules ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                        list(row.values()))
        self.db.audit(ip, "schedule.create", row["sandbox_id"],
                      detail={"schedule": row["id"], "cron": row["cron"], "tz": row["tz"]})
        return self.view(row["id"])

    def update(self, schedule_id: str, fields: dict[str, Any], ip: str) -> dict[str, Any]:
        old = self._row(schedule_id)
        row = self._check(fields)
        now = time.time()
        # Changing when or what it runs starts its clock again from now (nothing "missed" in between).
        row.update(updated_at=now, next_at=self._next(row["cron"], row["tz"], now) if row["enabled"] else None)
        if row["enabled"] and old["enabled"] and (old["cron"], old["tz"]) == (row["cron"], row["tz"]):
            row["next_at"] = old["next_at"] or row["next_at"]
        self.db.execute(f"UPDATE schedules SET {', '.join(f'{k} = ?' for k in row)} WHERE id = ?",
                        [*row.values(), schedule_id])
        self.db.audit(ip, "schedule.update", row["sandbox_id"],
                      detail={"schedule": schedule_id, "cron": row["cron"], "tz": row["tz"],
                              "enabled": bool(row["enabled"])})
        return self.view(schedule_id)

    def set_enabled(self, schedule_id: str, enabled: bool, ip: str) -> dict[str, Any]:
        row = self._row(schedule_id)
        now = time.time()
        next_at = None
        if enabled:
            try:
                next_at = self._next(row["cron"], row["tz"], now)
            except cron.CronError as e:
                raise InvalidTransition(str(e)) from e
        self.db.execute("UPDATE schedules SET enabled = ?, next_at = ?, updated_at = ? WHERE id = ?",
                        (int(enabled), next_at, now, schedule_id))
        self.db.audit(ip, "schedule.enable" if enabled else "schedule.disable", row["sandbox_id"],
                      detail={"schedule": schedule_id})
        return self.view(schedule_id)

    def delete(self, schedule_id: str, ip: str) -> None:
        row = self._row(schedule_id)
        self.db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        self.db.audit(ip, "schedule.delete", row["sandbox_id"], detail={"schedule": schedule_id})

    def using_playbook(self, playbook_id: str) -> list[str]:
        return [self._label(r) for r in self.db.query("SELECT * FROM schedules WHERE playbook_id = ?", (playbook_id,))]

    def _label(self, row: dict[str, Any], playbook: dict[str, Any] | None = None) -> str:
        if row["name"]:
            return row["name"]
        if row["playbook_id"]:
            pb = playbook or self.m.playbooks.find(row["playbook_id"])
            name = pb["name"] if pb else "A deleted playbook"
            return f"{name}: {row['playbook_input']}" if row["playbook_input"] else name
        return (row["prompt"] or "").strip().splitlines()[0][:80]

    def busy(self, schedule_id: str) -> str | None:
        """Why the schedule's previous task blocks another: it's still queued or running."""
        src = source_of(schedule_id)
        if self.db.query_one("SELECT id FROM queued_tasks WHERE source = ? LIMIT 1", (src,)):
            return "its previous task is still waiting in the queue"
        run = self.db.query_one("SELECT id, state FROM runs WHERE source = ? AND state IN ('queued', 'running') "
                                "ORDER BY created_at DESC LIMIT 1", (src,))
        if run:
            return f"its previous run ({run['id']}) is still going"
        return None

    def _queue(self, row: dict[str, Any], ip: str) -> dict[str, Any]:
        """Queue the schedule's task now; raises SandboxError if it can't be."""
        timeout = max_turns = None
        playbook_id = row["playbook_id"]
        if playbook_id:
            from .playbooks import render

            pb = self.m.playbooks.find(playbook_id)
            if pb is None:
                raise InvalidTransition("Its playbook was deleted; choose another or give it a prompt")
            prompt = render(pb, row["playbook_input"])
            timeout = pb["timeout_minutes"] * 60 if pb["timeout_minutes"] else None
            max_turns = pb["max_turns"]
        else:
            prompt = row["prompt"]
        return self.m.queue.add(row["sandbox_id"], prompt=prompt, runner="claude-code", timeout=timeout,
                                max_turns=max_turns, continue_previous=row["start"] == "continue", ip=ip,
                                model=row["model"], effort=row["effort"], mode=row["mode"],
                                source=source_of(row["id"]), fresh=row["start"] == "fresh",
                                playbook_id=playbook_id)

    def _note(self, schedule_id: str, note: str | None, fired: float | None = None) -> None:
        now = time.time()
        if fired is not None:
            self.db.execute("UPDATE schedules SET note = ?, note_at = ?, last_fired_at = ? WHERE id = ?",
                            (note, now if note else None, fired, schedule_id))
        else:
            self.db.execute("UPDATE schedules SET note = ?, note_at = ? WHERE id = ?", (note, now, schedule_id))

    async def run_now(self, schedule_id: str, ip: str) -> dict[str, Any]:
        row = self._row(schedule_id)
        if why := self.busy(schedule_id):
            raise InvalidTransition(f"Not queued: {why}")
        self._queue(row, ip)
        self._note(schedule_id, None, fired=time.time())
        self.db.audit(ip, "schedule.run_now", row["sandbox_id"], detail={"schedule": schedule_id})
        await self.m.queue.kick(row["sandbox_id"])
        return self.view(schedule_id)

    async def tick(self, now: float | None = None) -> None:
        """One round of the job: queue every schedule that is due."""
        now = time.time() if now is None else now
        for row in self.db.query("SELECT * FROM schedules WHERE enabled = 1 AND next_at IS NOT NULL AND next_at <= ? "
                                 "ORDER BY next_at", (now,)):
            try:
                await self._due(row, now)
            except Exception:  # noqa: BLE001  (one broken schedule doesn't hold up the others)
                log.exception("schedule %s failed", row["id"])

    async def _due(self, row: dict[str, Any], now: float) -> None:
        sid, due = row["id"], row["next_at"]
        sb = self.db.get_sandbox(row["sandbox_id"])
        if sb is None or sb.state == "destroyed":
            self.db.execute("UPDATE schedules SET enabled = 0, next_at = NULL WHERE id = ? AND next_at = ?", (sid, due))
            self._note(sid, "Turned off: its sandbox was destroyed")
            return
        try:
            c, tz = cron.parse(row["cron"]), cron.zone(row["tz"])
            nxt = cron.next_after(c, _utc(now), tz).timestamp()
        except cron.CronError as e:
            self.db.execute("UPDATE schedules SET enabled = 0, next_at = NULL WHERE id = ? AND next_at = ?", (sid, due))
            self._note(sid, f"Turned off: {e}")
            return
        # Claim this due time; whoever moved next_at on first queues it.
        if self.db.execute("UPDATE schedules SET next_at = ? WHERE id = ? AND enabled = 1 AND next_at = ?",
                           (nxt, sid, due)) != 1:
            return
        when = cron.label(_utc(due), tz)
        missed = None
        if now - due > LATE:
            n = cron.count_between(c, _utc(due), _utc(now), tz)
            more = f" and {n - 1} more time{'s' if n > 2 else ''}" if n > 1 else ""
            missed = f"Kiln wasn't running at {when}{more}; it ran once when Kiln came back"
        if why := self.busy(sid):
            note = f"Skipped {when}: {why}"
            self._note(sid, f"{missed}. {note}" if missed else note)
            self.db.audit("system", "schedule.skip", row["sandbox_id"], detail={"schedule": sid, "due": due,
                                                                                "why": why})
            return
        try:
            self._queue(row, "schedule")
        except SandboxError as e:
            self._note(sid, f"Couldn't queue it at {when}: {e}")
            self.db.audit("system", "schedule.fire", row["sandbox_id"], ok=False,
                          detail={"schedule": sid, "due": due, "error": str(e)[:200]})
            return
        self._note(sid, missed, fired=now)
        self.db.audit("system", "schedule.fire", row["sandbox_id"],
                      detail={"schedule": sid, "due": due, **({"missed": True} if missed else {})})
        await self.m.queue.kick(row["sandbox_id"])

    def view(self, schedule_id: str) -> dict[str, Any]:
        return self._out(self._row(schedule_id))

    def list(self, sandbox_id: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM schedules", []
        if sandbox_id:
            q += " WHERE sandbox_id = ?"
            args.append(sandbox_id)
        return [self._out(r) for r in self.db.query(q + " ORDER BY created_at", args)]

    def _out(self, row: dict[str, Any]) -> dict[str, Any]:
        src = source_of(row["id"])
        last = self.db.query_one("SELECT id, state, created_at, finished_at, verify FROM runs WHERE source = ? "
                                 "ORDER BY created_at DESC LIMIT 1", (src,))
        waiting = self.db.query_one("SELECT id FROM queued_tasks WHERE source = ? LIMIT 1", (src,))
        pb = self.m.playbooks.find(row["playbook_id"]) if row["playbook_id"] else None
        sb = self.db.get_sandbox(row["sandbox_id"])
        out = {**row, "enabled": bool(row["enabled"]), "label": self._label(row, pb),
               "sandbox_name": sb.name if sb and sb.state != "destroyed" else None,
               "playbook_name": pb["name"] if pb else None, "last_run": last, "waiting": bool(waiting),
               "description": None, "next_label": None, "problem": None}
        try:
            c, tz = cron.parse(row["cron"]), cron.zone(row["tz"])
            out["description"] = cron.describe(c)
            if row["next_at"]:
                out["next_label"] = cron.label(_utc(row["next_at"]), tz)
        except cron.CronError as e:
            out["problem"] = str(e)
        if row["playbook_id"] and pb is None:
            out["problem"] = "Its playbook was deleted; choose another or give it a prompt"
        elif out["sandbox_name"] is None:
            out["problem"] = "Its sandbox was destroyed"
        return out
