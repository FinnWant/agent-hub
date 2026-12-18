"""Quality gates beyond the checks command, and the findings they produce.

Phase 1 of the multi-agent plan: make a single agent's work hard to get wrong before agents
multiply. A sandbox's quality settings (all optional, stored as JSON, snapshotted onto each run):

  fast_cmd        run after every file edit (a PostToolUse hook), e.g. `ruff check {file}`;
                  `{file}` becomes the edited path. Failure goes straight back to the agent,
                  while the mistake is one edit old.
  protected       path patterns the agent must not change, e.g. acceptance tests
                  (`tests/acceptance/**`). Enforced twice: a PreToolUse hook denies edits to them,
                  and the gate compares them with where the run started (git, so changes made any
                  other way count too). A run that changed one fails its gate.
  coverage_cmd    produces a Cobertura XML report (coverage_file, default coverage.xml), e.g.
                  `python -m pytest -q --cov=. --cov-report=xml`. The gate measures coverage of
                  the lines this run added or changed, against coverage_floor (default 80%).

The gate (verify.run_gate) runs: protected paths, then the checks command, then coverage. It
sends the agent back from its Stop hook, and runs once more after the run, as the checks always
have.

Findings: every problem a gate or hook catches is recorded with a kind and a key (a lint code, a
failing test, a path), so defects can be counted by kind. A finding that comes up again in
another run of the same sandbox is "recurring": the agent is told about it in the ledger, and
the owner is asked to turn it into a check, so a correction made once doesn't have to be made
again. Corrections become rules, not reminders.
"""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
import shlex
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from . import config
from .docker_backend import BackendError
from .hooks import HookCall, HookReply

if TYPE_CHECKING:
    from .db import Run
    from .runs import RunManager

WORKSPACE = "/workspace"
EDIT_TOOLS = ("Edit", "MultiEdit", "NotebookEdit", "Write")
MAX_PATTERNS = 50
MAX_COVERAGE_XML = 32 * 2**20
# The sandbox's git, with nothing the agent configured able to change what it reports: no
# external diff or textconv, every file as text (attributes can't hide lines), no replace refs,
# no file-system monitor or untracked cache deciding what changed.
GIT = ["/usr/bin/git", "-c", "core.quotePath=false", "-c", "core.attributesFile=/dev/null",
       "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
       "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.relative=false"]
GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_PAGER": "cat"}

KIND_TEXT = {
    "check_failed": "the checks failed",
    "fast_check": "a fast check failed after an edit",
    "protected_edit": "an edit to a protected file was blocked",
    "protected_changed": "a protected file was changed",
    "coverage_below_floor": "changed code wasn't covered by tests",
    "unverified_finish": "the agent finished but its work failed the gate",
    "review_missing": "the lead tried to finish without a review",
    "review_stale": "the work changed after the review",
    "review_changes": "the reviewer asked for changes",
}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@dataclass
class Quality:
    fast_cmd: str = ""
    protected: list[str] = field(default_factory=list)
    coverage_cmd: str = ""
    coverage_file: str = "coverage.xml"
    coverage_floor: int = 80

    @classmethod
    def load(cls, text: str | None) -> Quality:
        try:
            data = json.loads(text or "{}")
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        except (ValueError, TypeError):
            return cls()

    def dump(self) -> str | None:
        return None if self == Quality() else json.dumps(asdict(self))

    @property
    def gates(self) -> bool:
        """Whether the stop/final gate has anything of this to do."""
        return bool(self.protected or self.coverage_cmd)


def parse_patterns(text: str) -> list[str]:
    """One path pattern per line (# comments); relative to /workspace, `**` spans directories."""
    out = []
    for line in text.splitlines():
        p = line.strip()
        if not p or p.startswith("#"):
            continue
        p = p.removeprefix(WORKSPACE + "/").lstrip("/")
        if ".." in p.split("/") or len(p) > 200 or not p:
            raise ValueError(f"Not a path pattern inside /workspace: {line.strip()!r}")
        out.append(p)
    if len(out) > MAX_PATTERNS:
        raise ValueError(f"At most {MAX_PATTERNS} protected patterns")
    return out


def glob_regex(pattern: str) -> re.Pattern[str]:
    if pattern.endswith("/"):
        pattern += "**"
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def protected_match(patterns: list[str], path: str) -> str | None:
    for p in patterns:
        if glob_regex(p).match(path):
            return p
    return None


