"""Agent runs: lifecycle, limits, event log and live fan-out.

    queued -> running -> succeeded | failed | cancelled | timed_out

One run per sandbox at a time. Every event is redacted, stored (up to RUN_MAX_EVENTS) and
published to WebSocket subscribers. Whatever the outcome, the agent's work is committed to
`agent/<run-id>` so it can be reviewed; only a successful run is pushed (if allowed).

Agents run detached in their sandbox, so a run survives a Kiln restart: the
runner state stored with the events says where to pick the output up again, and the owner can
send messages to a running agent.
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
import secrets
import threading
import time
from typing import Any

from . import config, github_auth
from .db import ACTIVE_RUN_STATES, Database, Run
from .redact import Redactor
from .team import ROLES_VERSION as TEAM_ROLES_VERSION
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .docker_backend import BackendError
from .hooks import HookCall, HookReply
from .loops import EDITS, LoopWatch
from .runners import MAX_MESSAGE, AgentRunner, RunError, RunProcess, RunSpec, check_choice
from .templates import TEMPLATES
from .sandboxes import CapacityError, InvalidTransition, NotFound, SandboxError, SandboxService
from .workspace import BRANCH_RE, Workspace, WorkspaceError

log = logging.getLogger(__name__)

FINAL_STATES = ("succeeded", "failed", "cancelled", "timed_out")
# Agents that work for another run in a worktree: a mission's builders and a group's attempts.
SUB_ROLES = ("builder", "attempt")


@dataclass
class HookHandler:
    """Reacts to a Claude Code hook. `wait` > 0: the hook waits up to that many
    seconds for the handlers' reply (a deny / exit 2 from any handler wins); 0: fire and forget.
    `fn(manager, run, call)` gets the hook's input in `call.payload`."""

    event: str
    fn: Callable[[RunManager, Run, HookCall], Awaitable[HookReply | None]]
    wait: int = 0
    matcher: str | None = None
    applies: Callable[[Run], bool] | None = None  # None: every run; else installed only where True
    matcher_for: Callable[[Run], str] | None = None  # a matcher that depends on the run
    installed: bool = True  # False: not a Claude Code hook, but a Kiln command using the channel
    wait_for: Callable[[Run], int] | None = None  # a wait that depends on the run

    def for_run(self, run: Run) -> bool:
        return self.applies is None or bool(self.applies(run))

    def wait_of(self, run: Run) -> int:
        return self.wait_for(run) if self.wait_for else self.wait

    def matcher_of(self, run: Run) -> str | None:
        return self.matcher_for(run) if self.matcher_for else self.matcher


_TOOL_LIST = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\|[A-Za-z][A-Za-z0-9_]*)*")


def merge_matchers(matchers: set[str | None]) -> str | None:
    """One matcher for every handler of an event: theirs if they agree, the union if each is a
    plain list of tool names, else None (every call goes to Kiln, and each handler filters)."""
    if None in matchers or not matchers:
        return None
    if len(matchers) == 1:
        return next(iter(matchers))
    if all(_TOOL_LIST.fullmatch(m or "") for m in matchers):
        return "|".join(sorted({t for m in matchers for t in (m or "").split("|")}))
    return None


async def mark_compaction(manager: RunManager, run: Run, call: HookCall) -> None:
    trigger = call.payload.get("trigger")
    how = "automatically, its context was full" if trigger == "auto" else "on request"
    manager._sys(run, f"The agent's context is being compacted ({how}); it continues from a summary")


def overflow_path(run_id: str):
    from pathlib import Path

    return Path(config.settings.db_path).parent / "run-logs" / f"{run_id}.jsonl.gz"


def overflow(run_id: str, event: dict[str, Any]) -> None:
    """Events past RUN_MAX_EVENTS: appended to a gzip file next to the database (the full log)."""
    import gzip

    path = overflow_path(run_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "at") as f:
            f.write(json.dumps(event) + "\n")
    except OSError:
        log.warning("couldn't keep the overflow log of run %s", run_id, exc_info=True)


def outcome(run: Run) -> str:
    """How a finished run ended, in words for the agent continuing it."""
    if run.state == "succeeded":
        how = "finished"
    elif run.state == "timed_out":
        how = f"was stopped at its time limit ({run.timeout // 60} min) before finishing"
    elif run.state == "cancelled":
        how = "was cancelled by the owner before finishing"
    else:
        how = "failed" + (f" ({run.error.splitlines()[0][:200]})" if run.error else "")
    if run.verify == "failed":
        how += f", and its checks (`{run.verify_cmd}`) fail"
    elif run.verify == "passed":
        how += ", and its checks pass"
    return how


def needs_review(run: Run, state: str, commit: str | None) -> bool:
    """A finished run whose work waits for the owner: it succeeded and left commits on its branch.
    A builder's work goes to its lead, and an attempt's is chosen among its group's."""
    return state == "succeeded" and bool(commit) and run.role not in SUB_ROLES


def default_hooks() -> list[HookHandler]:
    from .owner import owner_hooks
    from .verify import stop_handler

    from .ledger import ledger_hook
    from .orchestrator import mission_hooks
    from .quality import quality_hooks
    from .team import team_hooks

    # quality and mission hooks before the owner's: an edit to a protected file, or to one another
    # builder owns, is denied without asking anyone
    return [HookHandler("PreCompact", mark_compaction), stop_handler(), *quality_hooks(), *mission_hooks(),
            *team_hooks(), *owner_hooks(), ledger_hook()]


