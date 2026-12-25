"""Attempts: one prompt given to several agents at once, so the owner can keep the best result.

    group run (role "attempts": the sandbox's one run; branch agent/<group>, started where a
      │        single run would start: the base branch, the latest work, or the run built on)
      ├─ attempt 1   role "attempt", its own agent; worktree /workspace/.kiln/wt/<run> on
      ├─ attempt 2   branch agent/<run>, from the group's start; its own checks and report
      └─ ...

An attempt's `lead_run_id` and `group_id` are its group's id, so run lists leave attempts out as
they do a mission's builders; its `attempt` is its number. On the group run, `attempt` holds how
many attempts it has. The group runs while any attempt does, and succeeds (review "pick") once an
attempt succeeded with commits. Picking one points the group's branch at that attempt's commit;
from then on the group is reviewed, merged and opened as a pull request like any other run.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import TYPE_CHECKING, Any

from . import config
from .db import Run
from .docker_backend import BackendError
from .orchestrator import WT_ROOT
from .runners import RunError, check_choice
from .sandboxes import CapacityError, InvalidTransition, NotFound, SandboxError
from .workspace import WorkspaceError

if TYPE_CHECKING:
    from .runners import RunSpec
    from .runs import RunManager

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempt_tasks (
    task_id  TEXT PRIMARY KEY,  -- a queued task that starts attempts
    models   TEXT NOT NULL      -- JSON list: the model (or null, the default) of each attempt
);
"""

QUEUE_NOTE = "Paused: run {id}'s attempts wait for you to pick one"
WAIT_S = 5           # the group looks at its attempts at least this often
SUMMARY_CHARS = 600  # of each attempt's summary, in the group's report

ENDED = {"failed": "failed", "cancelled": "was cancelled", "timed_out": "hit its time limit"}


def size(n: int) -> str:
    return f"{n / 2**30:g} GB" if n >= 2**30 else f"{n // 2**20} MB"


def attempt_prompt(spec: RunSpec) -> str:
    """Added to an attempt's system prompt: where it works instead of /workspace."""
    return (
        "\n\nYou are one of several agents given this same request at once, each in its own copy of the "
        "repository; the owner keeps the best result. Ignore the /workspace above: your copy is the git "
        f"worktree {spec.workdir}, on branch {spec.branch}. Work and run commands there, and leave /workspace "
        "and the other worktrees under /workspace/.kiln/wt/ alone. Read /workspace/.kiln/LEDGER.md for "
        "context, but don't edit it: the other attempts share it. Don't start a preview server either: the "
        "attempts share one port."
    )


def first_message(run: Run, prompt: str, count: int) -> str:
    return (f"[Kiln] You are attempt {run.attempt} of {count} at this request. The others work on it at the same "
            f"time, each on its own branch, and the owner keeps one. Work on your own: you can't see theirs.\n\n"
            f"{prompt}")


def model_of(run: Run) -> str | None:
    """The model the run asked for, else the one it used (measured at the gateway)."""
    if run.model:
        return run.model
    from .usage import RunUsage

    return RunUsage.load(run.usage).model or None if run.usage else None


def summary_of(run: Run) -> str:
    try:
        rep = json.loads(run.report) if run.report else {}
    except ValueError:
        rep = {}
    text = (rep.get("sections") or {}).get("Done") or rep.get("summary") or ""
    text = text.strip()
    return text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS].rstrip() + "…"


def facts_of(run: Run) -> dict[str, Any]:
    try:
        return (json.loads(run.report) if run.report else {}).get("facts") or {}
    except ValueError:
        return {}


def row(run: Run) -> dict[str, Any]:
    """One attempt, as the group's report keeps it."""
    f = facts_of(run)
    minutes = f.get("minutes")
    if minutes is None and run.started_at:
        minutes = round(((run.finished_at or time.time()) - run.started_at) / 60, 1)
    return {"run": run.id, "attempt": run.attempt, "model": model_of(run), "effort": run.effort,
            "state": run.state, "error": (run.error or "").splitlines()[0][:300] if run.error else None,
            "minutes": minutes, "cost_est": run.cost_est if run.cost_est is not None else run.cost_usd,
            "checks": run.verify, "commit": run.commit_sha, "files": f.get("files"),
            "insertions": f.get("insertions"), "deletions": f.get("deletions"), "summary": summary_of(run)}


