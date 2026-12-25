"""Scheduled tasks, and suggested tasks per sandbox (both on the Automations page)."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from .. import auth, cron
from ..deps import Admin, Runs

router = APIRouter()


class ScheduleBody(BaseModel):
    sandbox_id: str = Field(min_length=1, max_length=40)
    name: str | None = Field(default=None, max_length=80)
    prompt: str | None = Field(default=None, max_length=20_000)
    playbook_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{12}$")
    playbook_input: str | None = Field(default=None, max_length=2000)
    cron: str = Field(min_length=1, max_length=cron.MAX_LEN)
    tz: str | None = Field(default=None, max_length=64)
    mode: str = Field(default="single", pattern=r"^(single|mission)$")
    model: str | None = Field(default=None, max_length=80)
    effort: str | None = Field(default=None, max_length=10)
    start: str = Field(default="latest", pattern=r"^(latest|fresh|continue)$")
    enabled: bool = True


class Enabled(BaseModel):
    enabled: bool


class Weekly(BaseModel):
    weekly: bool


@router.get("/api/schedules")
def list_schedules(_: Admin, runs: Runs, sandbox_id: str | None = Query(None, max_length=40)) -> dict:
    return {"items": runs.schedules.list(sandbox_id), "default_tz": cron.local_zone()}


@router.get("/api/schedules/preview")
def preview_schedule(_: Admin, runs: Runs, cron_expr: str = Query("", alias="cron", max_length=200),
                     tz: str = Query("", max_length=64)) -> dict:
    """The schedule in words and its next three times, or why it can't be used."""
    return runs.schedules.preview(cron_expr, tz or cron.local_zone())


@router.get("/api/timezones")
def timezones(_: Admin) -> dict:
    return {"default": cron.local_zone(), "zones": cron.zones()}


@router.post("/api/schedules", status_code=201)
def create_schedule(body: ScheduleBody, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.schedules.create(body.model_dump(), auth.client_ip(request))


@router.put("/api/schedules/{schedule_id}")
def update_schedule(schedule_id: str, body: ScheduleBody, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.schedules.update(schedule_id, body.model_dump(), auth.client_ip(request))


@router.patch("/api/schedules/{schedule_id}")
def enable_schedule(schedule_id: str, body: Enabled, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.schedules.set_enabled(schedule_id, body.enabled, auth.client_ip(request))


@router.delete("/api/schedules/{schedule_id}", status_code=204)
def delete_schedule(schedule_id: str, _: Admin, request: Request, runs: Runs) -> None:
    runs.schedules.delete(schedule_id, auth.client_ip(request))


@router.post("/api/schedules/{schedule_id}/run")
async def run_schedule_now(schedule_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """Queue the schedule's task now (refused while its previous one is still queued or running)."""
    return await runs.schedules.run_now(schedule_id, auth.client_ip(request))


@router.get("/api/sandboxes/{sandbox_id}/suggestions")
def suggestions(sandbox_id: str, _: Admin, runs: Runs) -> dict:
    return runs.suggestions.view(sandbox_id)


@router.post("/api/sandboxes/{sandbox_id}/suggestions/scan")
async def find_tasks(sandbox_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """Look for TODO notes, failing checks and runs that failed without a follow-up."""
    return await runs.suggestions.scan(sandbox_id, auth.client_ip(request))


@router.post("/api/sandboxes/{sandbox_id}/suggestions/ask")
async def ask_for_ideas(sandbox_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """Queue a read-only agent run that ends with a list of proposed tasks."""
    return await runs.suggestions.ask_agent(sandbox_id, auth.client_ip(request))


@router.patch("/api/sandboxes/{sandbox_id}/suggestions")
def set_weekly(sandbox_id: str, body: Weekly, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.suggestions.set_weekly(sandbox_id, body.weekly, auth.client_ip(request))


@router.post("/api/sandboxes/{sandbox_id}/suggestions/restore")
def restore_dismissed(sandbox_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.suggestions.restore(sandbox_id, auth.client_ip(request))


@router.post("/api/suggestions/{suggestion_id}/queue")
async def queue_suggestion(suggestion_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    return await runs.suggestions.queue(suggestion_id, auth.client_ip(request))


@router.post("/api/suggestions/{suggestion_id}/dismiss")
def dismiss_suggestion(suggestion_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    return runs.suggestions.dismiss(suggestion_id, auth.client_ip(request))
