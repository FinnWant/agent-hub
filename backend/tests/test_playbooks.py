"""Playbooks: built-ins seeded once, CRUD, rendering, and the playbook recorded on runs."""

from __future__ import annotations

import pytest

from app.playbooks import BUILTINS, Playbooks, render, sections_instruction
from app.sandboxes import InvalidTransition
from tests.conftest import CSRF
from tests.test_queue import enqueue, runs_of, wait_for
from tests.test_runs import make_sandbox, start, wait_final

BODY = {"name": "Tidy imports", "description": "Sort and prune imports.", "template": "Tidy the imports in {input}.",
        "input_label": "Folder", "sections": ["Changed", "Skipped"], "mode": "single", "model": "sonnet",
        "effort": "low", "timeout_minutes": 15, "max_turns": 20, "fresh": True}


def playbooks(admin):
    return admin.get("/api/playbooks").json()


def by_name(admin, name):
    return next(p for p in playbooks(admin)["items"] if p["name"] == name)


def test_builtins_are_seeded_once(runs):
    names = {p["name"] for p in runs.playbooks.list()}
    assert {b["name"] for b in BUILTINS} <= names
    bump = next(p for p in runs.playbooks.list() if p["builtin"] == "bump-deps")
    runs.playbooks.delete(bump["id"], "1.2.3.4", [])
    Playbooks(runs.db)  # a restart: the deleted one stays deleted
    assert "Bump dependencies" not in {p["name"] for p in runs.playbooks.list()}
    assert runs.playbooks.missing_builtins() == ["Bump dependencies"]
    assert runs.playbooks.restore("1.2.3.4") == ["Bump dependencies"]
    assert runs.playbooks.missing_builtins() == []
    assert len([p for p in runs.playbooks.list() if p["builtin"] == "bump-deps"]) == 1


def test_restore_keeps_a_renamed_builtin_and_avoids_name_clashes(runs):
    docs = runs.playbooks.builtin("write-docs")
    runs.playbooks.update(docs["id"], {**docs, "name": "Docs please"}, "ip")
    assert runs.playbooks.restore("ip") == []  # renamed still counts
    fix = runs.playbooks.builtin("fix-tests")
    runs.playbooks.delete(fix["id"], "ip", [])
    runs.playbooks.create({**BODY, "name": "Fix the failing tests"}, "ip")
    assert runs.playbooks.restore("ip") == ["Fix the failing tests (built-in)"]


def test_render():
    pb = {"name": "x", "template": "Document {input} well. Then {input} again.", "input_label": "Module",
          "sections": ["Documented", "Gaps"]}
    text = render(pb, "  app/cron.py ")
    assert text.startswith("Document app/cron.py well. Then app/cron.py again.\n\n")
    assert text.endswith(sections_instruction(["Documented", "Gaps"]))
    assert '"Documented", "Gaps"' in text and "in this order" in text
    with pytest.raises(InvalidTransition, match="needs Module"):
        render(pb, " ")
    plain = {"name": "y", "template": "Just do it.", "sections": []}
    assert render(plain, "ignored") == "Just do it."


def test_crud_and_audit(admin):
    r = admin.post("/api/playbooks", json=BODY, headers=CSRF)
    assert r.status_code == 201, r.text
    pb = r.json()
    assert pb["needs_input"] and pb["sections"] == ["Changed", "Skipped"] and pb["fresh"] is True
    assert pb["model"] == "sonnet" and pb["builtin"] is None and "in this order" in pb["suffix"]

    edited = admin.put(f"/api/playbooks/{pb['id']}", json={**BODY, "template": "Tidy all imports.",
                                                             "sections": [" ## Changed: ", "changed", ""]},
                       headers=CSRF).json()
    assert edited["needs_input"] is False and edited["input_label"] is None  # no {input}, no label
    assert edited["sections"] == ["Changed"]

    assert admin.delete(f"/api/playbooks/{pb['id']}", headers=CSRF).status_code == 204
    assert admin.delete(f"/api/playbooks/{pb['id']}", headers=CSRF).status_code == 404
    actions = [e["action"] for e in admin.get("/api/audit").json()]
    assert {"playbook.create", "playbook.update", "playbook.delete"} <= set(actions)


