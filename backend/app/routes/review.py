"""Review of a finished run: comments on its diff, merge, send back, discard."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from app import auth
from app.deps import Admin, Runs
from app.github_follow import follower
from app.review import MAX_CODE, MAX_COMMENT, MAX_NOTE, LineRef, reviews

router = APIRouter()

def _run_out(run) -> dict:
    from app.main import run_out

    return run_out(run)


class NewComment(BaseModel):
    path: str = Field(min_length=1, max_length=1000, pattern=r"^[^\x00-\x1f]+$")
    start_side: Literal["old", "new"]
    start_line: int = Field(ge=1, le=10_000_000)
    end_side: Literal["old", "new"]
    end_line: int = Field(ge=1, le=10_000_000)
    code: str = Field(default="", max_length=MAX_CODE * 4)
    body: str = Field(min_length=1, max_length=MAX_COMMENT)


class CommentEdit(BaseModel):
    body: str = Field(min_length=1, max_length=MAX_COMMENT)


class Note(BaseModel):
    body: str = Field(default="", max_length=MAX_NOTE)


class Merge(BaseModel):
    method: Literal["squash", "merge", "rebase"] | None = None


class Discard(BaseModel):
    close_pr: bool = False


@router.get("/api/runs/{run_id}/review")
def review_state(run_id: str, _: Admin, runs: Runs) -> dict:
    """The run's review: its comments (drafts and sent), the draft note, where earlier rounds of
    comments went, and how Merge would merge."""
    return reviews(runs).view(run_id)


@router.post("/api/runs/{run_id}/review/comments", status_code=201)
def add_comment(run_id: str, body: NewComment, _: Admin, request: Request, runs: Runs) -> dict:
    ref = LineRef(body.path, body.start_side, body.start_line, body.end_side, body.end_line)
    return reviews(runs).add_comment(run_id, ref, body.code, body.body, auth.client_ip(request))


@router.patch("/api/runs/{run_id}/review/comments/{comment_id}")
def edit_comment(run_id: str, comment_id: str, body: CommentEdit, _: Admin, request: Request, runs: Runs) -> dict:
    return reviews(runs).edit_comment(run_id, comment_id, body.body, auth.client_ip(request))


@router.delete("/api/runs/{run_id}/review/comments/{comment_id}", status_code=204)
def delete_comment(run_id: str, comment_id: str, _: Admin, request: Request, runs: Runs) -> Response:
    reviews(runs).delete_comment(run_id, comment_id, auth.client_ip(request))
    return Response(status_code=204)


@router.put("/api/runs/{run_id}/review/note")
def set_note(run_id: str, body: Note, _: Admin, request: Request, runs: Runs) -> dict:
    return {"note": reviews(runs).set_note(run_id, body.body, auth.client_ip(request))}


@router.post("/api/runs/{run_id}/review/send")
async def send_back(run_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """Request changes: the draft comments go to a run continuing this one (queued if the sandbox
    is busy)."""
    out = await asyncio.to_thread(reviews(runs).send, run_id, auth.client_ip(request))
    started = out["run"]
    if started is not None:
        runs.launch(started)
    else:
        await runs.queue.kick(runs.get(run_id).sandbox_id)
    return {"run": _run_out(runs.get(run_id)), "started": _run_out(started) if started else None,
            "queued": out["queued"]}


@router.post("/api/runs/{run_id}/review/merge")
async def merge(run_id: str, body: Merge, _: Admin, request: Request, runs: Runs) -> dict:
    out = await asyncio.to_thread(reviews(runs).merge, run_id, auth.client_ip(request), body.method)
    await follower(runs).ended_in_kiln(runs.get(run_id))
    return {"run": _run_out(runs.get(run_id)), "message": out["message"], "carried": out["carried"]}


@router.post("/api/runs/{run_id}/review/discard")
async def discard(run_id: str, body: Discard, _: Admin, request: Request, runs: Runs) -> dict:
    out = await asyncio.to_thread(reviews(runs).discard, run_id, auth.client_ip(request), body.close_pr)
    await follower(runs).ended_in_kiln(runs.get(run_id))
    return {"run": _run_out(runs.get(run_id)), "message": out["message"]}


@router.post("/api/runs/{run_id}/review/reopen")
def reopen(run_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    return {"run": _run_out(reviews(runs).reopen(run_id, auth.client_ip(request)))}
