"""Quality gates (quality.py, verify.run_gate): protected files, fast checks after edits,
coverage of changed lines, and findings that recur becoming candidates for new checks."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from app import config, quality
from app.db import Run
from app.docker_backend import ExecResult
from app.hooks import HookCall
from app.verify import check_before_stop
from tests.conftest import CSRF
from tests.test_runs import make_sandbox, start, wait_final


def reply(code: int, output: str = "") -> ExecResult:
    return ExecResult(exit_code=code, output=output, truncated=False, timed_out=False)


def set_quality(admin, sid, **q):
    r = admin.patch(f"/api/sandboxes/{sid}", json={"quality": q}, headers=CSRF)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Pieces
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pattern,path,hit", [
    ("tests/acceptance/**", "tests/acceptance/test_a.py", True),
    ("tests/acceptance/**", "tests/acceptance/deep/x/test_b.py", True),
    ("tests/acceptance/", "tests/acceptance/test_a.py", True),
    ("tests/acceptance/**", "tests/unit/test_a.py", False),
    ("**/test_*.py", "test_top.py", True),
    ("**/test_*.py", "a/b/test_x.py", True),
    ("*.lock", "poetry.lock", True),
    ("*.lock", "sub/poetry.lock", False),
    ("src/?.py", "src/a.py", True),
    ("src/?.py", "src/ab.py", False),
    ("Makefile", "Makefile", True),
    ("Makefile", "Makefile.bak", False),
])
def test_protected_patterns(pattern, path, hit):
    assert (quality.protected_match([pattern], path) is not None) is hit


def test_patterns_are_parsed_and_kept_inside_the_workspace():
    assert quality.parse_patterns("# acceptance\ntests/acceptance/**\n\n/workspace/Makefile\n") == [
        "tests/acceptance/**", "Makefile"]
    with pytest.raises(ValueError):
        quality.parse_patterns("../etc/passwd")
    assert quality.rel("/workspace/a/../b.py") == "b.py" and quality.rel("src/x.py") == "src/x.py"
    assert quality.rel("/etc/passwd") is None and quality.rel("/workspace/../etc") is None


def test_signatures_name_what_failed():
    assert quality.signature("app/x.py:3:1: F401 'os' imported but unused") == "F401"
    assert quality.signature("src/a.ts(3,1): error TS2322: Type 'x'") == "TS2322"
    assert quality.signature("  4:7  error  'x' is assigned a value but never used  no-unused-vars\n") == "no-unused-vars"
    assert quality.signature("app/a.py:9: error: Incompatible return value  [return-value]") == "return-value"
    assert quality.signature("....\nFAILED tests/test_x.py::test_sum - assert 3 == 4\n") == "tests/test_x.py::test_sum"
    assert quality.signature("something broke") == ""


DIFF = """diff --git a/app/calc.py b/app/calc.py
--- a/app/calc.py
+++ b/app/calc.py
@@ -10,0 +11,3 @@ def add(a, b):
+def mul(a, b):
+    if a == 0:
+        return 0
@@ -20 +23 @@
-    x
+    y
diff --git a/old.py b/old.py
--- a/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
"""

COBERTURA = b"""<?xml version="1.0" ?>
<coverage><sources><source>/workspace</source></sources><packages><package><classes>
<class filename="app/calc.py"><lines>
<line number="11" hits="1"/><line number="12" hits="1"/><line number="13" hits="0"/><line number="23" hits="1"/>
</lines></class>
<class filename="app/new.py"><lines><line number="1" hits="0"/><line number="2" hits="0"/></lines></class>
</classes></package></packages></coverage>"""


def test_changed_lines_and_coverage_of_them():
    changed = quality.parse_changed_lines(DIFF)
    assert changed == {"app/calc.py": {11, 12, 13, 23}}
    report = quality.parse_cobertura(COBERTURA)
    assert report["app/calc.py"][13] == 0
    cov = quality.measure_coverage(changed, set(), report, 80)
    assert (cov.covered, cov.total, cov.passed) == (3, 4, False) and cov.uncovered == {"app/calc.py": [13]}
    assert "75%" in cov.message and "app/calc.py: 13" in cov.message
    assert quality.measure_coverage(changed, set(), report, 75).passed
    # a new file counts whole; one the report doesn't know about isn't code it measures
    cov = quality.measure_coverage({}, {"app/new.py", "README.md"}, report, 80)
    assert (cov.covered, cov.total) == (0, 2) and "app/new.py: 1-2" in cov.message
    assert quality.measure_coverage({"README.md": {1}}, set(), report, 80).passed


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def test_settings_api_sets_quality_gates(admin):
    sb = make_sandbox(admin)
    assert sb["quality"] == {"fast_cmd": "", "protected": [], "coverage_cmd": "", "coverage_file": "coverage.xml",
                             "coverage_floor": 80, "screenshots": False}
    out = set_quality(admin, sb["id"], fast_cmd=" ruff check {file} ", protected="tests/acceptance/**\n# x\nMakefile",
                      coverage_cmd="pytest --cov --cov-report=xml", coverage_floor=90)
    assert out["quality"] == {"fast_cmd": "ruff check {file}", "protected": ["tests/acceptance/**", "Makefile"],
                              "coverage_cmd": "pytest --cov --cov-report=xml", "coverage_file": "coverage.xml",
                              "coverage_floor": 90, "screenshots": False}
    out = set_quality(admin, sb["id"], fast_cmd="")  # the rest stay
    assert out["quality"]["fast_cmd"] == "" and out["quality"]["coverage_floor"] == 90
    bad = admin.patch(f"/api/sandboxes/{sb['id']}", json={"quality": {"protected": "../x"}}, headers=CSRF)
    assert bad.status_code >= 400
    bad = admin.patch(f"/api/sandboxes/{sb['id']}", json={"quality": {"coverage_floor": 101}}, headers=CSRF)
    assert bad.status_code == 422


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

@pytest.fixture
def qrun(admin, svc, runs, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, verify_max_repairs=2))
    sb = make_sandbox(admin)
    q = quality.Quality(fast_cmd="ruff check {file}", protected=["tests/acceptance/**"])
    run = Run(id="c0ffee000002", sandbox_id=sb["id"], runner="claude-code", prompt="x", timeout=60, max_turns=5,
              state="running", start_sha="a" * 40, quality=q.dump())
    svc.db.insert_run(run)
    return run


def edit(path, tool="Edit"):
    return HookCall("PreToolUse", "1-1", {"tool_name": tool, "tool_input": {"file_path": path}})


def test_edits_to_protected_files_are_denied(runs, svc, qrun):
    r = asyncio.run(quality.guard_protected(runs, qrun, edit("/workspace/tests/acceptance/test_api.py")))
    out = r.stdout["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "protected" in out["permissionDecisionReason"]
    assert asyncio.run(quality.guard_protected(runs, qrun, edit("/workspace/app/api.py"))) is None
    assert asyncio.run(quality.guard_protected(runs, qrun, HookCall("PreToolUse", "1-2", {
        "tool_name": "Bash", "tool_input": {"command": "ls"}}))) is None
    [f] = svc.db.findings(run_id=qrun.id)
    assert f["kind"] == "protected_edit" and f["key"] == "tests/acceptance/test_api.py"


def test_fast_check_after_an_edit(runs, svc, backend, qrun):
    post = HookCall("PostToolUse", "1-3", {"tool_name": "Write", "tool_input": {"file_path": "/workspace/app/my file.py"}})
    backend.exec_replies = [("ruff check", reply(1, "app/my file.py:1:1: F401 'os' imported but unused"))]
    r = asyncio.run(quality.fast_check(runs, qrun, post))
    assert r.code == 2 and "F401" in r.stderr and "app/my file.py" in r.stderr
    assert backend.exec_calls[-1][0] == ["bash", "-c", "ruff check 'app/my file.py'"]
    [f] = svc.db.findings(run_id=qrun.id)
    assert (f["kind"], f["key"]) == ("fast_check", "F401")
    [ev] = [e for e in svc.db.run_events(qrun.id) if e.get("kind") == "check"]
    assert ev["phase"] == "edit" and ev["step"] == "fast" and ev["file"] == "app/my file.py"
    backend.exec_replies = [("ruff check", reply(0, ""))]
    assert asyncio.run(quality.fast_check(runs, qrun, post)) is None


def test_quality_hooks_are_installed_only_where_set(runs, svc, qrun):
    sb = svc.get(qrun.sandbox_id)
    spec = runs._spec(qrun, sb)
    assert spec.hooks["PostToolUse"] == config.settings.fast_check_timeout + 15
    assert spec.hook_matchers["PostToolUse"] == "Edit|MultiEdit|NotebookEdit|Write"
    assert spec.hooks["Stop"] == config.settings.verify_timeout + 60  # protected files are checked at the stop
    cov = dataclasses.replace(qrun, verify_cmd="make test", quality=quality.Quality(coverage_cmd="pytest --cov").dump())
    assert runs._spec(cov, sb).hooks["Stop"] == 2 * config.settings.verify_timeout + 60
    bare = dataclasses.replace(qrun, quality=None)
    spec = runs._spec(bare, sb)
    assert "PostToolUse" not in spec.hooks and "Stop" not in spec.hooks and "PreToolUse" not in spec.hooks
    # with approval rules too, the PreToolUse matcher covers both
    both = dataclasses.replace(qrun, approval_rules="Bash: git push")
    assert runs._spec(both, sb).hook_matchers["PreToolUse"] == "Bash|Edit|MultiEdit|NotebookEdit|Write"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------

def stop(runs, run):
    return asyncio.run(check_before_stop(runs, run, HookCall("Stop", "1-1", {"stop_hook_active": False})))


def test_stop_gate_sends_the_agent_back_when_protected_files_changed(runs, svc, backend, qrun):
    backend.exec_replies = [("--name-only", reply(0, "tests/acceptance/test_api.py\napp/api.py\n")),
                            ("ls-files", reply(0, "tests/acceptance/new_test.py\n"))]
    r = stop(runs, qrun)
    assert r.code == 2 and "tests/acceptance/test_api.py" in r.stderr and "tests/acceptance/new_test.py" in r.stderr
    assert "app/api.py" not in r.stderr and f"git checkout {'a' * 40}" in r.stderr
    kinds = {(f["kind"], f["key"]) for f in svc.db.findings(run_id=qrun.id)}
    assert kinds == {("protected_changed", "tests/acceptance/test_api.py"),
                     ("protected_changed", "tests/acceptance/new_test.py")}
    [ev] = [e for e in svc.db.run_events(qrun.id) if e.get("kind") == "check"]
    assert ev["step"] == "protected" and not ev["passed"] and ev["phase"] == "stop"

    backend.exec_replies = [("--name-only", reply(0, "app/api.py\n")), ("ls-files", reply(0, ""))]
    assert stop(runs, qrun) is None
    # git commands run with nothing the agent configured in the way
    cmd, env = next(c for c in backend.exec_calls if "--name-only" in c[0])
    assert cmd[0] == "/usr/bin/git" and env["GIT_NO_REPLACE_OBJECTS"] == "1" and "--no-ext-diff" in cmd


def test_stop_gate_measures_coverage_of_changed_lines(runs, svc, backend, qrun):
    q = quality.Quality(coverage_cmd="pytest --cov --cov-report=xml", coverage_floor=80)
    run = dataclasses.replace(qrun, quality=q.dump(), verify_cmd="make test")
    svc.db.update_run(qrun, quality=q.dump(), verify_cmd="make test")
    sb = svc.get(run.sandbox_id)
    backend.files[(sb.container_id, "/workspace/coverage.xml")] = COBERTURA
    backend.exec_replies = [("make test", reply(0, "ok")), ("pytest --cov", reply(0, "ok")),
                            ("-U0", reply(0, DIFF)), ("ls-files", reply(0, ""))]
    r = stop(runs, run)
    assert r.code == 2 and "75%" in r.stderr and "app/calc.py: 13" in r.stderr and "Add tests" in r.stderr
    steps = [(e["step"], e["passed"]) for e in svc.db.run_events(run.id) if e.get("kind") == "check"]
    assert steps == [("checks", True), ("coverage", False)]
    [f] = svc.db.findings(run_id=run.id)
    assert (f["kind"], f["key"]) == ("coverage_below_floor", "app/calc.py")

    # failing checks come first; coverage isn't measured
    backend.exec_replies = [("make test", reply(1, "FAILED tests/test_calc.py::test_mul - boom"))]
    r = stop(runs, run)
    assert r.code == 2 and "make test" in r.stderr and "last round" in r.stderr
    assert svc.db.findings(run_id=run.id)[0]["key"] == "tests/test_calc.py::test_mul"


def test_a_missing_coverage_report_fails_the_gate(runs, svc, backend, qrun):
    q = quality.Quality(coverage_cmd="pytest --cov")
    run = dataclasses.replace(qrun, quality=q.dump())
    backend.exec_replies = [("pytest --cov", reply(0, "ok"))]
    r = stop(runs, run)
    assert r.code == 2 and "Cobertura report at coverage.xml" in r.stderr


def test_final_gate_keeps_a_run_that_changed_protected_files_from_being_pushed(admin, svc, backend, workspace):
    sb = make_sandbox(admin, repo_url="https://github.com/example/playground")
    admin.patch(f"/api/sandboxes/{sb['id']}", json={"allow_push": True}, headers=CSRF)
    set_quality(admin, sb["id"], protected="tests/acceptance/**")
    backend.exec_replies = [("--name-only", reply(0, "tests/acceptance/test_api.py\n")), ("ls-files", reply(0, ""))]
    done = wait_final(admin, start(admin, sb["id"]).json()["id"])
    assert done["state"] == "succeeded" and done["verify"] == "failed" and workspace.pushed == []
    assert done["quality"] and "tests/acceptance/**" in done["quality"]
    [f] = svc.db.findings(run_id=done["id"])
    assert (f["kind"], f["key"]) == ("unverified_finish", "protected_changed")
    log = admin.get(f"/api/runs/{done['id']}/log").json()
    assert any(e.get("text") == "Quality gate failed: protected files were changed" for e in log)


# ---------------------------------------------------------------------------
# Findings: corrections become rules
# ---------------------------------------------------------------------------

def test_a_problem_in_a_second_run_is_recurring(admin, runs, svc, qrun):
    notes = []
    runs.owner.notify = notes.append
    second = dataclasses.replace(qrun, id="c0ffee000003")
    svc.db.insert_run(second)
    assert not quality.record(runs, qrun, "fast_check", "F401", "unused import")
    assert not quality.record(runs, qrun, "fast_check", "F401", "unused import again")  # same run
    assert quality.recurring(runs, qrun.sandbox_id) == []
    assert quality.record(runs, second, "fast_check", "F401", "app/x.py:1:1: F401 'os' imported but unused")
    assert not quality.record(runs, second, "fast_check", "F401", "again")  # told once
    [rec] = quality.recurring(runs, qrun.sandbox_id)
    assert (rec["kind"], rec["key"], rec["runs"], rec["times"]) == ("fast_check", "F401", 2, 4)
    assert len(notes) == 1 and notes[0]["kind"] == "quality.recurring" and "Make it a check?" in notes[0]["body"]
    lines = "\n".join(quality.ledger_lines(runs, qrun.sandbox_id))
    assert "## Recurring problems" in lines and "`F401` (2 runs)" in lines

    out = admin.get(f"/api/sandboxes/{qrun.sandbox_id}/findings").json()
    assert out["by_kind"] == {"fast_check": 4} and out["recurring"][0]["key"] == "F401"
    assert len(out["recent"]) == 4 and out["threshold"] == 2
