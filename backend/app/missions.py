"""Missions: one goal from the owner, worked on by agents that each own tasks.

    mission ─┬─ agent (role, parent agent, run) ── its run: process, branch, log, gateway key
             └─ task  (brief, owner agent, dependencies, report)

Phase 0 of the multi-agent plan: the data model and the event stream exist, and every run is a
one-agent mission (mode "single", one "solo" agent with no parent, one task), so runs work
exactly as before. A run that continues another joins that run's mission as a new agent.

The mission's event stream merges its agents' run logs in time order. Each event carries the
agent that produced it and that agent's parent, so a tree of agents can be followed live. The
fields line up with OpenTelemetry's GenAI conventions (an agent is an `invoke_agent` span whose
parent span is its parent agent's), should Kiln export traces later.
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

from .db import ACTIVE_RUN_STATES, Database, Run

TASK_STATE = {"succeeded": "done", "failed": "failed", "cancelled": "cancelled", "timed_out": "failed"}


def _id() -> str:
    return secrets.token_hex(6)


def _title(prompt: str) -> str:
    first = (prompt.strip().splitlines() or [""])[0].strip()
    return first[:117] + "..." if len(first) > 120 else first or "(no prompt)"


class Missions:
    def __init__(self, db: Database) -> None:
        self.db = db

    def start_for_run(self, run: Run, continues: Run | None = None) -> None:
        """Record a run as an agent of a mission: a new one-agent mission, or the mission of the
        run it continues. Sets run.mission_id and run.agent_id."""
        now = time.time()
        mission = self.db.get_row("missions", continues.mission_id) if continues and continues.mission_id else None
        if mission is None:
            mission = {"id": _id(), "sandbox_id": run.sandbox_id, "goal": run.prompt[:20_000], "mode": "single",
                       "state": "running", "account": run.account or "1", "created_at": now, "finished_at": None}
            self.db.insert_row("missions", mission)
        else:
            self.db.update_row("missions", mission["id"], state="running", finished_at=None)
        agent_id = _id()
        self.db.insert_row("agents", {"id": agent_id, "mission_id": mission["id"], "parent_id": None, "role": "solo",
                                      "run_id": run.id, "model": None, "state": "running", "created_at": now,
                                      "finished_at": None})
        brief = {"objective": run.prompt[:20_000],
                 "done_when": [f"checks pass: {run.verify_cmd}"] if run.verify_cmd else []}
        self.db.insert_row("tasks", {"id": _id(), "mission_id": mission["id"], "parent_id": None,
                                     "title": _title(run.prompt), "brief": json.dumps(brief), "owner_agent": agent_id,
                                     "depends_on": "[]", "state": "running", "report": None, "created_at": now,
                                     "updated_at": now})
        self.db.update_run(run, mission_id=mission["id"], agent_id=agent_id)

    def finish_run(self, run: Run, model: str | None = None) -> None:
        """The run ended: so did its agent and its task; the mission too, once no agent is left."""
        if not run.agent_id or not run.mission_id:
            return
        now = time.time()
        self.db.update_row("agents", run.agent_id, state=run.state, finished_at=now,
                           **({"model": model[:80]} if model else {}))
        report = {"run": run.id, "state": run.state, "checks": run.verify, "commit": run.commit_sha,
                  "branch": run.branch, "error": run.error}
        for task in self.db.rows("tasks", mission_id=run.mission_id, owner_agent=run.agent_id):
            if task["state"] in ("pending", "running"):
                self.db.update_row("tasks", task["id"], state=TASK_STATE.get(run.state, "failed"),
                                   report=json.dumps(report), updated_at=now)
        if not any(a["state"] in ACTIVE_RUN_STATES for a in self.db.rows("agents", mission_id=run.mission_id)):
            self.db.update_row("missions", run.mission_id, state=run.state, finished_at=now)

    # ---- reading -------------------------------------------------------------

    def list(self, sandbox_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        where = {"sandbox_id": sandbox_id} if sandbox_id else {}
        return self.db.rows("missions", order="created_at DESC", limit=limit, **where)

    def view(self, mission_id: str) -> dict[str, Any] | None:
        mission = self.db.get_row("missions", mission_id)
        if mission is None:
            return None
        tasks = self.db.rows("tasks", mission_id=mission_id)
        for t in tasks:
            t["brief"] = json.loads(t["brief"] or "{}")
            t["depends_on"] = json.loads(t["depends_on"] or "[]")
            t["report"] = json.loads(t["report"]) if t["report"] else None
        return {**mission, "agents": self.db.rows("agents", mission_id=mission_id), "tasks": tasks}

    def events(self, mission_id: str, after: float = 0.0, limit: int = 2000) -> list[dict[str, Any]]:
        """The mission's agents' events after time `after`, in time order, each with its agent."""
        out: list[dict[str, Any]] = []
        for agent in self.db.rows("agents", mission_id=mission_id):
            if not agent["run_id"]:
                continue
            for ev in self.db.run_events(agent["run_id"]):
                if ev["ts"] > after:
                    out.append({**ev, "run_id": agent["run_id"], "agent_id": agent["id"],
                                "parent_id": agent["parent_id"], "role": agent["role"]})
        out.sort(key=lambda e: (e["ts"], e["run_id"], e["seq"]))
        return out[:limit]
