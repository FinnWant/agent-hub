"""The board: every sandbox's work in one place, by state."""

from __future__ import annotations

import itertools
import json
import time

import pytest

from app import board as board_mod
from app.db import Database, Run, Sandbox
from tests.conftest import CSRF
from tests.test_runs import make_sandbox, start, wait_final

NOW = 1_800_000_000.0
DAY = 86400
_ids = itertools.count(1)


@pytest.fixture
def db() -> Database:
    db = Database(":memory:")
    for sid, name in (("sba", "alpha"), ("sbb", "beta")):
        db.insert_sandbox(Sandbox(id=sid, name=name, template="python", volume=f"v-{sid}", memory=1, cpus=1,
                                  state="running"))
    return db


def add(db: Database, sandbox_id: str = "sba", **kw) -> Run:
    """A run as it would be recorded; finished an hour ago unless it's active or says otherwise."""
    kw.setdefault("state", "succeeded")
    if kw["state"] not in ("queued", "running"):
        kw.setdefault("finished_at", NOW - 3600)
    kw.setdefault("started_at", NOW - 7200)
    kw.setdefault("created_at", NOW - 7300)
    run = Run(id=kw.pop("id", f"{next(_ids):012x}"), sandbox_id=sandbox_id, runner="claude-code",
              prompt=kw.pop("prompt", "do a thing"), timeout=600, max_turns=10, **kw)
    db.insert_run(run)
    return run


def view(db: Database, **kw) -> dict:
    return board_mod.board(db, now=NOW, **kw)


def ids(b: dict, column: str, kind: str = "run") -> list[str]:
    return [c["id"] for c in b["columns"][column]["items"] if c["kind"] == kind]


def where(b: dict, run_id: str) -> list[str]:
    return [name for name, col in b["columns"].items() for c in col["items"] if c.get("run_id") == run_id]


def test_each_state_lands_in_its_column(db):
    running = add(db, state="running")
    queued = add(db, "sbb", state="queued", started_at=None, created_at=NOW - 5)
    ready = add(db, review="ready", commit_sha="abc")
    pick = add(db, review="pick", group_id="g1")
    failed = add(db, state="failed", error="Boom\nmore detail")
    timed_out = add(db, state="timed_out")
    cancelled = add(db, state="cancelled")
    merged = add(db, review="merged", reviewed_at=NOW - 60, commit_sha="abc")
    discarded = add(db, review="discarded", reviewed_at=NOW - 120, commit_sha="abc")
    sent_back = add(db, review="changes", reviewed_at=NOW - 180, commit_sha="abc")
    nothing = add(db, commit_sha=None)
    b = view(db)
    assert ids(b, "running") == [queued.id, running.id]  # the newest first
    assert set(ids(b, "ready")) == {ready.id, pick.id}
    assert set(ids(b, "failed")) == {failed.id, timed_out.id, cancelled.id}
    assert set(ids(b, "done")) == {merged.id, discarded.id, sent_back.id, nothing.id}
    for r in (running, queued, ready, pick, failed, timed_out, cancelled, merged, discarded, sent_back, nothing):
        assert len(where(b, r.id)) == 1, r
    card = next(c for c in b["columns"]["failed"]["items"] if c["id"] == failed.id)
    assert card["error"] == "Boom"
    assert b["columns"]["done"]["items"][0]["id"] == merged.id  # the latest review first
    assert [s["name"] for s in b["sandboxes"]] == ["alpha", "beta"]


def test_a_builder_never_appears(db):
    lead = add(db, state="running", role="lead", mission_id="m1")
    for state, extra in (("running", {}), ("succeeded", {"review": "ready", "commit_sha": "x"}),
                         ("failed", {}), ("succeeded", {})):
        add(db, state=state, role="builder", lead_run_id=lead.id, **extra)
    b = view(db)
    shown = [c["id"] for col in b["columns"].values() for c in col["items"]]
    assert shown == [lead.id]


def test_failed_then_continued_or_reviewed_leaves_failed(db):
    failed = add(db, state="failed")
    continued = add(db, state="timed_out")
    reviewed = add(db, state="cancelled", review="discarded", reviewed_at=NOW - 10)
    assert set(ids(view(db), "failed")) == {failed.id, continued.id}
    follow_up = add(db, state="running", parent_run_id=continued.id)
    b = view(db)
    assert ids(b, "failed") == [failed.id]
    assert follow_up.id in ids(b, "running")
    assert reviewed.id in ids(b, "done")  # discarded: done, not failed


