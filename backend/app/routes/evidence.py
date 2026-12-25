"""Screenshots the agent took of its running app, kept with the run."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Response

from ..deps import Admin, Runs
from ..evidence import KEEP, public

router = APIRouter()


@router.get("/api/runs/{run_id}/evidence")
def list_evidence(run_id: str, _: Admin, runs: Runs) -> dict:
    run = runs.get(run_id)
    return {"items": [public(r) for r in runs.evidence.list(run.id)], "keep": KEEP}


@router.get("/api/evidence/{evidence_id}")
async def get_evidence(evidence_id: str, _: Admin, runs: Runs, thumb: bool = False) -> Response:
    from ..main import UPLOAD_CSP

    row = runs.evidence.get(evidence_id)
    if row is None:
        raise HTTPException(404, "No such screenshot")
    try:
        data = await asyncio.to_thread(runs.evidence.read, row, thumb)
    except (OSError, ValueError):
        raise HTTPException(404, "That screenshot is no longer available") from None
    mime = "image/jpeg" if thumb else row["mime"]
    ext = ".jpg" if mime == "image/jpeg" else ".png"
    return Response(data, media_type=mime, headers={
        "Content-Disposition": f'inline; filename="screenshot-{row["id"]}{ext}"',
        "Content-Security-Policy": UPLOAD_CSP, "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin", "Cache-Control": "private, max-age=86400"})
