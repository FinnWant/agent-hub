"""Teams (team.py): a lead with helpers in one Claude Code process: the role cards and skills,
the lead's flags, the helper tree from the stream, and gate 2 (the reviewer's verdict)."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from app import config, team
from app.db import Run
from app.docker_backend import ExecResult
from app.hooks import HookCall
from app.runners import ClaudeCodeRunner, Outcome, RunSpec
from app.verify import check_before_stop
from tests.conftest import CSRF
from tests.test_runs import TOKEN, launch_call, make_sandbox, start, wait_final

FP = "f" * 64


def reply(code: int, output: str = "") -> ExecResult:
    return ExecResult(exit_code=code, output=output, truncated=False, timed_out=False)


def spec(**kw):
    return RunSpec(run_id="abcdef012345", container_id="c", prompt="x", timeout=600, max_turns=7,
                   branch="agent/abcdef012345", **kw)


# ---------------------------------------------------------------------------
# Role cards and skills
# ---------------------------------------------------------------------------

def test_plugins_are_root_owned_files_with_cards_and_skills(settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, team_scout_model="haiku",
                                                                team_reviewer_model="sonnet"))
    entries = {path: (data, mode) for path, data, mode in team.plugin_entries()}
    base, crew = "usr/local/lib/kiln/plugins/kiln", "usr/local/lib/kiln/plugins/kiln-team"
    assert json.loads(entries[f"{base}/.claude-plugin/plugin.json"][0])["name"] == "kiln"
    assert json.loads(entries[f"{crew}/.claude-plugin/plugin.json"][0])["name"] == "kiln-team"
    scout = entries[f"{crew}/agents/scout.md"][0].decode()
    reviewer = entries[f"{crew}/agents/reviewer.md"][0].decode()
    assert scout.startswith("---\nname: scout\n") and "\nmodel: haiku\n" in scout and "Edit" not in scout.split("---")[1]
    assert "\nmodel: sonnet\n" in reviewer and "VERDICT: approve" in reviewer and "Write" not in reviewer.split("---")[1]
    assert f"{base}/skills/escalate/SKILL.md" in entries and f"{base}/skills/acceptance-tests/SKILL.md" in entries
    assert f"{crew}/skills/delegate-brief/SKILL.md" in entries
    assert f"{base}/agents/scout.md" not in entries  # solo runs get skills, not helpers
    assert entries[f"{crew}/VERSION"][0].decode().strip() == team.ROLES_VERSION
    # world-readable, never writable by the agent (put_tree writes them as root)
    assert all(mode in (0o644, 0o755) for _, mode in entries.values())


def test_lead_flags(backend, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, team_lead_model="opus",
                                                                team_lead_effort="high", agent_model="sonnet"))
    r = ClaudeCodeRunner(backend)
    solo = r.argv(spec())
    assert solo[solo.index("--plugin-dir") + 1] == team.BASE_PLUGIN and team.TEAM_PLUGIN not in solo
    assert solo[solo.index("--model") + 1] == "sonnet" and "--effort" not in solo
    assert team.REVIEWER not in solo[solo.index("--append-system-prompt") + 1]
    lead = r.argv(spec(team=True, start_sha="a" * 40))
    assert [lead[i + 1] for i, a in enumerate(lead) if a == "--plugin-dir"] == [team.BASE_PLUGIN, team.TEAM_PLUGIN]
    assert lead[lead.index("--model") + 1] == "opus" and lead[lead.index("--effort") + 1] == "high"
    prompt = lead[lead.index("--append-system-prompt") + 1]
    assert team.REVIEWER in prompt and team.SCOUT in prompt and "a" * 40 in prompt


# ---------------------------------------------------------------------------
# The helper tree, from the stream
# ---------------------------------------------------------------------------

def test_helper_messages_are_tagged_with_their_parent(backend):
    r, o = ClaudeCodeRunner(backend), Outcome()
    lines = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Agent", "input": {
            "subagent_type": "kiln-team:scout", "description": "Find the size helpers", "prompt": "Where is..."}}]}},
        {"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": [
            {"type": "tool_use", "id": "toolu_2", "name": "Grep", "input": {"pattern": "format_size"}}]}},
        {"type": "user", "parent_tool_use_id": "toolu_1", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_2", "content": "app/config.py:40"}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "config.py:40"}]}]}},
    ]
    evs = [e for line in lines for e in r.parse(1, json.dumps(line), o)]
    assert [(e["kind"], e.get("parent")) for e in evs] == [
        ("agent", None), ("tool", "toolu_1"), ("tool_result", "toolu_1"), ("agent_done", None)]
    assert evs[0]["role"] == "kiln-team:scout" and evs[0]["text"] == "Find the size helpers" and evs[0]["id"] == "toolu_1"
    assert evs[3]["id"] == "toolu_1" and evs[3]["text"] == "config.py:40" and not evs[3]["is_error"]
    json.dumps(o.extra)  # runner state stays JSON (it's stored to re-attach after a restart)
    assert o.extra["helpers"] == []


def test_a_team_run_records_its_helpers_in_the_mission(admin, svc, runs, backend, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, claude_code_oauth_token=TOKEN))
    runs.runners["claude-code"] = ClaudeCodeRunner(backend)
    sb = make_sandbox(admin)
    assert admin.patch(f"/api/sandboxes/{sb['id']}", json={"team": True}, headers=CSRF).json()["team"] is True
    out = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_9", "name": "Agent",
                                                       "input": {"subagent_type": "kiln-team:scout",
                                                                 "description": "Where are runs created?"}}]}},
        {"type": "assistant", "parent_tool_use_id": "toolu_9", "message": {"content": [{"type": "text", "text": "Looking"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_9", "content": "runs.py:250"}]}},
        {"type": "result", "is_error": False, "result": "ok"},
    ]
    backend.stream_script = [(0, 1, json.dumps(m).encode() + b"\n") for m in out]
    # nothing changed in the fake workspace, so gate 2 has nothing to review
    backend.exec_replies = [("--name-only", reply(0, "")), ("ls-files", reply(0, ""))]
    done = wait_final(admin, start(admin, sb["id"]).json()["id"])
    assert done["state"] == "succeeded" and done["team"] is True and done["roles_version"] == team.ROLES_VERSION
    argv, _ = launch_call(backend)
    assert team.TEAM_PLUGIN in argv
    view = admin.get(f"/api/missions/{done['mission_id']}").json()
    assert view["mode"] == "team"
    roles = {a["role"]: a for a in view["agents"]}
    assert roles["lead"]["run_id"] == done["id"] and roles["scout"]["parent_id"] == roles["lead"]["id"]
    assert roles["scout"]["state"] == "succeeded" and roles["scout"]["run_id"] is None
    [task] = [t for t in view["tasks"] if t["owner_agent"] == roles["scout"]["id"]]
    assert task["title"] == "Where are runs created?" and task["state"] == "done"
    evs = admin.get(f"/api/missions/{done['mission_id']}/events").json()
    looking = next(e for e in evs if e.get("text") == "Looking")
    assert looking["agent_id"] == roles["scout"]["id"] and looking["role"] == "scout"
    assert looking["parent_id"] == roles["lead"]["id"]


# ---------------------------------------------------------------------------
# Gate 2: the reviewer's verdict on exactly the current work
# ---------------------------------------------------------------------------

def test_verdicts():
    assert team.verdict_of("Looks good.\nVERDICT: approve") == "approve"
    assert team.verdict_of("1. app/x.py:3 missing test\n\n**VERDICT: changes**") == "changes"
    assert team.verdict_of("VERDICT: changes\n...\nVERDICT: approve\n") == "approve"  # the last one counts
    assert team.verdict_of("I approve") is None


@pytest.fixture
def lead(admin, svc, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, verify_max_repairs=3))
    sb = make_sandbox(admin)
    run = Run(id="c0ffee000010", sandbox_id=sb["id"], runner="claude-code", prompt="x", timeout=60, max_turns=5,
              state="running", start_sha="a" * 40, team=True)
    svc.db.insert_run(run)
    return run


def reviewed(runs, run, text, subagent=team.REVIEWER):
    payload = {"tool_name": "Agent", "tool_input": {"subagent_type": subagent, "prompt": "review"},
               "tool_response": {"content": [{"type": "text", "text": text}]}}
    return asyncio.run(team.review_returned(runs, run, HookCall("PostToolUse", "1-9", payload)))


def stop(runs, run):
    return asyncio.run(check_before_stop(runs, run, HookCall("Stop", "1-1", {"stop_hook_active": False})))


def work(backend, fp=FP):
    backend.exec_replies = [("sha256sum", reply(0, fp + "\n")), ("--name-only", reply(0, "app/x.py\n")),
                            ("ls-files", reply(0, ""))]


def test_the_lead_cant_finish_without_an_approving_review_of_the_current_work(runs, svc, backend, lead):
    work(backend)
    r = stop(runs, lead)
    assert r.code == 2 and "No review yet" in r.stderr and team.REVIEWER in r.stderr and "a" * 40 in r.stderr

    assert reviewed(runs, lead, "1. app/x.py:3 no test for the empty case\nVERDICT: changes") is None
    r = stop(runs, lead)
    assert r.code == 2 and "asked for changes" in r.stderr and "no test for the empty case" in r.stderr

    work(backend, "e" * 64)  # the lead changed the work: the old review no longer counts
    r = stop(runs, lead)
    assert r.code == 2 and "changed after the last review" in r.stderr

    assert reviewed(runs, lead, "All good.\nVERDICT: approve") is None
    assert stop(runs, lead) is None

    [rev1, rev2] = [e for e in svc.db.run_events(lead.id) if e.get("kind") == "review"]
    assert (rev1["verdict"], rev1["fingerprint"]) == ("changes", FP) and (rev2["verdict"], rev2["fingerprint"]) == (
        "approve", "e" * 64)
    kinds = [f["kind"] for f in svc.db.findings(run_id=lead.id)]
    assert {"review_missing", "review_changes", "review_stale"} <= set(kinds)
    steps = [(e["step"], e["passed"]) for e in svc.db.run_events(lead.id) if e.get("kind") == "check"]
    assert steps[-1] == ("review", True)


def test_a_review_without_a_verdict_line_is_sent_back(runs, svc, backend, lead):
    work(backend)
    r = reviewed(runs, lead, "Seems fine to me.")
    assert r.code == 2 and "VERDICT: approve" in r.stderr
    assert reviewed(runs, lead, "Where is x?", subagent=team.SCOUT) is None  # scouts aren't reviews
    assert len([e for e in svc.db.run_events(lead.id) if e.get("kind") == "review"]) == 1


def test_nothing_changed_means_nothing_to_review(runs, backend, lead):
    backend.exec_replies = [("--name-only", reply(0, "")), ("ls-files", reply(0, ""))]
    assert stop(runs, lead) is None


def test_team_hooks_are_installed_only_for_team_runs(runs, svc, lead):
    sb = svc.get(lead.sandbox_id)
    spec_ = runs._spec(lead, sb)
    assert spec_.hooks["PostToolUse"] == 150 and spec_.hook_matchers["PostToolUse"] == "Agent|Task"
    assert "Stop" in spec_.hooks and spec_.team and spec_.start_sha == "a" * 40
    solo = runs._spec(dataclasses.replace(lead, team=False), sb)
    assert "PostToolUse" not in solo.hooks and "Stop" not in solo.hooks and not solo.team
