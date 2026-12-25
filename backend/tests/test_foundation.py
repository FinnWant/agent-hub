"""Shared pieces the features build on: a run's model and effort, the review state, queued
task options, finish listeners and background jobs."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.jobs import Jobs
from app.runners import ClaudeCodeRunner, RunError, RunSpec, check_choice
from tests.conftest import CSRF
from tests.test_runs import make_sandbox, start, wait_final


def spec(**kw) -> RunSpec:
    return RunSpec(run_id="abcdef012345", container_id="c", prompt="p", timeout=60, max_turns=7, branch="agent/x",
                   **kw)


def flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def test_model_and_effort_reach_the_command_line(backend, settings, monkeypatch):
    r = ClaudeCodeRunner(backend)
    assert flag(r.argv(spec()), "--model") is None and flag(r.argv(spec()), "--effort") is None
    argv = r.argv(spec(model="sonnet", effort="high"))
    assert flag(argv, "--model") == "sonnet" and flag(argv, "--effort") == "high"
    import dataclasses

    from app import config

    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, team_lead_model="opus",
                                                                team_lead_effort="max"))
    assert flag(r.argv(spec(team=True)), "--model") == "opus"
    lead = r.argv(spec(team=True, model="haiku", effort="low"))
    assert flag(lead, "--model") == "haiku" and flag(lead, "--effort") == "low"


@pytest.mark.parametrize("model,effort", [("gpt-4", None), ("opus; rm -rf /", None), ("--help", None),
                                          (None, "huge"), ("claude-", None)])
def test_bad_choices_are_refused(model, effort):
    with pytest.raises(RunError):
        check_choice(model, effort)


def test_good_choices():
    assert check_choice(" opus ", "xhigh") == ("opus", "xhigh")
    assert check_choice("claude-sonnet-5-5", None) == ("claude-sonnet-5-5", None)
    assert check_choice("", "") == (None, None)


def test_run_records_its_choice_and_waits_for_review(admin, runs):
    sb = make_sandbox(admin)
    r = start(admin, sb["id"], model="haiku", effort="low")
    assert r.status_code == 201, r.text
    assert r.json()["model"] == "haiku" and r.json()["effort"] == "low"
    done = wait_final(admin, r.json()["id"])
    assert done["state"] == "succeeded" and done["commit_sha"]
    assert done["review"] == "ready"
    bad = start(admin, sb["id"], model="not a model")
    assert bad.status_code == 409 and "Unknown model" in bad.json()["detail"]


def test_finish_listeners_see_every_run(admin, runs):
    seen = []
    runs.finish_listeners.append(lambda run: seen.append(run.id))

    async def later(run):
        seen.append("async:" + run.id)

    runs.finish_listeners.append(later)
    runs.finish_listeners.append(lambda run: 1 / 0)  # one failing listener spoils nothing
    sb = make_sandbox(admin)
    rid = start(admin, sb["id"]).json()["id"]
    wait_final(admin, rid)
    for _ in range(100):
        if len(seen) == 2:
            break
        time.sleep(0.02)
    assert seen == [rid, "async:" + rid]


def test_queued_task_carries_its_options(admin, runs):
    sb = make_sandbox(admin)
    first = start(admin, sb["id"]).json()
    r = admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "next", "model": "sonnet", "effort": "medium"},
                   headers=CSRF)
    assert r.status_code in (200, 201), r.text
    wait_final(admin, first["id"])
    for _ in range(200):
        latest = admin.get(f"/api/sandboxes/{sb['id']}/runs").json()[0]
        if latest["id"] != first["id"]:
            break
        time.sleep(0.02)
    assert latest["prompt"] == "next" and latest["model"] == "sonnet" and latest["effort"] == "medium"
    assert latest["source"] == "queue"


def test_queue_refuses_bad_options(admin, runs):
    sb = make_sandbox(admin)
    r = admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "x", "effort": "turbo"}, headers=CSRF)
    assert r.status_code == 409


def test_jobs_run_and_survive_failures():
    async def main():
        jobs, calls = Jobs(), []

        async def ok():
            calls.append("ok")

        async def bad():
            calls.append("bad")
            raise RuntimeError("boom")

        jobs.add("ok", 0.01, ok, first_delay=0)
        jobs.add("bad", 0.01, bad, first_delay=0)
        jobs.start()
        await asyncio.sleep(0.08)
        await jobs.stop()
        assert calls.count("ok") >= 2 and calls.count("bad") >= 2
        n = len(calls)
        await asyncio.sleep(0.03)
        assert len(calls) == n  # stopped
        await jobs.run_now("ok")
        assert calls[-1] == "ok"

    asyncio.run(main())
