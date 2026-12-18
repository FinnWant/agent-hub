"""Missions: a lead agent plans the work, builders do it in worktrees, Kiln merges it (gate 3).

    lead run (role "lead", /workspace, its branch)
      ├─ kiln plan plan.json      the task graph: who owns which files, contracts, tests, order
      ├─ kiln delegate T1 T2      a builder run per task (role "builder", own process)
      │     builder: /workspace/.kiln/wt/<run>, branch agent/<run>, from the lead's last commit;
      │     may edit only what its task owns; `kiln ask`, then `kiln report` before it stops
      ├─ kiln merge T1            builder's branch into the lead's; the checks must pass, else undone
      └─ finishes once every task is merged or cancelled (its own gates, review included)

The agents talk to Kiln with the `kiln` command (hooks.KILN_SCRIPT), over the same channel as the
hooks: Kiln runs the command and prints the result. Authority is by role: only the lead plans,
delegates, merges and decides; a builder asks and reports.

A task is a row in the `tasks` table (missions.py) with id "<lead run>:<key>"; its brief holds the
plan's fields, the builder runs it had and its accepted report. States:

    proposed   in a plan the owner hasn't approved yet (plans of more than MISSION_PLAN_GATE tasks)
    planned    ready to delegate (once the tasks it depends on are merged)
    running    a builder works on it
    done       the builder finished, checks passing; waits for `kiln merge`
    failed     the builder failed twice, or finished with failing checks
    conflict   its branch didn't merge cleanly into the lead's
    gate_failed  merged, but the checks failed, so the merge was undone
    merged     in the lead's branch
    cancelled

Questions, answers, decisions and notes go in `mission_log` (db.py): builders' questions are Q-n,
the lead's decisions D-n; decisions in force go to every builder started later.
"""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import re
import secrets
import time
from typing import TYPE_CHECKING, Any

from . import config
from .db import Run
from .docker_backend import BackendError
from .hooks import HookCall, HookReply
from .quality import EDIT_TOOLS, WORKSPACE, Quality, glob_regex, parse_patterns, protected_match, rel

if TYPE_CHECKING:
    from .runners import RunSpec
    from .runs import RunManager

log = logging.getLogger(__name__)

WT_ROOT = "/workspace/.kiln/wt"
KEY = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,19}")
STARTED = ("running", "done", "failed", "conflict", "gate_failed")  # own their files
FINAL = ("merged", "cancelled")
MAX_FILE = 256 * 1024
MAX_TEXT = 4000
NAGS = 3  # times a stop is sent back for a missing report or unmerged tasks
WRAP_UP = 8 * 60       # what a lead keeps back after a builder's limit: merging, checks, the final review
MIN_BUILDER = 10 * 60  # less than this for a builder isn't worth starting one
WARN_SHARE = 0.2       # the lead hears its time is running out with this share left (at least WARN_MIN)
WARN_MIN = 10 * 60

LIST_FIELDS = ("done_when", "out_of_scope")
PATH_FIELDS = ("owns", "contracts", "acceptance_tests")
REPORT_LISTS = ("files_changed", "assumptions", "open_questions", "risks")


class PlanError(ValueError):
    pass


def mins(seconds: float) -> str:
    m = max(0, round(seconds / 60))
    return f"{m} minute{'' if m == 1 else 's'}"


class ToolError(Exception):
    """A `kiln` command that can't be done: the message goes back to the agent."""


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

MISSION_PROMPT = """

## You lead a mission
The owner chose a mission, so by default you split the work into tasks for builders: separate
agents, each in its own git worktree and branch, each editing only the files its task owns. You
plan, settle the shared parts, answer builders and merge; the builders write the code. Kiln merges
a builder's work into your branch when you ask, once the checks pass on the result (gate 3).

A request with two or more parts that can live in separate files (a backend and its frontend, a
feature and its CLI, a service and its test suite) gets 2-3 builders. Do the work yourself only
when it's genuinely small (a change to a few files) or can't be split without two builders editing
the same files. Decide after a short look around (send scouts rather than reading widely). If you
do it yourself, first run `kiln note "Doing this myself: <one sentence on why>"`: the owner sees it.

1. Explore, then settle the shared parts first: interfaces, types, schemas, and the acceptance tests
   each task must pass. Commit them (`git add -A && git commit -m "..."`): builders start from your
   last commit, and Kiln won't start one while you have uncommitted changes.
2. Write the plan as JSON (outside the repository, e.g. /tmp/plan.json) and run `kiln plan /tmp/plan.json`:
   {"tasks": [{"id": "T1", "title": "...", "objective": "...", "owns": ["src/api/**"],
     "contracts": ["src/types.ts"], "acceptance_tests": ["tests/test_api.py"],
     "done_when": ["..."], "out_of_scope": ["..."], "depends_on": []}]}
   owns: path patterns, relative to /workspace (`**` spans directories), that the builder may edit;
   no two unfinished tasks may overlap. contracts and acceptance_tests: files the builder can't change.
   At most @MAX_TASKS@ tasks. A mission of more than @GATE@ tasks needs the owner's approval of the plan
   first: Kiln tells you when it comes.
3. `kiln delegate T1 T2` starts builders (at most @MAX_BUILDERS@ at once; a task can start once the
   tasks it depends on are merged). Then end your turn: Kiln keeps you running, tells you when each
   builder finishes, and passes on their questions (answer with `kiln answer Q-1 "..."`).
4. `kiln merge T1` for each finished task. On a conflict or failing checks Kiln undoes the merge;
   `kiln retry T1 "what to do differently"` starts the task again from your current branch.
5. Once every task is merged or cancelled, have your reviewer review the merged result, then finish.

The whole mission (your work, the builders, merges and the final review) has one time limit:
`kiln tasks` shows what's left, and Kiln warns you when it's running out. A builder must finish
and be merged before it, so delegate early and merge each task as soon as it's done.

Also: `kiln tasks`, `kiln decide "..."` (a decision every builder gets and must follow),
`kiln message T1 "..."`, `kiln cancel T1`, `kiln note "..."`, `kiln log`, `kiln help`.
"""


def mission_prompt() -> str:
    s = config.settings
    return (MISSION_PROMPT.replace("@MAX_TASKS@", str(s.mission_max_tasks))
            .replace("@GATE@", str(s.mission_plan_gate)).replace("@MAX_BUILDERS@", str(s.mission_max_builders)))


