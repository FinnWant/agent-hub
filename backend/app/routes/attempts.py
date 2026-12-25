"""Attempts: one prompt to several agents at once, then the owner picks the result to keep."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app import auth, config
from app.deps import Admin, Runs

router = APIRouter()

RUN_ID = r"^[0-9a-f]{12}$"


class StartAttempts(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000)
    count: int = Field(ge=2, le=10)
    # One per attempt, to compare models (None or "": the configured default); or leave it out.
    models: list[Annotated[str | None, Field(max_length=80)]] | None = Field(default=None, max_length=10)
    model: str | None = Field(default=None, max_length=80)  # every attempt's, when `models` isn't given
    effort: str | None = Field(default=None, max_length=10)
    runner: str = Field(default="claude-code", max_length=40)
    timeout_minutes: int | None = Field(default=None, ge=1, le=24 * 60)
    max_turns: int | None = Field(default=None, ge=1, le=10_000)
    fresh: bool = False
    build_on: str | None = Field(default=None, pattern=RUN_ID)
    attachments: list[Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]] = Field(default_factory=list, max_length=50)
    mode: str = Field(default="single", pattern=r"^(single|mission)$")  # mission is refused, with the reason
    playbook_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{12}$")


def _out(runs, group, attempts) -> dict:
    from app.main import run_out

    sb = runs.db.get_sandbox(group.sandbox_id)
    return {"group": run_out(group), "attempts": [run_out(a) for a in attempts],
            "limit": runs.attempts.limit(sb.memory) if sb else None}


@router.post("/api/sandboxes/{sandbox_id}/attempts", status_code=201)
async def start_attempts(sandbox_id: str, body: StartAttempts, _: Admin, request: Request, runs: Runs) -> dict:
    """Start `count` attempts at one prompt, each its own agent and branch, as one group run."""
    if body.playbook_id:
        runs.playbooks.get(body.playbook_id)
    group = await asyncio.to_thread(
        runs.attempts.create, sandbox_id=sandbox_id, prompt=body.prompt.strip(), runner=body.runner,
        count=body.count, models=body.models, model=body.model, effort=body.effort,
        timeout=body.timeout_minutes * 60 if body.timeout_minutes else None, max_turns=body.max_turns,
        ip=auth.client_ip(request), fresh=body.fresh, build_on=body.build_on, attachments=body.attachments,
        playbook_id=body.playbook_id,
        mission=body.mode == "mission")
    runs.launch(group)
    return _out(runs, runs.get(group.id), runs.attempts.of(group))


@router.get("/api/sandboxes/{sandbox_id}/attempts/limit")
def attempts_limit(sandbox_id: str, _: Admin, runs: Runs) -> dict:
    """How many attempts this sandbox can run at once (its memory and ATTEMPTS_MAX)."""
    sb = runs.sandboxes.get(sandbox_id)
    s = config.settings
    return {"limit": runs.attempts.limit(sb.memory), "max": s.attempts_max, "memory_each": s.attempt_memory}


@router.get("/api/runs/{run_id}/attempts")
def get_attempts(run_id: str, _: Admin, runs: Runs) -> dict:
    """A group run and its attempts (given the group or any of its attempts)."""
    group, attempts = runs.attempts.view(run_id)
    return _out(runs, group, attempts)


@router.post("/api/runs/{run_id}/attempts/{attempt_id}/pick")
async def pick_attempt(run_id: str, attempt_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """Keep this attempt: the group's branch gets its work and the group goes to review."""
    group = await runs.attempts.pick(run_id, attempt_id, auth.client_ip(request))
    return _out(runs, group, runs.attempts.of(group))


@router.post("/api/runs/{run_id}/attempts/discard")
async def discard_attempts(run_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """Keep none of the attempts."""
    group = await runs.attempts.discard(run_id, auth.client_ip(request))
    return _out(runs, group, runs.attempts.of(group))
