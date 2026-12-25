"""Playbooks: reusable prompts with report sections and run defaults."""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from .. import auth
from ..deps import Admin, Runs

router = APIRouter()


class PlaybookBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=200)
    template: str = Field(min_length=1, max_length=20_000)
    input_label: str | None = Field(default=None, max_length=80)
    sections: list[str] = Field(default_factory=list, max_length=20)
    mode: str = Field(default="single", pattern=r"^(single|mission)$")
    model: str | None = Field(default=None, max_length=80)
    effort: str | None = Field(default=None, max_length=10)
    timeout_minutes: int | None = Field(default=None, ge=1, le=24 * 60)
    max_turns: int | None = Field(default=None, ge=1, le=10_000)
    fresh: bool = False


@router.get("/api/playbooks")
def list_playbooks(_: Admin, runs: Runs) -> dict:
    return {"items": runs.playbooks.list(), "missing_builtins": runs.playbooks.missing_builtins()}


@router.post("/api/playbooks", status_code=201)
def create_playbook(body: PlaybookBody, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.playbooks.create(body.model_dump(), auth.client_ip(request))


@router.put("/api/playbooks/{playbook_id}")
def update_playbook(playbook_id: str, body: PlaybookBody, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.playbooks.update(playbook_id, body.model_dump(), auth.client_ip(request))


@router.delete("/api/playbooks/{playbook_id}", status_code=204)
def delete_playbook(playbook_id: str, _: Admin, request: Request, runs: Runs) -> None:
    runs.playbooks.delete(playbook_id, auth.client_ip(request), runs.schedules.using_playbook(playbook_id))


@router.post("/api/playbooks/restore")
def restore_playbooks(_: Admin, request: Request, runs: Runs) -> dict:
    """Add back the built-in playbooks that were deleted."""
    added = runs.playbooks.restore(auth.client_ip(request))
    return {"added": added, "items": runs.playbooks.list(), "missing_builtins": runs.playbooks.missing_builtins()}
