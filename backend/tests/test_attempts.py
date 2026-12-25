"""Attempts (attempts.py): one prompt to several agents at once, each in its own worktree and branch;
the group run finishes once they all have, and the owner picks the one to keep."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from app.attempts import QUEUE_NOTE, attempt_prompt
from app.db import Run
from app.runners import ClaudeCodeRunner
from tests.conftest import CSRF
from tests.test_runs import make_sandbox, status_reply, wait_final

FINAL = {"succeeded", "failed", "cancelled", "timed_out"}


def start(admin, sid, prompt="improve the README", **kw):
    return admin.post(f"/api/sandboxes/{sid}/attempts", json={"prompt": prompt, "count": 3, **kw}, headers=CSRF)


def group_view(admin, rid):
    r = admin.get(f"/api/runs/{rid}/attempts")
    assert r.status_code == 200, r.text
    return r.json()


def big_sandbox(admin, **kw):
    return make_sandbox(admin, memory="2g", **kw)


def test_three_attempts_one_fails_then_pick(admin, runs, workspace):
    sb = big_sandbox(admin)
    r = start(admin, sb["id"], "improve the README\nfail 2", models=["opus", "sonnet", None], effort="high")
    assert r.status_code == 201, r.text
    group = r.json()["group"]
    assert group["role"] == "attempts" and group["attempt"] == 3 and group["branch"] == f"agent/{group['id']}"
    done = wait_final(admin, group["id"])
    assert done["state"] == "succeeded" and done["review"] == "pick" and done["commit_sha"] is None

    view = group_view(admin, group["id"])
    atts = view["attempts"]
    assert [a["attempt"] for a in atts] == [1, 2, 3]
    assert [a["model"] for a in atts] == ["opus", "sonnet", None] and {a["effort"] for a in atts} == {"high"}
    assert [a["state"] for a in atts] == ["succeeded", "failed", "succeeded"]
    for a in atts:
        assert a["role"] == "attempt" and a["group_id"] == a["lead_run_id"] == group["id"]
        assert a["workdir"] == f"/workspace/.kiln/wt/{a['id']}" and a["branch"] == f"agent/{a['id']}"
        assert a["start_sha"] == done["start_sha"] and a["base_branch"] == done["base_branch"]
        assert a["review"] is None and not a["pushed"]  # an attempt's work is never pushed on its own
    assert atts[0]["commit_sha"] and atts[2]["commit_sha"]  # a failed attempt's work is kept on its branch too
    # the run list shows the group alone
    listed = admin.get(f"/api/sandboxes/{sb['id']}/runs").json()
    assert [x["id"] for x in listed] == [group["id"]]
    # each attempt kept its own worktree for the pick, except the failed one
    assert workspace.worktrees == {atts[0]["workdir"], atts[2]["workdir"]}
    rep = done["report"]
    assert [row["state"] for row in rep["attempts"]] == ["succeeded", "failed", "succeeded"]
    assert "Attempt 2" in rep["summary"] and "failed" in rep["summary"] and rep["picked"] is None
    assert any("Attempt 2 failed" in (e.get("text") or "") for e in admin.get(f"/api/runs/{group['id']}/log").json())

    bad = admin.post(f"/api/runs/{group['id']}/attempts/{atts[1]['id']}/pick", headers=CSRF)
    assert bad.status_code == 409 and "succeeded with changes" in bad.json()["detail"]
    r = admin.post(f"/api/runs/{group['id']}/attempts/{atts[2]['id']}/pick", headers=CSRF)
    assert r.status_code == 200, r.text
    picked = r.json()["group"]
    assert picked["review"] == "ready" and picked["commit_sha"] == atts[2]["commit_sha"]
    assert picked["branch"] == f"agent/{group['id']}" and picked["report"]["picked"] == atts[2]["id"]
    assert workspace.moved == [(picked["branch"], atts[2]["commit_sha"])]
    assert workspace.worktrees == set()
    assert [a["review"] for a in r.json()["attempts"]] == ["discarded", "discarded", None]
    again = admin.post(f"/api/runs/{group['id']}/attempts/{atts[0]['id']}/pick", headers=CSRF)
    assert again.status_code == 409 and "picked already" in again.json()["detail"]
    # From here the group is a run like any other: it can be continued, and opened as a PR.
    cont = admin.post(f"/api/sandboxes/{sb['id']}/runs", json={"prompt": "now the tests", "continue_from": group["id"]},
                      headers=CSRF)
    assert cont.status_code == 201, cont.text
    assert wait_final(admin, cont.json()["id"])["state"] == "succeeded"
    assert workspace.started_from == picked["branch"]
    audit = [e["action"] for e in admin.get("/api/audit").json()]
    assert "attempts.start" in audit and "attempts.pick" in audit


def test_every_attempt_gets_the_single_agent_prompt_in_its_worktree(admin, runs, backend):
    seen = []
    demo = runs.runners["claude-code"]
    real_start = demo.start

    async def record(spec):
        seen.append(spec)
        return await real_start(spec)

    demo.start = record
    sb = big_sandbox(admin)
    group = start(admin, sb["id"], models=["opus", "sonnet", "haiku"], effort="low").json()["group"]
    wait_final(admin, group["id"])
    assert sorted(s.model for s in seen) == ["haiku", "opus", "sonnet"]
    claude = ClaudeCodeRunner(backend)
    for spec in seen:
        assert spec.role == "attempt" and spec.workdir.startswith("/workspace/.kiln/wt/")
        assert spec.prompt.startswith("[Kiln] You are attempt ") and "of 3" in spec.prompt
        argv = claude.argv(spec)
        assert argv[argv.index("--model") + 1] == spec.model and argv[argv.index("--effort") + 1] == "low"
        system = argv[argv.index("--append-system-prompt") + 1]
        assert spec.workdir in system and "kiln-team:" not in system  # not a builder's prompt
        assert system.endswith(attempt_prompt(spec))


def test_attempts_take_the_files_sent_with_the_prompt(admin, runs, backend):
    up = admin.post("/api/uploads?name=notes.txt", content=b"remember this", headers={**CSRF,
                    "Content-Type": "application/octet-stream"}).json()
    sb = big_sandbox(admin)
    group = start(admin, sb["id"], count=2, attachments=[up["id"]]).json()["group"]
    wait_final(admin, group["id"])
    atts = group_view(admin, group["id"])["attempts"]
    for a in atts:
        assert any("Attached 1 file" in (e.get("text") or "") for e in admin.get(f"/api/runs/{a['id']}/log").json())


def test_cancelling_the_group_cancels_every_attempt(admin, runs, workspace):
    runs.runners["claude-code"].scale = 1.0
    sb = big_sandbox(admin)
    group = start(admin, sb["id"]).json()["group"]
    deadline = time.monotonic() + 5
    while not all(a["state"] == "running" for a in group_view(admin, group["id"])["attempts"]):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert admin.post(f"/api/runs/{group['id']}/cancel", headers=CSRF).status_code == 200
    done = wait_final(admin, group["id"])
    assert done["state"] == "cancelled" and done["review"] is None
    assert {a["state"] for a in group_view(admin, group["id"])["attempts"]} == {"cancelled"}
    assert workspace.worktrees == set()


def test_stopping_the_sandbox_ends_the_attempts(admin, runs):
    runs.runners["claude-code"].scale = 1.0
    sb = big_sandbox(admin)
    group = start(admin, sb["id"], count=2).json()["group"]
    time.sleep(0.3)
    assert admin.post(f"/api/sandboxes/{sb['id']}/stop", headers=CSRF).status_code == 200
    assert admin.get(f"/api/runs/{group['id']}").json()["state"] == "cancelled"
    assert {a["state"] for a in group_view(admin, group["id"])["attempts"]} == {"cancelled"}


def test_no_attempt_succeeding_fails_the_group_with_the_reasons(admin, runs, workspace):
    sb = big_sandbox(admin)
    group = start(admin, sb["id"], "x\nfail", count=2).json()["group"]
    done = wait_final(admin, group["id"])
    assert done["state"] == "failed" and done["review"] is None
    assert done["error"].startswith("None of the 2 attempts succeeded with changes")
    assert "attempt 1 failed (Simulated failure)" in done["error"]
    assert workspace.worktrees == set()


def test_timed_out_and_empty_attempts_count_as_failed(svc, runs):
    sb = svc.create(name="t", template="python", repo_url=None, base_branch=None, memory=2 * 2**30, cpus=None, ip="t")
    group = Run(id="aaaaaaaaaaa1", sandbox_id=sb.id, runner="claude-code", prompt="p", timeout=60, max_turns=5,
                state="running", role="attempts", attempt=2, branch="agent/aaaaaaaaaaa1", base_branch="main",
                started_at=time.time())
    svc.db.insert_run(group)
    for n, state in ((1, "timed_out"), (2, "succeeded")):
        svc.db.insert_run(Run(id=f"bbbbbbbbbbb{n}", sandbox_id=sb.id, runner="claude-code", prompt="p", timeout=60,
                              max_turns=5, state=state, role="attempt", attempt=n, group_id=group.id,
                              lead_run_id=group.id, finished_at=time.time()))
    asyncio.run(runs.attempts.execute(svc.db.get_run(group.id), resumed=True))
    done = svc.db.get_run(group.id)
    assert done.state == "failed" and "attempt 1 hit its time limit" in done.error
    assert "attempt 2 made no changes" in done.error


def test_limits_and_what_doesnt_combine(admin, runs, settings):
    small = make_sandbox(admin)  # 1 GB: two attempts at most
    r = start(admin, small["id"])
    assert r.status_code == 409 and "enough for 2 agents at once" in " ".join(r.json()["reasons"])
    sb = big_sandbox(admin, name="big")
    assert start(admin, sb["id"], count=5).status_code == 409  # ATTEMPTS_MAX
    assert start(admin, sb["id"], count=1).status_code == 422
    r = start(admin, sb["id"], mode="mission")
    assert r.status_code == 409 and "Missions and attempts don't combine" in r.json()["detail"]
    r = start(admin, sb["id"], models=["opus"])
    assert r.status_code == 409 and "each of the 3" in r.json()["detail"]
    assert start(admin, sb["id"], models=["opus", "gpt", "haiku"]).status_code == 409
    r = admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "x", "attempts": 3, "mode": "mission"},
                   headers=CSRF)
    assert r.status_code == 409 and "Missions and attempts" in r.json()["detail"]
    r = admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "x", "attempts": 2, "continue_previous": True},
                   headers=CSRF)
    assert r.status_code == 409 and "can't continue" in r.json()["detail"]
    assert admin.get(f"/api/sandboxes/{sb['id']}/attempts/limit").json()["limit"] == 4
    assert admin.get(f"/api/sandboxes/{small['id']}/attempts/limit").json()["limit"] == 2
    # one group holds the sandbox's run slot
    runs.runners["claude-code"].scale = 1.0
    assert start(admin, sb["id"], count=2, playbook_id="0" * 12).status_code == 404
    group = start(admin, sb["id"], count=2).json()["group"]
    r = admin.post(f"/api/sandboxes/{sb['id']}/runs", json={"prompt": "y"}, headers=CSRF)
    assert r.status_code == 409 and group["id"] in r.json()["detail"]
    admin.post(f"/api/runs/{group['id']}/cancel", headers=CSRF)
    wait_final(admin, group["id"])


def test_the_queue_starts_attempts_and_waits_for_the_pick(admin, runs):
    sb = big_sandbox(admin)
    admin.patch(f"/api/sandboxes/{sb['id']}/queue", json={"paused": True}, headers=CSRF)
    q = admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "compare", "attempts": 2,
                                                             "models": ["opus", "haiku"], "effort": "medium"},
                   headers=CSRF)
    assert q.status_code == 201, q.text
    assert q.json()["items"][0]["attempts"] == 2
    admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "the next step"}, headers=CSRF)
    started = admin.patch(f"/api/sandboxes/{sb['id']}/queue", json={"paused": False}, headers=CSRF).json()["started"]
    assert started["role"] == "attempts" and started["source"] == "queue"
    done = wait_final(admin, started["id"])
    assert done["state"] == "succeeded" and done["review"] == "pick"
    atts = group_view(admin, started["id"])["attempts"]
    assert [a["model"] for a in atts] == ["opus", "haiku"] and {a["effort"] for a in atts} == {"medium"}
    queue = admin.get(f"/api/sandboxes/{sb['id']}/queue").json()
    assert queue["paused"] and queue["note"] == QUEUE_NOTE.format(id=started["id"])
    assert len(queue["items"]) == 1
    admin.post(f"/api/runs/{started['id']}/attempts/{atts[1]['id']}/pick", headers=CSRF)
    queue = admin.get(f"/api/sandboxes/{sb['id']}/queue").json()
    assert not queue["paused"] and queue["items"] == []  # the next task started on the picked work
    nxt = admin.get(f"/api/sandboxes/{sb['id']}/runs").json()[0]
    assert nxt["prompt"] == "the next step" and nxt["built_on"] == started["id"]
    wait_final(admin, nxt["id"])


def test_discarding_keeps_none(admin, runs, workspace):
    sb = big_sandbox(admin)
    group = start(admin, sb["id"], count=2).json()["group"]
    wait_final(admin, group["id"])
    r = admin.post(f"/api/runs/{group['id']}/attempts/discard", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["group"]["review"] == "discarded"
    assert {a["review"] for a in r.json()["attempts"]} == {"discarded"}
    assert workspace.worktrees == set()
    assert admin.post(f"/api/runs/{group['id']}/attempts/discard", headers=CSRF).status_code == 409


def test_the_group_sets_up_once_for_its_attempts_and_they_take_kiln_toml_checks(admin, svc, runs, backend,
                                                                                 workspace):
    sb = big_sandbox(admin)
    workspace.base_files = {"main": {"kiln.toml": '[setup]\nrun = "npm ci"\n\n[checks]\nrun = "npm test"\n'}}
    group = start(admin, sb["id"], count=2).json()["group"]
    done = wait_final(admin, group["id"])
    assert done["state"] == "succeeded"
    setups = [argv for argv, _ in backend.stream_calls if argv[:1] == ["/usr/bin/setsid"]]
    assert [argv[-1] for argv in setups] == ["npm ci"] and svc.get(sb["id"]).setup_hash
    assert {a["verify_cmd"] for a in group_view(admin, group["id"])["attempts"]} == {"npm test"}


def test_the_picked_attempts_screenshots_go_to_the_group(admin, svc, runs):
    sb = big_sandbox(admin)
    group = start(admin, sb["id"], count=2).json()["group"]
    wait_final(admin, group["id"])
    a1, a2 = group_view(admin, group["id"])["attempts"]
    for rid in (a1["id"], a2["id"]):
        svc.db.execute("INSERT INTO evidence (id, run_id, sandbox_id, source_run, file, name, mime, width, height, "
                       "size, sha256, taken_at, created_at) VALUES (?, ?, ?, ?, '01.png', 'home', 'image/png', 1, 1, "
                       "1, 'x', 1, 1)", (rid[:8] + "abcd1234", rid, sb["id"], rid))
    admin.post(f"/api/runs/{group['id']}/attempts/{a2['id']}/pick", headers=CSRF)
    assert [r["source_run"] for r in runs.evidence.list(group["id"])] == [a2["id"]]
    assert runs.evidence.list(a2["id"]) == [] and len(runs.evidence.list(a1["id"])) == 1


def restart_state(svc, sb_id, attempts):
    group = Run(id="cccccccccccc", sandbox_id=sb_id, runner="script", prompt="p", timeout=600, max_turns=5,
                state="running", role="attempts", attempt=len(attempts), branch="agent/cccccccccccc",
                base_branch="main", start_sha="f" * 40, started_at=time.time() - 30)
    svc.db.insert_run(group)
    for n, (state, extra) in enumerate(attempts, 1):
        svc.db.insert_run(Run(id=f"ddddddddddd{n}", sandbox_id=sb_id, runner="script", prompt="p", timeout=600,
                              max_turns=5, state=state, role="attempt", attempt=n, group_id=group.id,
                              lead_run_id=group.id, branch=f"agent/ddddddddddd{n}", base_branch="main",
                              workdir=f"/workspace/.kiln/wt/ddddddddddd{n}", start_sha="f" * 40,
                              started_at=time.time() - 30, **extra))
    return group


def test_restart_reattaches_the_attempts_and_the_group_waits(admin, svc, runs, backend):
    sb = big_sandbox(admin)
    group = restart_state(svc, sb["id"], [
        ("succeeded", {"commit_sha": "1" * 40, "finished_at": time.time() - 5}),
        ("running", {"runner_state": json.dumps({"offset": 0})}),
        ("queued", {}),  # never got going: it can't be followed
    ])
    backend.exec_replies = status_reply("ALIVE")
    resumable = runs.reconcile_on_startup()
    assert sorted(r.id for r, _ in resumable) == sorted([group.id, "ddddddddddd2"])
    assert svc.db.get_run("ddddddddddd3").state == "failed"

    backend.exec_replies = status_reply("DONE")
    backend.stream_script = [(0, 1, b"after restart\n")]

    async def go():
        tasks = [runs.resume(r, st) for r, st in resumable]
        await asyncio.wait_for(asyncio.gather(*tasks), 10)

    asyncio.run(go())
    done = svc.db.get_run(group.id)
    assert done.state == "succeeded" and done.review == "pick"
    assert svc.db.get_run("ddddddddddd2").state == "succeeded"
    texts = [e.get("text") for e in svc.db.run_events(group.id)]
    assert any("Kiln restarted" in (t or "") for t in texts)


def test_restart_after_every_attempt_ended_finishes_the_group(admin, svc, runs):
    sb = big_sandbox(admin)
    group = restart_state(svc, sb["id"], [("failed", {"finished_at": time.time()}),
                                          ("succeeded", {"commit_sha": "2" * 40, "finished_at": time.time()})])
    resumable = runs.reconcile_on_startup()
    assert [r.id for r, _ in resumable] == [group.id]
    asyncio.run(runs.attempts.execute(resumable[0][0], resumed=True))
    assert svc.db.get_run(group.id).state == "succeeded"


def test_restart_with_the_sandbox_gone_fails_the_group(svc, runs):
    group = restart_state(svc, "nosandbox", [("running", {"runner_state": json.dumps({"offset": 0})})])
    assert runs.reconcile_on_startup() == []
    assert svc.db.get_run(group.id).state == "failed"
    assert svc.db.get_run("ddddddddddd1").state == "failed"


def test_one_attempt_crashing_leaves_the_others_going(admin, runs, workspace, monkeypatch):
    sb = big_sandbox(admin)
    real = workspace.worktree_at
    calls = []

    def flaky(sb_, run, start_, log):
        calls.append(run.id)
        if len(calls) == 1:
            raise RuntimeError("disk on fire")
        return real(sb_, run, start_, log)

    monkeypatch.setattr(workspace, "worktree_at", flaky)
    group = start(admin, sb["id"], count=2).json()["group"]
    done = wait_final(admin, group["id"])
    states = sorted(a["state"] for a in group_view(admin, group["id"])["attempts"])
    assert states == ["failed", "succeeded"] and done["state"] == "succeeded"


def test_worktrees_from_a_start_and_moving_the_branch_with_real_git(tmp_path, settings):
    from tests.test_workspace import LocalBackend, git, run as ws_run, sandbox
    from app.workspace import GitWorkspace, WorkspaceError

    backend = LocalBackend(tmp_path / "box")
    w = GitWorkspace(backend, in_bundle=str(tmp_path / "box" / "in.bundle"), cache_dir=tmp_path / "cache")
    w.wt_root = str(backend.ws / ".kiln" / "wt") + "/"
    sb = sandbox()
    group = ws_run("aaaaaaaaaaaa")
    group.base_branch = sb.base_branch = w.prepare(sb, group, lambda _: None)
    start_sha = group.start_sha
    (backend.ws / "scratch.txt").write_text("the owner's uncommitted work doesn't stop the attempts")
    made = []
    for rid, text in (("bbbbbbbbbbbb", "one"), ("cccccccccccc", "two")):
        att = ws_run(rid)
        att.workdir, att.base_branch, att.start_sha = f"{w.wt_root}{rid}", group.base_branch, start_sha
        assert w.worktree_at(sb, att, start_sha, lambda _: None) == start_sha
        Path(att.workdir, "answer.txt").write_text(text)
        fin = w.finalize(sb, att, lambda _: None)
        assert fin.changed and fin.commits == 1
        assert w.stats(sb, att)["names"] == ["answer.txt"]
        made.append((att, fin.commit_sha))
    assert git("rev-parse", "HEAD", cwd=backend.ws) == start_sha  # /workspace itself didn't move
    (backend.ws / "scratch.txt").unlink()
    w.move_branch(sb, group, made[1][1])
    assert git("rev-parse", group.branch, cwd=backend.ws) == made[1][1]
    assert (backend.ws / "answer.txt").read_text() == "two"  # /workspace is on the group's branch: it follows
    git("checkout", "-q", "main", cwd=backend.ws)
    w.move_branch(sb, group, made[0][1])
    assert git("rev-parse", group.branch, cwd=backend.ws) == made[0][1]
    with pytest.raises(WorkspaceError):
        w.move_branch(sb, group, "0" * 40)
    with pytest.raises(WorkspaceError):
        w.move_branch(sb, group, "HEAD; rm -rf /")
    bad = ws_run("dddddddddddd")
    bad.workdir = "/etc/evil"
    with pytest.raises(WorkspaceError):
        w.worktree_at(sb, bad, start_sha, lambda _: None)
    for att, _ in made:
        w.remove_worktree(sb, att)  # outside /workspace here: a no-op, as it must be
