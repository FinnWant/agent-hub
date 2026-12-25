"""kiln.toml and the setup step, for a sandbox's Settings tab."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from .. import auth, repo_config
from ..deps import Admin, Runs, Svc
from ..docker_backend import BackendError
from ..sandboxes import SandboxError
from ..workspace import WorkspaceError

router = APIRouter()


async def _out(svc, runs, sandbox_id: str) -> dict:
    repo_config.interrupted(runs, sandbox_id)
    sb = svc.get(sandbox_id)
    out = repo_config.describe(sb, svc.db)
    out["setup"]["due"] = await asyncio.to_thread(repo_config.due, runs.workspace, sb)
    return out


@router.get("/api/sandboxes/{sandbox_id}/repo-config")
async def get_config(sandbox_id: str, _: Admin, svc: Svc, runs: Runs) -> dict:
    return await _out(svc, runs, sandbox_id)


@router.post("/api/sandboxes/{sandbox_id}/repo-config/reload")
async def reload_config(sandbox_id: str, _: Admin, request: Request, svc: Svc, runs: Runs) -> dict:
    """Read kiln.toml from the base branch now (fetching it from the remote first)."""
    sb = svc.get(sandbox_id)
    ip = auth.client_ip(request)
    try:
        info = await asyncio.to_thread(repo_config.refresh, svc.db, runs.workspace, sb, True)
    except (WorkspaceError, BackendError) as e:
        svc.db.audit(ip, "repo_config.reload", sandbox_id, ok=False, detail={"error": str(e)[:300]})
        raise SandboxError(f"Couldn't read kiln.toml: {e}") from e
    svc.db.audit(ip, "repo_config.reload", sandbox_id,
                 detail={"found": info["found"], "commit": info["commit"], "error": (info["error"] or "")[:200]})
    return await _out(svc, runs, sandbox_id)


@router.post("/api/sandboxes/{sandbox_id}/setup")
async def run_setup(sandbox_id: str, _: Admin, request: Request, svc: Svc, runs: Runs) -> dict:
    """Run the setup command now, on what /workspace has checked out. Poll the config for its output."""
    sb = svc.get(sandbox_id)
    try:
        repo_config.start_now(runs, sb)
    except SandboxError as e:
        svc.db.audit(auth.client_ip(request), "setup.run", sandbox_id, ok=False, detail={"error": str(e)[:300]})
        raise
    svc.db.audit(auth.client_ip(request), "setup.run", sandbox_id, detail={"command": repo_config.effective(sb).setup.run[:200]})
    return await _out(svc, runs, sandbox_id)


@router.post("/api/sandboxes/{sandbox_id}/setup/stop")
async def stop_setup(sandbox_id: str, _: Admin, request: Request, svc: Svc, runs: Runs) -> dict:
    svc.get(sandbox_id)
    stopped = await repo_config.stop(runs, sandbox_id)
    svc.db.audit(auth.client_ip(request), "setup.stop", sandbox_id, ok=stopped)
    return await _out(svc, runs, sandbox_id)


@router.post("/api/sandboxes/{sandbox_id}/setup/done")
async def mark_setup_done(sandbox_id: str, _: Admin, request: Request, svc: Svc, runs: Runs) -> dict:
    """Count setup as done for the watched files /workspace has now, e.g. after running it by hand."""
    sb = svc.get(sandbox_id)
    try:
        digest = await repo_config.mark_done(runs, sb)
    except SandboxError as e:
        svc.db.audit(auth.client_ip(request), "setup.mark_done", sandbox_id, ok=False, detail={"error": str(e)[:300]})
        raise
    svc.db.audit(auth.client_ip(request), "setup.mark_done", sandbox_id, detail={"hash": digest[:16]})
    return await _out(svc, runs, sandbox_id)


@router.post("/api/sandboxes/{sandbox_id}/setup/forget")
async def forget_setup(sandbox_id: str, _: Admin, request: Request, svc: Svc, runs: Runs) -> dict:
    """Run setup again before the next run, whatever changed."""
    sb = svc.get(sandbox_id)
    svc.db.update_sandbox(sb, setup_hash=None)
    svc.db.audit(auth.client_ip(request), "setup.forget", sandbox_id)
    return await _out(svc, runs, sandbox_id)