BUILDER_PROMPT = """You are a builder in a mission run by Kiln, unattended in a disposable, network-restricted
sandbox. A lead agent planned the work and gave you one task: your first message.

Work in @WORKDIR@, a git worktree on branch @BRANCH@ that starts from the lead's commit @START@.
Don't touch /workspace outside it, don't switch branches, push or rewrite history: Kiln commits
what you leave in the worktree, and the lead merges it.

- Edit only the files your task owns: Kiln blocks other edits. Contracts and acceptance tests are
  fixed: make the code meet them.
- A question for the lead: `kiln ask "question"`. It doesn't wait: the answer arrives later as a
  message, so carry on meanwhile with what doesn't depend on it, or with a sensible assumption.
  Decisions the lead sends you hold.
- Before you finish, have your reviewer (`kiln-team:reviewer`, with the Agent tool) review your
  diff against @START@ and act on its verdict. Kiln won't let you finish without an approving
  review of your current work.
- Then write your report as JSON outside the worktree (e.g. /tmp/report.json) and run
  `kiln report /tmp/report.json`:
  {"summary": "...", "files_changed": ["path", ...], "tests": "what you ran, and the result",
   "assumptions": ["..."], "open_questions": ["..."], "risks": ["..."]}
  files_changed: every file you changed, relative to the worktree, and nothing else. Kiln checks
  it against your diff.
- Finish with a short summary: Done, Not done, Assumptions, Risks. @STYLE@
"""


def builder_prompt(spec: RunSpec) -> str:
    from .runners import REPORT_STYLE

    return (BUILDER_PROMPT.replace("@WORKDIR@", spec.workdir).replace("@BRANCH@", spec.branch)
            .replace("@START@", spec.start_sha or "(its start commit)").replace("@STYLE@", REPORT_STYLE))


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def _text(task: dict[str, Any], name: str, limit: int = MAX_TEXT, required: bool = True) -> str:
    v = task.get(name, "")
    if not isinstance(v, str) or (required and not v.strip()):
        raise PlanError(f"{task.get('id', '?')}: \"{name}\" must be a non-empty string")
    if len(v) > limit:
        raise PlanError(f"{task.get('id', '?')}: \"{name}\" is longer than {limit} characters")
    return v.strip()


def _list(task: dict[str, Any], name: str) -> list[str]:
    v = task.get(name, [])
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise PlanError(f"{task.get('id', '?')}: \"{name}\" must be a list of strings")
    if len(v) > 50:
        raise PlanError(f"{task.get('id', '?')}: \"{name}\" has more than 50 entries")
    return [x.strip()[:500] for x in v if x.strip()]


def _paths(task: dict[str, Any], name: str) -> list[str]:
    try:
        return parse_patterns("\n".join(_list(task, name)))
    except ValueError as e:
        raise PlanError(f"{task.get('id', '?')}: {name}: {e}") from None


def literal_prefix(pattern: str) -> str:
    m = re.search(r"[*?\[]", pattern)
    return pattern if m is None else pattern[:m.start()]


def overlap(a: str, b: str) -> bool:
    """Could patterns a and b match the same path? Conservative: by their literal prefixes."""
    pa, pb = literal_prefix(a), literal_prefix(b)
    if len(pa) > len(pb):
        a, b, pa, pb = b, a, pb, pa
    if not pb.startswith(pa):
        return False
    if pa == a and not pa.endswith("/"):  # a is one exact path: the same, or a directory of b's
        return pb == pa or pb.startswith(pa + "/") or bool(glob_regex(b).match(a))
    return True


def validate_plan(data: Any, current: list[dict[str, Any]], max_tasks: int) -> tuple[list[dict[str, Any]], list[str]]:
    """The plan's tasks, normalised, and the keys of current unstarted tasks it drops.
    `current`: the mission's tasks (key, state, spec). A started task may be listed again only
    unchanged; unstarted ones are replaced."""
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list) or not data["tasks"]:
        raise PlanError('The plan must be a JSON object with a non-empty "tasks" list')
    by_key = {t["key"]: t for t in current}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in data["tasks"]:
        if not isinstance(raw, dict):
            raise PlanError("Each task must be a JSON object")
        key = raw.get("id")
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise PlanError(f"Task id {key!r}: use a short id such as T1 (letters, digits, - and _)")
        if key in seen:
            raise PlanError(f"Task id {key} appears twice")
        seen.add(key)
        spec = {"id": key, "title": _text(raw, "title", 120), "objective": _text(raw, "objective"),
                **{f: _paths(raw, f) for f in PATH_FIELDS}, **{f: _list(raw, f) for f in LIST_FIELDS},
                "depends_on": _list(raw, "depends_on")}
        if not spec["owns"]:
            raise PlanError(f"{key}: \"owns\" can't be empty: which files may its builder edit?")
        old = by_key.get(key)
        if old and old["state"] not in ("proposed", "planned"):
            if old["spec"] != spec:
                raise PlanError(f"{key} has already started ({old['state']}), so it can't change. Give "
                                "new work a new id.")
            continue
        out.append(spec)
    kept = [t for t in current if t["state"] not in ("proposed", "planned") and t["state"] != "cancelled"]
    dropped = [t["key"] for t in current if t["state"] in ("proposed", "planned") and t["key"] not in seen]
    everything = {t["key"]: t["spec"] for t in kept} | {t["id"]: t for t in out}
    live = [t for t in current if t["state"] in STARTED]
    if len([k for k, t in everything.items() if k not in by_key or by_key[k]["state"] != "merged"]) > max_tasks:
        raise PlanError(f"At most {max_tasks} unfinished tasks per mission; merge some or plan bigger tasks")
    owners = [(t["key"], t["spec"]["owns"]) for t in live] + [(t["id"], t["owns"]) for t in out]
    for i, (ka, oa) in enumerate(owners):
        for kb, ob in owners[i + 1:]:
            for a in oa:
                for b in ob:
                    if overlap(a, b):
                        raise PlanError(f"{ka} and {kb} could both edit the same files (`{a}` and `{b}`). "
                                        "Give each file to one task; shared parts go in contracts, "
                                        "which you commit first.")
    for t in out:
        for d in t["depends_on"]:
            if d not in everything:
                raise PlanError(f"{t['id']} depends on {d}, which isn't in the plan")
            if d == t["id"]:
                raise PlanError(f"{t['id']} depends on itself")
    # cycles: repeatedly take tasks whose dependencies are all taken
    done: set[str] = set()
    while len(done) < len(everything):
        free = {k for k, t in everything.items() if k not in done and set(t["depends_on"]) <= done}
        if not free:
            raise PlanError("The dependencies form a cycle: " + ", ".join(sorted(set(everything) - done)))
        done |= free
    return out, dropped


