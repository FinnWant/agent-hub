"""Missions (orchestrator.py): the plan and its checks, the `kiln` command and who may use it, the
plan gate, builders in worktrees, the merge queue (gate 3), reports, ownership, stopping, and
recovery when a builder fails."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from app import config, orchestrator
from app.db import Run
from app.docker_backend import ExecResult
from app.hooks import KILN_SCRIPT, HookCall, provision_entries
from app.orchestrator import PlanError, overlap, validate_plan
from app.runners import ClaudeCodeRunner
from tests.conftest import CSRF
from tests.test_runs import TOKEN, launch_call, make_sandbox, start, wait_final


def ok(output: str = "") -> ExecResult:
    return ExecResult(exit_code=0, output=output, truncated=False, timed_out=False)


def fail(output: str = "boom") -> ExecResult:
    return ExecResult(exit_code=1, output=output, truncated=False, timed_out=False)


def task(key, owns, deps=(), **kw):
    return {"id": key, "title": f"Task {key}", "objective": f"Do {key}", "owns": list(owns),
            "depends_on": list(deps), **kw}


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def test_overlap_by_literal_prefix():
    assert overlap("src/api/**", "src/api/users.py")
    assert overlap("src/**", "src/api/**")
    assert overlap("*.md", "docs/x.md")  # no literal prefix: could be anything
    assert not overlap("src/api/**", "src/web/**")
    assert not overlap("src/a.py", "src/ab.py")
    assert not overlap("src/a", "src/ab/**")
    assert overlap("src/a", "src/a/**")


def test_validate_plan_checks_the_graph():
    tasks, dropped = validate_plan({"tasks": [task("T1", ["src/api/**"], contracts=["/workspace/src/types.ts"]),
                                              task("T2", ["src/web/**"], ["T1"])]}, [], 12)
    assert [t["id"] for t in tasks] == ["T1", "T2"] and dropped == []
    assert tasks[0]["contracts"] == ["src/types.ts"] and tasks[1]["depends_on"] == ["T1"]
    bad = [
        ({"tasks": []}, "non-empty"),
        ({"tasks": [task("T1", [])]}, "can't be empty"),
        ({"tasks": [task("T 1", ["a/**"])]}, "short id"),
        ({"tasks": [task("T1", ["a/**"]), task("T1", ["b/**"])]}, "twice"),
        ({"tasks": [task("T1", ["src/**"]), task("T2", ["src/api/**"])]}, "same files"),
        ({"tasks": [task("T1", ["a/**"], ["T9"])]}, "isn't in the plan"),
        ({"tasks": [task("T1", ["a/**"], ["T2"]), task("T2", ["b/**"], ["T1"])]}, "cycle"),
        ({"tasks": [task("T1", ["../etc/**"])]}, "owns"),
        ({"tasks": [task(f"T{i}", [f"d{i}/**"]) for i in range(4)]}, "At most 3"),
    ]
    for plan, why in bad:
        with pytest.raises(PlanError, match=why):
            validate_plan(plan, [], 3)


def test_a_started_task_cant_change_and_still_owns_its_files():
    spec = validate_plan({"tasks": [task("T1", ["src/api/**"])]}, [], 12)[0][0]
    current = [{"key": "T1", "state": "running", "spec": spec},
               {"key": "T2", "state": "planned", "spec": task("T2", ["x/**"])}]
    with pytest.raises(PlanError, match="already started"):
        validate_plan({"tasks": [task("T1", ["src/**"])]}, current, 12)
    with pytest.raises(PlanError, match="same files"):
        validate_plan({"tasks": [task("T3", ["src/api/x.py"])]}, current, 12)
    new, dropped = validate_plan({"tasks": [task("T3", ["web/**"], ["T1"])]}, current, 12)
    assert [t["id"] for t in new] == ["T3"] and dropped == ["T2"]  # unstarted tasks are replaced


# ---------------------------------------------------------------------------
# Fixtures: a lead run in a running sandbox, builders not really launched
# ---------------------------------------------------------------------------

@pytest.fixture
def mission(admin, runs, svc, monkeypatch):
    sb = make_sandbox(admin)
    lead = Run(id="aaaaaaaaaaaa", sandbox_id=sb["id"], runner="claude-code", prompt="build it", timeout=3600,
               max_turns=50, state="running", branch="agent/aaaaaaaaaaaa", base_branch="main",
               verify_cmd="make test", role="lead", team=True, start_sha="1" * 40)
    runs.db.insert_run(lead)
    runs.missions.start_for_run(lead)
    launched: list[Run] = []
    monkeypatch.setattr(runs, "launch", lambda run: launched.append(run))
    sent: dict[str, list[str]] = {}

    async def tell(run, text):
        sent.setdefault(run.id, []).append(text)
        return True

    monkeypatch.setattr(runs.orchestrator, "tell", tell)
    container = svc.get(sb["id"]).container_id
    return {"lead": runs.db.get_run(lead.id), "launched": launched, "sent": sent, "sb": sb, "container": container}


def kiln(runs, run, *args, cwd="/workspace"):
    payload = {"_text": "\0".join([cwd, *args]) + "\0"}
    return asyncio.run(runs.orchestrator.tool(runs.db.get_run(run.id), HookCall("KilnTool", "1-1", payload)))


def put_json(backend, container, path, data):
    backend.files[(container, path)] = json.dumps(data).encode()


def test_kiln_is_installed_and_reaches_kiln_through_the_hook_channel():
    entries = {p: (d, m) for p, d, m in provision_entries("/tmp/r", "r1", {}, {})}
    assert entries["usr/local/bin/kiln"] == (KILN_SCRIPT.encode(), 0o755)
    assert "KilnTool" in KILN_SCRIPT and "\\0" in KILN_SCRIPT


def test_plan_delegate_and_tasks(runs, backend, mission):
    lead = mission["lead"]
    put_json(backend, mission["container"], "/tmp/plan.json",
             {"tasks": [task("T1", ["src/api/**"], contracts=["src/types.ts"], acceptance_tests=["tests/test_api.py"]),
                        task("T2", ["src/web/**"], ["T1"])]})
    r = kiln(runs, lead, "plan", "plan.json", cwd="/tmp")
    assert r.code == 0 and "kiln delegate T1 T2" in r.text, r.stderr
    r = kiln(runs, lead, "delegate", "T2")
    assert r.code == 2 and "merge those first" in r.stderr
    r = kiln(runs, lead, "delegate", "T1")
    assert r.code == 0 and "Started T1" in r.text, r.stderr
    (b,) = mission["launched"]
    assert b.role == "builder" and b.lead_run_id == lead.id and b.task_id == "T1" and b.team
    assert b.workdir == f"/workspace/.kiln/wt/{b.id}" and b.branch == f"agent/{b.id}"
    assert json.loads(b.owns) == ["src/api/**"] and b.verify_cmd == "make test"
    assert {"src/types.ts", "tests/test_api.py"} <= set(json.loads(b.quality)["protected"])
    assert "Your task, T1" in b.prompt and "src/api/**" in b.prompt
    assert [r.id for r in runs.db.list_runs(sandbox_id=lead.sandbox_id)] == [lead.id]  # builders aren't listed
    assert runs.active_for(lead.sandbox_id).id == lead.id
    text = kiln(runs, lead, "tasks").text
    assert "T1     running" in text and "T2     planned" in text and "after T1" in text
    view = runs.orchestrator.view(runs.db.get_run(lead.id))
    assert [t["key"] for t in view["tasks"]] == ["T1", "T2"] and view["tasks"][0]["builder"]["id"] == b.id
    agents = {a["run_id"]: a for a in runs.db.rows("agents", mission_id=lead.mission_id)}
    assert agents[b.id]["role"] == "builder" and agents[b.id]["parent_id"] == lead.agent_id


def test_authority_by_role(runs, mission):
    lead = mission["lead"]
    builder = Run(id="bbbbbbbbbbbb", sandbox_id=lead.sandbox_id, runner="claude-code", prompt="x", timeout=60,
                  max_turns=5, state="running", role="builder", lead_run_id=lead.id, task_id="T1")
    runs.db.insert_run(builder)
    solo = Run(id="cccccccccccc", sandbox_id=lead.sandbox_id, runner="claude-code", prompt="x", timeout=60,
               max_turns=5, state="running")
    runs.db.insert_run(solo)
    assert "only in a mission" in kiln(runs, solo, "tasks").stderr
    for cmd in ("plan", "delegate", "merge", "decide", "answer", "cancel"):
        assert "Only the lead" in kiln(runs, builder, cmd, "x").stderr
    assert "builder's command" in kiln(runs, lead, "ask", "why?").stderr
    assert "kiln ask" in kiln(runs, builder, "help").text and "kiln plan" in kiln(runs, lead).text
    assert "Unknown command" in kiln(runs, lead, "frobnicate").stderr


def test_delegate_needs_a_clean_tree_and_has_a_limit(runs, backend, workspace, mission, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, mission_max_builders=1))
    lead = mission["lead"]
    put_json(backend, mission["container"], "/tmp/p.json", {"tasks": [task("T1", ["a/**"]), task("T2", ["b/**"])]})
    kiln(runs, lead, "plan", "/tmp/p.json")
    workspace.clean = False
    assert "uncommitted changes" in kiln(runs, lead, "delegate", "T1").stderr
    workspace.clean = True
    assert "At most 1 builders" in kiln(runs, lead, "delegate", "T1", "T2").stderr
    assert kiln(runs, lead, "delegate", "T1").code == 0
    assert "At most 1 builders" in kiln(runs, lead, "delegate", "T2").stderr


def test_a_big_plan_waits_for_the_owner(admin, runs, backend, mission):
    lead = mission["lead"]
    put_json(backend, mission["container"], "/tmp/p.json",
             {"tasks": [task(f"T{i}", [f"d{i}/**"]) for i in range(1, 5)]})
    r = kiln(runs, lead, "plan", "/tmp/p.json")
    assert r.code == 0 and "approval" in r.text
    assert "waits for the owner's approval" in kiln(runs, lead, "delegate", "T1").stderr
    assert runs.orchestrator.keep_open(lead.id)  # the lead keeps listening meanwhile
    (req,) = [q for q in runs.db.list_requests(state="pending", run_id=lead.id) if q["kind"] == "plan"]
    r = admin.post(f"/api/requests/{req['id']}/answer", json={"choice": "approve"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert {t["state"] for t in runs.orchestrator.tasks(lead)} == {"planned"}
    assert "approved your plan" in mission["sent"][lead.id][-1]
    assert not runs.orchestrator.keep_open(lead.id)


def test_a_rejected_plan_is_dropped(admin, runs, backend, mission):
    lead = mission["lead"]
    put_json(backend, mission["container"], "/tmp/p.json",
             {"tasks": [task(f"T{i}", [f"d{i}/**"]) for i in range(1, 5)]})
    kiln(runs, lead, "plan", "/tmp/p.json")
    (req,) = [q for q in runs.db.list_requests(state="pending", run_id=lead.id) if q["kind"] == "plan"]
    admin.post(f"/api/requests/{req['id']}/answer", json={"choice": "reject", "text": "too many"}, headers=CSRF)
    assert runs.orchestrator.tasks(lead) == []
    assert "too many" in mission["sent"][lead.id][-1]


# ---------------------------------------------------------------------------
# Builders: questions, decisions, reports, ownership
# ---------------------------------------------------------------------------

def delegated(runs, backend, mission, plan=None):
    lead = mission["lead"]
    put_json(backend, mission["container"], "/tmp/p.json", plan or {"tasks": [task("T1", ["src/api/**"])]})
    assert kiln(runs, lead, "plan", "/tmp/p.json").code == 0
    assert kiln(runs, lead, "delegate", "T1").code == 0
    b = mission["launched"][-1]
    runs.db.update_run(b, state="running", start_sha="2" * 40)
    return lead, runs.db.get_run(b.id)


def test_questions_answers_and_decisions(runs, backend, mission):
    lead, b = delegated(runs, backend, mission)
    r = kiln(runs, b, "ask", "Should ids be UUIDs?")
    assert "Q-1" in r.text
    assert "Builder T1 asks Q-1: Should ids be UUIDs?" in mission["sent"][lead.id][-1]
    r = kiln(runs, lead, "answer", "Q-1", "Yes,", "v4")
    assert "D-1" in r.text and "sent to T1" in r.text
    assert mission["sent"][b.id][-1] == "[Lead's answer to Q-1] Yes, v4"
    assert "D-2" in kiln(runs, lead, "decide", "Use", "snake_case").text
    assert "D-2" in mission["sent"][b.id][-1]
    assert "No question Q-7" in kiln(runs, lead, "answer", "Q-7", "x").stderr
    kiln(runs, b, "note", "parser is slow")
    log = kiln(runs, lead, "log").text
    assert "Q-1 (T1): Should ids be UUIDs?" in log and "D-2: Use snake_case" in log and "note (T1)" in log
    # decisions in force reach builders started later
    runs.orchestrator._set(runs.orchestrator.task(lead, "T1"), state="failed")
    kiln(runs, lead, "retry", "T1", "keep it small")
    brief = mission["launched"][-1].prompt
    assert "D-1: (Q-1, T1) Yes, v4" in brief and "D-2: Use snake_case" in brief and "keep it small" in brief


def test_report_is_checked_against_the_diff_and_ownership(runs, backend, mission):
    lead, b = delegated(runs, backend, mission)
    c = mission["container"]
    backend.exec_replies = [("--name-only", ok("src/api/a.py\nREADME.md\n")), ("ls-files", ok("src/api/new.py\n"))]
    put_json(backend, c, "/tmp/r.json", {"summary": "did it", "files_changed": ["src/api/a.py", "src/api/gone.py"]})
    r = kiln(runs, b, "report", "/tmp/r.json")
    assert r.code == 2
    assert "didn't list them in files_changed: README.md, src/api/new.py" in r.stderr
    assert "don't differ from your start: src/api/gone.py" in r.stderr
    assert "outside the files your task owns" in r.stderr and "README.md" in r.stderr.split("owns")[-1]
    assert runs.orchestrator.stop_verdict(b)[0] == "block"  # no report yet
    backend.exec_replies = [("--name-only", ok("src/api/a.py\n")), ("ls-files", ok("src/api/new.py\n"))]
    put_json(backend, c, "/tmp/r.json", {"summary": "did it", "tests": "pytest: 4 passed",
                                         "files_changed": [f"{b.workdir}/src/api/a.py", "src/api/new.py"]})
    r = kiln(runs, b, "report", "/tmp/r.json")
    assert r.code == 0, r.stderr
    rep = runs.orchestrator.task(lead, "T1")["report"]
    assert rep["files_changed"] == ["src/api/a.py", "src/api/new.py"] and rep["version"] == "report.v1"
    assert runs.orchestrator.stop_verdict(runs.db.get_run(b.id)) == ("gate", "")
    git = [c for c, _ in backend.exec_calls if isinstance(c, list) and "/usr/bin/git" in c]
    assert git and git[-1][git[-1].index("-C") + 1] == b.workdir  # in the builder's worktree


def test_ownership_guard(runs, backend, mission):
    lead, b = delegated(runs, backend, mission)

    def edit(run, path):
        call = HookCall("PreToolUse", "1-1", {"tool_name": "Edit", "tool_input": {"file_path": path}})
        r = asyncio.run(orchestrator.guard_ownership(runs, run, call))
        return r and r.stdout["hookSpecificOutput"]["permissionDecisionReason"]

    assert edit(b, f"{b.workdir}/src/api/x.py") is None
    assert edit(b, "src/api/x.py") is None  # relative to its worktree
    assert "isn't yours" in edit(b, f"{b.workdir}/src/web/x.py")
    assert "outside it" in edit(b, "/workspace/src/api/x.py")
    assert edit(b, "/tmp/scratch.py") is None
    assert "builder's worktree" in edit(lead, f"{b.workdir}/src/api/x.py")
    assert edit(lead, "/workspace/src/api/x.py") is None


# ---------------------------------------------------------------------------
# The merge queue (gate 3)
# ---------------------------------------------------------------------------

def test_merge_runs_the_checks_and_undoes_a_failing_merge(runs, backend, workspace, mission):
    lead, b = delegated(runs, backend, mission)
    o = runs.orchestrator
    assert "only done tasks" in kiln(runs, lead, "merge", "T1").stderr
    o._set(o.task(lead, "T1"), state="done")
    backend.exec_replies = [("make test", fail("2 failed"))]
    r = kiln(runs, lead, "merge", "T1")
    assert r.code == 2 and "undid the merge" in r.stderr and "2 failed" in r.stderr
    assert workspace.merged == [b.branch] and workspace.unmerged == ["d" * 40]
    assert o.task(lead, "T1")["state"] == "gate_failed"
    o._set(o.task(lead, "T1"), state="done")
    backend.exec_replies = [("make test", ok("all good"))]
    r = kiln(runs, lead, "merge", "T1")
    assert r.code == 0 and "checks pass" in r.text
    assert o.task(lead, "T1")["state"] == "merged"
    assert any(e.get("kind") == "check" and e.get("step") == "merge" for e in runs.db.run_events(lead.id))


def test_merge_conflict_and_retry(runs, backend, workspace, mission):
    lead, b = delegated(runs, backend, mission)
    o = runs.orchestrator
    o._set(o.task(lead, "T1"), state="done")
    workspace.merge_result = ("conflict", ["src/api/a.py"])
    r = kiln(runs, lead, "merge", "T1")
    assert r.code == 2 and "src/api/a.py" in r.stderr and "kiln retry T1" in r.stderr
    assert o.task(lead, "T1")["state"] == "conflict"
    assert runs.db.findings(run_id=lead.id)[0]["kind"] == "merge_conflict"
    r = kiln(runs, lead, "retry", "T1", "rebase on the new types")
    again = mission["launched"][-1]
    assert r.code == 0 and again.id != b.id and again.task_id == "T1"
    assert "conflicted" in again.prompt and b.branch in again.prompt and "rebase on the new types" in again.prompt
    assert o.task(lead, "T1")["runs"] == [b.id, again.id]
    workspace.merge_result = ("dirty", "")
    o._set(o.task(lead, "T1"), state="done")
    assert "commit them before merging" in kiln(runs, lead, "merge", "T1").stderr


# ---------------------------------------------------------------------------
# Stopping, builders ending, recovery
# ---------------------------------------------------------------------------

def test_the_lead_waits_for_builders_and_must_merge(runs, backend, mission):
    lead, b = delegated(runs, backend, mission, {"tasks": [task("T1", ["a/**"]), task("T2", ["b/**"])]})
    o = runs.orchestrator
    assert o.stop_verdict(lead) == ("wait", "") and o.keep_open(lead.id)
    runs.db.update_run(b, state="succeeded")
    o._set(o.task(lead, "T1"), state="done")
    verdict, why = o.stop_verdict(lead)
    assert verdict == "block" and "not merged: T1" in why and "not started: T2" in why
    assert not o.keep_open(lead.id)
    o._set(o.task(lead, "T1"), state="merged")
    kiln(runs, lead, "cancel", "T2")
    assert o.stop_verdict(lead) == ("gate", "")


def test_builders_fit_in_the_missions_time(runs, backend, mission, monkeypatch):
    lead, o = mission["lead"], runs.orchestrator
    put_json(backend, mission["container"], "/tmp/p.json",
             {"tasks": [task("T1", ["a/**"]), task("T2", ["b/**"])]})
    assert kiln(runs, lead, "plan", "/tmp/p.json").code == 0
    left = {"s": 20 * 60.0}
    monkeypatch.setattr(runs, "time_left", lambda rid: left["s"] if rid == lead.id else None)
    assert kiln(runs, lead, "delegate", "T1").code == 0
    b = mission["launched"][-1]
    assert b.timeout == 20 * 60 - orchestrator.WRAP_UP  # finishes, with time to merge it, before the lead stops
    assert "Time left in this mission: 20 minutes." in kiln(runs, lead, "tasks").text
    left["s"] = 15 * 60.0
    r = kiln(runs, lead, "delegate", "T2")
    assert r.code == 2 and "Only 15 minutes left" in r.stderr and "kiln cancel T2" in r.stderr
    assert o.task(lead, "T2")["state"] == "planned"


def test_the_lead_hears_when_time_is_running_out(runs, backend, mission, monkeypatch):
    lead, b = delegated(runs, backend, mission, {"tasks": [task("T1", ["a/**"]), task("T2", ["b/**"])]})
    o = runs.orchestrator
    o._set(o.task(lead, "T1"), state="done")
    monkeypatch.setattr(runs, "time_left", lambda rid: 9 * 60.0)
    asyncio.run(o.watch_clock(lead))
    (warning,) = mission["sent"][lead.id]
    assert "About 9 minutes left" in warning and "Merge what's finished now: T1" in warning
    assert "Don't start T2" in warning
    monkeypatch.setattr(runs, "time_left", lambda rid: None)  # the run ended: nothing to watch
    asyncio.run(o.watch_clock(lead))
    assert len(mission["sent"][lead.id]) == 1


def test_a_mission_gets_the_mission_time_limit(admin, runs):
    sb = make_sandbox(admin)
    r = start(admin, sb["id"], mode="mission")
    assert r.status_code == 201, r.text
    assert r.json()["timeout"] == config.settings.mission_timeout_default
    assert config.settings.mission_timeout_default > config.settings.run_timeout_default
    wait_final(admin, r.json()["id"])
    r = start(admin, sb["id"], mode="mission", timeout_minutes=45)  # the owner's own limit wins
    assert r.json()["timeout"] == 45 * 60
    wait_final(admin, r.json()["id"])


def test_a_lead_that_plans_nothing_must_say_why_once(runs, mission):
    lead, o = mission["lead"], runs.orchestrator
    verdict, why = o.stop_verdict(lead)
    assert verdict == "block" and "planned no tasks" in why and "kiln note" in why
    assert o.stop_verdict(lead) == ("gate", "")  # asked once; then the usual gate
    o._nags.clear()
    assert kiln(runs, lead, "note", "Doing this myself: one small file").code == 0
    assert o.stop_verdict(lead) == ("gate", "")


def test_a_mission_lead_is_told_builders_write_the_code():
    from app.team import lead_prompt

    assert "You write the code yourself" in lead_prompt("abc")
    mission = lead_prompt("abc", mission=True)
    assert "You write the code yourself" not in mission and "builders (below) write the code" in mission
    assert "by default you split the work" in orchestrator.mission_prompt()


def test_a_crashed_builder_is_retried_once_then_reported(runs, backend, workspace, mission):
    lead, b = delegated(runs, backend, mission)
    o = runs.orchestrator
    runs.db.update_run(b, state="failed", error="Agent exited with code 1")
    asyncio.run(o.run_finished(runs.db.get_run(b.id)))
    again = mission["launched"][-1]
    assert again.id != b.id and "earlier attempt failed" in again.prompt
    assert "started it once more" in mission["sent"][lead.id][-1]
    assert b.workdir not in getattr(workspace, "worktrees", set())
    runs.db.update_run(again, state="failed", error="Agent exited with code 1")
    asyncio.run(o.run_finished(runs.db.get_run(again.id)))
    assert o.task(lead, "T1")["state"] == "failed" and len(mission["launched"]) == 2
    assert "kiln retry T1" in mission["sent"][lead.id][-1]


def test_a_finished_builder_is_done_with_its_report(runs, backend, mission):
    lead, b = delegated(runs, backend, mission)
    o = runs.orchestrator
    o._set(o.task(lead, "T1"), report={"summary": "API ready"})
    runs.db.update_run(b, state="succeeded", verify="passed")
    asyncio.run(o.run_finished(runs.db.get_run(b.id)))
    assert o.task(lead, "T1")["state"] == "done"
    assert "API ready" in mission["sent"][lead.id][-1] and "kiln merge T1" in mission["sent"][lead.id][-1]
    log = runs.db.mission_log(lead.id, "event")
    assert any("finished" in e["text"] for e in log)


def test_the_api_shows_the_mission(admin, runs, backend, mission):
    lead, b = delegated(runs, backend, mission)
    view = admin.get(f"/api/runs/{lead.id}/mission").json()
    assert view["lead"] == lead.id and view["tasks"][0]["key"] == "T1"
    assert admin.get(f"/api/runs/{b.id}/mission").json()["lead"] == lead.id
    ids = [r["id"] for r in admin.get(f"/api/sandboxes/{lead.sandbox_id}/runs").json()]
    assert lead.id in ids and b.id not in ids


# ---------------------------------------------------------------------------
# Through a real runner
# ---------------------------------------------------------------------------

def test_starting_a_mission_gives_the_lead_its_instructions(admin, runs, backend, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, claude_code_oauth_token=TOKEN))
    runs.runners["claude-code"] = ClaudeCodeRunner(backend)
    sb = make_sandbox(admin)
    backend.stream_script = [(0, 1, json.dumps({"type": "result", "is_error": False, "result": "ok"}).encode() + b"\n")]
    backend.exec_replies = [("--name-only", ok("")), ("ls-files", ok(""))]
    done = wait_final(admin, start(admin, sb["id"], mode="mission").json()["id"])
    assert done["role"] == "lead" and done["team"] is True
    argv, _ = launch_call(backend)
    prompt = argv[argv.index("--append-system-prompt") + 1]
    assert "kiln plan" in prompt and "kiln delegate" in prompt
    assert admin.get(f"/api/missions/{done['mission_id']}").json()["mode"] == "mission"
    assert start(admin, sb["id"], mode="swarm").status_code == 422


def test_a_builder_runs_in_its_worktree_and_never_pushes(admin, runs, backend, workspace, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, claude_code_oauth_token=TOKEN,
                                                                team_builder_model="sonnet"))
    runs.runners["claude-code"] = ClaudeCodeRunner(backend)
    sb = make_sandbox(admin, allow_push=True, repo_url="https://github.com/o/r")
    lead = Run(id="aaaaaaaaaaaa", sandbox_id=sb["id"], runner="claude-code", prompt="build it", timeout=3600,
               max_turns=50, state="running", branch="agent/aaaaaaaaaaaa", base_branch="main", role="lead",
               team=True)
    runs.db.insert_run(lead)
    runs.missions.start_for_run(lead)
    sent = []

    async def tell(run, text):
        sent.append(text)
        return True

    monkeypatch.setattr(runs.orchestrator, "tell", tell)
    backend.stream_script = [(0, 1, json.dumps({"type": "result", "is_error": False, "result": "ok"}).encode() + b"\n")]
    backend.exec_replies = [("--name-only", ok("")), ("ls-files", ok(""))]
    runs.db.insert_row("tasks", {"id": f"{lead.id}:T1", "mission_id": runs.db.get_run(lead.id).mission_id,
                                 "parent_id": None, "title": "API", "brief": json.dumps(
                                     {"spec": task("T1", ["src/**"], contracts=[], acceptance_tests=[],
                                                   done_when=[], out_of_scope=[]), "runs": []}),
                                 "owner_agent": None, "depends_on": "[]", "state": "planned", "report": None,
                                 "created_at": 0, "updated_at": 0})
    t = runs.orchestrator.task(runs.db.get_run(lead.id), "T1")

    async def go():
        return runs.orchestrator.start_builder(runs.db.get_run(lead.id), t)

    import threading

    holder = {}
    th = threading.Thread(target=lambda: holder.setdefault("run", asyncio.run(_start_and_wait(runs, go))))
    th.start()
    th.join(20)
    b = holder["run"]
    assert b.role == "builder"
    argv, env = launch_call(backend)
    assert env["AH_CWD"] == b.workdir
    assert argv[argv.index("--model") + 1] == "sonnet"
    prompt = argv[argv.index("--append-system-prompt") + 1]
    assert b.workdir in prompt and "kiln report" in prompt and "e" * 40 in prompt
    assert workspace.pushed == [] and b.workdir not in getattr(workspace, "worktrees", set())
    assert any("Builder T1" in s for s in sent)


async def _start_and_wait(runs, go):
    run = await go()
    while True:
        await asyncio.sleep(0.02)
        fresh = runs.db.get_run(run.id)
        if fresh.state in ("succeeded", "failed", "cancelled", "timed_out") and run.id not in runs._tasks:
            return fresh
