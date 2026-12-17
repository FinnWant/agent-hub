"""Claude accounts as lanes (accounts.py) and runs as one-agent missions (missions.py)."""

from __future__ import annotations

import dataclasses
import json
import time

import pytest

from app import accounts, config
from app.accounts import RESUME_PROMPT, limit_until, utilization
from app.runners import ClaudeCodeRunner
from tests.conftest import CSRF
from tests.test_runs import make_sandbox, start, wait_final, wait_for

TOKEN1 = "sk-ant-oat01-" + "A" * 40
TOKEN2 = "sk-ant-oat01-" + "B" * 40


def jl(obj) -> bytes:
    return json.dumps(obj).encode() + b"\n"


# ---------------------------------------------------------------------------
# Reading a limit from the gateway's record of an account's latest response
# ---------------------------------------------------------------------------

def test_limit_until():
    now = 1_800_000_000.0
    assert limit_until(None, now) is None
    ok = {"t": now, "s": 200, "h": {"anthropic-ratelimit-unified-status": "allowed"}}
    assert limit_until(ok, now) is None
    reset = {"t": now, "s": 429, "h": {"anthropic-ratelimit-unified-reset": str(int(now + 3600))}}
    assert limit_until(reset, now) == now + 3600
    assert limit_until(reset, now + 3601) is None                         # it has passed
    ms = {"t": now, "s": 429, "h": {"anthropic-ratelimit-unified-reset": str(int((now + 60) * 1000))}}
    assert limit_until(ms, now) == pytest.approx(now + 60)
    rejected = {"t": now, "s": 200, "h": {"anthropic-ratelimit-unified-status": "rejected",
                                          "retry-after": "120"}}
    assert limit_until(rejected, now) == now + 120                        # relative to the record
    bare = {"t": now, "s": 429, "h": {}}
    assert limit_until(bare, now) == now + accounts.DEFAULT_WAIT
    iso = {"t": now, "s": 429, "h": {"anthropic-ratelimit-unified-reset": "2027-01-15T10:00:00Z"}}
    assert limit_until(iso, now) is not None
    assert utilization({"h": {"anthropic-ratelimit-unified-5h-utilization": "0.42", "x": "1"}}) == {"5h-utilization": 0.42}


# ---------------------------------------------------------------------------
# Lanes with a Claude Code run through the gateway (fake Docker)
# ---------------------------------------------------------------------------

@pytest.fixture
def two_accounts(settings, monkeypatch):
    """Both accounts configured and a fast lane check. Request it before `admin`."""
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        settings, claude_code_oauth_token=TOKEN1, claude_code_oauth_token_2=TOKEN2, meter_interval=0.05))
    monkeypatch.setattr(accounts, "INTERVAL", 0.05)


@pytest.fixture
def claude(runs, backend):
    runs.runners["claude-code"] = ClaudeCodeRunner(backend)
    return backend


def limited(backend, account, seconds=3600):
    backend.gateway.setdefault("account_status", {})[account] = {
        "t": time.time(), "s": 429, "h": {"anthropic-ratelimit-unified-reset": str(int(time.time() + seconds))}}


def allowed(backend, account):
    backend.gateway.setdefault("account_status", {})[account] = {
        "t": time.time(), "s": 200, "h": {"anthropic-ratelimit-unified-status": "allowed"}}


def key_of(backend, timeout=3.0):
    wait_for(lambda: backend.gateway and any(len(k) == 64 for k in backend.gateway["keys"]), timeout)
    return next(k for k in backend.gateway["keys"] if len(k) == 64)


def log_text(admin, rid):
    return " ".join(e.get("text", "") for e in admin.get(f"/api/runs/{rid}/log").json())


def test_sandbox_account_setting(admin, settings, monkeypatch):
    sb = make_sandbox(admin)
    assert sb["account"] is None
    r = admin.patch(f"/api/sandboxes/{sb['id']}", json={"account": "2"}, headers=CSRF)
    assert r.status_code == 400 and "no token" in r.text      # only one account configured
    assert admin.patch(f"/api/sandboxes/{sb['id']}", json={"account": "3"}, headers=CSRF).status_code == 422
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, claude_code_oauth_token_2=TOKEN2))
    r = admin.patch(f"/api/sandboxes/{sb['id']}", json={"account": "2"}, headers=CSRF)
    assert r.status_code == 200 and r.json()["account"] == "2"
    system = admin.get("/api/system").json()
    assert system["agent"]["claude_accounts"] == ["2"] and TOKEN2 not in json.dumps(system)


def test_each_sandbox_runs_on_its_account(two_accounts, admin, claude):
    sb = make_sandbox(admin)
    assert admin.patch(f"/api/sandboxes/{sb['id']}", json={"account": "2"}, headers=CSRF).status_code == 200
    claude.stream_script = [(0.3, 1, b"working\n"), (0, 1, jl({"type": "result", "is_error": False, "result": "ok"}))]
    r = start(admin, sb["id"])
    assert r.status_code == 201 and r.json()["account"] == "2"
    digest = key_of(claude)
    assert claude.gateway["accounts"][digest] == "2"           # the gateway sends it with account 2's token
    assert json.loads(claude.gateway["spec"]["environment"]["KILN_UPSTREAM_TOKENS"]) == {"1": TOKEN1, "2": TOKEN2}
    assert wait_final(admin, r.json()["id"])["state"] == "succeeded"
    acct = {a["id"]: a for a in admin.get("/api/accounts").json()}
    assert acct["2"]["usage"]["5h"]["runs"] == 1 and acct["1"]["usage"]["5h"]["runs"] == 0
    assert acct["2"]["sandboxes"] == [{"id": sb["id"], "name": sb["name"]}]
    assert TOKEN1 not in json.dumps(acct) and TOKEN2 not in json.dumps(acct)