def run_root(run: Run) -> str:
    """Where the run works: /workspace, or a mission builder's worktree (orchestrator.py)."""
    return getattr(run, "workdir", None) or WORKSPACE


def in_root(run: Run, cmd: str) -> str:
    """A shell command to run where the run works (commands run in /workspace by default)."""
    wd = getattr(run, "workdir", None)
    return f"cd {shlex.quote(wd)} && {{ {cmd}\n}}" if wd else cmd


def rel(path: str, root: str = WORKSPACE) -> str | None:
    """A tool's file path relative to `root` (/workspace); None if it's outside."""
    if not path:
        return None
    full = posixpath.normpath(path if path.startswith("/") else posixpath.join(root, path))
    if not full.startswith(root + "/"):
        return None
    return full[len(root) + 1:]


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

_TSC = re.compile(r"error (TS\d{4})")
_ESLINT = re.compile(r"^\s*\d+:\d+\s+(?:error|warning)\s+.*?\s{2,}(@?[a-z0-9-]+(?:/[a-z0-9-]+)?)\s*$", re.M)
_MYPY = re.compile(r"^\S+:\d+: error: .*\[([a-z][a-z0-9-]+)\]\s*$", re.M)
_CODE = re.compile(r"^[^:\n]+:\d+(?::\d+)?:?\s+([A-Z]{1,3}\d{3,4})\b", re.M)
_PYTEST = re.compile(r"^FAILED (\S+?)(?: - |\s*$)", re.M)
_JEST = re.compile(r"^\s*●\s+(.+?)\s*$", re.M)


def signature(output: str) -> str:
    """What a failure is about, the same way each time it happens: a lint or type error's code,
    else the first failing test."""
    for rx in (_TSC, _ESLINT, _MYPY, _CODE, _PYTEST, _JEST):
        if m := rx.search(output or ""):
            return m.group(1)[:120]
    return ""


def record(manager: RunManager, run: Run, kind: str, key: str, detail: str) -> bool:
    """Store a finding. True if it just became recurring (seen in a second run of the sandbox)."""
    key = (key or kind)[:200]
    db = manager.db
    before = db.finding_runs(run.sandbox_id, kind, key)
    db.add_finding(run.sandbox_id, run.id, kind, key, detail[:2000])
    threshold = config.settings.correction_threshold
    if run.id in before or len(before) + 1 != threshold:
        return False
    what = KIND_TEXT.get(kind, kind)
    manager._sys(run, f"Recurring problem ({len(before) + 1} runs): {what}: {key}. It's noted in the ledger; "
                      "a check or lint rule that catches it would stop it for good.")
    if manager.owner.notify:
        sb = manager.sandboxes.get(run.sandbox_id)
        try:
            manager.owner.notify({"kind": "quality.recurring", "title": f"{sb.name}: the same problem again",
                                  "body": f"{what}: {key}. Make it a check?", "sandbox": run.sandbox_id,
                                  "run": run.id, "url": f"/sandboxes/{run.sandbox_id}/settings"})
        except Exception:  # noqa: BLE001
            pass
    return True


def recurring(manager: RunManager, sandbox_id: str, limit: int = 10) -> list[dict[str, Any]]:
    threshold = config.settings.correction_threshold
    return [r for r in manager.db.finding_groups(sandbox_id) if r["runs"] >= threshold][:limit]


def ledger_lines(manager: RunManager, sandbox_id: str) -> list[str]:
    """For the ledger's Kiln block: problems that came up in more than one run."""
    rows = recurring(manager, sandbox_id)
    if not rows:
        return []
    lines = ["## Recurring problems", "",
             "These came up in more than one run. Avoid them, and if a check or lint rule would catch one "
             "automatically, add it or say so in your summary.", ""]
    for r in rows:
        first = (r["detail"].strip().splitlines() or [""])[0][:200]
        lines.append(f"- {KIND_TEXT.get(r['kind'], r['kind'])}: `{r['key']}` ({r['runs']} runs). {first}")
    return lines + [""]


# ---------------------------------------------------------------------------
# Hooks: protected paths (PreToolUse) and fast checks (PostToolUse)
# ---------------------------------------------------------------------------

def _edited_path(call: HookCall, root: str = WORKSPACE) -> str | None:
    if call.payload.get("tool_name") not in EDIT_TOOLS:
        return None
    inp = call.payload.get("tool_input") or {}
    return rel(str(inp.get("file_path") or inp.get("notebook_path") or ""), root)