def test_ready_run_continued_since_gives_way_to_its_continuation(db):
    first = add(db, review="ready", commit_sha="a")
    assert ids(view(db), "ready") == [first.id]
    second = add(db, review="ready", commit_sha="b", parent_run_id=first.id, finished_at=NOW - 60)
    assert ids(view(db), "ready") == [second.id]


def test_the_seven_day_window(db):
    recent_fail = add(db, state="failed", finished_at=NOW - 6 * DAY)
    add(db, state="failed", finished_at=NOW - 8 * DAY)
    recent_merge = add(db, review="merged", finished_at=NOW - 9 * DAY, reviewed_at=NOW - 2 * DAY)
    add(db, review="merged", finished_at=NOW - 9 * DAY, reviewed_at=NOW - 8 * DAY)
    add(db, commit_sha=None, finished_at=NOW - 8 * DAY)
    old_ready = add(db, review="ready", commit_sha="x", finished_at=NOW - 30 * DAY)
    b = view(db)
    assert ids(b, "failed") == [recent_fail.id]
    assert ids(b, "done") == [recent_merge.id]
    assert ids(b, "ready") == [old_ready.id]  # waiting for you doesn't expire
    assert b["window_days"] == 7


def test_archived_runs_are_hidden(db):
    for kw in ({"review": "ready", "commit_sha": "x"}, {"review": "pick", "group_id": "g"}, {"state": "failed"},
               {"review": "merged", "reviewed_at": NOW}, {"commit_sha": None}):
        add(db, archived=True, **kw)
    b = view(db)
    assert all(not col["items"] for col in b["columns"].values())


def test_attempt_groups_show_once(db):
    group = add(db, state="succeeded", review="pick", group_id="aaaaaaaaaaaa", id="aaaaaaaaaaaa", attempt=1,
                source="attempts", role="attempt", commit_sha="1")
    add(db, state="succeeded", group_id=group.id, attempt=2, source="attempts", role="attempt", commit_sha="2")
    add(db, state="failed", group_id=group.id, attempt=3, source="attempts", role="attempt")
    b = view(db)
    assert ids(b, "ready") == [group.id]
    assert ids(b, "failed") == [] and ids(b, "done") == []
    card = b["columns"]["ready"]["items"][0]
    assert card["attempts"] == 3 and card["review"] == "pick" and card["source_kind"] == "attempts"


def test_attempt_group_still_running_is_one_running_card(db):
    first = add(db, state="succeeded", group_id="bbbbbbbbbbbb", attempt=1, role="attempt", commit_sha="1")
    add(db, state="running", group_id="bbbbbbbbbbbb", attempt=2, role="attempt")
    b = view(db)
    assert len(b["columns"]["running"]["items"]) == 1
    assert b["columns"]["running"]["items"][0]["attempts"] == 2
    assert first.id not in [c["id"] for col in b["columns"].values() for c in col["items"]]


def test_card_fields(db):
    run = add(db, review="ready", commit_sha="x", title="Fix the login page", verify="failed", cost_est=1.234,
              cost_usd=0.5, pr_url="https://github.com/o/r/pull/7", pr_state="open", pr_fixes=2,
              source="issue:o/r#12", model="opus", effort="high", account="2")
    card = view(db)["columns"]["ready"]["items"][0]
    assert card["href"] == f"/sandboxes/sba/runs?run={run.id}"
    assert card["title"] == "Fix the login page" and card["sandbox_name"] == "alpha"
    assert card["cost"] == 1.234 and card["cost_estimated"] is True
    assert card["verify"] == "failed" and card["changed"] is True
    assert (card["pr_url"], card["pr_state"], card["pr_fixes"]) == (run.pr_url, "open", 2)
    assert (card["source_kind"], card["source_ref"]) == ("issue", "o/r#12")
    assert (card["model"], card["effort"], card["account"]) == ("opus", "high", "2")
    assert card["at"] == run.finished_at
    untitled = add(db, "sbb", state="failed", prompt="\n## Make it faster\nand more", cost_usd=0.25)
    card = next(c for c in view(db)["columns"]["failed"]["items"] if c["id"] == untitled.id)
    assert card["title"] == "Make it faster" and card["cost"] == 0.25 and card["cost_estimated"] is False


