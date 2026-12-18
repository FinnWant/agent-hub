"""Checks: a sandbox's own command (e.g. `npm test && npm run lint`) that says whether the
agent's work is done. "The agent says it's done" is the weakest signal there is, so Kiln runs
the checks itself:

  * when the agent tries to stop (a Stop hook, see hooks.py): failing checks block the stop,
    and the agent gets the output and keeps working, up to VERIFY_MAX_REPAIRS times;
  * once more after the agent has finished, before the work is committed and pushed. The run
    records `verify` = passed | failed; a branch whose checks fail is never pushed.

The checks are one step of a gate (run_gate) that also covers protected files and coverage of
changed lines when the sandbox sets them (quality.py).

Checks run in /workspace as the sandbox user, with the sandbox's limits, like anything the agent
runs. They prove what the project's own tests prove, no more: the agent can edit the tests too,
which is why the diff still gets reviewed.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import config
from .docker_backend import BackendError
from .hooks import HookCall, HookReply

if TYPE_CHECKING:
    from .db import Run
    from .runs import RunManager

TAIL = 3000  # characters of check output shown in the log and given to the agent
MAX_COMMAND = 1000


@dataclass
class Check:
    passed: bool
    exit_code: int | None
    output: str          # the end of it
    timed_out: bool
    seconds: float

    def event(self, phase: str, attempt: int | None = None) -> dict[str, Any]:
        ev: dict[str, Any] = {"type": "log", "kind": "check", "phase": phase, "passed": self.passed,
                              "exit_code": self.exit_code, "timed_out": self.timed_out,
                              "seconds": round(self.seconds, 1), "text": self.output}
        if attempt is not None:
            ev["attempt"] = attempt
        return ev

    def summary(self) -> str:
        if self.passed:
            return "pass"
        if self.timed_out:
            return "took too long"
        return f"fail (exit {self.exit_code})" if self.exit_code is not None else "fail"


def tail(text: str, n: int = TAIL) -> str:
    text = text.rstrip()
    return text if len(text) <= n else "…" + text[-n:]


async def run_check(manager: RunManager, run: Run) -> Check:
    from .quality import in_root

    sb = manager.sandboxes.get(run.sandbox_id)
    t0 = time.monotonic()
    try:
        r = await asyncio.to_thread(manager.sandboxes.backend.exec, sb.container_id or "",
                                    ["bash", "-c", in_root(run, run.verify_cmd or "true")], config.settings.verify_timeout)
    except BackendError as e:
        return Check(False, None, f"Couldn't run the checks: {e}", False, time.monotonic() - t0)
    passed = r.exit_code == 0 and not r.timed_out
    return Check(passed, r.exit_code, tail(r.output), r.timed_out, time.monotonic() - t0)


@dataclass
class Gate:
    passed: bool
    step: str            # the step that failed (protected | checks | coverage), or "" if all passed
    message: str         # what to tell the agent about the failure
    skipped: bool = False  # nothing to check

    def summary(self) -> str:
        return {"protected": "protected files were changed", "checks": "the checks fail",
                "coverage": "changed code isn't covered by tests",
                "review": "the reviewer hasn't approved the current work"}.get(self.step, "pass")


def gate_applies(run: Run) -> bool:
    from .quality import Quality

    return bool(run.verify_cmd) or Quality.load(run.quality).gates or bool(run.team)


async def run_gate(manager: RunManager, run: Run, phase: str, attempt: int | None = None) -> Gate:
    """The quality gate, in order: protected files unchanged, the checks pass, changed lines covered,
    and for a team, the reviewer approved the current work (gate 2, team.py).
    Stops at the first failure. Each step logs a "check" event and records a finding if it fails."""
    from . import quality

    q = quality.Quality.load(run.quality)
    final = phase == "final"

    def found(kind: str, key: str, detail: str) -> None:
        # After the run, a failure the stop gate didn't send back is a defect that got through.
        quality.record(manager, run, "unverified_finish" if final else kind, key if not final else kind, detail)

    def event(step: str, passed: bool, text: str, t0: float, **extra: Any) -> None:
        ev = {"type": "log", "kind": "check", "phase": phase, "step": step, "passed": passed,
              "seconds": round(time.monotonic() - t0, 1), "text": text, **extra}
        if attempt is not None:
            ev["attempt"] = attempt
        manager.emit(run, ev)

    if q.protected and run.start_sha:
        t0 = time.monotonic()
        try:
            changed = await asyncio.to_thread(quality.protected_changes, manager, run)
        except BackendError as e:
            note = f"Couldn't compare protected files: {e}"
            event("protected", False, note, t0)
            return Gate(False, "protected", note)
        text = ("Changed: " + ", ".join(changed)) if changed else "Protected files unchanged"
        event("protected", not changed, text, t0)
        if changed:
            for path in changed:
                found("protected_changed", path, f"{path} differs from {run.start_sha[:12]}")
            listing = "\n".join(f"  {p}" for p in changed[:30])
            return Gate(False, "protected", (
                "These files are protected (they hold tests or files the owner fixed) and this run changed "
                f"them:\n{listing}\nPut them back as they were (`git checkout {run.start_sha} -- <path>`; "
                "delete any you added there), then make the code meet them instead. If one is genuinely "
                "wrong, leave it as it was and say so in your summary."))

    if run.verify_cmd:
        check = await run_check(manager, run)
        ev = check.event(phase, attempt)
        ev["step"] = "checks"
        manager.emit(run, ev)
        if not check.passed:
            found("check_failed", quality.signature(check.output) or "checks", check.output)
            return Gate(False, "checks", (
                f"Kiln ran this project's checks (`{run.verify_cmd}`) and they {check.summary()}. "
                "Fix the cause (don't weaken or skip the checks), then finish. "
                f"Output (the end of it):\n{check.output}"))

    if q.coverage_cmd and run.start_sha:
        t0 = time.monotonic()
        try:
            cov = await asyncio.to_thread(quality.coverage_of_run, manager, run)
        except BackendError as e:
            cov = quality.Coverage(False, None, 0, 0, {}, f"Couldn't measure coverage: {e}")
        event("coverage", cov.passed, cov.message, t0, percent=cov.percent, covered=cov.covered, total=cov.total,
              floor=q.coverage_floor)
        if not cov.passed:
            first = next(iter(cov.uncovered), "coverage")
            found("coverage_below_floor", first, cov.message)
            return Gate(False, "coverage", (
                f"{cov.message}.\nAdd tests that exercise the code you added or changed (they must pass), "
                "rather than removing code or excluding it from coverage."))

    if run.team:
        from .team import review_gate

        t0 = time.monotonic()
        try:
            ok, problem, message = await asyncio.to_thread(review_gate, manager, run)
        except BackendError as e:
            ok, problem, message = False, "review_missing", f"Couldn't check the review: {e}"
        event("review", ok, message.split("\n")[0], t0)
        if not ok:
            found(problem, "review", message)
            return Gate(False, "review", message)

    return Gate(True, "", "")


async def check_before_stop(manager: RunManager, run: Run, call: HookCall) -> HookReply | None:
    """Stop hook: the agent wants to finish. A failing gate sends it back, a few times at most."""
    if run.role:  # a mission's lead or builder (orchestrator.py)
        verdict, why = manager.orchestrator.stop_verdict(run)
        if verdict == "wait":
            return None
        if verdict == "block":
            return HookReply(code=2, stderr=why)
    attempts = manager.verify_attempts.get(run.id, run.verify_attempts or 0)
    # A team's review (gate 2) takes rounds of its own: ask for it, then act on it.
    limit = config.settings.verify_max_repairs + (2 if run.team else 0)
    if attempts >= limit:
        if run.id not in manager.verify_gave_up:
            manager.verify_gave_up.add(run.id)
            manager._sys(run, f"Checks still fail after {limit} rounds of fixes; the agent may stop")
        return None
    manager._sys(run, f"The agent is done; running the checks: {run.verify_cmd}" if run.verify_cmd
                 else "The agent is done; running the quality gates")
    gate = await run_gate(manager, run, "stop", attempts + 1)
    if gate.passed:
        return None
    attempts += 1
    manager.verify_attempts[run.id] = attempts
    manager.db.update_run(run, verify_attempts=attempts)
    left = limit - attempts
    last = "This is the last round: after it you may stop either way.\n" if left == 0 else ""
    return HookReply(code=2, stderr=last + gate.message)


def stop_handler():
    from .runs import HookHandler

    from .quality import Quality

    def wait(run: Run) -> int:
        # The gate's commands, one after the other (checks, then coverage), plus a margin.
        steps = bool(run.verify_cmd) + bool(Quality.load(run.quality).coverage_cmd)
        return config.settings.verify_timeout * max(1, steps) + 60

    return HookHandler("Stop", check_before_stop, wait=config.settings.verify_timeout + 60,
                       applies=gate_applies, wait_for=wait)