def render_brief(spec: dict[str, Any], decisions: list[dict[str, Any]], note: str = "") -> str:
    def items(name: str, title: str) -> str:
        return f"{title}:\n" + "\n".join(f"- {x}" for x in spec[name]) + "\n\n" if spec.get(name) else ""

    text = (f"[Kiln] Your task, {spec['id']}: {spec['title']}\n\n{spec['objective']}\n\n"
            + items("owns", "You own (the only files you may edit)")
            + items("contracts", "Contracts (fixed: build against them, don't change them)")
            + items("acceptance_tests", "Acceptance tests (fixed: make them pass)")
            + items("done_when", "Done when")
            + items("out_of_scope", "Out of scope"))
    if decisions:
        text += "Decisions of the lead, in force:\n" + "\n".join(f"- D-{d['n']}: {d['text']}" for d in decisions) + "\n\n"
    if note:
        text += f"Note: {note}\n\n"
    return text + "When it's done: review, `kiln report`, and a short summary (see your instructions)."


# ---------------------------------------------------------------------------
# The orchestrator
# ---------------------------------------------------------------------------

HELP = {
    "lead": ("kiln plan FILE.json        record the task plan (see your instructions)\n"
             "kiln delegate T1 [T2 ...]  start builders for planned tasks\n"
             "kiln tasks                 the tasks and their state\n"
             "kiln merge T1              merge a finished task into your branch (checks must pass)\n"
             "kiln retry T1 [\"note\"]     start a task again from your current branch\n"
             "kiln cancel T1             stop a task (and its builder)\n"
             "kiln answer Q-1 \"text\"     answer a builder's question (recorded as a decision)\n"
             "kiln decide \"text\"         a decision every builder gets and must follow\n"
             "kiln message T1 \"text\"     tell a running builder something\n"
             "kiln note \"text\"           add a note to the mission log\n"
             "kiln log                   the mission log: questions, decisions, notes, events"),
    "builder": ("kiln ask \"question\"        ask the lead (doesn't wait: the answer comes as a message)\n"
                "kiln report FILE.json      your report, before you finish (see your instructions)\n"
                "kiln tasks                 the mission's tasks\n"
                "kiln note \"text\"           add a note to the mission log\n"
                "kiln log                   the mission log: questions, decisions, notes, events"),
}
LEAD_ONLY = {"plan", "delegate", "merge", "retry", "cancel", "answer", "decide", "message"}
BUILDER_ONLY = {"ask", "report"}


