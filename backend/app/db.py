"""SQLite storage: sandboxes, agent runs (with their event logs), missions and the audit log."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS sandboxes (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    template      TEXT NOT NULL,
    repo_url      TEXT,
    base_branch   TEXT,
    state         TEXT NOT NULL,
    error         TEXT,
    container_id  TEXT,
    volume        TEXT NOT NULL,
    memory        INTEGER NOT NULL,
    cpus          REAL NOT NULL,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sandboxes_state ON sandboxes(state);

CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    ip      TEXT NOT NULL,
    action  TEXT NOT NULL,
    target  TEXT,
    ok      INTEGER NOT NULL,
    detail  TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);

CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    sandbox_id    TEXT NOT NULL,
    runner        TEXT NOT NULL,
    prompt        TEXT NOT NULL,
    state         TEXT NOT NULL,
    branch        TEXT,
    base_branch   TEXT,
    commit_sha    TEXT,
    pushed        INTEGER NOT NULL DEFAULT 0,
    exit_code     INTEGER,
    error         TEXT,
    timeout       INTEGER NOT NULL,
    max_turns     INTEGER NOT NULL,
    cost_usd      REAL,
    num_turns     INTEGER,
    created_at    REAL NOT NULL,
    started_at    REAL,
    finished_at   REAL
);
CREATE INDEX IF NOT EXISTS runs_sandbox ON runs(sandbox_id, created_at);
CREATE INDEX IF NOT EXISTS runs_state ON runs(state);

CREATE TABLE IF NOT EXISTS revoked_sessions (
    sig         TEXT PRIMARY KEY,
    expires     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint    TEXT PRIMARY KEY,
    p256dh      TEXT NOT NULL,
    auth        TEXT NOT NULL,
    label       TEXT,
    created_at  REAL NOT NULL,
    last_ok_at  REAL,
    failures    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS requests (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    sandbox_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- approval | question | budget
    state       TEXT NOT NULL,          -- pending | answered | expired | closed
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    options     TEXT NOT NULL,          -- JSON list
    answer      TEXT,                   -- JSON {"choice", "text", "amount"}
    created_at  REAL NOT NULL,
    answered_at REAL,
    deadline    REAL,
    hook_id     TEXT,
    data        TEXT NOT NULL           -- JSON
);
CREATE INDEX IF NOT EXISTS requests_state ON requests(state, created_at);
CREATE INDEX IF NOT EXISTS requests_run ON requests(run_id);

CREATE TABLE IF NOT EXISTS checkpoints (
    run_id  TEXT NOT NULL,
    n       INTEGER NOT NULL,
    sha     TEXT NOT NULL,
    ts      REAL NOT NULL,
    seq     INTEGER NOT NULL,       -- the run's last log event when it was taken
    files   TEXT NOT NULL,          -- JSON: files changed since the previous checkpoint
    PRIMARY KEY (run_id, n)
);

CREATE TABLE IF NOT EXISTS queued_tasks (
    id          TEXT PRIMARY KEY,
    sandbox_id  TEXT NOT NULL,
    prompt      TEXT NOT NULL,
    runner      TEXT NOT NULL,
    timeout     INTEGER,                -- seconds; NULL: the default
    max_turns   INTEGER,
    continue_previous INTEGER NOT NULL DEFAULT 0,  -- continue the run before it, not a fresh one
    position    REAL NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS queued_tasks_sandbox ON queued_tasks(sandbox_id, position);

-- A mission is one goal from the owner, worked on by one or more agents; an agent's work and
-- log are its run's.
CREATE TABLE IF NOT EXISTS missions (
    id           TEXT PRIMARY KEY,
    sandbox_id   TEXT NOT NULL,
    goal         TEXT NOT NULL,
    mode         TEXT NOT NULL,          -- single | team (a lead with helpers) | mission (a lead with builders)
    state        TEXT NOT NULL,          -- running | succeeded | failed | cancelled | timed_out
    account      TEXT NOT NULL,          -- the Claude account (lane) all its agents use
    created_at   REAL NOT NULL,
    finished_at  REAL
);
CREATE INDEX IF NOT EXISTS missions_sandbox ON missions(sandbox_id, created_at);

CREATE TABLE IF NOT EXISTS agents (
    id           TEXT PRIMARY KEY,
    mission_id   TEXT NOT NULL,
    parent_id    TEXT,                   -- the agent that delegated to it; NULL: reports to the owner
    role         TEXT NOT NULL,          -- solo | lead | builder | scout | reviewer
    run_id       TEXT,                   -- its process, log and branch
    model        TEXT,
    state        TEXT NOT NULL,
    created_at   REAL NOT NULL,
    finished_at  REAL
);
CREATE INDEX IF NOT EXISTS agents_mission ON agents(mission_id);
CREATE INDEX IF NOT EXISTS agents_run ON agents(run_id);

CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    mission_id   TEXT NOT NULL,
    parent_id    TEXT,                   -- the task it was split from
    title        TEXT NOT NULL,
    brief        TEXT NOT NULL,          -- JSON: the delegate brief (objective, owns, done_when, ...)
    owner_agent  TEXT,                   -- the one agent allowed to write its files
    depends_on   TEXT NOT NULL,          -- JSON list of task ids
    state        TEXT NOT NULL,          -- pending | running | done | failed | cancelled
    report       TEXT,                   -- JSON: the agent's report, checked by Kiln
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_mission ON tasks(mission_id);

-- A mission's messages (orchestrator.py): builders' questions to the lead (Q-n), the lead's
-- answers and decisions (D-n, in force for every builder), notes, and Kiln's own events.
CREATE TABLE IF NOT EXISTS mission_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_run_id  TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- question | answer | decision | note | message | event
    n            INTEGER,                -- Q-n / D-n
    task         TEXT,                   -- the task it's about (a question's asker)
    author       TEXT NOT NULL,          -- lead | a task id | kiln | owner
    text         TEXT NOT NULL,
    ref          INTEGER,                -- an answer's question number
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS mission_log_lead ON mission_log(lead_run_id, id);

-- Problems a quality gate or hook caught (quality.py), counted by kind; the same (kind, key) in
-- two runs of a sandbox is a recurring problem.
CREATE TABLE IF NOT EXISTS findings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sandbox_id  TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- check_failed | fast_check | protected_edit | ...
    key         TEXT NOT NULL,          -- what it was about: a lint code, a test, a path
    detail      TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_sandbox ON findings(sandbox_id, kind, key);
CREATE INDEX IF NOT EXISTS findings_run ON findings(run_id);

-- Files attached to a prompt (uploads.py). run_id / task_id: what it was sent with (NULL: not
-- yet sent; such uploads expire).
CREATE TABLE IF NOT EXISTS uploads (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- image | text
    mime        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    orig_size   INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    created_at  REAL NOT NULL,
    run_id      TEXT,
    task_id     TEXT,
    position    INTEGER NOT NULL DEFAULT 0  -- order within its request, as the owner attached them
);
CREATE INDEX IF NOT EXISTS uploads_run ON uploads(run_id);
CREATE INDEX IF NOT EXISTS uploads_task ON uploads(task_id);

CREATE TABLE IF NOT EXISTS run_events (
    run_id  TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    ts      REAL NOT NULL,
    data    TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
"""