class RunManager:
    def __init__(self, db: Database, sandboxes: SandboxService, runners: dict[str, AgentRunner],
                 workspace: Workspace) -> None:
        self.db = db
        self.sandboxes = sandboxes
        self.runners = runners
        self.workspace = workspace
        self._lock = threading.Lock()
        self._seq: dict[str, int] = {}
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self._procs: dict[str, RunProcess] = {}
        self._cancel_reason: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._dropped: set[str] = set()
        self._hook_tasks: set[asyncio.Task] = set()
        self.hooks: list[HookHandler] = default_hooks()
        self.verify_attempts: dict[str, int] = {}  # run id -> times sent back by failing checks
        self.verify_gave_up: set[str] = set()
        from .owner import Owner

        self.owner = Owner(self)
        self._timeouts: dict[str, asyncio.Timeout] = {}
        self._paused: dict[str, tuple[int, float]] = {}  # run id -> (open owner requests, since)
        self._budget_warned: set[str] = set()
        self.on_finished = None  # callable(run, sandbox_name), e.g. Notifier.run_finished
        # Called with every finished run (builders and attempts too) once it's recorded; may be async.
        self.finish_listeners: list[Callable[[Run], Any]] = []
        from .jobs import Jobs

        self.jobs = Jobs()
        from .taskqueue import TaskQueue

        self.queue = TaskQueue(self)
        from .accounts import Lanes
        from .missions import Missions

        from .orchestrator import Orchestrator

        self.missions = Missions(db)
        from .uploads import Uploads

        self.uploads = Uploads(db)
        from .housekeeping import Housekeeping

        self.housekeeping = Housekeeping(self)
        from .evidence import Evidence

        self.evidence = Evidence(self)
        self.lanes = Lanes(self)
        self.orchestrator = Orchestrator(self)
        from .attempts import Attempts

        self.attempts = Attempts(self)

        from .playbooks import Playbooks
        from .schedules import Schedules
        from .suggestions import Suggestions

        self.playbooks = Playbooks(db)
        self.schedules = Schedules(self)
        self.suggestions = Suggestions(self)

    def get(self, run_id: str) -> Run:
        run = self.db.get_run(run_id)
        if run is None:
            raise NotFound("No such run")
        return run

    def active_for(self, sandbox_id: str) -> Run | None:
        runs = self.db.list_runs(sandbox_id=sandbox_id, states=ACTIVE_RUN_STATES, limit=1)
        return runs[0] if runs else None

    def emit(self, run: Run, event: dict[str, Any], runner_state: dict[str, Any] | None = None) -> None:
        """Store and publish an event; `runner_state` (if given) is stored with it atomically."""
        event = Redactor.from_settings().obj(event)
        seq = self._seq.get(run.id)
        if seq is None:  # e.g. a rewind after the run ended: carry on from the stored log
            seq = self.db.last_run_seq(run.id) + 1
        self._seq[run.id] = seq + 1
        ts = time.time()
        if seq < config.settings.run_max_events or event["type"] in ("status", "done", "cost"):
            self.db.add_run_event(run.id, seq, ts, event, runner_state)
        else:
            if run.id not in self._dropped:
                self._dropped.add(run.id)
                self.db.add_run_event(run.id, seq, ts, {"type": "log", "kind": "system",
                                                        "text": "Log limit reached; the rest is kept in the full "
                                                                "log (download it from the run)."}, runner_state)
            elif runner_state is not None:
                self.db.add_run_event(run.id, seq, ts, None, runner_state)
            overflow(run.id, {"seq": seq, "ts": ts, **event})
        for q in list(self._subscribers.get(run.id, ())):
            q.put_nowait({"seq": seq, "ts": ts, **event})

    def subscribe(self, run_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(run_id, set()).add(q)
        return q

    def unsubscribe(self, run_id: str, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(run_id)
        if subs:
            subs.discard(q)
            if not subs:
                del self._subscribers[run_id]

    def _sys(self, run: Run, text: str) -> None:
        self.emit(run, {"type": "log", "kind": "system", "text": text})

    def _status(self, run: Run, state: str, **fields: Any) -> None:
        self.db.update_run(run, state=state, **fields)
        self.emit(run, {"type": "status", "state": state})

    def latest_work(self, sandbox_id: str) -> Run | None:
        """The newest succeeded run of the sandbox that committed something: by default a new run
        builds on its work (unless that's in the base branch already, see workspace.prepare). Work
        the owner merged (squashed, perhaps) or discarded isn't built on."""
        for r in self.db.list_runs(sandbox_id=sandbox_id, limit=50):
            if r.state == "succeeded" and r.commit_sha and r.branch and not r.archived and not r.tidied_at \
                    and r.review not in ("merged", "discarded"):
                return r
        return None

    def create(self, *, sandbox_id: str, prompt: str, runner: str, timeout: int | None,
               max_turns: int | None, ip: str, continue_from: str | None = None,
               fresh: bool = False, build_on: str | None = None, mission: bool = False,
               attachments: list[str] | None = None, from_task: str | None = None,
               model: str | None = None, effort: str | None = None, source: str | None = None,
               push_to: str | None = None, playbook_id: str | None = None) -> Run:
        """Validate and record a run. Call `launch(run)` from the event loop afterwards.
        `continue_from`: a finished run of this sandbox whose branch (and agent session) the new
        run picks up. Otherwise the run starts from `build_on` (a run of this sandbox) or, unless
        `fresh`, from the latest run's work (latest_work); else from the base branch.
        `mission`: the agent leads a mission: it may plan tasks for builders.
        `attachments`: ids of checked uploads sent with the prompt; `from_task`: the
        queued task this run comes from, whose attachments it takes over.
        `model`, `effort`: for this run's agent (None: the configured default). `source`: who
        started it (Run.source). `push_to`: an agent/ branch its work is pushed to instead of its
        own, e.g. the branch of the pull request it fixes; it must continue that branch's run.
        `playbook_id`: the playbook the prompt came from, kept for the record."""
        s = config.settings
        try:
            model, effort = check_choice(model, effort)
        except RunError as e:
            raise InvalidTransition(str(e)) from e
        if push_to is not None:
            if continue_from is None or not BRANCH_RE.fullmatch(push_to):
                raise InvalidTransition("push_to needs a run to continue, and an agent/ branch")
        built_on = None
        if continue_from is None and build_on is not None:
            on = self.db.get_run(build_on)
            if on is None or on.sandbox_id != sandbox_id or not on.branch:
                raise NotFound("No such run in this sandbox to build on")
            if on.tidied_at:
                raise InvalidTransition("That run's branch was removed by Tidy up; start fresh instead")
            built_on = on.id
        elif continue_from is None and not fresh:
            on = self.latest_work(sandbox_id)
            built_on = on.id if on else None
        if continue_from is not None:
            parent = self.db.get_run(continue_from)
            if parent is None or parent.sandbox_id != sandbox_id:
                raise NotFound("No such run in this sandbox to continue")
            if parent.active:
                raise InvalidTransition("That run is still going; send it a message instead")
            if not parent.base_branch or not parent.branch:
                raise InvalidTransition("That run never got as far as its branch, so there's nothing to continue")
            if parent.tidied_at:
                raise InvalidTransition("That run's branch was removed by Tidy up, so it can't be continued; "
                                        "start a new run instead")
            if parent.runner != runner:
                raise InvalidTransition("A run can only be continued by the same agent")
        if mission and runner != "claude-code":
            raise InvalidTransition("Only Claude Code can lead a mission")
        sb = self.sandboxes.get(sandbox_id)
        if sb.state != "running" or not sb.container_id:
            raise InvalidTransition("Start the sandbox first")
        agent = self.runners.get(runner)
        if agent is None:
            raise SandboxError(f"Unknown runner {runner!r}")
        if problem := agent.problem():
            raise SandboxError(problem)
        account = self.lanes.account_of(sb)
        if runner == "claude-code":
            self.lanes.check_start(account)
        host = self.sandboxes.host_state()
        if host.free_disk < s.min_free_disk:
            reason = (f"Only {host.free_disk / 2**30:.0f} GB of disk is free; runs need at least "
                      f"{s.min_free_disk / 2**30:.0f} GB. Try Clean up on the Sandboxes page.")
            self.db.audit(ip, "run.start", sandbox_id, ok=False, detail={"blocked": [reason]})
            raise CapacityError([reason])
        if host.mem_available < s.memory_reserve:
            reason = (f"Only {host.mem_available / 2**30:.1f} GB of memory is available; runs need "
                      f"{s.memory_reserve / 2**30:.0f} GB left free for the rest of the server.")
            self.db.audit(ip, "run.start", sandbox_id, ok=False, detail={"blocked": [reason]})
            raise CapacityError([reason])
        from .repo_config import effective

        settings = effective(sb)
        with self._lock:
            if active := self.active_for(sandbox_id):
                raise InvalidTransition(f"Run {active.id} is still {active.state} in this sandbox")
            rid = secrets.token_hex(6)
            if attachments:
                self.uploads.reserve(attachments, run_id=rid)
            elif from_task:
                self.uploads.move_task_to_run(from_task, rid)
            run = Run(id=rid, sandbox_id=sandbox_id, runner=runner, prompt=prompt,
                      timeout=min(timeout or (s.mission_timeout_default if mission else s.run_timeout_default),
                                  s.run_timeout_max),
                      max_turns=min(max_turns or s.run_max_turns_default, s.run_max_turns_max),
                      branch=f"agent/{rid}", verify_cmd=settings.verify_cmd, parent_run_id=continue_from,
                      built_on=built_on,
                      budget_usd=sb.budget_usd or None, approval_rules=sb.approval_rules or None,
                      account=account, quality=settings.quality.dump(),
                      team=(bool(sb.team) or mission) and runner == "claude-code",
                      roles_version=TEAM_ROLES_VERSION if runner == "claude-code" else None,
                      role="lead" if mission else None, model=model, effort=effort, source=source,
                      push_to=push_to, playbook_id=playbook_id,
                      pr_url=parent.pr_url if push_to else None)
            self.db.insert_run(run)
            self.missions.start_for_run(run, self.db.get_run(continue_from) if continue_from else None)
        self.db.audit(ip, "run.start", sandbox_id, detail={"run": rid, "runner": runner, "prompt": prompt[:200],
                                                           **({"continues": continue_from} if continue_from else {})})
        self.emit(run, {"type": "status", "state": "queued"})
        return run

    def launch(self, run: Run) -> asyncio.Task:
        task = asyncio.create_task(self.attempts.execute(run) if run.role == "attempts" else self._execute(run))
        self._tasks[run.id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run.id, None))
        return task

    def open_pr(self, run_id: str, ip: str, draft: bool = False) -> Run:
        """Push the run's branch if it isn't yet (the owner asked, so the automatic-push setting
        doesn't apply), then open a pull request into its base branch."""
        from .github import GitHubError, open_pull_request, repo_slug

        run = self.get(run_id)
        if run.active:
            raise InvalidTransition("Wait for the run to finish")
        if run.pr_url:
            return run
        if not (run.branch and run.base_branch and run.commit_sha):
            raise InvalidTransition("This run made no commits, so there's nothing to open a pull request for")
        sb = self.sandboxes.get(run.sandbox_id)
        if not sb.repo_url:
            raise InvalidTransition("This sandbox has no repository")
        try:
            repo_slug(sb.repo_url)
            if not run.pushed:
                if sb.state != "running" or not sb.container_id:
                    raise InvalidTransition("Start the sandbox first, so the branch can be pushed")
                if not github_auth.configured():
                    raise GitHubError("No GitHub access is set up on the server (a GitHub App: "
                                      "python -m app.set_github_app, or a token: python -m app.set_secret github)")
                if not self.workspace.push(sb, run, lambda t: self._sys(run, t), explicit=True):
                    raise GitHubError("The branch couldn't be pushed")
                self.db.update_run(run, pushed=True)
            url = open_pull_request(sb.repo_url, run, draft=draft)
        except (GitHubError, WorkspaceError) as e:
            self.db.audit(ip, "run.pr", run.sandbox_id, ok=False, detail={"run": run.id, "error": str(e)[:300]})
            raise SandboxError(str(e)) from e
        self.db.update_run(run, pr_url=url)
        self._sys(run, f"Opened pull request {url}")
        self.db.audit(ip, "run.pr", run.sandbox_id, detail={"run": run.id, "url": url})
        return run

    def can_send(self, run_id: str) -> bool:
        proc = self._procs.get(run_id)
        return bool(proc is not None and getattr(proc, "can_send", False) and run_id not in self._cancel_reason)

    async def send(self, run_id: str, text: str, ip: str) -> None:
        run = self.get(run_id)
        text = text.strip()
        if not text or len(text) > MAX_MESSAGE:
            raise RunError(f"A message must be 1 to {MAX_MESSAGE} characters")
        proc = self._procs.get(run_id)
        if not run.active or proc is None or run_id in self._cancel_reason:
            raise RunError("The run isn't running any more; start a new run instead")
        if not hasattr(proc, "send"):
            raise RunError("This agent can't take messages while it works")
        self.db.audit(ip, "run.message", run.sandbox_id, detail={"run": run_id, "text": text[:200]})
        try:
            await proc.send(text)
        except BackendError as e:
            raise RunError(f"Couldn't deliver the message: {e}") from e

    async def cancel(self, run_id: str, ip: str, reason: str = "cancelled") -> Run:
        run = self.get(run_id)
        if not run.active:
            return run
        self._cancel_reason.setdefault(run_id, reason)
        self.db.audit(ip, "run.cancel", run.sandbox_id, detail={"run": run_id, "reason": reason})
        if proc := self._procs.get(run_id):
            await proc.cancel()
        if run.role == "attempts":
            await self.attempts.cancel_group(run, ip)
        return self.get(run_id)

    async def cancel_for_sandbox(self, sandbox_id: str, ip: str, wait: float = 30) -> None:
        """Before a sandbox is stopped or destroyed: end its run cleanly."""
        run = self.active_for(sandbox_id)
        if run is None:
            return
        await self.cancel(run.id, ip, reason="cancelled")
        if task := self._tasks.get(run.id):
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait)
            except TimeoutError:
                pass

    def reconcile_on_startup(self) -> list[tuple[Run, dict[str, Any]]]:
        """Runs that were active when Kiln stopped: those whose agent is still running (or has
        finished since) are returned with their runner state, to `resume()`. The rest can't be
        followed any more: stop them and mark them failed."""
        from .runners import kill_argv

        resumable: list[tuple[Run, dict[str, Any]]] = []
        for run in self.db.list_runs(states=ACTIVE_RUN_STATES, limit=1000, builders=True):
            sb = self.db.get_sandbox(run.sandbox_id)
            alive = bool(sb and sb.container_id and sb.state == "running")
            if alive and run.role == "attempts" and run.state == "running" and run.base_branch:
                resumable.append((run, {}))  # it waits for its attempts, which are resumed or failed here
                continue
            if alive and (state := self._resumable(run, sb)) is not None:
                resumable.append((run, state))
                continue
            if alive:
                try:
                    self.sandboxes.backend.exec(sb.container_id, kill_argv(run.id), 30)
                except Exception:  # noqa: BLE001
                    pass
            self.db.update_run(run, state="failed", error="Kiln restarted during the run",
                               finished_at=time.time())
        return resumable

    def _resumable(self, run: Run, sb) -> dict[str, Any] | None:
        runner = self.runners.get(run.runner)
        if run.state != "running" or not run.base_branch or not run.runner_state:
            return None
        if not (hasattr(runner, "attach") and hasattr(runner, "status")):
            return None
        try:
            state = json.loads(run.runner_state)
            status = runner.status(self._spec(run, sb))
        except Exception:  # noqa: BLE001
            log.warning("can't check run %s after the restart", run.id, exc_info=True)
            return None
        return state if isinstance(state, dict) and status in ("ALIVE", "DONE") else None

    def resume(self, run: Run, state: dict[str, Any]) -> asyncio.Task:
        task = asyncio.create_task(self.attempts.execute(run, resumed=True) if run.role == "attempts"
                                   else self._execute(run, resume=state))
        self._tasks[run.id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run.id, None))
        return task

    def _spec(self, run: Run, sb) -> RunSpec:
        hooks: dict[str, int] = {}
        matchers: dict[str, set[str | None]] = {}
        for h in self.hooks:
            if not h.installed or not h.for_run(run):
                continue
            hooks[h.event] = max(hooks.get(h.event, 0), h.wait_of(run))
            matchers.setdefault(h.event, set()).add(h.matcher_of(run))
        return RunSpec(run_id=run.id, container_id=sb.container_id or "", prompt=run.prompt, account=run.account or "1",
                       timeout=run.timeout, max_turns=run.max_turns, branch=run.branch or "",
                       preview_port=TEMPLATES[sb.template].preview_port, sandbox_id=sb.id, hooks=hooks,
                       hook_matchers={e: m for e, ms in matchers.items() if (m := merge_matchers(ms))},
                       team=bool(run.team), start_sha=run.start_sha or "", role=run.role or "",
                       workdir=run.workdir or "", model=run.model or "", effort=run.effort or "")

    def _share_hooks(self, run: Run, spec: RunSpec) -> None:
        """A sandbox has one hook settings file for all its agents, so a run that
        starts while others go installs the hooks they need too. Each agent's hooks reach only its
        own run, and Kiln answers at once any that no handler of that run wants."""
        others = [r for r in self.db.list_runs(sandbox_id=run.sandbox_id, states=("running",), limit=20,
                                               builders=True)
                  if r.id != run.id and r.runner == run.runner]
        if not others:
            return
        sb = self.sandboxes.get(run.sandbox_id)
        matchers: dict[str, set[str | None]] = {e: {m} for e, m in spec.hook_matchers.items()}
        for e in spec.hooks:
            matchers.setdefault(e, {None})
        for other in others:
            o = self._spec(other, sb)
            for e, wait in o.hooks.items():
                spec.hooks[e] = max(spec.hooks.get(e, 0), wait)
                matchers.setdefault(e, set()).add(o.hook_matchers.get(e))
        spec.hook_matchers = {e: m for e, ms in matchers.items() if (m := merge_matchers(ms))}

    async def _attach(self, run: Run, spec: RunSpec) -> None:
        """Copy the files sent with the prompt into the sandbox (root-owned, read-only) and tell the
        agent where they are."""
        rows = self.db.run_uploads(run.group_id if run.role == "attempt" and run.group_id else run.id)
        if not rows:
            return
        from .uploads import prompt_note

        entries, paths = await asyncio.to_thread(self.uploads.sandbox_entries, run.id, rows)
        await asyncio.to_thread(self.sandboxes.backend.put_tree, spec.container_id, entries)
        note = prompt_note(rows, paths)
        spec.prompt = f"{spec.prompt}\n\n{note}"
        if spec.fallback_prompt:
            spec.fallback_prompt = f"{spec.fallback_prompt}\n\n{note}"
        self._sys(run, f"Attached {len(rows)} file{'s' if len(rows) != 1 else ''} for the agent: "
                       + ", ".join(r["name"] for r in rows))

    async def _ledger(self, sb, run: Run) -> None:
        if run.runner == "claude-code" and run.role not in SUB_ROLES:  # its lead or group keeps the ledger
            from .ledger import refresh_quietly

            await refresh_quietly(self, self.sandboxes.get(sb.id), run)

    def _background(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._hook_tasks.add(task)
        task.add_done_callback(self._hook_tasks.discard)

    async def _checkpoint_loop(self, run: Run, sb, poke: asyncio.Event) -> None:
        s = config.settings
        while True:
            try:
                await asyncio.wait_for(poke.wait(), s.checkpoint_interval)
            except TimeoutError:
                pass
            if poke.is_set():
                poke.clear()
                await asyncio.sleep(s.checkpoint_debounce)  # let a burst of edits finish
            await self._checkpoint(run, sb)

    async def _checkpoint(self, run: Run, sb) -> None:
        if not hasattr(self.workspace, "checkpoint") or not run.base_branch:
            return
        n = len(self.db.checkpoints(run.id)) + 1
        try:
            res = await asyncio.to_thread(self.workspace.checkpoint, sb, run, n)
        except Exception:  # noqa: BLE001  (e.g. the agent holds a git lock; next time then)
            log.info("no checkpoint for run %s this time", run.id, exc_info=True)
            return
        if res is None:
            return
        sha, files = res
        self.db.add_checkpoint(run.id, n, sha, self._seq.get(run.id, 1) - 1, files)
        self.emit(run, {"type": "log", "kind": "checkpoint", "n": n, "sha": sha, "files": files[:20],
                        "text": f"Checkpoint {n}: {len(files)} file{'' if len(files) == 1 else 's'} changed"})

    async def rewind(self, run_id: str, n: int, ip: str) -> Run:
        run = self.get(run_id)
        if run.active:
            raise InvalidTransition("Stop the run before rewinding it")
        if active := self.active_for(run.sandbox_id):
            raise InvalidTransition(f"Run {active.id} is going in this sandbox")
        if run.tidied_at:
            raise InvalidTransition("That run's branch was removed by Tidy up")
        cp = next((c for c in self.db.checkpoints(run_id) if c["n"] == n), None)
        if cp is None:
            raise NotFound("No such checkpoint")
        sb = self.sandboxes.get(run.sandbox_id)
        if sb.state != "running":
            raise InvalidTransition("Start the sandbox first")
        await asyncio.to_thread(self.workspace.rewind, sb, run, cp["sha"])
        self.db.update_run(run, rewound_to=n, commit_sha=cp["sha"])
        self.db.audit(ip, "run.rewind", run.sandbox_id, detail={"run": run_id, "checkpoint": n})
        self.emit(run, {"type": "log", "kind": "system",
                        "text": f"Rewound {run.branch} to checkpoint {n}; continue the run to carry on from there"})
        return run

    async def _loop_tripped(self, run: Run, proc: RunProcess, watch: LoopWatch, why: str) -> None:
        watch.trips += 1
        self.emit(run, {"type": "log", "kind": "loop", "text": f"The agent {why}"})
        if watch.trips == 1 and getattr(proc, "can_send", False):
            try:
                await proc.send(f"[Kiln] You {why}. Stop and step back: work out why it keeps failing before trying "
                                "again, and take a different approach. If the sandbox itself is in the way (network "
                                "rules, no root), work around it or say so in your summary.")
                return
            except Exception:  # noqa: BLE001
                pass
        gw, digest = self._gateway_for(run, proc)
        if gw is not None:
            await asyncio.to_thread(gw.hold, digest, True)
        self.owner.create(run, "stuck", "The agent seems stuck",
                          f"It {why}" + (", even after being told to step back" if watch.trips > 1 else "") +
                          ". Its API calls are on hold. Let it continue (optionally with advice, which is sent to "
                          "it), or stop the run.", ["Continue", "Stop"], config.settings.budget_wait)

    async def stuck_decided(self, run_id: str, ans: dict[str, Any] | None) -> None:
        run = self.db.get_run(run_id)
        if run is None or not run.active:
            return
        proc = self._procs.get(run_id)
        if ans and ans.get("choice") == "continue":
            gw, digest = self._gateway_for(run, proc)
            if gw is not None:
                await asyncio.to_thread(gw.hold, digest, False)
            if ans.get("text") and proc is not None and getattr(proc, "can_send", False):
                await proc.send(f"[Owner] {ans['text']}")
            return
        self._sys(run, "Stopped: the agent was stuck" + ("" if ans else " and nobody answered"))
        await self.cancel(run_id, "owner" if ans else "system", reason="cancelled")

    async def _report(self, sb, run: Run) -> None:
        from .report import build

        stats = None
        if run.base_branch and hasattr(self.workspace, "stats"):
            try:
                stats = await asyncio.to_thread(self.workspace.stats, sb, run)
            except Exception:  # noqa: BLE001
                log.info("no diff stats for run %s", run.id, exc_info=True)
        import dataclasses

        fresh = dataclasses.replace(self.db.get_run(run.id) or run, state=run.state)
        report = build(fresh, self._last_result(run.id), stats, len(self.db.checkpoints(run.id)),
                       self.db.list_requests(run_id=run.id, limit=200), self.db.run_events(run.id))
        self.db.update_run(run, report=json.dumps(report))

    def pause_clock(self, run: Run, delta: int) -> None:
        """Owner requests open (+1) and close (-1). While any is open the run's time limit stops."""
        count, since = self._paused.get(run.id, (0, 0.0))
        now = time.monotonic()
        if count == 0 and delta > 0:
            since = now
        count = max(0, count + delta)
        if count == 0 and delta < 0 and since:
            waited = now - since
            fresh = self.db.get_run(run.id)
            total = (fresh.paused_seconds if fresh else 0) + waited
            self.db.update_run(run, paused_seconds=total)
            if clock := self._timeouts.get(run.id):
                if (when := clock.when()) is not None:
                    clock.reschedule(when + waited)
            since = 0.0
        self._paused[run.id] = (count, since)

    def time_left(self, run_id: str) -> float | None:
        """Seconds before the run's time limit (pauses included), or None when it isn't running."""
        clock = self._timeouts.get(run_id)
        when = clock.when() if clock is not None else None
        return None if when is None else max(0.0, when - asyncio.get_running_loop().time())

    def _gateway_for(self, run: Run, proc: RunProcess | None):
        gw = getattr(self.runners.get(run.runner), "gateway", None)
        state = proc.state() if proc is not None and hasattr(proc, "state") else {}
        digest = state.get("key_digest")
        if gw is None or not digest or not getattr(self.runners.get(run.runner), "via_gateway", False):
            return None, None
        return gw, digest

    async def _meter_loop(self, run: Run, proc: RunProcess) -> None:
        while True:
            await asyncio.sleep(config.settings.meter_interval)
            await self._meter_once(run, proc)

    async def _meter_once(self, run: Run, proc: RunProcess | None) -> None:
        from .usage import RunUsage

        gw, digest = self._gateway_for(run, proc)
        if gw is None:
            return
        fresh = self.db.get_run(run.id)
        u = RunUsage.load(fresh.usage if fresh else None)
        try:
            records, u.offset = await asyncio.to_thread(gw.read_usage, digest, u.offset)
        except Exception:  # noqa: BLE001  (the gateway may be restarting)
            log.warning("couldn't read the usage of run %s", run.id, exc_info=True)
            return
        if not records:
            return
        for rec in records:
            u.add(rec)
        self.db.update_run(run, usage=u.dump(), cost_est=round(u.cost, 4))
        await self._check_budget(run, u.cost, gw, digest)

    async def _check_budget(self, run: Run, cost: float, gw, digest: str) -> None:
        fresh = self.db.get_run(run.id)
        budget = fresh.budget_usd if fresh else None
        if not budget or fresh is None or not fresh.active:
            return
        if cost >= 0.8 * budget and run.id not in self._budget_warned and self.owner.notify:
            self._budget_warned.add(run.id)
            sb = self.sandboxes.get(run.sandbox_id)
            self._sys(run, f"The run has used about ${cost:.2f} of its ${budget:.2f} budget")
            self.owner.notify({"kind": "run.budget", "title": f"{sb.name}: run at 80% of its budget",
                               "body": f"About ${cost:.2f} of ${budget:.2f}", "sandbox": run.sandbox_id,
                               "run": run.id, "url": f"/sandboxes/{run.sandbox_id}/runs?run={run.id}"})
        open_budget = [r for r in self.db.list_requests(state="pending", run_id=run.id) if r["kind"] == "budget"]
        if cost >= budget and not open_budget:
            await asyncio.to_thread(gw.hold, digest, True)
            self._sys(run, f"Over its ${budget:.2f} budget (about ${cost:.2f} used): the agent is paused")
            self.owner.create(run, "budget", f"Over its ${budget:.2f} budget",
                              f"The run has used about ${cost:.2f} (estimated at API prices) of its ${budget:.2f} "
                              "budget. Its API calls are on hold. Extend the budget to let it carry on, or stop it.",
                              ["Extend", "Stop"], config.settings.budget_wait, data={"spent": round(cost, 4),
                                                                                       "budget": budget})

    async def budget_decided(self, run_id: str, ans: dict[str, Any] | None) -> None:
        run = self.db.get_run(run_id)
        if run is None or not run.active:
            return
        gw, digest = self._gateway_for(run, self._procs.get(run_id))
        if ans and ans.get("choice") == "extend":
            self.db.update_run(run, budget_usd=(run.budget_usd or 0) + float(ans["amount"]))
            self._budget_warned.discard(run_id)
            if gw is not None:
                await asyncio.to_thread(gw.hold, digest, False)
            self._sys(run, f"Budget raised to ${run.budget_usd:.2f}; the agent carries on")
            return
        self._sys(run, "Stopped at its budget" + ("" if ans else " (no answer in time)"))
        await self.cancel(run_id, "owner" if ans else "system", reason="cancelled")

    def _continue(self, spec: RunSpec, run: Run, parent: Run) -> None:
        """The new run's first message: how the previous run ended, then the new request. If the
        agent's session can't be resumed, also what the previous run was asked and said."""
        note = (f"[Kiln] This continues an earlier run in this sandbox. That run {outcome(parent)}. "
                f"Its work is committed on this branch, which starts where it stopped.")
        spec.prompt = f"{note}\n\n{run.prompt}"
        spec.resume_session = parent.session_id
        summary = self._last_result(parent.id) or "(it gave no summary)"
        spec.fallback_prompt = (f"{note} You don't have that conversation any more; here is what matters.\n\n"
                                f"It was asked:\n{parent.prompt[:4000]}\n\nIts final summary:\n{summary[:4000]}"
                                + ("\n\nIt continued an even earlier run; look at the git log for the rest."
                                   if parent.parent_run_id else "")
                                + f"\n\nNow:\n{run.prompt}")

    def _last_result(self, run_id: str) -> str | None:
        texts = [e.get("text") for e in self.db.run_events(run_id) if e.get("kind") == "result"]
        return texts[-1] if texts else None

    def _on_hook(self, run: Run, proc: RunProcess, event: dict[str, Any]) -> None:
        call = HookCall(event=event["event"], id=event["id"])
        task = asyncio.create_task(self._handle_hook(run, proc, call))
        self._hook_tasks.add(task)  # handled alongside the log: a waiting handler holds nothing up
        task.add_done_callback(self._hook_tasks.discard)

    async def _handle_hook(self, run: Run, proc: RunProcess, call: HookCall) -> None:
        handlers = [h for h in self.hooks if h.event == call.event and h.for_run(run)]
        waits = any(h.wait_of(run) > 0 for h in handlers)
        replies: list[HookReply] = []
        try:
            if handlers and hasattr(proc, "hook_payload"):
                call.payload = await proc.hook_payload(call.id)
            for h in handlers:
                try:
                    if (r := await h.fn(self, run, call)) is not None:
                        replies.append(r)
                        if r.code == 2 or (r.stdout or {}).get("hookSpecificOutput", {}).get(
                                "permissionDecision") == "deny":
                            break  # decided: e.g. a protected file's edit isn't put to the owner
                except Exception:  # noqa: BLE001  (one handler never breaks the run)
                    log.exception("hook handler for %s failed in run %s", call.event, run.id)
            # With no handler of this run (another agent's hook, shared settings), answer at once.
            if (waits or not handlers) and hasattr(proc, "reply_hook"):
                blocking = [r for r in replies if r.code == 2]
                denied = [r for r in replies if (r.stdout or {}).get("hookSpecificOutput", {})
                          .get("permissionDecision") == "deny"]
                reply = (blocking or denied or replies or [HookReply()])[0]
                await proc.reply_hook(call.id, reply)
        except Exception:  # noqa: BLE001  (e.g. the sandbox stopped meanwhile)
            log.warning("couldn't handle the %s hook of run %s", call.event, run.id, exc_info=True)

    def _progress(self, run: Run, proc: RunProcess) -> dict[str, Any] | None:
        state = proc.state() if hasattr(proc, "state") else None
        if state and state.get("session_id") and state["session_id"] != run.session_id:
            self.db.update_run(run, session_id=str(state["session_id"])[:100])
        return state

    async def _execute(self, run: Run, resume: dict[str, Any] | None = None) -> None:
        sb = self.sandboxes.get(run.sandbox_id)
        spec = self._spec(run, sb)
        state, error, outcome = "failed", None, None
        runner = self.runners[run.runner]
        if resume is None:
            self._status(run, "running", started_at=time.time())
            limit: float = run.timeout
        else:  # Kiln restarted while the agent ran: pick up where the stored events end
            self._seq[run.id] = self.db.last_run_seq(run.id) + 1
            limit = max(1.0, run.timeout + (run.paused_seconds or 0) - (time.time() - (run.started_at or time.time())))
        proc: RunProcess | None = None
        meter: asyncio.Task | None = None
        checkpoints: asyncio.Task | None = None
        clock_watch: asyncio.Task | None = None
        try:
            if run.id in self._cancel_reason:
                raise asyncio.CancelledError
            if resume is None:
                parent = self.db.get_run(run.parent_run_id) if run.parent_run_id else None
                on = self.db.get_run(run.built_on) if run.built_on else None
                lead = self.db.get_run(run.lead_run_id) if run.lead_run_id else None
                if run.role == "builder":
                    if lead is None:
                        raise WorkspaceError("The builder's lead run is gone")
                    base = await asyncio.to_thread(self.workspace.prepare_worktree, sb, lead, run,
                                                   lambda t: self._sys(run, t))
                elif run.role == "attempt":
                    base = await asyncio.to_thread(self.attempts.prepare, sb, run, lambda t: self._sys(run, t))
                    spec.prompt = self.attempts.brief(run, spec.prompt)
                else:
                    base = await asyncio.to_thread(self.workspace.prepare, sb, run, lambda t: self._sys(run, t),
                                                   parent.branch if parent else None, on.branch if on else None)
                self.db.update_run(run, base_branch=base, start_mode=run.start_mode, start_sha=run.start_sha,
                                   prev_head=run.prev_head,
                                   built_on=run.built_on if run.start_mode == "on" else None)
                if not sb.base_branch and run.role not in SUB_ROLES:
                    self.db.update_sandbox(sb, base_branch=base)
                if run.role not in ("builder", "attempt"):  # they work in the main run's /workspace, set up already
                    from .repo_config import before_run

                    await before_run(self, sb, run)
                    spec = self._spec(run, sb)
                spec.start_sha = run.start_sha or ""
                await self._ledger(sb, run)
                if parent:
                    self._continue(spec, run, parent)
                elif on and run.start_mode == "on":
                    first = (on.prompt.strip().splitlines() or [""])[0][:300]
                    spec.prompt = (f"[Kiln] This branch already has the work of an earlier run in this sandbox "
                                   f"(it was asked: \"{first}\"); see the git log. Build on it.\n\n{spec.prompt}")
                await self._attach(run, spec)
                self._share_hooks(run, spec)
                proc = await runner.start(spec)
                if parent:
                    resumed = getattr(proc, "outcome", None) and proc.outcome.extra.get("resumed")
                    self._sys(run, f"Continuing run {parent.id} in the same agent session" if resumed else
                              f"Continuing run {parent.id}; its agent session isn't available, so the agent "
                              "gets a summary of it instead")
            else:
                try:
                    proc = await runner.attach(spec, resume)
                except Exception:
                    from .runners import kill_argv  # don't leave an agent running unsupervised

                    await asyncio.to_thread(self.sandboxes.backend.exec, spec.container_id, kill_argv(run.id), 30)
                    raise
                self._sys(run, "Kiln restarted; following the agent again")
            self._procs[run.id] = proc
            if run.role == "lead" and hasattr(proc, "keep_open"):
                proc.keep_open = lambda: self.orchestrator.keep_open(run.id)
            if resume is None and hasattr(proc, "state"):  # where to re-attach from, before any output
                self.db.update_run(run, runner_state=json.dumps(self._progress(run, proc)))
            if run.id in self._cancel_reason:
                await proc.cancel()
            meter = asyncio.create_task(self._meter_loop(run, proc))
            poke = asyncio.Event()
            if run.role not in SUB_ROLES:  # checkpoints snapshot /workspace, not a worktree
                checkpoints = asyncio.create_task(self._checkpoint_loop(run, sb, poke))
            watches: dict[str | None, LoopWatch] = {}  # one loop breaker per agent: the lead and each helper
            try:
                async with asyncio.timeout(limit) as clock:
                    self._timeouts[run.id] = clock
                    if run.role == "lead":  # once the clock exists: it reads the time left from it
                        clock_watch = asyncio.create_task(self.orchestrator.watch_clock(run))
                    async for event in proc.events():
                        progress = event.pop("_progress", False)
                        if event.get("type") == "hook":
                            self._on_hook(run, proc, event)
                            if progress:
                                self.db.add_run_event(run.id, 0, 0, None, self._progress(run, proc))
                            continue
                        self.emit(run, event, self._progress(run, proc) if progress else None)
                        kind = event.get("kind")
                        watch = watches.setdefault(event.get("parent"), LoopWatch())
                        if kind == "tool":
                            watch.tool(event.get("name", ""), event.get("text", ""))
                            if event.get("name") in EDITS:
                                poke.set()
                        elif kind == "tool_result" and (why := watch.result(bool(event.get("is_error")))):
                            self._background(self._loop_tripped(run, proc, watch, why))
                        elif kind == "agent":
                            from .team import helper_started

                            helper_started(self, run, event)
                        elif kind == "agent_done":
                            from .team import helper_finished

                            helper_finished(self, run, event)
            except TimeoutError:
                self._cancel_reason.setdefault(run.id, "timed_out")
                self._sys(run, f"Time limit reached ({run.timeout // 60} min); stopping the agent")
                await proc.cancel()
            outcome = proc.outcome
            reason = self._cancel_reason.get(run.id)
            if reason:
                state = "timed_out" if reason == "timed_out" else "cancelled"
            elif outcome.exit_code == 0 and outcome.is_error is not True:
                state = "succeeded"
            elif outcome.exit_code == 127 and outcome.is_error is None:
                error = ("The agent CLI isn't installed in this sandbox (it was created from an older "
                         "image). Create a new sandbox.")
            else:
                error = outcome.error or (f"Agent exited with code {outcome.exit_code}"
                                          if outcome.exit_code is not None else "Agent stopped unexpectedly")
        except asyncio.CancelledError:
            state = "cancelled"
        except (WorkspaceError, SandboxError, BackendError) as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001  (keep the run record honest whatever happened)
            log.exception("run %s crashed", run.id)
            error = f"Internal error: {e}"
        finally:
            self._timeouts.pop(run.id, None)
            if clock_watch is not None:
                clock_watch.cancel()
            if checkpoints is not None:
                checkpoints.cancel()
            if meter is not None:
                meter.cancel()
                await self._meter_once(run, proc)  # the last calls, before the key goes
            self._procs.pop(run.id, None)
            self.owner.close_for_run(run.id)
            self._paused.pop(run.id, None)
            self._budget_warned.discard(run.id)
            if run.role == "lead":
                await self.orchestrator.lead_finished(run)
            release = getattr(self.runners.get(run.runner), "release", None)
            if release:
                try:
                    await release(run.id, sb.container_id)
                except Exception:  # noqa: BLE001
                    log.exception("releasing run %s failed", run.id)

        from .verify import gate_applies, run_gate

        if state == "succeeded" and run.base_branch and gate_applies(run):
            self._sys(run, f"Running the checks: {run.verify_cmd}" if run.verify_cmd else "Running the quality gates")
            gate = await run_gate(self, run, "final")
            self.db.update_run(run, verify="passed" if gate.passed else "failed")
            if not gate.passed and gate.step != "checks":
                self._sys(run, f"Quality gate failed: {gate.summary()}")

        commit = None
        pushed = False
        if run.base_branch:  # the branch exists: keep whatever the agent produced
            try:
                fin = await asyncio.to_thread(self.workspace.finalize, sb, run, lambda t: self._sys(run, t))
                commit = fin.commit_sha if fin.changed else None
                if not fin.changed:
                    self._sys(run, "No changes were made")
                    if hasattr(self.workspace, "restore") and run.role not in SUB_ROLES:
                        await asyncio.to_thread(self.workspace.restore, sb, run, lambda t: self._sys(run, t))
                elif state == "succeeded" and run.verify == "failed":
                    if sb.allow_push or run.push_to:
                        self._sys(run, "Not pushed: the checks fail")
                elif state == "succeeded" and run.role not in SUB_ROLES:  # their lead or group's branch is pushed
                    # A pull request fix is pushed whatever the automatic-push setting: the owner
                    # asked for the pull request to be followed.
                    pushed = await asyncio.to_thread(self.workspace.push, sb, run, lambda t: self._sys(run, t),
                                                     explicit=bool(run.push_to))
            except (WorkspaceError, SandboxError) as e:
                self._sys(run, f"Couldn't save the agent's work: {e}")
                if state == "succeeded":
                    state, error = "failed", str(e)
            except Exception as e:  # noqa: BLE001
                log.exception("finalize failed for run %s", run.id)
                self._sys(run, f"Couldn't save the agent's work: {e}")

        if error:
            error = Redactor.from_settings().text(error)[:1000]
        self.db.update_run(run, error=error, finished_at=time.time(), commit_sha=commit,
                           pushed=pushed, exit_code=outcome.exit_code if outcome else None,
                           cost_usd=outcome.cost_usd if outcome else None,
                           num_turns=outcome.num_turns if outcome else None)
        # The final state is stored last, so whoever sees the run finished also sees its report.
        run.state = state
        if run.base_branch:
            await self._ledger(sb, run)
        await self._report(sb, run)
        if needs_review(run, state, commit):
            self.db.update_run(run, review="ready")
        self.db.update_run(run, state=state)
        self.emit(run, {"type": "done", "state": state, "error": error, "commit": commit,
                        "branch": run.branch, "pushed": pushed})
        if self.on_finished and run.role not in SUB_ROLES:
            try:
                self.on_finished(run, sb.name)
            except Exception:  # noqa: BLE001
                log.exception("run notification failed")
        try:
            from .usage import RunUsage

            fresh = self.db.get_run(run.id) or run
            if run.role not in SUB_ROLES:
                await self.lanes.run_ended(fresh)
            self.missions.finish_run(fresh, RunUsage.load(fresh.usage).model or None)
            if run.role == "builder":
                await self.orchestrator.run_finished(fresh)
        except Exception:  # noqa: BLE001  (the run itself is done and recorded)
            log.exception("recording the end of run %s's agent failed", run.id)
        self.db.audit("system", "run.finish", run.sandbox_id, ok=state == "succeeded",
                      detail={"run": run.id, "state": state, "commit": commit, "pushed": pushed,
                              "cost_usd": run.cost_usd})
        self._cancel_reason.pop(run.id, None)
        self._seq.pop(run.id, None)
        self._dropped.discard(run.id)
        self.verify_attempts.pop(run.id, None)
        self.verify_gave_up.discard(run.id)
        for listener in list(self.finish_listeners):
            try:
                res = listener(self.db.get_run(run.id) or run)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001  (the run itself is done and recorded)
                log.exception("a finish listener failed for run %s", run.id)
        if run.role == "attempt":
            try:
                await self.attempts.attempt_finished(self.db.get_run(run.id) or run)
            except Exception:  # noqa: BLE001  (the run itself is done and recorded)
                log.exception("telling attempt %s's group that it ended failed", run.id)
        if run.role in SUB_ROLES:
            return
        try:
            await self.queue.after_run(run)
        except Exception:  # noqa: BLE001  (the run itself is done and recorded)
            log.exception("starting the next queued task after run %s failed", run.id)