class Orchestrator:
    def __init__(self, manager: RunManager) -> None:
        self.m = manager
        self.db = manager.db
        self._merge_locks: dict[str, asyncio.Lock] = {}
        self._nags: dict[str, int] = {}

    # ---- tasks -----------------------------------------------------------------

    def tasks(self, lead: Run) -> list[dict[str, Any]]:
        out = []
        for row in self.db.rows("tasks", mission_id=lead.mission_id or "-"):
            if not row["id"].startswith(lead.id + ":"):
                continue  # e.g. the lead's own task
            brief = json.loads(row["brief"] or "{}")
            out.append({"id": row["id"], "key": row["id"].split(":", 1)[1], "title": row["title"],
                        "state": row["state"], "spec": brief.get("spec", {}), "runs": brief.get("runs", []),
                        "report": json.loads(row["report"]) if row["report"] else None,
                        "depends_on": json.loads(row["depends_on"] or "[]"), "updated_at": row["updated_at"]})
        return out

    def task(self, lead: Run, key: str) -> dict[str, Any]:
        t = next((t for t in self.tasks(lead) if t["key"] == key), None)
        if t is None:
            raise ToolError(f"No task {key}. `kiln tasks` lists them.")
        return t

    def _set(self, task: dict[str, Any], **changes: Any) -> None:
        row: dict[str, Any] = {"updated_at": time.time()}
        if "state" in changes:
            row["state"] = changes["state"]
        if "report" in changes:
            row["report"] = json.dumps(changes["report"])
        if "runs" in changes or "spec" in changes:
            row["brief"] = json.dumps({"spec": changes.get("spec", task["spec"]),
                                       "runs": changes.get("runs", task["runs"])})
        if "owner_agent" in changes:
            row["owner_agent"] = changes["owner_agent"]
        self.db.update_row("tasks", task["id"], **row)
        task.update({k: v for k, v in changes.items() if k in task})

    def active_builders(self, lead: Run) -> list[Run]:
        return [r for r in self.db.builder_runs(lead.id) if r.active]

    def plan_pending(self, lead: Run) -> dict[str, Any] | None:
        return next((r for r in self.db.list_requests(state="pending", run_id=lead.id) if r["kind"] == "plan"), None)

    def keep_open(self, lead_id: str) -> bool:
        """The lead keeps reading messages while builders work or its plan awaits the owner."""
        lead = self.db.get_run(lead_id)
        return bool(lead and lead.active and (self.active_builders(lead) or self.plan_pending(lead)))

    def view(self, lead: Run) -> dict[str, Any]:
        builders = {r.id: r for r in self.db.builder_runs(lead.id)}
        tasks = []
        for t in self.tasks(lead):
            b = builders.get(t["runs"][-1]) if t["runs"] else None
            tasks.append({**{k: t[k] for k in ("key", "title", "state", "spec", "runs", "report", "depends_on",
                                                 "updated_at")},
                          "builder": {"id": b.id, "state": b.state, "verify": b.verify, "branch": b.branch,
                                      "cost_est": b.cost_est} if b else None})
        plan = self.plan_pending(lead)
        return {"lead": lead.id, "tasks": tasks, "log": self.db.mission_log(lead.id),
                "plan_request": plan["id"] if plan else None,
                "limits": {"builders": config.settings.mission_max_builders,
                           "tasks": config.settings.mission_max_tasks, "plan_gate": config.settings.mission_plan_gate}}

    # ---- telling agents ----------------------------------------------------------

    def event(self, lead: Run, text: str, **extra: Any) -> None:
        self.db.add_mission_log(lead.id, "event", "kiln", text[:MAX_TEXT], task=extra.get("task"))
        self.m.emit(lead, {"type": "log", "kind": "mission", "text": text, **extra})

    async def tell(self, run: Run, text: str) -> bool:
        proc = self.m._procs.get(run.id)
        if proc is None or not getattr(proc, "can_send", False):
            return False
        try:
            await proc.send(text)
            return True
        except Exception:  # noqa: BLE001  (it may be finishing)
            log.info("couldn't tell run %s", run.id, exc_info=True)
            return False

    def _builder_of(self, lead: Run, task: dict[str, Any]) -> Run | None:
        return self.db.get_run(task["runs"][-1]) if task["runs"] else None

    # ---- the `kiln` command ----------------------------------------------------------

    async def tool(self, run: Run, call: HookCall) -> HookReply:
        parts = str(call.payload.get("_text") or "").split("\0")
        if parts and parts[-1] == "":
            parts.pop()
        cwd, args = (parts[0] if parts else WORKSPACE), parts[1:]
        try:
            text = await self._run_tool(run, cwd, args)
            return HookReply(text=text)
        except (ToolError, PlanError) as e:
            return HookReply(code=2, stderr=str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("kiln %s failed in run %s", args[:1], run.id)
            return HookReply(code=2, stderr=f"Kiln couldn't do that: {e}")

    async def _run_tool(self, run: Run, cwd: str, args: list[str]) -> str:
        role = run.role
        if role not in ("lead", "builder"):
            raise ToolError("`kiln` works only in a mission (a lead and its builders). Start the run as a mission.")
        cmd, rest = (args[0] if args else "help"), args[1:]
        if cmd in ("help", "-h", "--help"):
            return HELP[role]
        if cmd in LEAD_ONLY and role != "lead":
            raise ToolError(f"Only the lead can `kiln {cmd}`. Ask it with `kiln ask \"...\"`.")
        if cmd in BUILDER_ONLY and role != "builder":
            raise ToolError(f"`kiln {cmd}` is a builder's command.")
        lead = run if role == "lead" else self.db.get_run(run.lead_run_id or "")
        if lead is None:
            raise ToolError("This builder's lead is gone")
        if cmd == "plan":
            return await self.plan(lead, await self._read_json(run, cwd, self._one(rest, "kiln plan FILE.json")))
        if cmd == "delegate":
            if not rest:
                raise ToolError("usage: kiln delegate T1 [T2 ...]")
            return await self.delegate(lead, rest)
        if cmd == "tasks":
            return self.tasks_text(lead)
        if cmd == "merge":
            return await self.merge(lead, self._one(rest, "kiln merge T1"))
        if cmd == "retry":
            if not rest:
                raise ToolError("usage: kiln retry T1 [\"what to do differently\"]")
            return await self.retry(lead, rest[0], " ".join(rest[1:]))
        if cmd == "cancel":
            return await self.cancel(lead, self._one(rest, "kiln cancel T1"))
        if cmd == "answer":
            if len(rest) < 2:
                raise ToolError("usage: kiln answer Q-1 \"answer\"")
            return await self.answer(lead, rest[0], " ".join(rest[1:]))
        if cmd == "decide":
            return await self.decide(lead, self._said(rest, "kiln decide \"decision\""))
        if cmd == "message":
            if len(rest) < 2:
                raise ToolError("usage: kiln message T1 \"text\"")
            return await self.message(lead, rest[0], " ".join(rest[1:]))
        if cmd == "ask":
            return await self.ask(lead, run, self._said(rest, "kiln ask \"question\""))
        if cmd == "report":
            return await self.report(lead, run, await self._read_json(run, cwd, self._one(rest, "kiln report FILE.json")))
        if cmd == "note":
            text = self._said(rest, "kiln note \"text\"")
            self.db.add_mission_log(lead.id, "note", "lead" if run is lead else run.task_id or "?", text)
            return "Noted."
        if cmd == "log":
            return self.log_text(lead)
        raise ToolError(f"Unknown command `kiln {cmd}`.\n{HELP[role]}")

    @staticmethod
    def _one(rest: list[str], usage: str) -> str:
        if len(rest) != 1 or not rest[0].strip():
            raise ToolError(f"usage: {usage}")
        return rest[0].strip()

    @staticmethod
    def _said(rest: list[str], usage: str) -> str:
        text = " ".join(rest).strip()
        if not text:
            raise ToolError(f"usage: {usage}")
        return text[:MAX_TEXT]

    async def _read_json(self, run: Run, cwd: str, path: str) -> Any:
        full = posixpath.normpath(path if path.startswith("/") else posixpath.join(cwd or WORKSPACE, path))
        if not (full.startswith(WORKSPACE + "/") or full.startswith("/tmp/")):
            raise ToolError(f"{full}: put the file under /tmp or /workspace")
        sb = self.m.sandboxes.get(run.sandbox_id)
        try:
            raw = await asyncio.to_thread(self.m.sandboxes.backend.get_file, sb.container_id or "", full, MAX_FILE)
        except BackendError as e:
            raise ToolError(f"Couldn't read {full}: {e}") from None
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise ToolError(f"{full} isn't valid JSON: {e}") from None

    # ---- lead: plan, delegate, merge ---------------------------------------------------

    async def plan(self, lead: Run, data: Any) -> str:
        s = config.settings
        current = self.tasks(lead)
        new, dropped = validate_plan(data, current, s.mission_max_tasks)
        by_key = {t["key"]: t for t in current}
        for key in dropped:
            self.db.delete_row("tasks", f"{lead.id}:{key}")
        if (pending := self.plan_pending(lead)) is not None:
            self.m.owner._resolve(pending, "closed", None)
        unfinished = {t["key"] for t in current if t["state"] not in FINAL and t["key"] not in dropped} | \
                     {t["id"] for t in new}
        gate = bool(new) and len(unfinished) > s.mission_plan_gate
        state = "proposed" if gate else "planned"
        now = time.time()
        for spec in new:
            if (old := by_key.get(spec["id"])) is not None:
                self._set(old, state=state, spec=spec)
                self.db.update_row("tasks", old["id"], title=spec["title"], depends_on=json.dumps(spec["depends_on"]))
                continue
            self.db.insert_row("tasks", {
                "id": f"{lead.id}:{spec['id']}", "mission_id": lead.mission_id, "parent_id": None,
                "title": spec["title"], "brief": json.dumps({"spec": spec, "runs": []}), "owner_agent": None,
                "depends_on": json.dumps(spec["depends_on"]), "state": state, "report": None,
                "created_at": now, "updated_at": now})
        keys = ", ".join(t["id"] for t in new) or "(no new tasks)"
        self.event(lead, f"Plan: {keys}" + (" (awaiting the owner's approval)" if gate else ""), plan=True)
        if gate:
            body = "\n\n".join(f"{t['id']}: {t['title']}\n{t['objective'][:600]}\nOwns: {', '.join(t['owns'])}"
                               + (f"\nDepends on: {', '.join(t['depends_on'])}" if t["depends_on"] else "")
                               for t in new)
            self.m.owner.create(lead, "plan", f"Approve a plan of {len(unfinished)} tasks?",
                                "The lead wants to split the work like this:\n\n" + body, ["Approve", "Reject"], None,
                                data={"tasks": [t["id"] for t in new]})
            return (f"Plan recorded: {keys}. With {len(unfinished)} tasks it needs the owner's approval first. "
                    "End your turn or keep exploring; Kiln tells you when the owner answers.")
        return f"Plan recorded: {keys}. Start them with `kiln delegate {' '.join(t['id'] for t in new)}`."

    async def plan_decided(self, lead_id: str, ans: dict[str, Any] | None) -> None:
        lead = self.db.get_run(lead_id)
        if lead is None:
            return
        proposed = [t for t in self.tasks(lead) if t["state"] == "proposed"]
        if ans and ans.get("choice") == "approve":
            for t in proposed:
                self._set(t, state="planned")
            note = f" The owner adds: {ans['text']}" if ans.get("text") else ""
            self.event(lead, "The owner approved the plan" + (f": {ans['text']}" if ans.get("text") else ""))
            await self.tell(lead, f"[Kiln] The owner approved your plan.{note} Delegate with "
                                  f"`kiln delegate {' '.join(t['key'] for t in proposed)}`.")
            return
        for t in proposed:
            self.db.delete_row("tasks", t["id"])
        why = (ans or {}).get("text") or ""
        self.event(lead, "The owner rejected the plan" + (f": {why}" if why else ""))
        await self.tell(lead, "[Kiln] The owner rejected your plan" + (f": {why}" if why else ".")
                        + " Make a new one (`kiln plan`), or do the work yourself.")

    async def _check_clean(self, lead: Run) -> None:
        sb = self.m.sandboxes.get(lead.sandbox_id)
        if not await asyncio.to_thread(self.m.workspace.is_clean, sb):
            raise ToolError("You have uncommitted changes. Builders start from your last commit, so commit "
                            "first (`git add -A && git commit -m \"...\"`).")

    def _capacity(self, lead: Run, wanted: int) -> None:
        running = self.active_builders(lead)
        free = config.settings.mission_max_builders - len(running)
        if wanted > free:
            names = ", ".join(r.task_id or r.id for r in running) or "none"
            raise ToolError(f"At most {config.settings.mission_max_builders} builders at once ({len(running)} "
                            f"running: {names}). Start the rest when one finishes.")

    async def delegate(self, lead: Run, keys: list[str]) -> str:
        tasks = self.tasks(lead)
        by_key = {t["key"]: t for t in tasks}
        chosen = []
        for key in dict.fromkeys(keys):
            t = by_key.get(key)
            if t is None:
                raise ToolError(f"No task {key}. `kiln tasks` lists them.")
            if t["state"] == "proposed":
                raise ToolError(f"{key} waits for the owner's approval of the plan.")
            if t["state"] != "planned":
                raise ToolError(f"{key} is {t['state']}; only planned tasks can be delegated"
                                + (" (`kiln retry` starts one again)" if t["state"] in STARTED else ""))
            waiting = [d for d in t["depends_on"] if by_key.get(d, {}).get("state") != "merged"]
            if waiting:
                raise ToolError(f"{key} depends on {', '.join(waiting)}: merge those first.")
            chosen.append(t)
        self._capacity(lead, len(chosen))
        await self._check_clean(lead)
        started = [f"{t['key']} (run {self.start_builder(lead, t).id})" for t in chosen]
        return (f"Started {', '.join(started)}. End your turn while they work: Kiln tells you when each "
                "finishes and passes on their questions.")

    def start_builder(self, lead: Run, task: dict[str, Any], note: str = "") -> Run:
        from .team import ROLES_VERSION

        s = config.settings
        spec = task["spec"]
        q = Quality.load(lead.quality)
        q.protected = list(dict.fromkeys(q.protected + spec.get("contracts", []) + spec.get("acceptance_tests", [])))
        timeout = min(lead.timeout, s.run_timeout_default)
        left = self.m.time_left(lead.id)
        if left is not None:  # a builder that would outlive its lead is cancelled with it, its work unmerged
            room = int(left - WRAP_UP)
            if room < MIN_BUILDER:
                raise ToolError(f"Only {mins(left)} left before this mission's time limit: not enough for a builder "
                                f"to finish and be merged. Merge what's done, make small fixes yourself, or "
                                f"`kiln cancel {task['key']}`, then finish.")
            timeout = min(timeout, room)
        rid = secrets.token_hex(6)
        run = Run(id=rid, sandbox_id=lead.sandbox_id, runner=lead.runner,
                  prompt=render_brief(spec, self.db.mission_log(lead.id, "decision"), note),
                  timeout=timeout, max_turns=lead.max_turns,
                  branch=f"agent/{rid}", verify_cmd=lead.verify_cmd, approval_rules=lead.approval_rules,
                  account=lead.account, quality=q.dump(), team=True, roles_version=ROLES_VERSION,
                  role="builder", lead_run_id=lead.id, task_id=task["key"], workdir=f"{WT_ROOT}/{rid}",
                  owns=json.dumps(spec["owns"]), mission_id=lead.mission_id)
        self.db.insert_run(run)
        agent_id = secrets.token_hex(6)
        now = time.time()
        self.db.insert_row("agents", {"id": agent_id, "mission_id": lead.mission_id, "parent_id": lead.agent_id,
                                      "role": "builder", "run_id": rid, "model": None, "state": "running",
                                      "created_at": now, "finished_at": None})
        self.db.update_run(run, agent_id=agent_id)
        self._set(task, state="running", runs=task["runs"] + [rid], owner_agent=agent_id)
        self.event(lead, f"Builder for {task['key']} started: run {rid}", task=task["key"], run=rid)
        self.m.emit(run, {"type": "status", "state": "queued"})
        self.m.launch(run)
        return run

    def tasks_text(self, lead: Run) -> str:
        tasks = self.tasks(lead)
        if not tasks:
            return "No tasks yet. `kiln plan FILE.json` records a plan."
        lines = []
        for t in tasks:
            run = t["runs"][-1] if t["runs"] else None
            deps = f" after {', '.join(t['depends_on'])}" if t["depends_on"] else ""
            lines.append(f"{t['key']:<6} {t['state']:<11} {t['title']}{deps}" + (f" (run {run})" if run else ""))
        if (left := self.m.time_left(lead.id)) is not None:
            lines.append(f"Time left in this mission: {mins(left)}.")
        return "\n".join(lines)

    def log_text(self, lead: Run, limit: int = 60) -> str:
        rows = self.db.mission_log(lead.id)[-limit:]
        if not rows:
            return "The mission log is empty."
        out = []
        for r in rows:
            who = r["author"]
            if r["kind"] == "question":
                out.append(f"Q-{r['n']} ({r['task']}): {r['text']}")
            elif r["kind"] == "decision":
                out.append(f"D-{r['n']}: {r['text']}")
            elif r["kind"] == "answer":
                out.append(f"  answer to Q-{r['ref']}: {r['text']}")
            else:
                out.append(f"{r['kind']} ({who}): {r['text']}")
        return "\n".join(out)

    async def merge(self, lead: Run, key: str) -> str:
        from .quality import record
        from .verify import run_check

        lock = self._merge_locks.setdefault(lead.id, asyncio.Lock())
        async with lock:
            task = self.task(lead, key)
            if task["state"] != "done":
                raise ToolError(f"{key} is {task['state']}; only done tasks can be merged.")
            builder = self._builder_of(lead, task)
            if builder is None or not builder.branch:
                raise ToolError(f"{key} has no builder branch to merge")
            sb = self.m.sandboxes.get(lead.sandbox_id)
            how, detail = await asyncio.to_thread(self.m.workspace.merge, sb, lead, builder,
                                                  f"Merge {key}: {task['title']}")
            if how == "dirty":
                raise ToolError("You have uncommitted changes; commit them before merging.")
            if how == "elsewhere":
                raise ToolError(f"/workspace isn't on your branch {lead.branch} (it's on {detail}); "
                                f"`git checkout {lead.branch}` first.")
            if how == "conflict":
                files = list(detail) if isinstance(detail, list) else []
                self._set(task, state="conflict")
                record(self.m, lead, "merge_conflict", key, ", ".join(files[:20]))
                self.event(lead, f"{key} conflicts with your branch: {', '.join(files[:10]) or 'files'}", task=key)
                raise ToolError(f"{key} doesn't merge cleanly into your branch (conflicts in: "
                                f"{', '.join(files[:20]) or 'unknown files'}); nothing was merged. "
                                f"`kiln retry {key} \"...\"` starts it again from your current branch.")
            prev = str(detail)
            if lead.verify_cmd:
                check = await run_check(self.m, lead)
                ev = check.event("merge")
                ev.update(step="merge", task=key)
                self.m.emit(lead, ev)
                if not check.passed:
                    await asyncio.to_thread(self.m.workspace.unmerge, sb, lead, prev)
                    self._set(task, state="gate_failed")
                    record(self.m, lead, "merge_checks_failed", key, check.output)
                    self.event(lead, f"{key} merged but the checks {check.summary()}; the merge was undone", task=key)
                    raise ToolError(f"With {key} merged, the checks (`{lead.verify_cmd}`) {check.summary()}, so "
                                    f"Kiln undid the merge. Output:\n{check.output}\n\nFix it in your branch, or "
                                    f"`kiln retry {key} \"...\"`.")
            self._set(task, state="merged")
            self.event(lead, f"Merged {key} into {lead.branch}", task=key)
            return f"Merged {key} into your branch" + (", and the checks pass." if lead.verify_cmd else ".")

    async def retry(self, lead: Run, key: str, note: str) -> str:
        task = self.task(lead, key)
        if task["state"] not in ("done", "failed", "conflict", "gate_failed", "cancelled"):
            raise ToolError(f"{key} is {task['state']}; it can't be retried now.")
        if waiting := [d for d in task["depends_on"] if self.task(lead, d)["state"] != "merged"]:
            raise ToolError(f"{key} depends on {', '.join(waiting)}: merge those first.")
        self._capacity(lead, 1)
        await self._check_clean(lead)
        prev = self._builder_of(lead, task)
        why = {"conflict": "conflicted with the lead's branch", "gate_failed": "failed the checks once merged",
               "failed": "failed", "done": "finished", "cancelled": "was cancelled"}[task["state"]]
        text = f"This task was attempted before ({why})"
        if prev and prev.branch:
            text += f"; that attempt is on branch {prev.branch} (`git log`/`git diff` it, or merge it in if useful)"
        text += ". You start from the lead's current branch."
        if note:
            text += f" The lead says: {note}"
        run = self.start_builder(lead, task, text)
        return f"Started {key} again (run {run.id})."

    async def cancel(self, lead: Run, key: str) -> str:
        task = self.task(lead, key)
        if task["state"] in FINAL:
            return f"{key} is already {task['state']}."
        builder = self._builder_of(lead, task)
        self._set(task, state="cancelled")
        if builder is not None and builder.active:
            await self.m.cancel(builder.id, "lead", reason="cancelled")
        self.event(lead, f"Cancelled {key}", task=key)
        return f"Cancelled {key}."

    # ---- questions and decisions ----------------------------------------------------------

    async def answer(self, lead: Run, ref: str, text: str) -> str:
        m = re.fullmatch(r"Q-?(\d{1,5})", ref.strip(), re.I)
        if not m:
            raise ToolError("usage: kiln answer Q-1 \"answer\"")
        n = int(m.group(1))
        q = next((r for r in self.db.mission_log(lead.id, "question") if r["n"] == n), None)
        if q is None:
            raise ToolError(f"No question Q-{n}. `kiln log` lists them.")
        text = text.strip()[:MAX_TEXT]
        self.db.add_mission_log(lead.id, "answer", "lead", text, task=q["task"], ref=n)
        d = self.db.add_mission_log(lead.id, "decision", "lead", f"(Q-{n}, {q['task']}) {text}", numbered=True)
        delivered = False
        task = next((t for t in self.tasks(lead) if t["key"] == q["task"]), None)
        if task and (b := self._builder_of(lead, task)) is not None and b.active:
            delivered = await self.tell(b, f"[Lead's answer to Q-{n}] {text}")
        return (f"Recorded as D-{d['n']}" + (f" and sent to {q['task']}." if delivered else
                f"; {q['task']} isn't running any more, but builders started later get it."))

    async def decide(self, lead: Run, text: str) -> str:
        d = self.db.add_mission_log(lead.id, "decision", "lead", text, numbered=True)
        sent = []
        for b in self.active_builders(lead):
            if await self.tell(b, f"[Lead's decision D-{d['n']}, which you must follow] {text}"):
                sent.append(b.task_id or b.id)
        return f"Recorded as D-{d['n']}" + (f"; sent to {', '.join(sent)}." if sent else "; builders started later get it.")

    async def message(self, lead: Run, key: str, text: str) -> str:
        task = self.task(lead, key)
        b = self._builder_of(lead, task)
        if b is None or not b.active:
            raise ToolError(f"{key} has no running builder.")
        self.db.add_mission_log(lead.id, "message", "lead", text[:MAX_TEXT], task=key)
        if not await self.tell(b, f"[Lead] {text}"):
            raise ToolError(f"{key}'s builder isn't taking messages right now.")
        return f"Sent to {key}."

    async def ask(self, lead: Run, builder: Run, text: str) -> str:
        q = self.db.add_mission_log(lead.id, "question", builder.task_id or builder.id, text, task=builder.task_id,
                                    numbered=True)
        self.m.emit(lead, {"type": "log", "kind": "mission", "task": builder.task_id,
                           "text": f"Q-{q['n']} from {builder.task_id}: {text}"})
        told = await self.tell(lead, f"[Kiln] Builder {builder.task_id} asks Q-{q['n']}: {text}\n"
                                     f"Answer with `kiln answer Q-{q['n']} \"...\"`.")
        return (f"Asked the lead as Q-{q['n']}." + ("" if told else " (It's busy; it will see it in `kiln log`.)")
                + " Its answer will reach you as a message. Carry on meanwhile with what doesn't depend on it, "
                "or with a sensible assumption (say which in your report).")

    # ---- builder: report --------------------------------------------------------------

    async def report(self, lead: Run, builder: Run, data: Any) -> str:
        from .quality import changed_paths

        if not isinstance(data, dict):
            raise ToolError("The report must be a JSON object (see your instructions)")
        if not isinstance(data.get("summary"), str) or not data["summary"].strip():
            raise ToolError('The report needs a "summary"')
        rep: dict[str, Any] = {"version": "report.v1", "summary": data["summary"].strip()[:MAX_TEXT],
                               "tests": str(data.get("tests") or "")[:MAX_TEXT]}
        for f in REPORT_LISTS:
            v = data.get(f, [])
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ToolError(f'"{f}" must be a list of strings')
            rep[f] = [x.strip()[:500] for x in v if x.strip()][:200]
        root = builder.workdir or WORKSPACE
        listed = {rel(p, root) or p for p in rep["files_changed"]}
        actual = set(await asyncio.to_thread(changed_paths, self.m, builder))
        actual.discard(Quality.load(builder.quality).coverage_file or "coverage.xml")  # Kiln's gate writes it
        owns = json.loads(builder.owns or "[]")
        problems = []
        if missing := sorted(actual - listed):
            problems.append("You changed these but didn't list them in files_changed: " + ", ".join(missing[:30]))
        if extra := sorted(listed - actual):
            problems.append("files_changed lists these, but they don't differ from your start: " + ", ".join(extra[:30]))
        if outside := sorted(p for p in actual if protected_match(owns, p) is None):
            problems.append("These are outside the files your task owns; put them back as they were "
                            f"(`git checkout {builder.start_sha or 'HEAD'} -- <path>`, or delete new ones): "
                            + ", ".join(outside[:30]))
        if problems:
            raise ToolError("Report not accepted:\n- " + "\n- ".join(problems))
        rep["files_changed"] = sorted(actual)
        task = self.task(lead, builder.task_id or "")
        if task["runs"] and task["runs"][-1] == builder.id:
            self._set(task, report=rep)
        self.event(lead, f"{builder.task_id} reported: {rep['summary'][:300]}", task=builder.task_id)
        return "Report accepted. Finish with your summary."

    # ---- stopping ----------------------------------------------------------------------

    def stop_verdict(self, run: Run) -> tuple[str, str]:
        """("wait", "") let it stop and wait for messages; ("block", why) send it back;
        ("gate", "") go on to the usual quality gate."""
        nags = self._nags.get(run.id, 0)
        if run.role == "builder":
            lead = self.db.get_run(run.lead_run_id or "")
            task = next((t for t in self.tasks(lead) if t["key"] == run.task_id), None) if lead else None
            if task and not task["report"] and nags < NAGS:
                self._nags[run.id] = nags + 1
                return "block", ("Before you finish: write your report as JSON and run `kiln report FILE.json` "
                                 "(see your instructions). Kiln checks it against your diff.")
            return "gate", ""
        if run.role != "lead":
            return "gate", ""
        if self.active_builders(run) or self.plan_pending(run):
            return "wait", ""
        tasks = self.tasks(run)
        if not tasks and not self._said_why(run) and nags < 1:
            self._nags[run.id] = nags + 1
            return "block", ("This is a mission and you planned no tasks for builders. If the work splits into "
                             "parts with separate files, plan and delegate them now. If it's really too small or "
                             "too tightly coupled, run `kiln note \"Doing this myself: <why>\"` so the owner "
                             "knows, then finish.")
        done = [t["key"] for t in tasks if t["state"] == "done"]
        planned = [t["key"] for t in tasks if t["state"] in ("planned", "proposed")]
        if (done or planned) and nags < NAGS:
            self._nags[run.id] = nags + 1
            parts = []
            if done:
                parts.append(f"finished but not merged: {', '.join(done)} (`kiln merge`)")
            if planned:
                parts.append(f"planned but not started: {', '.join(planned)} (`kiln delegate`)")
            return "block", ("Your mission has tasks " + "; ".join(parts) + ". Finish them or `kiln cancel` "
                             "them before you finish.")
        return "gate", ""

    def _said_why(self, lead: Run) -> bool:
        """The lead left a note (why it did the work itself, usually)."""
        return any(e["kind"] == "note" and e["author"] == "lead" for e in self.db.mission_log(lead.id))

    # ---- builders ending ------------------------------------------------------------------

    async def run_finished(self, run: Run) -> None:
        """A builder ended: its task's state, a retry after a crash, and a message to the lead."""
        from .runs import outcome

        self._nags.pop(run.id, None)
        lead = self.db.get_run(run.lead_run_id or "")
        if lead is None:
            return
        task = next((t for t in self.tasks(lead) if t["key"] == run.task_id), None)
        sb = self.m.sandboxes.get(run.sandbox_id)
        try:
            await asyncio.to_thread(self.m.workspace.remove_worktree, sb, run)  # its branch stays
        except Exception:  # noqa: BLE001
            log.info("couldn't remove the worktree of run %s", run.id, exc_info=True)
        if task is None or not task["runs"] or task["runs"][-1] != run.id:
            return
        key = task["key"]
        if task["state"] == "cancelled":
            text = f"Builder {key} stopped (cancelled)."
        elif run.state == "succeeded" and run.verify != "failed":
            self._set(task, state="done")
            summary = (task["report"] or {}).get("summary")
            text = (f"Builder {key} finished" + (f": {summary[:600]}" if summary else " (without an accepted report)")
                    + f". Merge it with `kiln merge {key}`.")
        elif run.state == "succeeded":
            self._set(task, state="failed")
            text = f"Builder {key} finished, but its checks fail. `kiln retry {key} \"...\"` to try again."
        elif run.state in ("failed", "timed_out") and len(task["runs"]) < 2 and lead.active:
            note = (f"An earlier attempt {outcome(run)}; its work is on branch {run.branch}, if any of it helps "
                    "(`git diff`/`git merge` it).")
            try:
                again = self.start_builder(lead, task, note)
                text = f"Builder {key} {outcome(run)}; Kiln started it once more (run {again.id})."
            except Exception as e:  # noqa: BLE001
                self._set(task, state="failed")
                text = f"Builder {key} {outcome(run)}, and Kiln couldn't start it again: {e}"
        else:
            self._set(task, state="failed" if run.state != "cancelled" else "cancelled")
            text = f"Builder {key} {outcome(run)}. `kiln retry {key} \"...\"` to try again, or `kiln cancel {key}`."
        self.event(lead, text, task=key, run=run.id)
        if lead.active:
            await self.tell(lead, f"[Kiln] {text}")

    async def watch_clock(self, lead: Run) -> None:
        """Tells the lead once when its time is running out, so it merges what's done in time."""
        warn = max(WARN_MIN, lead.timeout * WARN_SHARE)
        while True:
            left = self.m.time_left(lead.id)
            if left is None:
                return
            if left > warn:
                await asyncio.sleep(min(60.0, left - warn))  # pauses push the limit back: look again
                continue
            tasks = self.tasks(lead)
            done = [t["key"] for t in tasks if t["state"] == "done"]
            running = [t["key"] for t in tasks if t["state"] == "running"]
            waiting = [t["key"] for t in tasks if t["state"] in ("planned", "proposed")]
            parts = [f"About {mins(left)} left before this mission's time limit; at the limit Kiln stops you "
                     "and your builders, and unmerged work stays unmerged."]
            if done:
                parts.append(f"Merge what's finished now: {', '.join(done)} (`kiln merge`).")
            if running:
                parts.append(f"Still building: {', '.join(running)}; merge each as soon as it's done, or "
                             "`kiln cancel` it if it can't make it.")
            if waiting:
                parts.append(f"Don't start {', '.join(waiting)}: cancel it, or do it yourself if it's small.")
            parts.append("Leave time for the reviewer's look at the merged result.")
            self.event(lead, " ".join(parts))
            await self.tell(lead, "[Kiln] " + " ".join(parts))
            return

    async def lead_finished(self, lead: Run) -> None:
        """The lead ended: its builders end too."""
        for b in self.active_builders(lead):
            try:
                await self.m.cancel(b.id, "system", reason="cancelled")
            except Exception:  # noqa: BLE001
                log.warning("couldn't stop builder %s", b.id, exc_info=True)


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

def _deny(reason: str) -> HookReply:
    return HookReply(stdout={"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                    "permissionDecisionReason": reason}})


async def guard_ownership(manager: RunManager, run: Run, call: HookCall) -> HookReply | None:
    """A builder edits only the files its task owns, in its worktree; the lead leaves worktrees alone."""
    if call.payload.get("tool_name") not in EDIT_TOOLS:
        return None
    inp = call.payload.get("tool_input") or {}
    path = str(inp.get("file_path") or inp.get("notebook_path") or "")
    if run.role == "builder":
        root = run.workdir or WORKSPACE
        r = rel(path, root)
        if r is None:
            if rel(path, WORKSPACE) is not None:
                return _deny(f"You work in your worktree {root}; {path} is outside it.")
            return None  # e.g. /tmp
        owns = json.loads(run.owns or "[]")
        if protected_match(owns, r) is None:
            manager._sys(run, f"Blocked an edit to {r}: task {run.task_id} doesn't own it")
            return _deny(f"{r} isn't yours: task {run.task_id} owns only {', '.join(owns)}. If it must change, "
                         "ask the lead (`kiln ask \"...\"`) and carry on with your own files.")
        return None
    if run.role == "lead":
        r = rel(path, WORKSPACE)
        if r is not None and r.startswith(".kiln/wt/"):
            return _deny("That's a builder's worktree. Tell the builder instead: `kiln message T1 \"...\"`.")
    return None


async def kiln_tool(manager: RunManager, run: Run, call: HookCall) -> HookReply:
    return await manager.orchestrator.tool(run, call)


def mission_hooks() -> list:
    from .runs import HookHandler

    s = config.settings
    return [
        HookHandler("PreToolUse", guard_ownership, wait=30, matcher="|".join(EDIT_TOOLS),
                    applies=lambda run: run.role in ("lead", "builder")),
        HookHandler("KilnTool", kiln_tool, wait=s.verify_timeout + 120, installed=False),
    ]