# Columns added after a table first shipped: (table, column, definition).
MIGRATIONS = [
    ("sandboxes", "allow_push", "INTEGER NOT NULL DEFAULT 0"),
    ("sandboxes", "preview_port", "INTEGER"),
    ("sandboxes", "workspace_bytes", "INTEGER"),
    ("runs", "session_id", "TEXT"),
    ("runs", "runner_state", "TEXT"),   # JSON: where to re-attach after a Kiln restart
    ("sandboxes", "verify_cmd", "TEXT"),
    ("runs", "verify_cmd", "TEXT"),
    ("runs", "verify", "TEXT"),         # passed | failed | None (no checks, or not run)
    ("runs", "verify_attempts", "INTEGER NOT NULL DEFAULT 0"),  # times sent back to fix checks
    ("runs", "parent_run_id", "TEXT"),
    ("sandboxes", "budget_usd", "REAL"),        # per run, estimated at API prices
    ("sandboxes", "approval_rules", "TEXT"),
    ("runs", "budget_usd", "REAL"),
    ("runs", "approval_rules", "TEXT"),
    ("runs", "usage", "TEXT"),
    ("runs", "cost_est", "REAL"),
    ("runs", "paused_seconds", "REAL NOT NULL DEFAULT 0"),  # waiting on the owner; not counted
    ("runs", "report", "TEXT"),
    ("runs", "rewound_to", "INTEGER"),
    ("runs", "pr_url", "TEXT"),
    ("sandboxes", "queue_paused", "INTEGER NOT NULL DEFAULT 0"),
    ("sandboxes", "queue_note", "TEXT"),
    ("runs", "built_on", "TEXT"),
    ("runs", "start_mode", "TEXT"),             # base | continue | on | merged | gone
    ("runs", "start_sha", "TEXT"),
    ("runs", "prev_head", "TEXT"),
    ("sandboxes", "account", "TEXT"),           # NULL: account "1"
    ("runs", "account", "TEXT"),
    ("runs", "mission_id", "TEXT"),
    ("runs", "agent_id", "TEXT"),
    ("sandboxes", "quality", "TEXT"),
    ("runs", "quality", "TEXT"),
    ("sandboxes", "team", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "team", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "roles_version", "TEXT"),
    ("runs", "role", "TEXT"),                    # lead | builder; NULL: a single agent
    ("runs", "lead_run_id", "TEXT"),
    ("runs", "task_id", "TEXT"),
    ("runs", "workdir", "TEXT"),                 # NULL: /workspace
    ("runs", "owns", "TEXT"),                    # JSON list of path patterns
    ("runs", "title", "TEXT"),                   # NULL: from the prompt
    ("runs", "pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "archived", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "tidied_at", "REAL"),
    ("uploads", "position", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "review", "TEXT"),                  # see REVIEW_STATES
    ("runs", "reviewed_at", "REAL"),
    ("runs", "model", "TEXT"),                   # NULL: the configured default
    ("runs", "effort", "TEXT"),
    ("runs", "source", "TEXT"),                  # see Run.source
    ("runs", "group_id", "TEXT"),                # attempts of one prompt: the group's run id
    ("runs", "attempt", "INTEGER"),
    ("runs", "push_to", "TEXT"),                 # push to this agent/ branch instead of its own
    ("runs", "pr_state", "TEXT"),                # open | merged | closed, as last seen on GitHub
    ("runs", "pr_checked_at", "REAL"),
    ("runs", "pr_fixes", "INTEGER NOT NULL DEFAULT 0"),
    ("sandboxes", "repo_config", "TEXT"),        # kiln.toml from the base branch, as JSON
    ("sandboxes", "setup_hash", "TEXT"),
    ("sandboxes", "follow_prs", "INTEGER NOT NULL DEFAULT 1"),
    ("sandboxes", "take_issues", "INTEGER NOT NULL DEFAULT 0"),
    ("queued_tasks", "model", "TEXT"),
    ("queued_tasks", "effort", "TEXT"),
    ("queued_tasks", "mode", "TEXT"),            # NULL: single; or mission
    ("queued_tasks", "source", "TEXT"),
    ("queued_tasks", "continue_from", "TEXT"),   # continue this run (continue_previous: the latest)
    ("queued_tasks", "push_to", "TEXT"),
    ("queued_tasks", "attempts", "INTEGER"),
    ("runs", "playbook_id", "TEXT"),             # the playbook its prompt came from
    ("queued_tasks", "playbook_id", "TEXT"),
    ("queued_tasks", "fresh", "INTEGER NOT NULL DEFAULT 0"),  # from the base branch, not the latest work
]

# A finished run's work, from the owner's side. ready: waiting for a look; changes: sent back with
# comments (a continuing run takes it from there); merged; discarded; pick: attempts to choose from.
REVIEW_STATES = ("ready", "changes", "merged", "discarded", "pick")

RUN_STATES = ("queued", "running", "succeeded", "failed", "cancelled", "timed_out")
ACTIVE_RUN_STATES = ("queued", "running")


@dataclass
class Sandbox:
    id: str
    name: str
    template: str
    volume: str
    memory: int
    cpus: float
    state: str = "creating"
    repo_url: str | None = None
    base_branch: str | None = None
    error: str | None = None
    container_id: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    allow_push: bool = False
    preview_port: int | None = None      # host port on the Tailscale IP
    workspace_bytes: int | None = None
    verify_cmd: str | None = None
    budget_usd: float | None = None      # per run, estimated at API prices
    approval_rules: str | None = None
    queue_paused: bool = False
    queue_note: str | None = None
    account: str | None = None           # None: account "1"
    quality: str | None = None
    team: bool = False
    repo_config: str | None = None
    setup_hash: str | None = None
    follow_prs: bool = True
    take_issues: bool = False

    def __post_init__(self) -> None:
        self.allow_push = bool(self.allow_push)
        self.team = bool(self.team)
        self.queue_paused = bool(self.queue_paused)
        self.follow_prs = bool(self.follow_prs)
        self.take_issues = bool(self.take_issues)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Run:
    id: str
    sandbox_id: str
    runner: str
    prompt: str
    timeout: int
    max_turns: int
    state: str = "queued"
    branch: str | None = None
    base_branch: str | None = None
    commit_sha: str | None = None
    pushed: bool = False
    exit_code: int | None = None
    error: str | None = None
    cost_usd: float | None = None
    num_turns: int | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    session_id: str | None = None
    runner_state: str | None = None      # internal; never sent to the browser
    verify_cmd: str | None = None
    verify: str | None = None
    verify_attempts: int = 0
    parent_run_id: str | None = None
    budget_usd: float | None = None
    approval_rules: str | None = None
    usage: str | None = None
    cost_est: float | None = None
    paused_seconds: float = 0.0
    report: str | None = None
    rewound_to: int | None = None
    pr_url: str | None = None
    built_on: str | None = None
    start_mode: str | None = None
    start_sha: str | None = None
    prev_head: str | None = None
    account: str | None = None
    mission_id: str | None = None
    agent_id: str | None = None
    quality: str | None = None
    team: bool = False
    roles_version: str | None = None
    role: str | None = None
    lead_run_id: str | None = None
    task_id: str | None = None
    workdir: str | None = None
    owns: str | None = None
    title: str | None = None
    pinned: bool = False
    archived: bool = False
    tidied_at: float | None = None
    review: str | None = None
    reviewed_at: float | None = None
    model: str | None = None
    effort: str | None = None
    # Who started it: NULL (the owner, in the UI or API), "queue", "schedule:<id>",
    # "issue:<owner>/<repo>#<n>", "pr:<run id>" (fixing that run's pull request), "attempts".
    source: str | None = None
    group_id: str | None = None
    attempt: int | None = None
    push_to: str | None = None
    pr_state: str | None = None
    pr_checked_at: float | None = None
    pr_fixes: int = 0
    playbook_id: str | None = None

    def __post_init__(self) -> None:
        self.pushed = bool(self.pushed)
        self.team = bool(self.team)
        self.pinned = bool(self.pinned)
        self.archived = bool(self.archived)

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_RUN_STATES

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Database:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            for table, column, definition in MIGRATIONS:
                cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def ensure(self, schema: str, migrations: list[tuple[str, str, str]] | None = None) -> None:
        """A feature's own tables: `schema` (CREATE ... IF NOT EXISTS) and added columns."""
        with self._lock:
            self._conn.executescript(schema)
            for table, column, definition in migrations or []:
                cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def query(self, sql: str, args: tuple | list = ()) -> list[dict[str, Any]]:
        """Rows of a statement built from fixed parts, with the values passed as args."""
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    def query_one(self, sql: str, args: tuple | list = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, tuple(args)).fetchone()
        return dict(row) if row else None

    def execute(self, sql: str, args: tuple | list = ()) -> int:
        """Returns the number of rows changed."""
        with self._lock:
            return self._conn.execute(sql, tuple(args)).rowcount

    def insert_sandbox(self, sb: Sandbox) -> None:
        d = sb.to_dict()
        cols = ", ".join(d)
        with self._lock:
            self._conn.execute(f"INSERT INTO sandboxes ({cols}) VALUES ({', '.join('?' * len(d))})",
                               tuple(d.values()))

    def update_sandbox(self, sb: Sandbox, **changes: Any) -> Sandbox:
        changes["updated_at"] = time.time()
        for k, v in changes.items():
            setattr(sb, k, v)
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._lock:
            self._conn.execute(f"UPDATE sandboxes SET {sets} WHERE id = ?", (*changes.values(), sb.id))
        return sb

    def get_sandbox(self, sandbox_id: str) -> Sandbox | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sandboxes WHERE id = ?", (sandbox_id,)).fetchone()
        return Sandbox(**dict(row)) if row else None

    def list_sandboxes(self, include_destroyed: bool = False) -> list[Sandbox]:
        q = "SELECT * FROM sandboxes"
        if not include_destroyed:
            q += " WHERE state != 'destroyed'"
        with self._lock:
            rows = self._conn.execute(q + " ORDER BY created_at DESC").fetchall()
        return [Sandbox(**dict(r)) for r in rows]

    def insert_run(self, run: Run) -> None:
        d = run.to_dict()
        with self._lock:
            self._conn.execute(f"INSERT INTO runs ({', '.join(d)}) VALUES ({', '.join('?' * len(d))})",
                               tuple(d.values()))

    def update_run(self, run: Run, **changes: Any) -> Run:
        for k, v in changes.items():
            setattr(run, k, v)
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._lock:
            self._conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", (*changes.values(), run.id))
        return run

    def get_run(self, run_id: str) -> Run | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return Run(**dict(row)) if row else None

    def list_runs(self, sandbox_id: str | None = None, states: tuple[str, ...] | None = None,
                  limit: int = 50, builders: bool = False, archived: bool | None = None) -> list[Run]:
        """Runs, newest first. A mission's builders only with `builders`: they
        belong to their lead's run, and "the sandbox's run" is never one of them."""
        q, args = "SELECT * FROM runs WHERE 1=1", []
        if not builders:
            q += " AND lead_run_id IS NULL"
        if sandbox_id:
            q += " AND sandbox_id = ?"
            args.append(sandbox_id)
        if states:
            q += f" AND state IN ({', '.join('?' * len(states))})"
            args.extend(states)
        if archived is not None:
            q += " AND archived = ?"
            args.append(int(archived))
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [Run(**dict(r)) for r in rows]

    def add_run_event(self, run_id: str, seq: int, ts: float, data: dict[str, Any] | None,
                      runner_state: dict[str, Any] | None = None) -> None:
        """Store an event (None: none to store) and, if given, the runner state reached with it,
        in one transaction, so a restart re-attaches exactly after the stored events."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                if data is not None:
                    self._conn.execute("INSERT INTO run_events (run_id, seq, ts, data) VALUES (?, ?, ?, ?)",
                                       (run_id, seq, ts, json.dumps(data)))
                if runner_state is not None:
                    self._conn.execute("UPDATE runs SET runner_state = ? WHERE id = ?",
                                       (json.dumps(runner_state), run_id))
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def builder_runs(self, lead_run_id: str) -> list[Run]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM runs WHERE lead_run_id = ? ORDER BY created_at",
                                      (lead_run_id,)).fetchall()
        return [Run(**dict(r)) for r in rows]

    def runs_started_since(self, ts: float) -> list[Run]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM runs WHERE started_at >= ? ORDER BY started_at",
                                      (ts,)).fetchall()
        return [Run(**dict(r)) for r in rows]

    def insert_row(self, table: str, row: dict[str, Any]) -> None:
        assert table in ("missions", "agents", "tasks", "uploads")
        with self._lock:
            self._conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                               tuple(row.values()))

    def update_row(self, table: str, row_id: str, **changes: Any) -> None:
        assert table in ("missions", "agents", "tasks", "uploads")
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._lock:
            self._conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*changes.values(), row_id))

    def get_row(self, table: str, row_id: str) -> dict[str, Any] | None:
        assert table in ("missions", "agents", "tasks", "uploads")
        with self._lock:
            row = self._conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def rows(self, table: str, order: str = "created_at", limit: int = 1000, **where: Any) -> list[dict[str, Any]]:
        assert table in ("missions", "agents", "tasks") and order in ("created_at", "created_at DESC")
        q, args = f"SELECT * FROM {table} WHERE 1=1", []
        for k, v in where.items():
            assert k.isidentifier()
            q += f" AND {k} = ?"
            args.append(v)
        with self._lock:
            return [dict(r) for r in self._conn.execute(f"{q} ORDER BY {order} LIMIT ?", (*args, limit))]

    def delete_row(self, table: str, row_id: str) -> None:
        assert table in ("tasks", "uploads")
        with self._lock:
            self._conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))

    def add_mission_log(self, lead_run_id: str, kind: str, author: str, text: str, task: str | None = None,
                        numbered: bool = False, ref: int | None = None) -> dict[str, Any]:
        with self._lock:
            n = None
            if numbered:
                row = self._conn.execute("SELECT MAX(n) FROM mission_log WHERE lead_run_id = ? AND kind = ?",
                                         (lead_run_id, kind)).fetchone()
                n = (row[0] or 0) + 1
            now = time.time()
            cur = self._conn.execute(
                "INSERT INTO mission_log (lead_run_id, kind, n, task, author, text, ref, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (lead_run_id, kind, n, task, author, text, ref, now))
        return {"id": cur.lastrowid, "lead_run_id": lead_run_id, "kind": kind, "n": n, "task": task,
                "author": author, "text": text, "ref": ref, "created_at": now}

    def mission_log(self, lead_run_id: str, kind: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM mission_log WHERE lead_run_id = ?", [lead_run_id]
        if kind:
            q += " AND kind = ?"
            args.append(kind)
        with self._lock:
            rows = self._conn.execute(f"{q} ORDER BY id LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def insert_request(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(f"INSERT INTO requests ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                               tuple(row.values()))

    def update_request(self, req_id: str, **changes: Any) -> None:
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._lock:
            self._conn.execute(f"UPDATE requests SET {sets} WHERE id = ?", (*changes.values(), req_id))

    def get_request(self, req_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM requests WHERE id = ?", (req_id,)).fetchone()
        return dict(row) if row else None

    def list_requests(self, state: str | None = None, run_id: str | None = None,
                      limit: int = 100) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM requests WHERE 1=1", []
        if state:
            q += " AND state = ?"
            args.append(state)
        if run_id:
            q += " AND run_id = ?"
            args.append(run_id)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self._conn.execute(q, args).fetchall()]

    def add_checkpoint(self, run_id: str, n: int, sha: str, seq: int, files: list[str]) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO checkpoints (run_id, n, sha, ts, seq, files) VALUES (?, ?, ?, ?, ?, ?)",
                               (run_id, n, sha, time.time(), seq, json.dumps(files)))

    def delete_checkpoints(self, run_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM checkpoints WHERE run_id = ?", (run_id,))

    def count_runs(self, sandbox_id: str, archived: bool) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM runs WHERE sandbox_id = ? AND lead_run_id IS NULL "
                                      "AND archived = ?", (sandbox_id, int(archived))).fetchone()[0]

    def checkpoints(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM checkpoints WHERE run_id = ? ORDER BY n", (run_id,)).fetchall()
        return [{**dict(r), "files": json.loads(r["files"])} for r in rows]

    def last_run_seq(self, run_id: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT MAX(seq) FROM run_events WHERE run_id = ?", (run_id,)).fetchone()
        return -1 if row[0] is None else int(row[0])

    def run_events(self, run_id: str, after_seq: int = -1, limit: int = 100_000) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, data FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                (run_id, after_seq, limit)).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], **json.loads(r["data"])} for r in rows]

    def add_finding(self, sandbox_id: str, run_id: str, kind: str, key: str, detail: str) -> None:
        with self._lock:
            self._conn.execute("INSERT INTO findings (sandbox_id, run_id, kind, key, detail, created_at) "
                               "VALUES (?, ?, ?, ?, ?, ?)", (sandbox_id, run_id, kind, key, detail, time.time()))

    def finding_runs(self, sandbox_id: str, kind: str, key: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT run_id FROM findings WHERE sandbox_id = ? AND kind = ? AND key = ?",
                                      (sandbox_id, kind, key)).fetchall()
        return {r[0] for r in rows}

    def finding_groups(self, sandbox_id: str) -> list[dict[str, Any]]:
        """(kind, key) with how many runs and times it came up, the latest detail first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, key, COUNT(DISTINCT run_id) AS runs, COUNT(*) AS times, MAX(created_at) AS last, "
                "(SELECT detail FROM findings f2 WHERE f2.sandbox_id = f.sandbox_id AND f2.kind = f.kind "
                " AND f2.key = f.key ORDER BY id DESC LIMIT 1) AS detail "
                "FROM findings f WHERE sandbox_id = ? GROUP BY kind, key ORDER BY runs DESC, last DESC",
                (sandbox_id,)).fetchall()
        return [dict(r) for r in rows]

    def findings(self, sandbox_id: str | None = None, run_id: str | None = None,
                 limit: int = 100) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM findings WHERE 1=1", []
        if sandbox_id:
            q += " AND sandbox_id = ?"
            args.append(sandbox_id)
        if run_id:
            q += " AND run_id = ?"
            args.append(run_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self._conn.execute(q, args).fetchall()]

    def finding_counts(self, sandbox_id: str | None = None, since: float = 0) -> dict[str, int]:
        q, args = "SELECT kind, COUNT(*) FROM findings WHERE created_at >= ?", [since]
        if sandbox_id:
            q += " AND sandbox_id = ?"
            args.append(sandbox_id)
        with self._lock:
            return {r[0]: r[1] for r in self._conn.execute(q + " GROUP BY kind", args).fetchall()}

    def queued_tasks(self, sandbox_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM queued_tasks WHERE sandbox_id = ? ORDER BY position, created_at",
                                      (sandbox_id,)).fetchall()
        return [{**dict(r), "continue_previous": bool(r["continue_previous"])} for r in rows]

    def insert_queued_task(self, row: dict[str, Any]) -> None:
        with self._lock:
            last = self._conn.execute("SELECT MAX(position) FROM queued_tasks WHERE sandbox_id = ?",
                                      (row["sandbox_id"],)).fetchone()[0]
            row = {**row, "position": (last or 0) + 1, "created_at": time.time()}
            self._conn.execute(f"INSERT INTO queued_tasks ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                               tuple(row.values()))

    def delete_queued_task(self, task_id: str, sandbox_id: str | None = None) -> bool:
        q, args = "DELETE FROM queued_tasks WHERE id = ?", [task_id]
        if sandbox_id:
            q += " AND sandbox_id = ?"
            args.append(sandbox_id)
        with self._lock:
            return self._conn.execute(q, args).rowcount > 0

    def set_queued_position(self, task_id: str, position: float) -> None:
        with self._lock:
            self._conn.execute("UPDATE queued_tasks SET position = ? WHERE id = ?", (position, task_id))

    def clear_queue(self, sandbox_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM queued_tasks WHERE sandbox_id = ?", (sandbox_id,))

    def insert_upload(self, row: dict[str, Any]) -> None:
        self.insert_row("uploads", row)

    def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        return self.get_row("uploads", upload_id)

    def delete_upload(self, upload_id: str) -> None:
        self.delete_row("uploads", upload_id)

    def count_pending_uploads(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM uploads WHERE run_id IS NULL AND task_id IS NULL"
                                      ).fetchone()[0]

    def pending_uploads(self, before: float) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM uploads WHERE run_id IS NULL AND task_id IS NULL "
                                      "AND created_at < ?", (before,)).fetchall()
        return [dict(r) for r in rows]

    def bind_upload(self, upload_id: str, run_id: str | None, task_id: str | None, position: int = 0) -> None:
        with self._lock:
            self._conn.execute("UPDATE uploads SET run_id = ?, task_id = ?, position = ? WHERE id = ?",
                               (run_id, task_id, position, upload_id))

    def rebind_task_uploads(self, task_id: str, run_id: str | None) -> None:
        """A queued task's uploads go to the run it became (or back to waiting, run_id None)."""
        with self._lock:
            self._conn.execute("UPDATE uploads SET run_id = ?, task_id = NULL, created_at = ? WHERE task_id = ?",
                               (run_id, time.time(), task_id))

    def run_uploads(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM uploads WHERE run_id = ? ORDER BY position, created_at",
                                      (run_id,)).fetchall()
        return [dict(r) for r in rows]

    def orphan_task_uploads(self, live_task_ids: set[str]) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM uploads WHERE task_id IS NOT NULL").fetchall()
        return [dict(r) for r in rows if r["task_id"] not in live_task_ids]

    def task_uploads(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM uploads WHERE task_id = ? ORDER BY position, created_at",
                                      (task_id,)).fetchall()
        return [dict(r) for r in rows]

    def save_push_subscription(self, endpoint: str, p256dh: str, auth: str, label: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO push_subscriptions (endpoint, p256dh, auth, label, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth, "
                "label = excluded.label, failures = 0",
                (endpoint, p256dh, auth, label, time.time()))

    def list_push_subscriptions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM push_subscriptions ORDER BY created_at")]

    def delete_push_subscription(self, endpoint: str) -> bool:
        with self._lock:
            return self._conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).rowcount > 0

    def touch_push_subscription(self, endpoint: str, ok: bool) -> None:
        with self._lock:
            if ok:
                self._conn.execute("UPDATE push_subscriptions SET last_ok_at = ?, failures = 0 WHERE endpoint = ?",
                                   (time.time(), endpoint))
            else:
                self._conn.execute("UPDATE push_subscriptions SET failures = failures + 1 WHERE endpoint = ?",
                                   (endpoint,))
                # A device that has failed many times in a row is gone for good.
                self._conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND failures >= 20", (endpoint,))

    def revoke_session(self, sig: str, expires: float) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM revoked_sessions WHERE expires < ?", (time.time(),))
            self._conn.execute("INSERT OR IGNORE INTO revoked_sessions (sig, expires) VALUES (?, ?)", (sig, expires))

    def session_revoked(self, sig: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM revoked_sessions WHERE sig = ?", (sig,)).fetchone() is not None

    def audit(self, ip: str, action: str, target: str | None = None, ok: bool = True,
              detail: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit (ts, ip, action, target, ok, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), ip, action, target, int(ok), json.dumps(detail) if detail else None))

    def list_audit(self, limit: int = 100, before_id: int | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM audit", []
        if before_id:
            q += " WHERE id < ?"
            args.append(before_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["ok"] = bool(d["ok"])
            d["detail"] = json.loads(d["detail"]) if d["detail"] else None
            out.append(d)
        return out