@pytest.mark.parametrize("source,expected", [
    (None, (None, None)), ("queue", ("queue", None)), ("attempts", ("attempts", None)),
    ("schedule:abc123", ("schedule", "abc123")), ("issue:o/r#5", ("issue", "o/r#5")),
    ("pr:0123456789ab", ("pr", "0123456789ab")), ("webhook:x", ("other", "webhook:x")), ("issue:", ("other", "issue:")),
])
def test_sources(source, expected):
    assert board_mod.parse_source(source) == expected


def test_mission_progress_on_a_running_lead(db):
    lead = add(db, state="running", role="lead", mission_id="m1", team=True)
    now = NOW
    for key, state in (("t1", "done"), ("t2", "done"), ("t3", "running"), ("t4", "planned")):
        db.insert_row("tasks", {"id": f"{lead.id}:{key}", "mission_id": "m1", "parent_id": None, "title": key,
                                "brief": "{}", "owner_agent": None, "depends_on": "[]", "state": state,
                                "report": None, "created_at": now, "updated_at": now})
    db.insert_row("tasks", {"id": "own", "mission_id": "m1", "parent_id": None, "title": "the lead's own",
                            "brief": "{}", "owner_agent": None, "depends_on": "[]", "state": "running",
                            "report": None, "created_at": now, "updated_at": now})
    card = view(db)["columns"]["running"]["items"][0]
    assert card["mission"] == {"done": 2, "total": 4}


def request(db: Database, run: Run, state: str = "pending", kind: str = "question", at: float = NOW - 30) -> str:
    rid = f"{next(_ids):012x}"
    db.insert_request({"id": rid, "run_id": run.id, "sandbox_id": run.sandbox_id, "kind": kind, "state": state,
                       "title": "The agent asks", "body": "Which database should I use?" + "x" * 400,
                       "options": json.dumps([]), "answer": None, "created_at": at, "answered_at": None,
                       "deadline": at + 600, "hook_id": None, "data": "{}"})
    return rid


def test_pending_requests(db):
    run = add(db, state="running", title="Migrate the data")
    lead = add(db, "sbb", state="running", role="lead")
    builder = add(db, "sbb", state="running", role="builder", lead_run_id=lead.id)
    asked = request(db, run)
    budget = request(db, builder, kind="budget", at=NOW - 10)
    request(db, run, state="answered")
    request(db, run, state="expired")
    b = view(db)
    assert ids(b, "needs_you", "request") == [budget, asked]
    card = b["columns"]["needs_you"]["items"][1]
    assert card["href"] == f"/sandboxes/sba/runs?run={run.id}"
    assert card["run_title"] == "Migrate the data" and card["request_kind"] == "question"
    assert card["sandbox_name"] == "alpha" and len(card["body"]) <= 281 and card["deadline"] == NOW - 30 + 600
    running = {c["id"]: c for c in b["columns"]["running"]["items"]}
    assert running[run.id]["needs_you"] and running[lead.id]["needs_you"]  # the builder's request is its lead's too
    assert board_mod.counts(db)["needs_you"] == 2


def test_filters(db):
    mine = add(db, state="failed")
    queued_by_me = add(db, state="failed", source="queue")
    scheduled = add(db, state="failed", source="schedule:s1")
    issue = add(db, "sbb", state="failed", source="issue:o/r#3")
    request(db, scheduled)
    assert set(ids(view(db), "failed")) == {mine.id, queued_by_me.id, scheduled.id, issue.id}
    only_mine = view(db, mine=True)
    assert set(ids(only_mine, "failed")) == {mine.id, queued_by_me.id}
    assert ids(only_mine, "needs_you", "request") == []
    assert set(ids(view(db, sandbox_id="sbb"), "failed")) == {issue.id}
    assert len(ids(view(db, sandbox_id="sba"), "needs_you", "request")) == 1


def test_destroyed_sandboxes_are_gone_from_the_board(db):
    add(db, "sbb", state="failed")
    db.update_sandbox(db.get_sandbox("sbb"), state="destroyed")
    b = view(db)
    assert not b["columns"]["failed"]["items"]
    assert [s["id"] for s in b["sandboxes"]] == ["sba"]


def test_columns_are_bounded(db):
    for i in range(board_mod.LIMIT + 5):
        add(db, state="failed", finished_at=NOW - 60 - i)
    col = view(db)["columns"]["failed"]
    assert col["count"] == board_mod.LIMIT and col["more"] is True
    assert [c["at"] for c in col["items"]] == sorted((c["at"] for c in col["items"]), reverse=True)
    assert view(db)["columns"]["done"]["more"] is False