def outcome_text(r: dict[str, Any]) -> str:
    """How an attempt went, from its report row: "succeeded in 4 min, ≈$0.31, checks pass, ..."."""
    if r["state"] == "succeeded" and r["commit"]:
        how = "succeeded"
    elif r["state"] == "succeeded":
        how = "made no changes"
    else:
        how = ENDED.get(r["state"], r["state"])
    parts = [how + (f" in {r['minutes']:g} min" if r["minutes"] is not None else "")]
    if r["cost_est"]:
        parts.append(f"≈${r['cost_est']:.2f}")
    if r["checks"]:
        parts.append(f"checks {'pass' if r['checks'] == 'passed' else 'fail'}")
    if r["files"] is not None and r["commit"]:
        parts.append(f"{r['files']} file{'' if r['files'] == 1 else 's'} +{r['insertions'] or 0} −{r['deletions'] or 0}")
    return ", ".join(parts)


def describe(r: dict[str, Any]) -> str:
    """An attempt in one line of the group's report."""
    who = ", ".join(x for x in (r["model"], r["effort"]) if x)
    line = f"- **Attempt {r['attempt']}**" + (f" ({who})" if who else "") + f": {outcome_text(r)}."
    first = (r["summary"].splitlines() or [""])[0].lstrip("-* ").strip() if r["summary"] else ""
    if first:
        line += f" {first}"
    elif r["error"] and r["state"] != "succeeded":
        line += f" {r['error']}"
    return line


def why_none(attempts: list[Run]) -> str:
    parts = []
    for a in attempts:
        if a.state == "succeeded":
            parts.append(f"attempt {a.attempt} made no changes")
        else:
            why = f" ({a.error.splitlines()[0][:120]})" if a.error and a.state == "failed" else ""
            parts.append(f"attempt {a.attempt} {ENDED.get(a.state, a.state)}{why}")
    n = len(attempts)
    return f"None of the {n} attempts succeeded with changes: " + "; ".join(parts)


def group_report(group: Run, attempts: list[Run], state: str) -> dict[str, Any]:
    rows = [row(a) for a in attempts]
    won = sum(1 for r in rows if r["state"] == "succeeded" and r["commit"])
    n = len(rows)
    if state == "succeeded":
        head = (f"{n} attempts, {won} with work to keep. Compare them and pick the one to keep; the others are "
                "discarded.")
    elif state == "cancelled":
        head = f"The {n} attempts were cancelled."
    else:
        head = f"None of the {n} attempts succeeded with changes."
    cost = [r["cost_est"] for r in rows if r["cost_est"] is not None]
    minutes = round(((group.finished_at or time.time()) - (group.started_at or time.time())) / 60, 1)
    facts = {"state": state, "error": group.error, "minutes": max(0.0, minutes), "waited_minutes": 0,
             "checks": None, "check_rounds": 0, "files": None, "insertions": None, "deletions": None,
             "file_names": [], "commit": None, "pushed": False, "cost_est": round(sum(cost), 4) if cost else None,
             "api_calls": None, "checkpoints": 0, "questions": 0, "approvals": 0, "compactions": 0, "loops": 0}
    return {"summary": "\n\n".join([head, "\n".join(describe(r) for r in rows)]), "sections": {}, "facts": facts,
            "attempts": rows, "picked": None}