@pytest.mark.parametrize("change,needle", [
    ({"name": "Bump dependencies"}, "already a playbook"),
    ({"name": "bump DEPENDENCIES"}, "already a playbook"),
    ({"model": "gpt-4"}, "Unknown model"),
    ({"effort": "huge"}, "Effort must be"),
    ({"template": "   "}, "Write the playbook's prompt"),
    ({"sections": [f"s{i}" for i in range(9)]}, "at most 8"),
])
def test_validation(admin, change, needle):
    r = admin.post("/api/playbooks", json={**BODY, **change}, headers=CSRF)
    assert r.status_code == 409 and needle in r.json()["detail"]


def test_pydantic_limits(admin):
    assert admin.post("/api/playbooks", json={**BODY, "mode": "swarm"}, headers=CSRF).status_code == 422
    assert admin.post("/api/playbooks", json={**BODY, "timeout_minutes": 0}, headers=CSRF).status_code == 422


def test_a_run_records_its_playbook(admin, runs):
    sb = make_sandbox(admin)
    pb = by_name(admin, "Fix the failing tests")
    r = start(admin, sb["id"], prompt=render(pb, None), playbook_id=pb["id"])
    assert r.status_code == 201 and r.json()["playbook_id"] == pb["id"]
    wait_final(admin, r.json()["id"])
    assert admin.get(f"/api/runs/{r.json()['id']}").json()["playbook_id"] == pb["id"]
    unknown = start(admin, sb["id"], playbook_id="0123456789ab")
    assert unknown.status_code == 404
    assert start(admin, sb["id"], playbook_id="nope").status_code == 422


def test_a_queued_playbook_task_keeps_it_and_can_start_fresh(admin, runs):
    runs.runners["claude-code"].scale = 0.3
    sb = make_sandbox(admin)
    first = start(admin, sb["id"], prompt="first").json()
    pb = by_name(admin, "Bump dependencies")
    q = enqueue(admin, sb["id"], render(pb, None), playbook_id=pb["id"], fresh=True)
    assert q["items"][0]["playbook_id"] == pb["id"] and q["items"][0]["fresh"] == 1
    assert admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": "x", "playbook_id": "0123456789ab"},
                      headers=CSRF).status_code == 404
    wait_final(admin, first["id"])
    second = wait_for(lambda: next((r for r in runs_of(admin, sb["id"]) if r["id"] != first["id"]), None))
    assert second["playbook_id"] == pb["id"]
    assert second["built_on"] is None  # fresh, although the first run left work to build on
    done = wait_final(admin, second["id"])
    assert done["state"] == "succeeded"


def test_deleting_a_playbook_a_schedule_uses_is_refused(admin):
    sb = make_sandbox(admin)
    pb = by_name(admin, "Write the docs for a module")
    s = admin.post("/api/schedules", json={"sandbox_id": sb["id"], "playbook_id": pb["id"], "playbook_input": "src",
                                           "cron": "0 9 * * 1", "tz": "UTC"}, headers=CSRF)
    assert s.status_code == 201, s.text
    r = admin.delete(f"/api/playbooks/{pb['id']}", headers=CSRF)
    assert r.status_code == 409 and "Schedules use this playbook" in r.json()["detail"]


def test_restore_endpoint(admin):
    pb = by_name(admin, "Bump dependencies")
    admin.delete(f"/api/playbooks/{pb['id']}", headers=CSRF)
    assert playbooks(admin)["missing_builtins"] == ["Bump dependencies"]
    r = admin.post("/api/playbooks/restore", headers=CSRF).json()
    assert r["added"] == ["Bump dependencies"] and r["missing_builtins"] == []
