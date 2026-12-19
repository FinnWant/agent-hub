"""Housekeeping: titles, pins, archive, and Tidy up's plan and what it may never remove."""

from __future__ import annotations

import time

from app.docker_backend import ExecResult
from app.housekeeping import default_title
from tests.conftest import CSRF
from tests.test_runs import make_sandbox, start, wait_final


def ok(output: str = "") -> ExecResult:
    return ExecResult(exit_code=0, output=output, truncated=False, timed_out=False)


def finished_runs(admin, sid, n):
    out = []
    for i in range(n):
        r = start(admin, sid, f"task {i}\nmore detail")
        assert r.status_code == 201, r.text
        out.append(wait_final(admin, r.json()["id"]))
    return out


def scan_reply(head, branches, refs=(), worktrees=(), dirs=()):
    lines = [f"HEAD {head}"] + [f"B {b} {e} {m}" for b, e, m in branches]
    lines += [f"R {r}" for r in refs] + [f"W {w}" for w in worktrees] + [f"D {d}" for d in dirs]
    return ok("\n".join(lines) + "\n")


def test_default_titles():
    assert default_title("\n\n## Fix the login bug\nwith details") == "Fix the login bug"
    assert len(default_title("x" * 300)) == 78


def test_rename_pin_and_archive(admin, runs):
    sb = make_sandbox(admin)
    (run,) = finished_runs(admin, sb["id"], 1)
    r = admin.patch(f"/api/runs/{run['id']}", json={"title": "  Login   fix ", "pinned": True}, headers=CSRF)
    assert r.status_code == 200 and r.json()["title"] == "Login fix" and r.json()["pinned"] is True
    r = admin.patch(f"/api/runs/{run['id']}", json={"archived": True}, headers=CSRF)
    assert r.json()["archived"] is True and r.json()["pinned"] is False  # archiving unpins
    assert admin.get(f"/api/sandboxes/{sb['id']}/runs").json() == []
    assert [x["id"] for x in admin.get(f"/api/sandboxes/{sb['id']}/runs?archived=true").json()] == [run["id"]]
    assert admin.get(f"/api/sandboxes/{sb['id']}").json()["archived_runs"] == 1
    r = admin.patch(f"/api/runs/{run['id']}", json={"title": ""}, headers=CSRF)
    assert r.json()["title"] is None  # back to the prompt's first line
    assert any(a["action"] == "run.update" for a in runs.db.list_audit())


def test_an_active_run_cant_be_archived(admin, runs, monkeypatch):
    sb = make_sandbox(admin)
    (run,) = finished_runs(admin, sb["id"], 1)
    runs.db.update_run(runs.db.get_run(run["id"]), state="running")
    r = admin.patch(f"/api/runs/{run['id']}", json={"archived": True}, headers=CSRF)
    assert r.status_code == 409


def test_archived_work_is_not_built_on(admin, runs):
    sb = make_sandbox(admin)
    (run,) = finished_runs(admin, sb["id"], 1)
    runs.db.update_run(runs.db.get_run(run["id"]), commit_sha="abc", state="succeeded")
    assert runs.latest_work(sb["id"]).id == run["id"]
    admin.patch(f"/api/runs/{run['id']}", json={"archived": True}, headers=CSRF)
    assert runs.latest_work(sb["id"]) is None


def test_tidy_plan_protects_what_matters(admin, runs, backend):
    sb = make_sandbox(admin)
    a, b, c, d, newest = finished_runs(admin, sb["id"], 5)
    db = runs.db
    db.update_run(db.get_run(c["id"]), pinned=1)
    db.update_run(db.get_run(d["id"]), archived=1)
    br = {x["id"]: x["branch"] for x in (a, b, c, d, newest)}
    backend.exec_replies = [("merge-base --is-ancestor", scan_reply(
        head=br[b["id"]],                                  # b is checked out in /workspace
        branches=[(br[a["id"]], 1, 1), (br[b["id"]], 1, 1), (br[c["id"]], 1, 1),
                  (br[d["id"]], 1, 0), (br[newest["id"]], 1, 1)],
        worktrees=["0" * 12], dirs=[a["id"], newest["id"]]))]
    plan = admin.get(f"/api/sandboxes/{sb['id']}/tidy").json()
    merged = [i["run"] for i in plan["groups"]["merged"]]
    assert merged == [a["id"]]                     # not b (checked out), c (pinned) or the newest run
    assert [i["run"] for i in plan["groups"]["archived"]] == [d["id"]]
    leftovers = {(i["kind"], i["run"]) for i in plan["groups"]["leftovers"]}
    assert leftovers == {("worktree", "0" * 12), ("dir", a["id"])}  # the newest run's directory stays