async def guard_protected(manager: RunManager, run: Run, call: HookCall) -> HookReply | None:
    q = Quality.load(run.quality)
    path = _edited_path(call, run_root(run))
    if not q.protected or path is None or (hit := protected_match(q.protected, path)) is None:
        return None
    record(manager, run, "protected_edit", path, f"{call.payload.get('tool_name')} on {path} (pattern {hit})")
    manager._sys(run, f"Blocked an edit to {path}: it's protected (`{hit}`)")
    return HookReply(stdout={"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": (
            f"{path} is protected (`{hit}`): it holds tests or files the owner fixed. Make the code meet them "
            "instead of changing them. If one is genuinely wrong, leave it and say so in your summary.")}})


async def fast_check(manager: RunManager, run: Run, call: HookCall) -> HookReply | None:
    from .verify import tail

    q = Quality.load(run.quality)
    path = _edited_path(call, run_root(run))
    if not q.fast_cmd or path is None:
        return None
    cmd = q.fast_cmd.replace("{file}", shlex.quote(path))
    sb = manager.sandboxes.get(run.sandbox_id)
    t0 = time.monotonic()
    try:
        r = await asyncio.to_thread(manager.sandboxes.backend.exec, sb.container_id or "",
                                    ["bash", "-c", in_root(run, cmd)], config.settings.fast_check_timeout)
    except BackendError:
        return None  # a check that couldn't run says nothing about the edit
    if r.exit_code == 0 and not r.timed_out:
        return None
    out = tail(r.output, 1500)
    manager.emit(run, {"type": "log", "kind": "check", "phase": "edit", "step": "fast", "passed": False,
                       "exit_code": r.exit_code, "timed_out": r.timed_out, "file": path,
                       "seconds": round(time.monotonic() - t0, 1), "text": out})
    record(manager, run, "fast_check", signature(r.output) or path, out)
    how = "took too long" if r.timed_out else f"fail (exit {r.exit_code})"
    return HookReply(code=2, stderr=f"Kiln's fast checks (`{cmd}`) {how} after your edit to {path}. Fix this "
                                    f"before moving on (don't silence the check).\n{out}")


def quality_hooks() -> list:
    from .runs import HookHandler

    edits = "|".join(EDIT_TOOLS)
    return [
        HookHandler("PreToolUse", guard_protected, wait=30, matcher=edits,
                    applies=lambda run: bool(Quality.load(run.quality).protected)),
        HookHandler("PostToolUse", fast_check, wait=config.settings.fast_check_timeout + 15, matcher=edits,
                    applies=lambda run: bool(Quality.load(run.quality).fast_cmd)),
    ]


# ---------------------------------------------------------------------------
# Gate steps: protected paths unchanged, coverage of changed lines
# ---------------------------------------------------------------------------

def _git(manager: RunManager, run: Run, args: list[str], timeout: int = 60):
    sb = manager.sandboxes.get(run.sandbox_id)
    return manager.sandboxes.backend.exec(sb.container_id or "", [*GIT, "-C", run_root(run), *args], timeout,
                                         env=GIT_ENV)


def changed_paths(manager: RunManager, run: Run) -> list[str]:
    """Files that differ from where the run started: committed, uncommitted, deleted or new."""
    if not run.start_sha:
        return []
    # --no-renames: a protected file moved elsewhere shows as deleted, not only as its new name
    diff = _git(manager, run, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only",
                               run.start_sha, "--"])
    new = _git(manager, run, ["ls-files", "--others", "--exclude-standard"])
    if diff.exit_code != 0:
        raise BackendError(f"git diff failed: {diff.output.strip()[-200:]}")
    names = diff.output.splitlines() + (new.output.splitlines() if new.exit_code == 0 else [])
    return sorted({n.strip() for n in names if n.strip()})


def protected_changes(manager: RunManager, run: Run) -> list[str]:
    q = Quality.load(run.quality)
    return [p for p in changed_paths(manager, run) if protected_match(q.protected, p)]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)


