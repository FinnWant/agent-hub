"""GitHub issues become queued tasks.

A sandbox that takes issues (Sandbox.take_issues) has a label, `kiln` unless the owner chose
another. Every ISSUE_POLL_INTERVAL seconds Kiln lists the open issues with that label in the
sandbox's repository and queues a task for each new one. Anyone can open an issue, but only
people with triage or write access can label one, so Kiln acts only when the latest time the label
was put on was by someone with write access. The title and body are still untrusted, and fenced as
data in the prompt.

Each issue is tracked here, so a restart or the next look never queues it twice. Removing the
label before the task starts takes the task out of the queue; putting it on again later (a new
label event) queues the issue again. When the run ends, Kiln opens a pull request that closes the
issue, or says on the issue why it didn't.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from . import github, github_auth
from .db import ACTIVE_RUN_STATES, Database, Run, Sandbox
from .github_follow import MARKER, Api, can_write, cap, fence, run_summary
from .redact import Redactor
from .sandboxes import NotFound, SandboxError
from .workspace import WorkspaceError

if TYPE_CHECKING:
    from .runs import RunManager

log = logging.getLogger(__name__)

DEFAULT_LABEL = "kiln"
# GitHub allows more, but a comma would split the label filter of the issues listing.
LABEL_RE = re.compile(r"^[^,\x00-\x1f\x7f]{1,50}$")
SOURCE_RE = re.compile(r"^issue:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([0-9]{1,9})$")
CAP_TITLE = 200
CAP_BODY = 8000
STALE_FINISH = 15 * 60  # a finish that stopped halfway (Kiln restarted) is tried again after this

SCHEMA = """
CREATE TABLE IF NOT EXISTS github_issues (
    repo_key TEXT NOT NULL,           -- owner/name in lower case
    number INTEGER NOT NULL,
    repo TEXT NOT NULL,               -- owner/name as the sandbox's URL has it
    sandbox_id TEXT NOT NULL,
    title TEXT,
    state TEXT NOT NULL,              -- queued | finishing | pr | failed | removed | ignored
    task_id TEXT,
    run_id TEXT,
    pr_url TEXT,
    label_event TEXT,                 -- the label event acted on (or ignored)
    seen_updated TEXT,                -- the issue's updated_at when Kiln last decided about it
    note TEXT,
    queued_at REAL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo_key, number)
);
CREATE TABLE IF NOT EXISTS github_sandboxes (
    sandbox_id TEXT PRIMARY KEY,
    issue_label TEXT NOT NULL
);
"""

OPEN = ("queued", "finishing")


def ensure(db: Database) -> None:
    db.ensure(SCHEMA)


def label_of(db: Database, sandbox_id: str) -> str:
    ensure(db)
    row = db.query_one("SELECT issue_label FROM github_sandboxes WHERE sandbox_id = ?", (sandbox_id,))
    return row["issue_label"] if row else DEFAULT_LABEL


def set_label(db: Database, sb: Sandbox, label: str, ip: str) -> None:
    """"" goes back to the default label."""
    label = label.strip()
    if label and not LABEL_RE.fullmatch(label):
        raise SandboxError("A label is 1 to 50 characters, without commas")
    if (label or DEFAULT_LABEL) == label_of(db, sb.id):
        return
    if label and label != DEFAULT_LABEL:
        db.execute("INSERT INTO github_sandboxes (sandbox_id, issue_label) VALUES (?, ?) "
                   "ON CONFLICT(sandbox_id) DO UPDATE SET issue_label = excluded.issue_label", (sb.id, label))
    else:
        db.execute("DELETE FROM github_sandboxes WHERE sandbox_id = ?", (sb.id,))
    db.audit(ip, "sandbox.settings", sb.id, detail={"issue_label": label or DEFAULT_LABEL})


def parse_source(source: str | None) -> tuple[str, int] | None:
    m = SOURCE_RE.fullmatch(source or "")
    return (f"{m.group(1)}/{m.group(2)}", int(m.group(3))) if m else None


def issue_prompt(repo: str, number: int, url: str, title: str, body: str) -> str:
    red = Redactor.from_settings()
    data = f"Title: {cap(red.text(title), CAP_TITLE)}\n\n{cap(red.text(body), CAP_BODY) or '(no description)'}"
    return "\n".join([
        f"Resolve GitHub issue #{number} in {repo}", "",
        f"[Kiln] Someone with write access to {repo} labelled issue #{number} ({url}) for you. Work out what it "
        "asks for, make the change on this branch, add or update tests where that makes sense, and commit. When "
        "you finish, Kiln opens a pull request that closes the issue.", "",
        fence(data, "the issue's title and description"), "",
        "If the issue is unclear, much larger than one change, or asks for something unsafe, make no changes and "
        "explain why in your summary; Kiln passes that on in a comment on the issue."])


def failure_reason(run: Run, manager: RunManager) -> str:
    """Why a run for an issue ended without a pull request, short enough for a public comment."""
    if run.state == "succeeded" and not run.commit_sha:
        summary = run_summary(run, manager, 500)
        return "the agent finished without changing any files." + (f" Its summary:\n\n> {summary}" if summary else "")
    if run.state == "succeeded":
        return "the project's checks fail on the agent's work."
    if run.state == "cancelled":
        return "the run was cancelled."
    if run.state == "timed_out":
        return "the run reached its time limit."
    first = (run.error or "").strip().splitlines()[:1]
    return "the run failed" + (f": {cap(Redactor.from_settings().text(first[0]), 200)}" if first else ".")


class Issues:
    JOB = "github.issues"

    def __init__(self, manager: RunManager) -> None:
        self.m = manager
        ensure(manager.db)
        self._lock = asyncio.Lock()

    @property
    def db(self) -> Database:
        return self.m.db

    def row(self, repo: str, number: int) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM github_issues WHERE repo_key = ? AND number = ?",
                                 (repo.lower(), number))

    def update(self, repo: str, number: int, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE github_issues SET {sets} WHERE repo_key = ? AND number = ?",
                        (*fields.values(), repo.lower(), number))

    def sandboxes(self) -> list[Sandbox]:
        return [sb for sb in self.db.list_sandboxes()
                if sb.take_issues and sb.repo_url and github_auth.slug(sb.repo_url)]

    async def round(self) -> None:
        """One look at the issues of every sandbox that takes them, and at the issues it took."""
        if not github_auth.configured():
            return
        async with self._lock:
            for sb in self.sandboxes():
                try:
                    kick = await asyncio.to_thread(self._sandbox_round, sb)
                except github.GitHubError as e:
                    if "Couldn't reach GitHub" in str(e):
                        log.warning("GitHub is unreachable; issues are looked at again next round")
                        return
                    log.info("taking issues for sandbox %s: %s", sb.id, e)
                    continue
                except Exception:  # noqa: BLE001  (one sandbox never stops the others)
                    log.exception("taking issues for sandbox %s failed", sb.id)
                    continue
                if kick:
                    await self.m.queue.kick(sb.id)
            await self._sweep()

    def _sandbox_round(self, sb: Sandbox) -> bool:
        api = Api(sb.repo_url or "")
        label = label_of(self.db, sb.id)
        listed, complete = api.list("issues", f"/issues?state=open&labels={quote(label, safe='')}",
                                    "listing the issues")
        issues = {i["number"]: i for i in listed
                  if isinstance(i, dict) and isinstance(i.get("number"), int) and "pull_request" not in i}
        queued = False
        for issue in issues.values():
            queued |= self._consider(sb, api, label, issue)
        if complete:
            for row in self.db.query("SELECT * FROM github_issues WHERE sandbox_id = ? AND state = 'queued' "
                                     "AND repo_key = ?", (sb.id, api.full_name.lower())):
                if row["number"] not in issues:
                    self._maybe_unqueue(sb, api, label, row)
        return queued

    def _consider(self, sb: Sandbox, api: Api, label: str, issue: dict[str, Any]) -> bool:
        number = issue["number"]
        row = self.row(api.full_name, number)
        updated = str(issue.get("updated_at") or "")
        if row and (row["state"] in OPEN or row["seen_updated"] == updated):
            return False
        event = self._label_event(api, number, label)
        if event is None or (row and row["label_event"] == event[0]):
            self._remember(sb, api, issue, row, seen_updated=updated)
            return False
        event_id, actor = event
        if not can_write(api, actor, "issues"):
            self._remember(sb, api, issue, row, state="ignored", label_event=event_id, seen_updated=updated,
                           note=f"labelled by {cap(actor, 60) or 'someone'}, who has no write access")
            return False
        return self._queue(sb, api, issue, row, event_id, updated)

    def _remember(self, sb: Sandbox, api: Api, issue: dict[str, Any], row: dict[str, Any] | None,
                  **fields: Any) -> None:
        if row is None:
            self.db.execute("INSERT OR IGNORE INTO github_issues (repo_key, number, repo, sandbox_id, title, state, "
                            "updated_at) VALUES (?, ?, ?, ?, ?, 'ignored', ?)",
                            (api.full_name.lower(), issue["number"], api.full_name, sb.id,
                             cap(issue.get("title"), CAP_TITLE), time.time()))
        self.update(api.full_name, issue["number"], **fields)

    def _label_event(self, api: Api, number: int, label: str) -> tuple[str, str] | None:
        """The latest time the label was put on: (event id, who did it)."""
        events, _ = api.list("issues", f"/issues/{number}/events", "reading the issue's events", max_pages=10)
        for ev in reversed(events):
            if isinstance(ev, dict) and ev.get("event") == "labeled" and \
                    str((ev.get("label") or {}).get("name") or "").lower() == label.lower():
                return str(ev.get("id")), str((ev.get("actor") or {}).get("login") or "")
        return None

    def _queue(self, sb: Sandbox, api: Api, issue: dict[str, Any], row: dict[str, Any] | None,
               event_id: str, updated: str) -> bool:
        number = issue["number"]
        source = f"issue:{api.full_name}#{number}"
        url = f"https://github.com/{api.full_name}/issues/{number}"
        title = str(issue.get("title") or "")
        prompt = issue_prompt(api.full_name, number, url, title, str(issue.get("body") or ""))
        runner = "claude-code" if "claude-code" in self.m.runners else next(iter(self.m.runners))
        try:
            view = self.m.queue.add(sb.id, prompt=prompt, runner=runner, timeout=None, max_turns=None,
                                    continue_previous=False, ip="github", source=source)
        except SandboxError as e:
            self._remember(sb, api, issue, row, note=cap(f"Couldn't queue it: {e}", 300))
            return False
        task_id = next((t["id"] for t in reversed(view["items"]) if t.get("source") == source), None)
        self._remember(sb, api, issue, row, sandbox_id=sb.id, state="queued", task_id=task_id, run_id=None,
                       pr_url=None, label_event=event_id, seen_updated=updated, note=None, queued_at=time.time(),
                       title=cap(title, CAP_TITLE))
        self.db.audit("github", "github.issue_queued", sb.id, detail={"issue": source, "task": task_id})
        self._comment(api, number, f"Kiln has queued this issue as a task in its sandbox “{sb.name}”. Kiln runs on "
                                   "its owner's own server, so there's no public page to follow; it will comment "
                                   "here again when the work is done.")
        return True

    def _comment(self, api: Api, number: int, text: str) -> None:
        try:
            api.comment(number, f"{text}\n\n{MARKER}", "issues")
        except github.GitHubError as e:
            log.info("couldn't comment on %s#%s: %s", api.full_name, number, e)
            self.update(api.full_name, number, note=cap(f"Couldn't comment on the issue: {e}", 300))

    def _maybe_unqueue(self, sb: Sandbox, api: Api, label: str, row: dict[str, Any]) -> None:
        """A queued issue fell out of the listing: if its label is gone (or it was closed) and the
        task hasn't started, take the task out of the queue."""
        issue = api.get("issues", f"/issues/{row['number']}", "reading the issue")
        labels = {str(lb.get("name") if isinstance(lb, dict) else lb).lower() for lb in (issue or {}).get("labels", [])}
        closed = (issue or {}).get("state") == "closed"
        if not closed and label.lower() in labels:
            return
        try:
            self.m.queue.remove(sb.id, row["task_id"] or "", "github")
        except NotFound:
            return  # it started already; it finishes as usual
        self.update(api.full_name, row["number"], state="removed", task_id=None,
                    seen_updated=str((issue or {}).get("updated_at") or ""),
                    note="closed before the task started" if closed else "label removed before the task started")
        self.db.audit("github", "github.issue_removed", sb.id,
                      detail={"issue": f"{api.full_name}#{row['number']}", "closed": closed})
        if not closed:
            self._comment(api, row["number"], "The label was removed before the task started, so Kiln took it out "
                                              "of its queue.")

    def run_for(self, row: dict[str, Any]) -> Run | None:
        """The run that took the issue's queued task: the first with its source since it was queued."""
        found = self.db.query("SELECT id FROM runs WHERE source = ? AND sandbox_id = ? AND created_at >= ? "
                              "ORDER BY created_at LIMIT 1",
                              (f"issue:{row['repo']}#{row['number']}", row["sandbox_id"], (row["queued_at"] or 0) - 1))
        return self.db.get_run(found[0]["id"]) if found else None

    async def _sweep(self) -> None:
        """Issues whose run ended without the finish being handled (Kiln restarted meanwhile), and
        tasks the owner removed from the queue."""
        stale = time.time() - STALE_FINISH
        for row in self.db.query("SELECT * FROM github_issues WHERE state = 'queued' "
                                 "OR (state = 'finishing' AND updated_at < ?)", (stale,)):
            if row["state"] == "queued" and row["task_id"] and self.db.query_one(
                    "SELECT 1 AS x FROM queued_tasks WHERE id = ?", (row["task_id"],)):
                continue
            run = self.run_for(row)
            if run is None:
                self.update(row["repo"], row["number"], state="removed", note="the task was removed from the queue")
            elif run.state not in ACTIVE_RUN_STATES:
                await self.finished(run)

    async def finished(self, run: Run) -> None:
        """An issue's run ended: open its pull request, or say why there's none."""
        where = parse_source(run.source)
        if where is None:
            return
        repo, number = where
        row = self.row(repo, number)
        if row is None or row["sandbox_id"] != run.sandbox_id or row["state"] not in OPEN:
            return
        if (mine := self.run_for(row)) is None or mine.id != run.id:
            return
        claimed = self.db.execute("UPDATE github_issues SET state = 'finishing', run_id = ?, updated_at = ? "
                                  "WHERE repo_key = ? AND number = ? AND (state = 'queued' OR "
                                  "(state = 'finishing' AND updated_at < ?))",
                                  (run.id, time.time(), repo.lower(), number, time.time() - STALE_FINISH))
        if claimed:
            await asyncio.to_thread(self._finish, row, run)

    def _finish(self, row: dict[str, Any], run: Run) -> None:
        sb = self.db.get_sandbox(run.sandbox_id)
        if sb is None or not sb.repo_url:
            self.update(row["repo"], row["number"], state="failed", note="the sandbox is gone")
            return
        api = Api(sb.repo_url)
        number = row["number"]
        if run.state == "succeeded" and run.commit_sha and run.verify != "failed":
            try:
                url = self._open_pr(sb, run, row)
            except (github.GitHubError, WorkspaceError, SandboxError) as e:
                msg = cap(Redactor.from_settings().text(str(e)), 300)
                self.update(row["repo"], number, state="failed", note=f"Couldn't open the pull request: {msg}")
                self.m._sys(run, f"Couldn't open a pull request for issue #{number}: {msg}")
                self._comment(api, number, "Kiln finished work on this issue but couldn't open a pull request; its "
                                           "owner has been told.")
                if self.m.owner.notify:
                    self.m.owner.notify({"kind": "run.failed", "title": f"{sb.name}: no pull request for issue #{number}",
                                         "body": msg, "sandbox": sb.id, "run": run.id,
                                         "url": f"/sandboxes/{sb.id}/runs?run={run.id}"})
                return
            self.update(row["repo"], number, state="pr", pr_url=url, note=None)
            self.db.audit("github", "github.issue_pr", sb.id, detail={"issue": run.source, "run": run.id, "pr": url})
            self._comment(api, number, f"Kiln opened {url} for this issue.")
            return
        reason = failure_reason(run, self.m)
        self.update(row["repo"], number, state="failed", note=cap(reason, 300))
        self._comment(api, number, f"Kiln worked on this issue but didn't open a pull request: {reason}\n\n"
                                   "To try again, remove the label and put it back.")

    def _open_pr(self, sb: Sandbox, run: Run, row: dict[str, Any]) -> str:
        """Push the run's branch (the owner asked for issues to be taken, so this is an explicit
        push, like Open PR) and open a pull request that closes the issue."""
        if run.pr_url:
            return run.pr_url
        if not run.pushed:
            if sb.state != "running" or not sb.container_id:
                raise SandboxError("The sandbox isn't running, so the branch can't be pushed")
            if not self.m.workspace.push(sb, run, lambda t: self.m._sys(run, t), explicit=True):
                raise github.GitHubError("The branch couldn't be pushed")
            self.db.update_run(run, pushed=True)
        title = cap(row["title"], 100).replace("\n", " ") or f"Resolve issue #{row['number']}"
        url = github.open_pull_request(sb.repo_url or "", run, title=title, extra=f"Closes #{row['number']}")
        self.db.update_run(run, pr_url=url)
        self.m._sys(run, f"Opened pull request {url} for issue #{row['number']}")
        return url

    def status(self, run: Run) -> dict[str, Any] | None:
        """The issue a run (or queued task) came from, for the run panel."""
        where = parse_source(run.source)
        if where is None:
            return None
        repo, number = where
        row = self.row(repo, number) or {}
        return {"repo": repo, "number": number, "url": f"https://github.com/{repo}/issues/{number}",
                "title": row.get("title"), "state": row.get("state"), "pr_url": row.get("pr_url"),
                "note": row.get("note"), "label": label_of(self.db, run.sandbox_id)}


__all__ = ["DEFAULT_LABEL", "Issues", "issue_prompt", "label_of", "parse_source", "set_label"]
