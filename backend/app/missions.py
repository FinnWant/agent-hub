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

import hashlib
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
            mission = {"id": _id(), "sandbox_id": run.sandbox_id, "goal": run.prompt[:20_000],
                       "mode": "mission" if run.role == "lead" else "team" if run.team else "single",
                       "state": "running", "account": run.account or "1", "created_at": now, "finished_at": None}
            self.db.insert_row("missions", mission)
        else:
            self.db.update_row("missions", mission["id"], state="running", finished_at=None)
        agent_id = _id()
        self.db.insert_row("agents", {"id": agent_id, "mission_id": mission["id"], "parent_id": None,
                                      "role": "lead" if run.team else "solo",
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
        self.end_helpers(run)
        now = time.time()
        self.db.update_row("agents", run.agent_id, state=run.state, finished_at=now,
                           **({"model": model[:80]} if model else {}))
        report = {"run": run.id, "state": run.state, "checks": run.verify, "commit": run.commit_sha,
                  "branch": run.branch, "error": run.error}
        for task in self.db.rows("tasks", mission_id=run.mission_id, owner_agent=run.agent_id):
            if run.role == "builder":
                break  # a mission task: its state is the orchestrator's
            if task["state"] in ("pending", "running"):
                self.db.update_row("tasks", task["id"], state=TASK_STATE.get(run.state, "failed"),
                                   report=json.dumps(report), updated_at=now)
        if not any(a["state"] in ACTIVE_RUN_STATES for a in self.db.rows("agents", mission_id=run.mission_id)):
            self.db.update_row("missions", run.mission_id, state=run.state, finished_at=now)

    # ---- helpers (team.py): subagents inside the run's process ----------------

    @staticmethod
    def helper_id(run_id: str, tool_id: str) -> str:
        return "h" + hashlib.sha256(f"{run_id}/{tool_id}".encode()).hexdigest()[:11]

    def helper_started(self, run: Run, tool_id: str, role: str, title: str, now: float) -> None:
        """A helper the run's agent started: an agent of the mission, its parent the run's agent.
        Its events are the run's, tagged with `parent` = tool_id."""
        hid = self.helper_id(run.id, tool_id)
        if not run.mission_id or self.db.get_row("agents", hid):
            return
        self.db.insert_row("agents", {"id": hid, "mission_id": run.mission_id, "parent_id": run.agent_id,
                                      "role": role, "run_id": None, "model": None, "state": "running",
                                      "created_at": now, "finished_at": None})
        brief = {"objective": title[:2000], "tool_id": tool_id, "run": run.id}
        self.db.insert_row("tasks", {"id": _id(), "mission_id": run.mission_id, "parent_id": None,
                                     "title": _title(title) if title.strip() else role, "brief": json.dumps(brief),
                                     "owner_agent": hid, "depends_on": "[]", "state": "running", "report": None,
                                     "created_at": now, "updated_at": now})

    def helper_finished(self, run: Run, tool_id: str, failed: bool) -> None:
        hid = self.helper_id(run.id, tool_id)
        if not self.db.get_row("agents", hid):
            return
        now = time.time()
        state = "failed" if failed else "succeeded"
        self.db.update_row("agents", hid, state=state, finished_at=now)
        for task in self.db.rows("tasks", mission_id=run.mission_id, owner_agent=hid):
            self.db.update_row("tasks", task["id"], state="failed" if failed else "done", updated_at=now)

    def end_helpers(self, run: Run) -> None:
        """The run ended: helpers still marked running ended with it."""
        if not run.mission_id:
            return
        for a in self.db.rows("agents", mission_id=run.mission_id, parent_id=run.agent_id):
            if a["state"] == "running" and a["run_id"] is None:
                self.db.update_row("agents", a["id"], state="cancelled", finished_at=time.time())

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
        agents = self.db.rows("agents", mission_id=mission_id)
        by_id = {a["id"]: a for a in agents}
        for agent in agents:
            if not agent["run_id"]:
                continue  # a helper: its events are in its parent's run, tagged with `parent`
            for ev in self.db.run_events(agent["run_id"]):
                if ev["ts"] <= after:
                    continue
                helper = by_id.get(self.helper_id(agent["run_id"], ev["parent"])) if ev.get("parent") else None
                who = helper or agent
                out.append({**ev, "run_id": agent["run_id"], "agent_id": who["id"],
                            "parent_id": who["parent_id"], "role": who["role"]})
        out.sort(key=lambda e: (e["ts"], e["run_id"], e["seq"]))
        return out[:limit]
