"""Following pull requests and taking issues: what the run panel and the sandbox settings show."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from .. import auth, config, github, github_auth
from ..deps import Admin, Runs, Svc
from ..github_follow import follower
from ..issues import DEFAULT_LABEL, label_of
from ..sandboxes import InvalidTransition, NotFound, SandboxError

router = APIRouter()


def view(runs, run) -> dict[str, Any]:
    f = follower(runs)
    return {"pr": f.status(run), "issue": runs.github_issues.status(run)}


@router.get("/api/runs/{run_id}/github")
def run_github(run_id: str, _: Admin, runs: Runs) -> dict:
    return view(runs, runs.get(run_id))


@router.post("/api/runs/{run_id}/github/check")
async def check_now(run_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """One look at the run's pull request now, outside the schedule."""
    run = runs.get(run_id)
    f = follower(runs)
    orig = f.original(run)
    if orig is None or not orig.pr_url:
        raise NotFound("This run has no pull request")
    if not github_auth.configured():
        raise InvalidTransition("No GitHub access is set up on the server")
    runs.db.audit(auth.client_ip(request), "github.pr_check", orig.sandbox_id, detail={"run": orig.id})
    try:
        await f.check(orig.id)
    except github.GitHubError as e:
        raise SandboxError(str(e)) from e
    return view(runs, runs.get(run_id))


@router.post("/api/runs/{run_id}/github/allow-fixes")
def allow_fixes(run_id: str, _: Admin, request: Request, runs: Runs) -> dict:
    """After Kiln gave up on a pull request: let it queue fixes again."""
    run = runs.get(run_id)
    follower(runs).allow_more(run, auth.client_ip(request))
    return view(runs, run)


@router.get("/api/sandboxes/{sandbox_id}/github")
def sandbox_github(sandbox_id: str, _: Admin, svc: Svc, runs: Runs) -> dict:
    sb = svc.get(sandbox_id)
    follower(runs)
    recent = runs.db.query("SELECT repo, number, title, state, pr_url, note, updated_at FROM github_issues "
                           "WHERE sandbox_id = ? AND state != 'ignored' ORDER BY updated_at DESC LIMIT 10", (sb.id,))
    return {"issue_label": label_of(runs.db, sb.id), "default_label": DEFAULT_LABEL,
            "follow_prs": sb.follow_prs, "take_issues": sb.take_issues, "github": github_auth.mode(),
            "pr_max_fixes": config.settings.pr_max_fixes, "pr_poll_interval": config.settings.pr_poll_interval,
            "issue_poll_interval": config.settings.issue_poll_interval,
            "issues": [{**r, "url": f"https://github.com/{r['repo']}/issues/{r['number']}"} for r in recent]}