def parse_changed_lines(diff: str) -> dict[str, set[int]]:
    """`git diff -U0` output -> path: line numbers added or changed (new side)."""
    out: dict[str, set[int]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            current = target[2:] if target.startswith("b/") else None
            if current is not None:
                out.setdefault(current, set())
        elif current is not None and (m := _HUNK.match(line)):
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            out[current].update(range(start, start + count))
    return {k: v for k, v in out.items() if v}


def parse_cobertura(xml: bytes) -> dict[str, dict[int, int]]:
    """Cobertura XML -> path relative to /workspace (as best it can tell): line -> hits."""
    root = ET.fromstring(xml)
    sources = [s.text.strip() for s in root.iter("source") if s.text and s.text.strip()]
    out: dict[str, dict[int, int]] = {}
    for cls in root.iter("class"):
        name = cls.get("filename") or ""
        if not name:
            continue
        candidates = [name] + [posixpath.join(s, name) for s in sources]
        path = next((p for p in (rel(c) for c in candidates) if p), name)
        lines = out.setdefault(path, {})
        for ln in cls.iter("line"):
            try:
                n, hits = int(ln.get("number") or 0), int(float(ln.get("hits") or 0))
            except ValueError:
                continue
            lines[n] = max(lines.get(n, 0), hits)
    return out


def _match_report(report: dict[str, dict[int, int]], path: str) -> dict[int, int] | None:
    if path in report:
        return report[path]
    hits = [k for k in report if path.endswith("/" + k) or k.endswith("/" + path)]
    return report[hits[0]] if len(hits) == 1 else None


def _ranges(lines: list[int]) -> str:
    out, start, prev = [], None, None
    for n in sorted(lines):
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    if start is not None:
        out.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ", ".join(out)


@dataclass
class Coverage:
    passed: bool
    percent: float | None       # None: no changed line is code the report knows
    covered: int
    total: int
    uncovered: dict[str, list[int]]
    message: str


def measure_coverage(changed: dict[str, set[int]], new_files: set[str], report: dict[str, dict[int, int]],
                     floor: int) -> Coverage:
    covered = total = 0
    uncovered: dict[str, list[int]] = {}
    for path in sorted(set(changed) | new_files):
        lines = _match_report(report, path)
        if lines is None:
            continue
        wanted = set(lines) if path in new_files else changed.get(path, set()) & set(lines)
        for n in wanted:
            total += 1
            if lines[n] > 0:
                covered += 1
            else:
                uncovered.setdefault(path, []).append(n)
    if total == 0:
        return Coverage(True, None, 0, 0, {}, "No changed line is code the coverage report covers")
    pct = 100.0 * covered / total
    passed = pct + 1e-9 >= floor
    where = "; ".join(f"{p}: {_ranges(ls)}" for p, ls in list(uncovered.items())[:15])
    msg = (f"{pct:.0f}% of the {total} changed lines of code are covered by tests (floor {floor}%)"
           + ("" if passed else f". Not covered: {where}"))
    return Coverage(passed, round(pct, 1), covered, total, uncovered, msg)


def coverage_of_run(manager: RunManager, run: Run) -> Coverage:
    """Run the coverage command, then measure the run's changed lines against its report."""
    from .verify import tail

    q = Quality.load(run.quality)
    sb = manager.sandboxes.get(run.sandbox_id)
    backend = manager.sandboxes.backend
    r = backend.exec(sb.container_id or "", ["bash", "-c", in_root(run, q.coverage_cmd)],
                     config.settings.verify_timeout)
    if r.exit_code != 0 or r.timed_out:
        return Coverage(False, None, 0, 0, {}, f"The coverage command (`{q.coverage_cmd}`) failed "
                                               f"(exit {r.exit_code}):\n{tail(r.output, 1500)}")
    try:
        xml = backend.get_file(sb.container_id or "", posixpath.join(run_root(run), q.coverage_file), MAX_COVERAGE_XML)
        report = parse_cobertura(xml)
    except (BackendError, ET.ParseError) as e:
        return Coverage(False, None, 0, 0, {}, f"The coverage command didn't leave a Cobertura report at "
                                               f"{q.coverage_file}: {e}")
    diff = _git(manager, run, ["diff", "--no-ext-diff", "--no-textconv", "--text", "-U0", "--no-color",
                               run.start_sha or "HEAD", "--"])
    new = _git(manager, run, ["ls-files", "--others", "--exclude-standard"])
    changed = parse_changed_lines(diff.output if diff.exit_code == 0 else "")
    new_files = {n.strip() for n in new.output.splitlines() if n.strip()} if new.exit_code == 0 else set()
    return measure_coverage(changed, new_files, report, q.coverage_floor)