def test_a_limit_pauses_the_lane_and_the_reset_resumes_it(two_accounts, admin, claude, runs):
    sb = make_sandbox(admin)
    other = make_sandbox(admin, name="other")
    for s in (sb, other):
        assert admin.patch(f"/api/sandboxes/{s['id']}", json={"account": "2"}, headers=CSRF).status_code == 200
    claude.stream_script = [(30, 1, b"working\n")]
    rid = start(admin, sb["id"]).json()["id"]
    digest = key_of(claude)

    limited(claude, "2")
    wait_for(lambda: f"{digest}.hold-lane" in claude.gateway["keys"])
    wait_for(lambda: "at its usage limit" in log_text(admin, rid))
    r = start(admin, other["id"])                               # nothing new starts on the lane ...
    assert r.status_code == 409 and "usage limit" in r.text
    assert admin.get("/api/accounts").json()[1]["limited_until"] > time.time()
    assert f"{digest}.hold" not in claude.gateway["keys"]       # ... and the owner's hold is untouched

    allowed(claude, "2")
    wait_for(lambda: f"{digest}.hold-lane" not in claude.gateway["keys"])
    wait_for(lambda: "has reset" in log_text(admin, rid))
    assert admin.post(f"/api/runs/{rid}/cancel", headers=CSRF).status_code == 200
    wait_final(admin, rid)


def test_a_run_stopped_by_the_limit_continues_at_the_reset(two_accounts, admin, claude, runs):
    sb = make_sandbox(admin)
    claude.stream_script = [(0.4, 1, b"working\n"),
                            (0, 1, jl({"type": "result", "is_error": True, "result": "Usage limit reached"}))]
    first = start(admin, sb["id"]).json()["id"]
    key_of(claude)
    limited(claude, "1")
    assert wait_final(admin, first)["state"] == "failed"
    queue = admin.get(f"/api/sandboxes/{sb['id']}/queue").json()
    assert not queue["paused"] and queue["items"][0]["prompt"] == RESUME_PROMPT
    assert queue["items"][0]["continue_previous"]
    time.sleep(0.3)
    assert len(admin.get(f"/api/sandboxes/{sb['id']}/runs").json()) == 1   # waits for the reset

    claude.stream_script = [(0, 1, jl({"type": "result", "is_error": False, "result": "finished"}))]
    allowed(claude, "1")
    wait_for(lambda: len(admin.get(f"/api/sandboxes/{sb['id']}/runs").json()) == 2)
    second = admin.get(f"/api/sandboxes/{sb['id']}/runs").json()[0]
    assert second["parent_run_id"] == first and second["prompt"] == RESUME_PROMPT
    assert wait_final(admin, second["id"])["state"] == "succeeded"
    assert second["mission_id"] == admin.get(f"/api/runs/{first}").json()["mission_id"]


# ---------------------------------------------------------------------------
# Missions
# ---------------------------------------------------------------------------

def test_every_run_is_a_one_agent_mission(admin):
    sb = make_sandbox(admin)
    run = start(admin, sb["id"], prompt="add a README section\n\nwith details").json()
    assert run["mission_id"] and run["agent_id"]
    wait_final(admin, run["id"])
    missions = admin.get("/api/missions", params={"sandbox_id": sb["id"]}).json()
    assert [m["id"] for m in missions] == [run["mission_id"]]
    m = admin.get(f"/api/missions/{run['mission_id']}").json()
    assert m["mode"] == "single" and m["state"] == "succeeded" and m["account"] == "1" and m["finished_at"]
    (agent,) = m["agents"]
    assert agent["role"] == "solo" and agent["parent_id"] is None and agent["run_id"] == run["id"]
    assert agent["state"] == "succeeded"
    (task,) = m["tasks"]
    assert task["title"] == "add a README section" and task["owner_agent"] == agent["id"]
    assert task["state"] == "done" and task["report"]["run"] == run["id"] and task["brief"]["objective"]

    # Continuing the run adds an agent to the same mission; the stream merges both logs.
    nxt = start(admin, sb["id"], prompt="now tests", continue_from=run["id"]).json()
    assert nxt["mission_id"] == run["mission_id"] and nxt["agent_id"] != run["agent_id"]
    wait_final(admin, nxt["id"])
    m = admin.get(f"/api/missions/{run['mission_id']}").json()
    assert len(m["agents"]) == 2 and len(m["tasks"]) == 2 and m["state"] == "succeeded"
    evs = admin.get(f"/api/missions/{run['mission_id']}/events").json()
    assert {e["agent_id"] for e in evs} == {run["agent_id"], nxt["agent_id"]}
    assert all(e["parent_id"] is None and e["role"] == "solo" for e in evs)
    assert [e["ts"] for e in evs] == sorted(e["ts"] for e in evs)
    later = admin.get(f"/api/missions/{run['mission_id']}/events", params={"after": evs[-2]["ts"]}).json()
    assert later == evs[-1:]
    assert admin.get("/api/missions/nope").status_code == 404


def test_clone_now(admin, workspace):
    sb = make_sandbox(admin, repo_url="https://github.com/example/repo")
    r = admin.post(f"/api/sandboxes/{sb['id']}/clone", headers=CSRF)
    assert r.status_code == 200 and r.json() == {"base_branch": "main"}
    assert admin.get(f"/api/sandboxes/{sb['id']}").json()["base_branch"] == "main"
