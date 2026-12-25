"""Housekeeping: run titles, pinning and archiving, and tidying up what old runs leave behind.

Tidy up (per sandbox) is two steps: a plan you can read, then doing it. Doing it computes the
plan again on the server, so it only ever removes what the plan would show at that moment.

What it can remove, by group:

  merged    branches (agent/<run>) whose work is already in the base branch (or was merged
            through its pull request), and the run's checkpoints. Nothing is lost: the work is in
            the base branch.
  archived  branches of runs you archived or discarded that are *not* merged. Their changes are
            gone after this, unless they were pushed or a pull request has them.
  leftovers builder worktrees and run scratch directories of runs that have ended.
  old       archive (hide) finished runs older than TIDY_ARCHIVE_DAYS. Nothing is deleted.

Never touched: an active run or the mission it belongs to; a pinned run; the run new work builds
on (latest work); the newest run (the queue can continue it); the branch checked out in
/workspace; the base branch. Unmerged branches of runs you haven't archived are kept.

Unsent attachments expire on their own (the background loop, `run_forever`), as do leftover
worktrees and scratch directories. Branches are only ever removed when you ask.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from . import config
from .db import Run
from .sandboxes import InvalidTransition

log = logging.getLogger(__name__)

RUN_ID = re.compile(r"^[0-9a-f]{12}$")
BRANCH = re.compile(r"^agent/[0-9a-f]{12}$")
GROUPS = ("merged", "archived", "leftovers", "old")

# Git in the sandbox's repository may carry config the agent wrote: never run its hooks or an
# fsmonitor command from Kiln's own steps.
GIT = "git -c core.hooksPath=/dev/null -c core.fsmonitor=false"

SCAN_SCRIPT = f"""
cd /workspace 2>/dev/null || exit 0
if [ -d .git ]; then
  echo "HEAD $({GIT} symbolic-ref --short -q HEAD || echo DETACHED)"
  base_ok=0
  {GIT} rev-parse -q --verify "refs/heads/$AH_BASE^{{commit}}" >/dev/null && base_ok=1
  for b in $AH_BRANCHES; do
    if {GIT} rev-parse -q --verify "refs/heads/$b^{{commit}}" >/dev/null; then
      m=0
      [ $base_ok = 1 ] && {GIT} merge-base --is-ancestor "refs/heads/$b" "refs/heads/$AH_BASE" 2>/dev/null && m=1
      echo "B $b 1 $m"
    else
      echo "B $b 0 0"
    fi
  done
  {GIT} for-each-ref --format='%(refname)' refs/kiln/ | sed -n 's#^refs/kiln/\\([0-9a-f]\\{{12\\}}\\)/.*#R \\1#p' | sort -u
fi
for d in /workspace/.kiln/wt/*/; do [ -d "$d" ] && basename "$d" | sed 's/^/W /'; done
for d in /tmp/kiln-runs/*/; do [ -d "$d" ] && basename "$d" | sed 's/^/D /'; done
exit 0
"""

APPLY_SCRIPT = f"""
cd /workspace || exit 1
for b in $AH_DEL_BRANCHES; do
  [ "$({GIT} symbolic-ref --short -q HEAD)" = "$b" ] && continue
  {GIT} branch -q -D -- "$b" >/dev/null 2>&1 && echo "deleted $b"
done
for r in $AH_DEL_REFS; do
  {GIT} for-each-ref --format='%(refname)' "refs/kiln/$r/" | while read -r ref; do
    {GIT} update-ref -d "$ref"
  done
done
for r in $AH_DEL_WT; do
  {GIT} worktree remove --force "/workspace/.kiln/wt/$r" >/dev/null 2>&1 || rm -rf -- "/workspace/.kiln/wt/$r"
done
[ -n "$AH_DEL_WT" ] && {GIT} worktree prune
for r in $AH_DEL_DIRS; do rm -rf -- "/tmp/kiln-runs/$r" 2>/dev/null; done
if [ -n "$AH_DEL_BRANCHES$AH_DEL_REFS" ]; then
  {GIT} reflog expire --expire-unreachable=now --all >/dev/null 2>&1
  {GIT} gc --quiet --prune=now >/dev/null 2>&1 || true