def test_tidy_apply_deletes_and_marks_runs(admin, runs, backend):
    sb = make_sandbox(admin)
    a, newest = finished_runs(admin, sb["id"], 2)
    runs.db.add_checkpoint(a["id"], 1, "f" * 40, 1, ["x.py"])
    backend.exec_replies = [
        ("merge-base --is-ancestor", scan_reply("main", [(a["branch"], 1, 1), (newest["branch"], 1, 1)])),
        ("branch -q -D", ok(f"deleted {a['branch']}\nDONE\n")),
    ]
    r = admin.post(f"/api/sandboxes/{sb['id']}/tidy", json={"groups": ["merged", "leftovers"]}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["done"]["merged"] == 1
    script, env = next((cmd, env) for cmd, env in backend.exec_calls if "branch -q -D" in str(cmd))
    assert env["AH_DEL_BRANCHES"] == a["branch"] and env["AH_DEL_REFS"] == a["id"]
    assert "core.hooksPath=/dev/null" in str(script)
    run = admin.get(f"/api/runs/{a['id']}").json()
    assert run["tidied_at"] and runs.db.checkpoints(a["id"]) == []
    # a tidied run can't be continued, built on or diffed
    r = start(admin, sb["id"], "more", continue_from=a["id"])
    assert r.status_code == 409 and "Tidy up" in r.json()["detail"]
    r = start(admin, sb["id"], "more", build_on=a["id"])
    assert r.status_code == 409


def test_nothing_is_tidied_while_a_run_is_going(admin, runs, backend):
    sb = make_sandbox(admin)
    a, b = finished_runs(admin, sb["id"], 2)
    runs.db.update_run(runs.db.get_run(b["id"]), state="running")
    plan = admin.get(f"/api/sandboxes/{sb['id']}/tidy").json()
    assert "is going" in plan["note"] and not plan["groups"]["merged"]
    calls = len(backend.exec_calls)
    admin.post(f"/api/sandboxes/{sb['id']}/tidy", json={"groups": ["merged"]}, headers=CSRF)
    assert not any("branch -q -D" in str(c) for c, _ in backend.exec_calls[calls:])


def test_tidy_archives_old_runs(admin, runs, settings):
    sb = make_sandbox(admin)
    old, newest = finished_runs(admin, sb["id"], 2)
    long_ago = time.time() - 90 * 86400
    runs.db.update_run(runs.db.get_run(old["id"]), finished_at=long_ago, created_at=long_ago)
    plan = admin.get(f"/api/sandboxes/{sb['id']}/tidy").json()
    assert [i["run"] for i in plan["groups"]["old"]] == [old["id"]]
    r = admin.post(f"/api/sandboxes/{sb['id']}/tidy", json={"groups": ["old"]}, headers=CSRF)
    assert r.json()["done"]["old"] == 1
    assert admin.get(f"/api/runs/{old['id']}").json()["archived"] is True


def test_tidy_rejects_unknown_groups(admin):
    sb = make_sandbox(admin)
    assert admin.post(f"/api/sandboxes/{sb['id']}/tidy", json={"groups": ["everything"]},
                      headers=CSRF).status_code == 422


def test_quiet_pass_expires_uploads_of_vanished_queue_tasks(admin, runs):
    up = admin.post("/api/uploads?name=a.txt", content=b"hello\n", headers=CSRF).json()
    runs.uploads.reserve([up["id"]], task_id="gone0000task")
    out = runs.housekeeping.quiet_pass()
    assert out["uploads"] == 1 and runs.uploads.get(up["id"]) is None


# ---- search ---------------------------------------------------------------------------------

def test_search_finds_runs_by_any_field(admin, runs):
    from app.search import snippet, terms

    sb = make_sandbox(admin, name="shop-site")
    a, b = finished_runs(admin, sb["id"], 2)
    db = runs.db
    db.update_run(db.get_run(a["id"]), prompt="Add a checkout page with Stripe", title=None)
    db.update_run(db.get_run(b["id"]), prompt="Fix the login form", title="Login fix",
                  report='{"done": ["Validated the email field"], "risks": ["50% of users"]}')

    res = admin.get("/api/search", params={"q": "stripe"}).json()["results"]
    assert [r["id"] for r in res] == [a["id"]] and res[0]["title"] == "Add a checkout page with Stripe"
    m = res[0]["match"]
    # the prompt's first line is its title, so the match is reported there (and not repeated as a snippet)
    assert m["field"] == "title" and m["text"][m["marks"][0][0]:m["marks"][0][1]] == "Stripe"

    res = admin.get("/api/search", params={"q": "email validated"}).json()["results"]
    assert [r["id"] for r in res] == [b["id"]] and res[0]["match"]["field"] == "report"
    assert admin.get("/api/search", params={"q": "shop-site"}).json()["results"][0]["sandbox_name"] == "shop-site"
    assert admin.get("/api/search", params={"q": "login stripe"}).json()["results"] == []   # every word
    assert admin.get("/api/search", params={"q": "50%"}).json()["results"][0]["id"] == b["id"]
    assert [r["id"] for r in admin.get("/api/search", params={"q": "%"}).json()["results"]] == [b["id"]]  # literal
    assert admin.get("/api/search", params={"q": b["id"][:6]}).json()["results"][0]["id"] == b["id"]

    db.update_run(db.get_run(b["id"]), archived=1)
    res = admin.get("/api/search", params={"q": "login"}).json()["results"]
    assert res[0]["archived"] is True  # archived runs are still found, and say so

    assert terms('fix "login form" now') == ["fix", "login form", "now"]
    text, marks = snippet("x " * 200 + "needle here", ["needle"])
    assert text.startswith("…") and text[marks[0][0]:marks[0][1]] == "needle"


def test_search_needs_login(client):
    assert client.get("/api/search", params={"q": "x"}).status_code == 401