class Attempts:
    def __init__(self, manager: RunManager) -> None:
        self.m = manager
        self.db = manager.db
        self.db.ensure(SCHEMA)
        self._changed: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def of(self, group: Run) -> list[Run]:
        return sorted((r for r in self.db.builder_runs(group.id) if r.role == "attempt"),
                      key=lambda r: r.attempt or 0)

    def group_of(self, run: Run) -> Run:
        if run.role == "attempts":
            return run
        if run.role == "attempt" and run.group_id and (group := self.db.get_run(run.group_id)):
            return group
        raise NotFound("Not a run with attempts")

    def limit(self, memory: int) -> int:
        """How many attempts a sandbox with `memory` can run at once."""
        s = config.settings
        return max(1, min(s.attempts_max, memory // max(1, s.attempt_memory)))

    def check(self, sb, count: int, models: list[str | None] | None, *, mission: bool = False,
              continuing: bool = False) -> list[str | None]:
        """The model of each attempt, after checking the request. Raises a user-facing error."""
        s = config.settings
        if mission:
            raise InvalidTransition("Missions and attempts don't combine: a mission already splits the work "
                                    "between builders. Run it as a mission or as attempts.")
        if continuing:
            raise InvalidTransition("Attempts start from the latest work or the base branch; they can't continue "
                                    "a run. Continue it as a single run instead.")
        if count < 2:
            raise InvalidTransition("Attempts need at least 2 agents; one is an ordinary run")
        if count > s.attempts_max:
            raise InvalidTransition(f"At most {s.attempts_max} attempts at once")
        fits = sb.memory // max(1, s.attempt_memory)
        if count > fits:
            raise CapacityError([f"This sandbox has {size(sb.memory)} of memory: enough for {fits} "
                                 f"agent{'' if fits == 1 else 's'} at once (about {size(s.attempt_memory)} each). "
                                 "Pick fewer attempts, or use a sandbox with more memory."])
        models = list(models or [])
        if models and len(models) != count:
            raise InvalidTransition(f"Give a model for each of the {count} attempts, or none")
        out: list[str | None] = []
        for model in models or [None] * count:
            try:
                out.append(check_choice(model, None)[0])
            except RunError as e:
                raise InvalidTransition(str(e)) from e
        return out

    def create(self, *, sandbox_id: str, prompt: str, runner: str, count: int, models: list[str | None] | None,
               timeout: int | None, max_turns: int | None, ip: str, model: str | None = None,
               effort: str | None = None, fresh: bool = False, build_on: str | None = None,
               attachments: list[str] | None = None, from_task: str | None = None, source: str | None = None,
               mission: bool = False, continuing: bool = False, playbook_id: str | None = None) -> Run:
        """Record a group run and its attempts (queued). Call `RunManager.launch(group)` afterwards.
        `models`: one per attempt (None: the configured default), or none at all to give every attempt
        `model`. The rest is as for RunManager.create."""
        sb = self.m.sandboxes.get(sandbox_id)
        chosen = self.check(sb, count, models, mission=mission, continuing=continuing)
        try:
            model, effort = check_choice(model, effort)
        except RunError as e:
            raise InvalidTransition(str(e)) from e
        if not models:
            chosen = [model] * count
        same = chosen[0] if len(set(chosen)) == 1 else None
        group = self.m.create(sandbox_id=sandbox_id, prompt=prompt, runner=runner, timeout=timeout,
                              max_turns=max_turns, ip=ip, fresh=fresh, build_on=build_on, attachments=attachments,
                              from_task=from_task, model=same, effort=effort, source=source,
                              playbook_id=playbook_id)
        self.db.update_run(group, role="attempts", attempt=count)
        now = time.time()
        for n, m in enumerate(chosen, 1):
            rid = secrets.token_hex(6)
            run = Run(id=rid, sandbox_id=group.sandbox_id, runner=group.runner, prompt=group.prompt,
                      timeout=group.timeout, max_turns=group.max_turns, branch=f"agent/{rid}",
                      verify_cmd=group.verify_cmd, built_on=group.built_on, budget_usd=group.budget_usd,
                      approval_rules=group.approval_rules, account=group.account, quality=group.quality,
                      team=group.team, roles_version=group.roles_version, role="attempt", lead_run_id=group.id,
                      group_id=group.id, attempt=n, workdir=f"{WT_ROOT}/{rid}", model=m, effort=effort,
                      source="attempts", mission_id=group.mission_id)
            self.db.insert_run(run)
            agent_id = secrets.token_hex(6)
            self.db.insert_row("agents", {"id": agent_id, "mission_id": group.mission_id, "parent_id": group.agent_id,
                                          "role": "attempt", "run_id": rid, "model": m, "state": "running",
                                          "created_at": now, "finished_at": None})
            self.db.update_run(run, agent_id=agent_id)
            self.m.emit(run, {"type": "status", "state": "queued"})
        self.db.audit(ip, "attempts.start", sandbox_id, detail={"run": group.id, "count": count, "models": chosen,
                                                               "effort": effort})
        return group

    def brief(self, run: Run, prompt: str) -> str:
        group = self.db.get_run(run.group_id or "")
        return first_message(run, prompt, (group.attempt if group else None) or 2)

    def prepare(self, sb, run: Run, log) -> str:
        """An attempt's worktree, from its group's start. Returns the base branch. Blocking."""
        group = self.db.get_run(run.group_id or "")
        if group is None or not group.start_sha or not group.base_branch:
            raise WorkspaceError("The attempt's group never got as far as its branch")
        self.m.workspace.worktree_at(sb, run, group.start_sha, log)
        run.start_sha, run.start_mode, run.prev_head = group.start_sha, group.start_mode, None
        run.built_on = group.built_on if group.start_mode == "on" else None
        return group.base_branch

    async def execute(self, group: Run, resumed: bool = False) -> None:
        """The group's life: prepare its start, launch the attempts, wait for them, and finish."""
        m = self.m
        error = None
        try:
            if resumed:
                m._seq[group.id] = self.db.last_run_seq(group.id) + 1
                m._sys(group, "Kiln restarted; following the attempts again")
            else:
                await self._begin(group)
            await self._wait(group)
        except asyncio.CancelledError:
            m._cancel_reason.setdefault(group.id, "cancelled")
            await self._stop(group, None)
        except (WorkspaceError, SandboxError, BackendError) as e:
            error = str(e)
            await self._stop(group, error)
        except Exception as e:  # noqa: BLE001  (keep the run record honest whatever happened)
            log.exception("attempts %s crashed", group.id)
            error = f"Internal error: {e}"
            await self._stop(group, error)
        await self._finish(group, error)

    async def _begin(self, group: Run) -> None:
        m = self.m
        sb = m.sandboxes.get(group.sandbox_id)
        m._status(group, "running", started_at=time.time())
        if group.id in m._cancel_reason:
            raise asyncio.CancelledError
        on = self.db.get_run(group.built_on) if group.built_on else None
        base = await asyncio.to_thread(m.workspace.prepare, sb, group, lambda t: m._sys(group, t), None,
                                       on.branch if on else None)
        built_on = group.built_on if group.start_mode == "on" else None
        self.db.update_run(group, base_branch=base, start_mode=group.start_mode, start_sha=group.start_sha,
                           prev_head=group.prev_head, built_on=built_on)
        if not sb.base_branch:
            self.db.update_sandbox(sb, base_branch=base)
        from .repo_config import before_run

        # Attempts skip setup as they share /workspace's dependencies, so the group sets up for them.
        await before_run(m, sb, group)
        group = self.db.get_run(group.id) or group
        await m._ledger(sb, group)
        attempts = self.of(group)
        for a in attempts:
            self.db.update_run(a, base_branch=base, start_sha=group.start_sha, start_mode=group.start_mode,
                               built_on=built_on, verify_cmd=group.verify_cmd, quality=group.quality)
        if group.id in m._cancel_reason:
            raise asyncio.CancelledError
        for a in attempts:
            m.launch(a)
            m._sys(group, f"Attempt {a.attempt} started" + (f" with {a.model}" if a.model else "") + f": run {a.id}")

    async def _wait(self, group: Run) -> None:
        """Until every attempt has ended. An attempt that's active but followed by nothing (it can't
        be, unless Kiln lost it) is marked failed after a while, so the group can't wait forever."""
        changed = self._changed.setdefault(group.id, asyncio.Event())
        unseen: dict[str, int] = {}
        while True:
            live = [a for a in self.of(group) if a.active]
            if not live:
                return
            for a in live:
                if a.id in self.m._tasks:
                    unseen.pop(a.id, None)
                    continue
                unseen[a.id] = unseen.get(a.id, 0) + 1
                if unseen[a.id] > 2:
                    self._end_unlaunched(a, "failed", "Kiln lost track of this attempt")
            changed.clear()
            try:
                await asyncio.wait_for(changed.wait(), WAIT_S)
            except TimeoutError:
                pass

    def _end_unlaunched(self, run: Run, state: str, error: str | None) -> None:
        self.m._cancel_reason.pop(run.id, None)
        self.db.update_run(run, state=state, error=error, finished_at=time.time())
        self.m.emit(run, {"type": "done", "state": state, "error": error, "commit": None, "branch": run.branch,
                          "pushed": False})
        self.m.missions.finish_run(self.db.get_run(run.id) or run)

    async def _stop(self, group: Run, error: str | None) -> None:
        """End every attempt still going: cancel those that run, and mark those never started."""
        for a in self.of(group):
            if not a.active:
                continue
            if a.id in self.m._tasks:
                try:
                    await self.m.cancel(a.id, "system", reason="cancelled")
                except Exception:  # noqa: BLE001
                    log.warning("couldn't cancel attempt %s", a.id, exc_info=True)
            else:
                self._end_unlaunched(a, "cancelled" if error is None else "failed",
                                     None if error is None else f"The attempts couldn't start: {error}")
        try:
            await asyncio.shield(self._wait(group))
        except asyncio.CancelledError:
            pass

    async def cancel_group(self, group: Run, ip: str) -> None:
        """The owner (or a stopping sandbox) cancelled the group: cancel each attempt."""
        for a in self.of(group):
            if a.active and a.id in self.m._tasks:
                await self.m.cancel(a.id, ip, reason="cancelled")
        if changed := self._changed.get(group.id):
            changed.set()

    async def attempt_finished(self, run: Run) -> None:
        """An attempt ended (and is fully recorded): tell its group."""
        group = self.db.get_run(run.group_id or "")
        if group is None:
            return
        self.m._sys(group, f"Attempt {run.attempt} {outcome_text(row(run))}")
        if not (run.state == "succeeded" and run.commit_sha):  # nothing to pick: its worktree can go now
            await self._remove_worktrees(group, [run])
        if changed := self._changed.get(group.id):
            changed.set()

    async def _remove_worktrees(self, group: Run, attempts: list[Run]) -> None:
        sb = self.db.get_sandbox(group.sandbox_id)
        if sb is None or sb.state != "running" or not sb.container_id:
            return  # housekeeping's Tidy up finds them later
        for a in attempts:
            try:
                await asyncio.to_thread(self.m.workspace.remove_worktree, sb, a)
            except Exception:  # noqa: BLE001
                log.info("couldn't remove the worktree of attempt %s", a.id, exc_info=True)

    async def _finish(self, group: Run, error: str | None) -> None:
        m = self.m
        attempts = self.of(group)
        reason = m._cancel_reason.pop(group.id, None)
        winners = [a for a in attempts if a.state == "succeeded" and a.commit_sha]
        if reason:
            state = "cancelled"
        elif error:
            state = "failed"
        elif winners:
            state = "succeeded"
        else:
            state, error = "failed", why_none(attempts) if attempts else "The group has no attempts"
        if error:
            from .redact import Redactor

            error = Redactor.from_settings().text(error)[:1000]
        now = time.time()
        est = [a.cost_est for a in attempts if a.cost_est is not None]
        own = [a.cost_usd for a in attempts if a.cost_usd is not None]
        self.db.update_run(group, error=error, finished_at=now, cost_est=round(sum(est), 4) if est else None,
                           cost_usd=round(sum(own), 4) if own else None)
        fresh = self.db.get_run(group.id) or group
        self.db.update_run(group, report=json.dumps(group_report(fresh, attempts, state)),
                           review="pick" if state == "succeeded" else None)
        group.state = state
        sb = self.db.get_sandbox(group.sandbox_id)
        if sb is not None and group.base_branch:
            await m._ledger(sb, group)
        if state != "succeeded":
            await self._remove_worktrees(group, attempts)
            await self._restore(group)
        self.db.update_run(group, state=state)  # last, as for any run: whoever sees it ended sees its report
        m.emit(group, {"type": "done", "state": state, "error": error, "commit": None, "branch": group.branch,
                       "pushed": False})
        fresh = self.db.get_run(group.id) or group
        self._notify(fresh, sb.name if sb else group.sandbox_id, len(winners))
        try:
            m.missions.finish_run(fresh, None)
        except Exception:  # noqa: BLE001
            log.exception("recording the end of attempts %s failed", group.id)
        self.db.audit("system", "run.finish", group.sandbox_id, ok=state == "succeeded",
                      detail={"run": group.id, "state": state, "attempts": len(attempts), "succeeded": len(winners)})
        m._seq.pop(group.id, None)
        m._dropped.discard(group.id)
        self._changed.pop(group.id, None)
        for listener in list(m.finish_listeners):
            try:
                res = listener(self.db.get_run(group.id) or fresh)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001  (the run itself is done and recorded)
                log.exception("a finish listener failed for run %s", group.id)
        try:
            if state == "succeeded" and self.db.queued_tasks(group.sandbox_id):
                m.queue._pause(group.sandbox_id, QUEUE_NOTE.format(id=group.id))
            else:
                await m.queue.after_run(fresh)
        except Exception:  # noqa: BLE001
            log.exception("starting the next queued task after run %s failed", group.id)

    def _notify(self, group: Run, sb_name: str, won: int) -> None:
        notify = self.m.owner.notify
        if notify is None or group.state == "cancelled":
            return
        first = (group.prompt.strip().splitlines() or [""])[0][:80]
        if group.state == "succeeded":
            msg = {"kind": "run.finished", "title": f"{sb_name}: attempts finished, pick one",
                   "body": f"{first} · {won} of {group.attempt} with work to keep"}
        else:
            msg = {"kind": "run.failed", "title": f"{sb_name}: no attempt succeeded",
                   "body": f"{first} · {(group.error or '').splitlines()[0][:120] if group.error else 'failed'}"}
        try:
            notify({**msg, "sandbox": group.sandbox_id, "run": group.id, "state": group.state,
                    "url": f"/sandboxes/{group.sandbox_id}/runs?run={group.id}"})
        except Exception:  # noqa: BLE001
            log.exception("attempts notification failed")

    async def _restore(self, group: Run) -> None:
        """Nothing to keep: put /workspace back on what it had checked out before the group."""
        sb = self.db.get_sandbox(group.sandbox_id)
        if sb is None or sb.state != "running" or not group.base_branch or not hasattr(self.m.workspace, "restore"):
            return
        try:
            await asyncio.to_thread(self.m.workspace.restore, sb, group, lambda t: self.m._sys(group, t))
        except Exception:  # noqa: BLE001
            log.info("couldn't restore /workspace after attempts %s", group.id, exc_info=True)

    def _ready(self, group_id: str) -> Run:
        group = self.m.get(group_id)
        if group.role != "attempts":
            raise NotFound("That run has no attempts")
        if group.active:
            raise InvalidTransition("Wait for the attempts to finish")
        if group.review != "pick":
            raise InvalidTransition("These attempts were discarded" if group.review == "discarded"
                                    else "One of these attempts was picked already" if group.commit_sha
                                    else "There's no attempt to pick")
        return group

    async def pick(self, group_id: str, attempt_id: str, ip: str) -> Run:
        """Keep one attempt: the group's branch gets its commit, and the group goes to review."""
        lock = self._locks.setdefault(group_id, asyncio.Lock())
        async with lock:
            group = self._ready(group_id)
            chosen = self.m.get(attempt_id)
            if chosen.group_id != group.id:
                raise NotFound("No such attempt in this run")
            if chosen.state != "succeeded" or not chosen.commit_sha:
                raise InvalidTransition("Only an attempt that succeeded with changes can be picked")
            if chosen.tidied_at:
                raise InvalidTransition("That attempt's branch was removed by Tidy up")
            sb = self.m.sandboxes.get(group.sandbox_id)
            if sb.state != "running" or not sb.container_id:
                raise InvalidTransition("Start the sandbox first, so the branch can be moved")
            try:
                await asyncio.to_thread(self.m.workspace.move_branch, sb, group, chosen.commit_sha)
            except WorkspaceError as e:
                self.db.audit(ip, "attempts.pick", group.sandbox_id, ok=False,
                              detail={"run": group.id, "attempt": chosen.id, "error": str(e)[:300]})
                raise SandboxError(str(e)) from e
            attempts = self.of(group)
            try:
                rep = json.loads(group.report) if group.report else {}
                picked = json.loads(chosen.report) if chosen.report else {}
            except ValueError:
                rep, picked = {}, {}
            rows = [row(a) for a in attempts]
            report = {**picked, "attempts": rows or rep.get("attempts", []), "picked": chosen.id}
            self.db.update_run(group, commit_sha=chosen.commit_sha, verify=chosen.verify,
                               verify_attempts=chosen.verify_attempts, report=json.dumps(report), review="ready")
            for a in attempts:
                if a.id != chosen.id:
                    self.db.update_run(a, review="discarded")
            self.m.evidence.move(chosen.id, group.id)
            await self._remove_worktrees(group, attempts)
            if summary := self.m._last_result(chosen.id):
                self.m.emit(group, {"type": "log", "kind": "result", "text": summary})
            self.m._sys(group, f"Picked attempt {chosen.attempt}" + (f" ({model_of(chosen)})" if model_of(chosen) else "")
                        + f": {group.branch} now has its work ({chosen.commit_sha[:10]})")
            if chosen.verify != "failed":
                try:
                    pushed = await asyncio.to_thread(self.m.workspace.push, sb, group, lambda t: self.m._sys(group, t))
                    if pushed:
                        self.db.update_run(group, pushed=True)
                except (WorkspaceError, SandboxError) as e:
                    self.m._sys(group, f"Couldn't push {group.branch}: {e}")
            self.db.audit(ip, "attempts.pick", group.sandbox_id, detail={"run": group.id, "attempt": chosen.id,
                                                                         "n": chosen.attempt,
                                                                         "commit": chosen.commit_sha})
            await self._resume_queue(group)
            return self.m.get(group.id)

    async def discard(self, group_id: str, ip: str) -> Run:
        """Keep none of the attempts."""
        lock = self._locks.setdefault(group_id, asyncio.Lock())
        async with lock:
            group = self._ready(group_id)
            attempts = self.of(group)
            self.db.update_run(group, review="discarded", reviewed_at=time.time())
            for a in attempts:
                self.db.update_run(a, review="discarded")
            await self._remove_worktrees(group, attempts)
            await self._restore(group)
            self.m._sys(group, "Discarded all the attempts")
            self.db.audit(ip, "attempts.discard", group.sandbox_id, detail={"run": group.id})
            await self._resume_queue(group)
            return self.m.get(group.id)

    async def _resume_queue(self, group: Run) -> None:
        """If the queue waited for this pick, it carries on."""
        sb = self.db.get_sandbox(group.sandbox_id)
        if sb is None or not sb.queue_paused or sb.queue_note != QUEUE_NOTE.format(id=group.id):
            return
        self.db.update_sandbox(sb, queue_paused=False, queue_note=None)
        self.db.audit("system", "queue.resume", sb.id, detail={"after": group.id})
        try:
            await self.m.queue.kick(sb.id)
        except Exception:  # noqa: BLE001
            log.exception("starting the next queued task after picking %s failed", group.id)

    def view(self, run_id: str) -> tuple[Run, list[Run]]:
        group = self.group_of(self.m.get(run_id))
        return group, self.of(group)

    def remember_models(self, task_id: str, models: list[str | None]) -> None:
        self.db.execute("INSERT OR REPLACE INTO attempt_tasks (task_id, models) VALUES (?, ?)",
                        (task_id, json.dumps(models)))

    def task_models(self, task_id: str) -> list[str | None] | None:
        found = self.db.query_one("SELECT models FROM attempt_tasks WHERE task_id = ?", (task_id,))
        try:
            models = json.loads(found["models"]) if found else None
        except ValueError:
            return None
        return models if isinstance(models, list) else None

    def forget_task(self, task_id: str) -> None:
        self.db.execute("DELETE FROM attempt_tasks WHERE task_id = ?", (task_id,))
