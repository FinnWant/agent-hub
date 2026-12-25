"""Scheduled tasks: validation, queueing once per due time, never piling up, missed times."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest

from app import cron
from app.playbooks import render
from tests.conftest import CSRF
from tests.test_queue import queue, runs_of, wait_for
from tests.test_runs import make_sandbox, start, wait_final


def create(admin, sb, **kw):
    body = {"sandbox_id": sb["id"], "prompt": "check the build", "cron": "0 9 * * 1-5", "tz": "UTC", **kw}
    r = admin.post("/api/schedules", json=body, headers=CSRF)
    assert r.status_code == 201, r.text
    return r.json()


def tick(admin, runs, now=None):
    admin.portal.call(runs.schedules.tick, now)


def make_due(runs, sid, ago=1.0):
    runs.db.execute("UPDATE schedules SET next_at = ? WHERE id = ?", (time.time() - ago, sid))


def get(admin, sid):
    return next(s for s in admin.get("/api/schedules").json()["items"] if s["id"] == sid)


def from_schedule(admin, sb, sid):
    return [r for r in runs_of(admin, sb["id"]) if r["source"] == f"schedule:{sid}"]


def test_create_computes_the_next_time_and_describes_it(admin):
    sb = make_sandbox(admin)
    s = create(admin, sb, tz="Europe/Berlin")
    assert s["description"] == "Weekdays at 9:00" and s["label"] == "check the build"
    assert s["enabled"] and s["next_at"] > time.time() and s["next_label"].endswith("09:00")
    assert s["sandbox_name"] == sb["name"] and s["last_run"] is None and s["problem"] is None
    local = cron.zone("Europe/Berlin")
    nxt = cron.next_after(cron.parse("0 9 * * 1-5"), datetime.now(timezone.utc), local)
    assert s["next_at"] == nxt.timestamp()
    listing = admin.get("/api/schedules").json()
    assert listing["default_tz"] and [x["id"] for x in listing["items"]] == [s["id"]]
    assert admin.get(f"/api/schedules?sandbox_id={sb['id']}").json()["items"][0]["id"] == s["id"]


def test_default_time_zone_is_the_servers(admin):
    sb = make_sandbox(admin)
    r = admin.post("/api/schedules", json={"sandbox_id": sb["id"], "prompt": "x", "cron": "@daily"}, headers=CSRF)
    assert r.status_code == 201 and r.json()["tz"] == cron.local_zone() and r.json()["cron"] == "0 0 * * *"


@pytest.mark.parametrize("change,needle", [
    ({"cron": "61 * * * *"}, "out of range"),
    ({"cron": "0 0 30 2 *"}, "never fires"),
    ({"tz": "Mars/Base"}, "Unknown time zone"),
    ({"prompt": ""}, "either a prompt or a playbook"),
    ({"playbook_id": "0123456789ab"}, "either a prompt or a playbook"),
    ({"model": "gpt-4"}, "Unknown model"),
])
def test_validation(admin, change, needle):
    sb = make_sandbox(admin)
    r = admin.post("/api/schedules", json={"sandbox_id": sb["id"], "prompt": "x", "cron": "0 9 * * *", "tz": "UTC",
                                           **change}, headers=CSRF)
    assert r.status_code == 409 and needle in r.json()["detail"], r.text


def test_validation_of_references(admin, runs):
    r = admin.post("/api/schedules", json={"sandbox_id": "nope", "prompt": "x", "cron": "0 9 * * *"}, headers=CSRF)
    assert r.status_code == 404
    sb = make_sandbox(admin)
    r = admin.post("/api/schedules", json={"sandbox_id": sb["id"], "playbook_id": "0123456789ab", "cron": "@daily"},
                   headers=CSRF)
    assert r.status_code == 404
    docs = runs.playbooks.builtin("write-docs")
    r = admin.post("/api/schedules", json={"sandbox_id": sb["id"], "playbook_id": docs["id"], "cron": "@daily"},
                   headers=CSRF)
    assert r.status_code == 409 and "needs Module or folder" in r.json()["detail"]
    assert admin.post("/api/schedules", json={"sandbox_id": sb["id"], "prompt": "x", "cron": "@daily",
                                              "start": "sideways"}, headers=CSRF).status_code == 422


def test_preview(admin):
    p = admin.get("/api/schedules/preview", params={"cron": "*/30 9-10 * * *", "tz": "UTC"}).json()
    assert p["ok"] and p["description"] == "Every 30 minutes from 9:00 to 10:30" and len(p["next"]) == 3
    assert all(":" in n["label"] for n in p["next"]) and p["next"][0]["at"] < p["next"][1]["at"]
    bad = admin.get("/api/schedules/preview", params={"cron": "0 25 * * *", "tz": "UTC"}).json()
    assert bad == {"ok": False, "error": "25 is out of range for the hour (0-23)"}
    zones = admin.get("/api/timezones").json()
    assert "Europe/Berlin" in zones["zones"] and zones["default"]


def test_a_due_schedule_queues_exactly_once(admin, runs):
    sb = make_sandbox(admin)
    s = create(admin, sb, model="haiku", effort="low")
    make_due(runs, s["id"])
    tick(admin, runs)
    tick(admin, runs)
    got = wait_for(lambda: from_schedule(admin, sb, s["id"]))
    assert len(got) == 1 and got[0]["prompt"] == "check the build"
    assert got[0]["model"] == "haiku" and got[0]["effort"] == "low"
    wait_final(admin, got[0]["id"])
    tick(admin, runs)
    assert len(from_schedule(admin, sb, s["id"])) == 1
    after = get(admin, s["id"])
    assert after["next_at"] > time.time() and after["last_run"]["id"] == got[0]["id"] and after["note"] is None
    assert after["last_fired_at"]
    audit = admin.get("/api/audit").json()
    assert any(e["action"] == "schedule.fire" and e["detail"]["schedule"] == s["id"] for e in audit)


def test_concurrent_rounds_claim_a_due_time_once(admin, runs):
    sb = make_sandbox(admin)
    s = create(admin, sb)
    make_due(runs, s["id"])

    async def both():
        await asyncio.gather(runs.schedules.tick(), runs.schedules.tick(), runs.schedules.tick())

    admin.portal.call(both)
    wait_for(lambda: from_schedule(admin, sb, s["id"]))
    time.sleep(0.1)
    assert len(from_schedule(admin, sb, s["id"])) == 1 and queue(admin, sb["id"])["items"] == []


def test_never_piles_up(admin, runs):
    runs.runners["claude-code"].scale = 2.0
    sb = make_sandbox(admin)
    s = create(admin, sb, cron="* * * * *")
    make_due(runs, s["id"])
    tick(admin, runs)
    first = wait_for(lambda: from_schedule(admin, sb, s["id"]))[0]
    assert first["state"] in ("queued", "running")
    make_due(runs, s["id"])
    tick(admin, runs)
    after = get(admin, s["id"])
    assert after["note"].startswith("Skipped") and f"previous run ({first['id']}) is still going" in after["note"]
    assert len(from_schedule(admin, sb, s["id"])) == 1 and queue(admin, sb["id"])["items"] == []
    assert any(e["action"] == "schedule.skip" for e in admin.get("/api/audit").json())
    r = admin.post(f"/api/schedules/{s['id']}/run", headers=CSRF)
    assert r.status_code == 409 and "still going" in r.json()["detail"]
    admin.post(f"/api/runs/{first['id']}/cancel", headers=CSRF)
    wait_final(admin, first["id"])


def test_a_task_still_waiting_in_the_queue_blocks_the_next(admin, runs):
    runs.runners["claude-code"].scale = 2.0
    sb = make_sandbox(admin)
    busy = start(admin, sb["id"], prompt="something long").json()
    s = create(admin, sb)
    make_due(runs, s["id"])
    tick(admin, runs)
    assert [t["source"] for t in queue(admin, sb["id"])["items"]] == [f"schedule:{s['id']}"]
    assert get(admin, s["id"])["waiting"] is True
    make_due(runs, s["id"])
    tick(admin, runs)
    assert len(queue(admin, sb["id"])["items"]) == 1
    assert "still waiting in the queue" in get(admin, s["id"])["note"]
    admin.post(f"/api/runs/{busy['id']}/cancel", headers=CSRF)


def test_missed_times_run_once_on_startup(admin, runs):
    sb = make_sandbox(admin)
    s = create(admin, sb, cron="0 * * * *")
    # Kiln was down for the last four hourly times
    hour = (time.time() // 3600) * 3600
    runs.db.execute("UPDATE schedules SET next_at = ? WHERE id = ?", (hour - 3 * 3600, s["id"]))
    tick(admin, runs)
    got = wait_for(lambda: from_schedule(admin, sb, s["id"]))
    assert len(got) == 1
    after = get(admin, s["id"])
    assert "Kiln wasn't running at" in after["note"] and "and 3 more times" in after["note"]
    assert "ran once when Kiln came back" in after["note"]
    assert after["next_at"] > time.time()
    wait_final(admin, got[0]["id"])
    tick(admin, runs)
    assert len(from_schedule(admin, sb, s["id"])) == 1


def test_a_slow_round_is_not_called_missed(admin, runs):
    sb = make_sandbox(admin)
    s = create(admin, sb)
    make_due(runs, s["id"], ago=40)
    tick(admin, runs)
    wait_for(lambda: from_schedule(admin, sb, s["id"]))
    assert get(admin, s["id"])["note"] is None


def test_run_now_enable_disable_edit_delete(admin, runs):
    sb = make_sandbox(admin)
    s = create(admin, sb)
    r = admin.post(f"/api/schedules/{s['id']}/run", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["next_at"] == s["next_at"]  # Run now doesn't move the schedule
    wait_final(admin, wait_for(lambda: from_schedule(admin, sb, s["id"]))[0]["id"])

    off = admin.patch(f"/api/schedules/{s['id']}", json={"enabled": False}, headers=CSRF).json()
    assert off["enabled"] is False and off["next_at"] is None and off["next_label"] is None
    runs.db.execute("UPDATE schedules SET next_at = ? WHERE id = ?", (time.time() - 5, s["id"]))
    tick(admin, runs)  # disabled: ignored even with a time set
    assert len(from_schedule(admin, sb, s["id"])) == 1
    on = admin.patch(f"/api/schedules/{s['id']}", json={"enabled": True}, headers=CSRF).json()
    assert on["enabled"] and on["next_at"] > time.time()

    edited = admin.put(f"/api/schedules/{s['id']}", json={"sandbox_id": sb["id"], "prompt": "new", "name": "Nightly",
                                                         "cron": "30 2 * * *", "tz": "America/New_York"},
                       headers=CSRF).json()
    assert edited["label"] == "Nightly" and edited["description"] == "Every day at 2:30"
    assert edited["tz"] == "America/New_York" and edited["next_at"] != on["next_at"]

    assert admin.delete(f"/api/schedules/{s['id']}", headers=CSRF).status_code == 204
    assert admin.delete(f"/api/schedules/{s['id']}", headers=CSRF).status_code == 404
    actions = {e["action"] for e in admin.get("/api/audit").json()}
    assert {"schedule.create", "schedule.run_now", "schedule.disable", "schedule.enable", "schedule.update",
            "schedule.delete"} <= actions


def test_playbook_schedule(admin, runs):
    sb = make_sandbox(admin)
    pb = runs.playbooks.builtin("write-docs")
    runs.playbooks.update(pb["id"], {**pb, "timeout_minutes": 12, "max_turns": 9}, "ip")
    s = create(admin, sb, prompt=None, playbook_id=pb["id"], playbook_input="app/cron.py", mode="single")
    assert s["label"] == "Write the docs for a module: app/cron.py" and s["playbook_name"] == pb["name"]
    admin.post(f"/api/schedules/{s['id']}/run", headers=CSRF)
    run = wait_final(admin, wait_for(lambda: from_schedule(admin, sb, s["id"]))[0]["id"])
    assert run["prompt"] == render(runs.playbooks.get(pb["id"]), "app/cron.py")
    assert run["playbook_id"] == pb["id"] and run["timeout"] == 12 * 60 and run["max_turns"] == 9


def test_start_fresh_and_continue(admin, runs):
    sb = make_sandbox(admin)
    base = wait_final(admin, start(admin, sb["id"], prompt="work").json()["id"])
    assert base["commit_sha"]
    fresh = create(admin, sb, start="fresh")
    admin.post(f"/api/schedules/{fresh['id']}/run", headers=CSRF)
    r1 = wait_final(admin, wait_for(lambda: from_schedule(admin, sb, fresh["id"]))[0]["id"])
    assert r1["built_on"] is None and r1["parent_run_id"] is None
    latest = create(admin, sb)
    admin.post(f"/api/schedules/{latest['id']}/run", headers=CSRF)
    r2 = wait_final(admin, wait_for(lambda: from_schedule(admin, sb, latest["id"]))[0]["id"])
    assert r2["built_on"] == r1["id"]
    cont = create(admin, sb, start="continue")
    admin.post(f"/api/schedules/{cont['id']}/run", headers=CSRF)
    r3 = wait_final(admin, wait_for(lambda: from_schedule(admin, sb, cont["id"]))[0]["id"])
    assert r3["parent_run_id"] == r2["id"]


def test_a_destroyed_sandbox_turns_the_schedule_off(admin, runs):
    sb = make_sandbox(admin)
    s = create(admin, sb)
    assert admin.delete(f"/api/sandboxes/{sb['id']}", headers=CSRF).status_code in (200, 204)
    make_due(runs, s["id"])
    tick(admin, runs)
    after = get(admin, s["id"])
    assert after["enabled"] is False and "destroyed" in after["note"] and after["problem"]


def test_a_deleted_playbook_is_reported_not_crashed(admin, runs):
    sb = make_sandbox(admin)
    pb = runs.playbooks.builtin("fix-tests")
    s = create(admin, sb, prompt=None, playbook_id=pb["id"])
    runs.db.execute("DELETE FROM playbooks WHERE id = ?", (pb["id"],))  # behind Kiln's back
    assert get(admin, s["id"])["problem"].startswith("Its playbook was deleted")
    make_due(runs, s["id"])
    tick(admin, runs)
    after = get(admin, s["id"])
    assert after["note"].startswith("Couldn't queue it") and after["next_at"] > time.time()
    assert from_schedule(admin, sb, s["id"]) == []
