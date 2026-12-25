from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query

from .. import board as board_mod
from ..deps import Admin, Svc

router = APIRouter()


@router.get("/api/board")
async def get_board(_: Admin, svc: Svc, sandbox_id: str | None = Query(None, pattern=r"^[A-Za-z0-9]{1,40}$"),
                    mine: bool = False) -> dict:
    """Every sandbox's work by state. `mine`: leave out what automations (schedules, issues,
    pull request fixes) started."""
    return await asyncio.to_thread(board_mod.board, svc.db, sandbox_id=sandbox_id, mine=mine)


@router.get("/api/board/counts")
async def get_counts(_: Admin, svc: Svc) -> dict:
    return await asyncio.to_thread(board_mod.counts, svc.db)