def test_queries_search_indexes_with_many_runs(db):
    """Thousands of runs: every query goes through an index, never through every run."""
    for i in range(3000):
        add(db, "sba" if i % 2 else "sbb", state=("succeeded", "failed", "cancelled")[i % 3],
            finished_at=NOW - i * 600, review="merged" if i % 5 == 0 else "ready" if i % 40 == 1 else None,
            reviewed_at=NOW - i * 600 if i % 5 == 0 else None, commit_sha="x")
    board_mod.ensure_indexes(db)
    db.execute("ANALYZE")  # statistics must not talk SQLite into a worse plan either
    seen: list[tuple[str, list]] = []
    query = db.query

    def spy(sql, args=()):
        seen.append((sql, list(args)))
        return query(sql, args)

    db.query = spy
    started = time.perf_counter()
    view(db)
    view(db, sandbox_id="sba", mine=True)
    assert time.perf_counter() - started < 1.0
    for sql, args in seen:
        if "FROM runs" not in sql and "JOIN runs" not in sql:
            continue
        plan = [r["detail"] for r in query("EXPLAIN QUERY PLAN " + sql, args)]
        # Runs (as r, its continuations c, a builder's lead l) are only ever searched by state,
        # review or id: a scan, or a walk through all of a sandbox's runs, would grow with history.
        on_runs = [p for p in plan if p.split()[0] in ("SCAN", "SEARCH") and p.split()[1] in ("r", "c", "l", "runs")]
        assert on_runs, plan
        assert all(p.startswith("SEARCH") and "runs_sandbox" not in p for p in on_runs), (sql, plan)


def test_queue_items_follow_the_runs(admin, runs):
    one, two = make_sandbox(admin, name="zulu"), make_sandbox(admin, name="alpha")
    for sb, prompts in ((one, ("second thing\nwith detail", "third thing")), (two, ("other sandbox",))):
        assert admin.patch(f"/api/sandboxes/{sb['id']}/queue", json={"paused": True}, headers=CSRF).status_code == 200
        for prompt in prompts:
            r = admin.post(f"/api/sandboxes/{sb['id']}/queue", json={"prompt": prompt}, headers=CSRF)
            assert r.status_code == 201, r.text
    rid = start(admin, one["id"]).json()["id"]
    col = admin.get("/api/board").json()["columns"]["running"]
    assert col["queued"] == 3
    queued = [c for c in col["items"] if c["kind"] == "queued"]
    assert [c["title"] for c in queued] == ["other sandbox", "second thing", "third thing"]  # by sandbox, in order
    assert all(c["paused"] for c in queued)
    assert queued[1]["href"] == f"/sandboxes/{one['id']}/runs" and queued[1]["sandbox_name"] == "zulu"
    assert col["items"][: col["count"]] == [c for c in col["items"] if c["kind"] == "run"]  # runs come first
    only_alpha = admin.get(f"/api/board?sandbox_id={two['id']}").json()["columns"]["running"]
    assert [c["title"] for c in only_alpha["items"]] == ["other sandbox"]
    wait_final(admin, rid)


def test_api_follows_a_real_run_to_review(admin, runs):
    sb = make_sandbox(admin)
    rid = start(admin, sb["id"], model="sonnet").json()["id"]
    done = wait_final(admin, rid)
    assert done["review"] == "ready"
    b = admin.get("/api/board").json()
    assert b["columns"]["running"]["items"] == []
    card = b["columns"]["ready"]["items"][0]
    assert card["id"] == rid and card["model"] == "sonnet" and card["sandbox_name"] == sb["name"]
    assert card["cost"] is not None and card["changed"] is True
    assert admin.get("/api/board/counts").json() == {"ready": 1, "needs_you": 0}
    assert admin.get(f"/api/board?sandbox_id={sb['id']}&mine=true").json()["columns"]["ready"]["count"] == 1
    assert admin.get("/api/board?sandbox_id=../x").status_code == 422


def test_the_board_needs_a_login(client):
    assert client.get("/api/board").status_code == 401
    assert client.get("/api/board/counts").status_code == 401


def test_review_send_backs_are_the_owners_own():
    from app.board import parse_source

    assert parse_source("review:abcdef012345") == ("review", "abcdef012345")