fi
echo DONE
"""


def default_title(prompt: str) -> str:
    first = next((line.strip(" #*-\t") for line in prompt.splitlines() if line.strip()), "")
    return (first[:77] + "…") if len(first) > 80 else first


class Housekeeping:
    def __init__(self, manager) -> None:
        self.m = manager
        self.db = manager.db

    def update_run(self, run_id: str, ip: str, *, title: str | None = None, pinned: bool | None = None,
                   archived: bool | None = None) -> Run:
        run = self.m.get(run_id)
        changes: dict[str, Any] = {}
        if title is not None:
            title = " ".join(title.split())[:120]
            changes["title"] = title or None
        if pinned is not None:
            changes["pinned"] = bool(pinned)
        if archived is not None:
            if archived and run.active:
                raise InvalidTransition("A run that's still going can't be archived")
            changes["archived"] = bool(archived)
            if archived:
                changes["pinned"] = False
        if not changes:
            return run
        run = self.db.update_run(run, **changes)
        self.db.audit(ip, "run.update", run.sandbox_id, detail={"run": run.id, **changes})
        return run

    def _protected(self, sandbox_id: str, runs: list[Run]) -> set[str]:
        keep: set[str] = set()
        if latest := self.m.latest_work(sandbox_id):
            keep.add(latest.id)
        newest = self.db.list_runs(sandbox_id=sandbox_id, limit=1)
        keep.update(r.id for r in newest)
        for r in runs:
            if r.active or r.pinned:
                keep.add(r.id)
                if r.lead_run_id:
                    keep.add(r.lead_run_id)
        # every run of a mission that's still going (its lead or any builder)
        for r in runs:
            if r.lead_run_id in keep or (r.role == "lead" and any(b.lead_run_id == r.id and b.active for b in runs)):
                keep.add(r.id)
                if r.lead_run_id:
                    keep.add(r.lead_run_id)
        return keep

    def _scan(self, sb, branches: list[str]) -> dict[str, Any]:
        env = {"AH_BASE": sb.base_branch or "main", "AH_BRANCHES": " ".join(branches)}
        r = self.m.sandboxes.backend.exec(sb.container_id or "", ["bash", "-c", SCAN_SCRIPT], 120, env)
        out: dict[str, Any] = {"head": None, "branches": {}, "refs": set(), "worktrees": set(), "dirs": set()}
        for line in r.output.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "HEAD":
                out["head"] = parts[1]
            elif len(parts) == 4 and parts[0] == "B" and BRANCH.fullmatch(parts[1]):
                out["branches"][parts[1]] = {"exists": parts[2] == "1", "merged": parts[3] == "1"}
            elif len(parts) == 2 and RUN_ID.fullmatch(parts[1]):
                key = {"R": "refs", "W": "worktrees", "D": "dirs"}.get(parts[0])
                if key:
                    out[key].add(parts[1])
        return out

    def plan(self, sandbox_id: str) -> dict[str, Any]:
        s = config.settings
        sb = self.m.sandboxes.get(sandbox_id)
        runs = self.db.list_runs(sandbox_id=sandbox_id, limit=100_000, builders=True)
        by_id = {r.id: r for r in runs}
        keep = self._protected(sandbox_id, runs)
        busy = self.m.active_for(sandbox_id)
        groups: dict[str, list[dict[str, Any]]] = {g: [] for g in GROUPS}
        note = None

        cutoff = time.time() - s.tidy_archive_days * 86400
        for r in runs:
            if (not r.lead_run_id and not r.archived and not r.pinned and r.id not in keep and not r.active
                    and (r.finished_at or r.created_at) < cutoff):
                groups["old"].append({"run": r.id, "title": r.title or default_title(r.prompt),
                                      "what": f"Archive (finished {int((time.time() - (r.finished_at or r.created_at)) // 86400)} days ago)"})

        if sb.state != "running" or not sb.container_id:
            note = "Start the sandbox to tidy up its branches and leftovers; archiving old runs works while it's stopped."
        elif busy:
            note = f"Run {busy.id} is going; branches and leftovers can be tidied up once it ends."
        else:
            candidates = [r for r in runs if r.branch and BRANCH.fullmatch(r.branch) and not r.tidied_at]
            scan = self._scan(sb, [r.branch for r in candidates])
            base = sb.base_branch
            for r in candidates:
                info = scan["branches"].get(r.branch)
                if r.id in keep or not info or not info["exists"] or r.branch in (scan["head"], base):
                    continue
                item = {"run": r.id, "branch": r.branch, "title": r.title or default_title(r.prompt)}
                if info["merged"]:
                    groups["merged"].append({**item, "what": f"Delete {r.branch} (its work is in {base})"})
                elif r.review == "merged":
                    groups["merged"].append({**item, "what": f"Delete {r.branch} (merged through its pull request)"})
                elif r.archived or r.review == "discarded" or (
                        r.lead_run_id and by_id.get(r.lead_run_id) and by_id[r.lead_run_id].archived):
                    kept = " (pushed to GitHub)" if r.pushed else " (a pull request has it)" if r.pr_url else ""
                    why = "discarded" if r.review == "discarded" and not r.archived else "archived and not merged"
                    groups["archived"].append({**item, "what": f"Delete {r.branch}: {why}{kept}"})
            for rid in sorted(scan["worktrees"]):
                if rid not in keep and not (by_id.get(rid) and by_id[rid].active):
                    groups["leftovers"].append({"run": rid, "kind": "worktree",
                                                "what": f"Remove the builder worktree .kiln/wt/{rid}"})
            for rid in sorted(scan["dirs"]):
                r = by_id.get(rid)
                if rid not in keep and not (r and r.active):
                    groups["leftovers"].append({"run": rid, "kind": "dir",
                                                "what": f"Remove the scratch directory of run {rid}"})
        return {"sandbox_id": sandbox_id, "note": note, "groups": groups,
                "count": sum(len(v) for v in groups.values())}

    def apply(self, sandbox_id: str, groups: list[str], ip: str) -> dict[str, Any]:
        groups = [g for g in groups if g in GROUPS]
        plan = self.plan(sandbox_id)
        sb = self.m.sandboxes.get(sandbox_id)
        done: dict[str, int] = {g: 0 for g in groups}
        now = time.time()
        if "old" in groups:
            for item in plan["groups"]["old"]:
                run = self.db.get_run(item["run"])
                if run and not run.active:
                    self.db.update_run(run, archived=True)
                    done["old"] += 1
        branches = [i for g in ("merged", "archived") if g in groups for i in plan["groups"][g]]
        leftovers = plan["groups"]["leftovers"] if "leftovers" in groups else []
        if (branches or leftovers) and sb.container_id and not self.m.active_for(sandbox_id):
            env = {
                "AH_DEL_BRANCHES": " ".join(i["branch"] for i in branches if BRANCH.fullmatch(i["branch"])),
                "AH_DEL_REFS": " ".join(i["run"] for i in branches if RUN_ID.fullmatch(i["run"])),
                "AH_DEL_WT": " ".join(i["run"] for i in leftovers if i["kind"] == "worktree" and RUN_ID.fullmatch(i["run"])),
                "AH_DEL_DIRS": " ".join(i["run"] for i in leftovers if i["kind"] == "dir" and RUN_ID.fullmatch(i["run"])),
            }
            r = self.m.sandboxes.backend.exec(sb.container_id, ["bash", "-c", APPLY_SCRIPT], 600, env)
            deleted = {line.split()[1] for line in r.output.splitlines() if line.startswith("deleted ")}
            for g in ("merged", "archived"):
                for item in plan["groups"][g] if g in groups else []:
                    if item["branch"] in deleted:
                        run = self.db.get_run(item["run"])
                        if run:
                            self.db.update_run(run, tidied_at=now)
                            self.db.delete_checkpoints(run.id)
                            self.m.evidence.delete_for_run(run.id)
                        done[g] += 1
            if "leftovers" in groups:
                done["leftovers"] = len(leftovers) if "DONE" in r.output else 0
        self.db.audit(ip, "sandbox.tidy", sandbox_id, detail={"groups": groups, "done": done})
        return {"done": done, "plan": self.plan(sandbox_id)}

    def quiet_pass(self) -> dict[str, int]:
        """What needs no decision: expired attachments, and worktrees and scratch directories of
        runs that ended, in running sandboxes with no run going."""
        out = {"uploads": self.m.uploads.expire(), "leftovers": 0}
        live_tasks = {t["id"] for sb in self.db.list_sandboxes() for t in self.db.queued_tasks(sb.id)}
        for row in self.db.orphan_task_uploads(live_tasks):  # their queued task is gone
            self.m.uploads.delete(row)
            out["uploads"] += 1
        for sb in self.db.list_sandboxes():
            if sb.state != "running" or not sb.container_id or self.m.active_for(sb.id):
                continue
            try:
                plan = self.plan(sb.id)
                if plan["groups"]["leftovers"]:
                    out["leftovers"] += self.apply(sb.id, ["leftovers"], "housekeeping")["done"].get("leftovers", 0)
            except Exception:  # noqa: BLE001  (a stopped or busy sandbox: next time)
                log.debug("housekeeping skipped sandbox %s", sb.id, exc_info=True)
        return out

    async def run_forever(self, every: int) -> None:
        while True:
            await asyncio.sleep(every)  # not at startup: let reconciling and resumed runs settle first
            try:
                await asyncio.to_thread(self.quiet_pass)
            except Exception:  # noqa: BLE001
                log.exception("housekeeping pass failed")
