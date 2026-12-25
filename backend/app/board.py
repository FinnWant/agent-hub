"""The board: every sandbox's work on one screen, by state.

`board(db, ...)` answers GET /api/board:

    {
      "now": <server time>,
      "window_days": 7,                       # how far back Failed and Done reach
      "sandboxes": [{"id", "name"}],          # for the filter, every sandbox not destroyed
      "columns": {                            # in display order
        "running":   {"count", "more", "queued", "items": [run card..., queued card...]},
        "needs_you": {"count", "more", "items": [request card...]},
        "ready":     {"count", "more", "items": [run card...]},
        "failed":    {"count", "more", "items": [run card...]},
        "done":      {"count", "more", "items": [run card...]},
      }
    }

What goes where:
- running: runs queued or running, then each sandbox's queued tasks ("up next").
- needs_you: pending owner requests (they're answered on the Needs-you page or in the run).
- ready: runs whose review is "ready" or "pick" (attempts to choose from), not archived, and not
  continued by a later run since (that one carries the work on).
- failed: runs that failed, timed out or were cancelled in the window, not archived, not reviewed
  and not continued since.
- done: runs merged, discarded or sent back with changes in the window, and runs that succeeded
  in it with nothing waiting for review.

`count` is the number of cards shown (in Running, of runs; its queued cards are counted in
`queued`); `more` says the column was cut at LIMIT and has older items. Each column's items are
newest first, except the queued cards, which follow the runs in each sandbox's queue order.

Cards share `kind`, `id`, `sandbox_id`, `sandbox_name`, `title`, `at` (the time the card is
about: started, finished, reviewed, queued or asked) and `href` (where clicking takes you).

- kind "run": `run_id`, `state`, `review`, `verify`, `cost`, `cost_estimated`, `started_at`,
  `finished_at`, `paused_seconds`, `account`, `model`, `effort`, `role`, `pr_url`, `pr_state`,
  `pr_fixes`, `source`, `source_kind` (null: the owner; queue | schedule | issue | pr | attempts |
  other), `source_ref` (the schedule id, "owner/repo#n" or the run whose pull request it fixes),
  `error` (first line), `changed` (left commits), `needs_you` (an open request waits on it),
  `mission` ({done, total} for a mission lead while it runs), `attempts` (how many runs its
  attempt group has; null when it isn't one).
- kind "queued": `position`, `paused` and `note` (the sandbox's queue), `source`, `source_kind`,
  `source_ref`, `model`, `mode`, `continues`.
- kind "request": `request_kind`, `body`, `run_id`, `run_title`, `deadline`.

A mission's builders and the attempts of a group never get cards of their own: a builder's
work shows on its lead's card, and a group shows once, as its group run (or its first attempt),
in the furthest-along column any of its attempts reached.

Further columns or cards (e.g. upcoming scheduled runs) are added as new keys; clients ignore
keys they don't know.
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Callable
from typing import Any

from .db import Database
from .housekeeping import default_title

LIMIT = 50
WINDOW_DAYS = 7
FAILED_STATES = ("failed", "timed_out", "cancelled")
# Sources that are the owner's own doing, with "review:<run>" (changes the owner asked for);
# anything else (schedules, issues, pull request fixes, and whatever comes later) is an automation.
OWNER_SOURCES = ("queue", "attempts")

INDEXES = """
CREATE INDEX IF NOT EXISTS runs_review ON runs(review, reviewed_at);
CREATE INDEX IF NOT EXISTS runs_state_finished ON runs(state, finished_at);
CREATE INDEX IF NOT EXISTS runs_parent ON runs(parent_run_id);
CREATE INDEX IF NOT EXISTS runs_group ON runs(group_id);
"""

RUN_COLS = ("r.id, r.sandbox_id, r.prompt, r.title, r.state, r.review, r.reviewed_at, r.verify, r.cost_usd, "
            "r.cost_est, r.created_at, r.started_at, r.finished_at, r.paused_seconds, r.account, r.model, "
            "r.effort, r.role, r.mission_id, r.pr_url, r.pr_state, r.pr_fixes, r.source, r.group_id, r.attempt, "
            "r.error, r.commit_sha, s.name AS sandbox_name")



def _base(index: str) -> str:
    """Every run query: runs of a sandbox that still exists, never a builder (it has a lead).
    The index is named so the plan stays an index search through any number of runs, whatever
    statistics SQLite may have gathered; CROSS JOIN keeps runs the outer loop."""
    return (f"SELECT {RUN_COLS} FROM runs r INDEXED BY {index} CROSS JOIN sandboxes s ON s.id = r.sandbox_id "
            "AND s.state != 'destroyed' WHERE r.lead_run_id IS NULL")


# Continued by a later run: that one carries the work on, so this one is no longer the thing to look at.
NOT_FOLLOWED = "NOT EXISTS (SELECT 1 FROM runs c WHERE c.parent_run_id = r.id)"


_indexed: weakref.WeakSet[Database] = weakref.WeakSet()


def ensure_indexes(db: Database) -> None:
    if db not in _indexed:
        db.ensure(INDEXES)
        _indexed.add(db)


def parse_source(source: str | None) -> tuple[str | None, str | None]:
    """(kind, ref) of Run.source: who started it, and what it points at."""
    if not source:
        return None, None
    if source in OWNER_SOURCES:
        return source, None
    prefix, _, ref = source.partition(":")
    if prefix in ("schedule", "issue", "pr", "review") and ref:
        return prefix, ref
    return "other", source


def _filters(sandbox_id: str | None, mine: bool, sandbox_col: str = "r.sandbox_id",
             source_col: str = "r.source") -> tuple[str, list[Any]]:
    sql, args = "", []
    if sandbox_id:
        sql += f" AND {sandbox_col} = ?"
        args.append(sandbox_id)
    if mine:
        sql += (f" AND ({source_col} IS NULL OR {source_col} IN ({', '.join('?' * len(OWNER_SOURCES))})"
                f" OR {source_col} LIKE 'review:%')")
        args.extend(OWNER_SOURCES)
    return sql, args


def _first_line(text: str | None) -> str | None:
    if not text:
        return None
    line = next((x.strip() for x in text.splitlines() if x.strip()), "")
    return line[:197] + "…" if len(line) > 200 else line


def _run_card(row: dict[str, Any], at: float | None) -> dict[str, Any]:
    kind, ref = parse_source(row["source"])
    cost, estimated = (row["cost_est"], True) if row["cost_est"] is not None else (row["cost_usd"], False)
    return {
        "kind": "run", "id": row["id"], "run_id": row["id"], "sandbox_id": row["sandbox_id"],
        "sandbox_name": row["sandbox_name"], "title": row["title"] or default_title(row["prompt"]) or "(no prompt)",
        "at": at or row["created_at"], "href": f"/sandboxes/{row['sandbox_id']}/runs?run={row['id']}",
        "state": row["state"], "review": row["review"], "verify": row["verify"],
        "cost": cost, "cost_estimated": estimated if cost is not None else False,
        "started_at": row["started_at"], "finished_at": row["finished_at"],
        "paused_seconds": row["paused_seconds"] or 0, "account": row["account"], "model": row["model"],
        "effort": row["effort"], "role": row["role"], "pr_url": row["pr_url"], "pr_state": row["pr_state"],
        "pr_fixes": row["pr_fixes"] or 0, "source": row["source"], "source_kind": kind, "source_ref": ref,
        "error": _first_line(row["error"]) if row["state"] in FAILED_STATES else None,
        "changed": bool(row["commit_sha"]), "needs_you": False, "mission": None, "attempts": None,
    }


def _column(items: list[dict[str, Any]], more: bool) -> dict[str, Any]:
    return {"count": len(items), "more": more, "items": items}


def _rows(db: Database, index: str, where: str, args: list[Any], order: str) -> tuple[list[dict[str, Any]], bool]:
    rows = db.query(f"{_base(index)} {where} ORDER BY {order} LIMIT ?", [*args, LIMIT + 1])
    return rows[:LIMIT], len(rows) > LIMIT


def running_rows(db: Database, sandbox_id: str | None = None, mine: bool = False):
    f, a = _filters(sandbox_id, mine)
    return _rows(db, "runs_state", f"AND r.state IN ('queued', 'running'){f}", a, "r.created_at DESC")


def ready_rows(db: Database, sandbox_id: str | None = None, mine: bool = False):
    f, a = _filters(sandbox_id, mine)
    return _rows(db, "runs_review", f"AND r.review IN ('ready', 'pick') AND r.archived = 0 AND {NOT_FOLLOWED}{f}",
                 a, "r.finished_at DESC")


def failed_rows(db: Database, since: float, sandbox_id: str | None = None, mine: bool = False):
    f, a = _filters(sandbox_id, mine)
    states = ", ".join("?" * len(FAILED_STATES))
    return _rows(db, "runs_state_finished", f"AND r.state IN ({states}) AND r.finished_at >= ? AND r.archived = 0 "
                                            f"AND r.review IS NULL AND {NOT_FOLLOWED}{f}",
                 [*FAILED_STATES, since, *a], "r.finished_at DESC")


def done_rows(db: Database, since: float, sandbox_id: str | None = None, mine: bool = False):
    """Reviewed (merged, discarded, or sent back with changes) in the window, and runs that
    succeeded in it with nothing to review. Each half has its own index; the union keeps it one
    statement."""
    f, a = _filters(sandbox_id, mine)
    reviewed = (f"{_base('runs_review')} AND r.review IN ('merged', 'discarded', 'changes') AND r.reviewed_at >= ? "
                f"AND r.archived = 0{f}")
    plain = (f"{_base('runs_state_finished')} AND r.state = 'succeeded' AND r.review IS NULL "
             f"AND r.finished_at >= ? AND r.archived = 0{f}")
    rows = db.query(f"SELECT * FROM ({reviewed} UNION ALL {plain}) ORDER BY COALESCE(reviewed_at, finished_at) DESC "
                    "LIMIT ?", [since, *a, since, *a, LIMIT + 1])
    return rows[:LIMIT], len(rows) > LIMIT


def request_rows(db: Database, sandbox_id: str | None = None, mine: bool = False):
    """Pending owner requests with their run (a builder's: its lead decides whose work it is)."""
    f, a = _filters(sandbox_id, mine, "q.sandbox_id", "COALESCE(l.source, r.source)")
    rows = db.query(
        "SELECT q.id, q.run_id, q.sandbox_id, q.kind, q.title, q.body, q.created_at, q.deadline, "
        "r.title AS run_title, r.prompt AS run_prompt, s.name AS sandbox_name "
        "FROM requests q JOIN sandboxes s ON s.id = q.sandbox_id AND s.state != 'destroyed' "
        "LEFT JOIN runs r ON r.id = q.run_id LEFT JOIN runs l ON l.id = r.lead_run_id "
        f"WHERE q.state = 'pending'{f} ORDER BY q.created_at DESC LIMIT ?", [*a, LIMIT + 1])
    return rows[:LIMIT], len(rows) > LIMIT


def queued_rows(db: Database, sandbox_id: str | None = None, mine: bool = False):
    f, a = _filters(sandbox_id, mine, "t.sandbox_id", "t.source")
    rows = db.query(
        "SELECT t.id, t.sandbox_id, t.prompt, t.position, t.created_at, t.source, t.model, t.mode, t.continue_from, "
        "t.continue_previous, s.name AS sandbox_name, s.queue_paused, s.queue_note "
        "FROM queued_tasks t JOIN sandboxes s ON s.id = t.sandbox_id AND s.state != 'destroyed' "
        f"WHERE 1=1{f} ORDER BY s.name, t.sandbox_id, t.position, t.created_at LIMIT ?", [*a, LIMIT + 1])
    return rows[:LIMIT], len(rows) > LIMIT


def _queued_card(row: dict[str, Any]) -> dict[str, Any]:
    kind, ref = parse_source(row["source"])
    return {"kind": "queued", "id": row["id"], "sandbox_id": row["sandbox_id"], "sandbox_name": row["sandbox_name"],
            "title": default_title(row["prompt"]) or "(no prompt)", "at": row["created_at"],
            "href": f"/sandboxes/{row['sandbox_id']}/runs", "position": row["position"],
            "paused": bool(row["queue_paused"]), "note": row["queue_note"], "source": row["source"],
            "source_kind": kind, "source_ref": ref, "model": row["model"], "mode": row["mode"],
            "continues": row["continue_from"] or ("previous" if row["continue_previous"] else None)}


def _request_card(row: dict[str, Any]) -> dict[str, Any]:
    run_title = row["run_title"] or (default_title(row["run_prompt"]) if row["run_prompt"] else None)
    body = row["body"] or ""
    return {"kind": "request", "id": row["id"], "sandbox_id": row["sandbox_id"], "sandbox_name": row["sandbox_name"],
            "title": row["title"], "at": row["created_at"],
            "href": f"/sandboxes/{row['sandbox_id']}/runs?run={row['run_id']}", "request_kind": row["kind"],
            "body": body[:277] + "…" if len(body) > 280 else body, "run_id": row["run_id"], "run_title": run_title,
            "deadline": row["deadline"]}


def _mission_progress(db: Database, leads: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Done and total tasks of each running mission lead, in one query. A lead's tasks are the
    mission's tasks whose id starts with the lead's run id (the lead's own task doesn't)."""
    missions = {r["mission_id"]: r["id"] for r in leads if r["mission_id"]}
    if not missions:
        return {}
    rows = db.query(f"SELECT id, mission_id, state FROM tasks WHERE mission_id IN ({', '.join('?' * len(missions))})",
                    list(missions))
    out: dict[str, dict[str, int]] = {lead: {"done": 0, "total": 0} for lead in missions.values()}
    for t in rows:
        lead = missions[t["mission_id"]]
        if t["id"].startswith(lead + ":"):
            out[lead]["total"] += 1
            out[lead]["done"] += t["state"] == "done"
    return out


def _group_sizes(db: Database, group_ids: set[str]) -> dict[str, int]:
    if not group_ids:
        return {}
    rows = db.query(f"SELECT group_id, COUNT(*) AS n FROM runs WHERE group_id IN ({', '.join('?' * len(group_ids))}) "
                    "GROUP BY group_id", list(group_ids))
    return {r["group_id"]: r["n"] for r in rows}


def _collapse(columns: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """One card per attempt group, in the furthest-along column any of its runs is in (running,
    then ready, done, failed), shown as the group run if it's there, else its lowest attempt."""
    seen: set[str] = set()
    out: dict[str, list[dict[str, Any]]] = {}
    for name in ("running", "ready", "done", "failed"):
        picked: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for row in columns[name]:
            key = row["group_id"] or row["id"]
            if key in seen:
                continue
            cur = picked.get(key)
            if cur is None:
                picked[key] = row
                order.append(key)
            elif row["id"] == key or (cur["id"] != key and (row["attempt"] or 0) < (cur["attempt"] or 0)):
                picked[key] = row
        seen.update(order)
        out[name] = [picked[k] for k in order]
    return out


def board(db: Database, *, sandbox_id: str | None = None, mine: bool = False,
          now: float | None = None) -> dict[str, Any]:
    ensure_indexes(db)
    now = time.time() if now is None else now
    since = now - WINDOW_DAYS * 86400
    running, running_more = running_rows(db, sandbox_id, mine)
    ready, ready_more = ready_rows(db, sandbox_id, mine)
    failed, failed_more = failed_rows(db, since, sandbox_id, mine)
    done, done_more = done_rows(db, since, sandbox_id, mine)
    requests, requests_more = request_rows(db, sandbox_id, mine)
    queued, _ = queued_rows(db, sandbox_id, mine)

    cols = _collapse({"running": running, "ready": ready, "done": done, "failed": failed})
    sizes = _group_sizes(db, {r["group_id"] for rows in cols.values() for r in rows if r["group_id"]})
    progress = _mission_progress(db, [r for r in cols["running"] if r["role"] == "lead"])
    waiting = _waiting_runs(db, {r["run_id"] for r in requests})

    def cards(rows: list[dict[str, Any]], at: Callable[[dict[str, Any]], float | None]) -> list[dict[str, Any]]:
        out = []
        for row in rows:
            card = _run_card(row, at(row))
            card["attempts"] = sizes.get(row["group_id"]) if row["group_id"] else None
            card["mission"] = progress.get(row["id"])
            card["needs_you"] = row["id"] in waiting
            out.append(card)
        return out

    running_cards = cards(cols["running"], lambda r: r["started_at"])
    queued_cards = [_queued_card(r) for r in queued]
    return {
        "now": now,
        "window_days": WINDOW_DAYS,
        "sandboxes": db.query("SELECT id, name FROM sandboxes WHERE state != 'destroyed' ORDER BY name"),
        "columns": {
            "running": {**_column(running_cards, running_more), "queued": len(queued_cards),
                        "items": running_cards + queued_cards},
            "needs_you": _column([_request_card(r) for r in requests], requests_more),
            "ready": _column(cards(cols["ready"], lambda r: r["finished_at"]), ready_more),
            "failed": _column(cards(cols["failed"], lambda r: r["finished_at"]), failed_more),
            "done": _column(cards(cols["done"], lambda r: r["reviewed_at"] or r["finished_at"]), done_more),
        },
    }


def _waiting_runs(db: Database, run_ids: set[str]) -> set[str]:
    """The runs open requests wait on, and the leads of those that are builders."""
    if not run_ids:
        return set()
    leads = db.query(f"SELECT lead_run_id FROM runs WHERE id IN ({', '.join('?' * len(run_ids))}) "
                     "AND lead_run_id IS NOT NULL", list(run_ids))
    return run_ids | {r["lead_run_id"] for r in leads}


def counts(db: Database) -> dict[str, int]:
    """For the navigation: runs ready for review (attempt groups once) and open requests."""
    ensure_indexes(db)
    ready, _ = ready_rows(db)
    requests = db.query_one("SELECT COUNT(*) AS n FROM requests q JOIN sandboxes s ON s.id = q.sandbox_id "
                            "AND s.state != 'destroyed' WHERE q.state = 'pending'")
    return {"ready": len({r["group_id"] or r["id"] for r in ready}), "needs_you": requests["n"] if requests else 0}
