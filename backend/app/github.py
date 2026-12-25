"""GitHub's REST API, called on the host with the credential held on the server: opening, reading,
merging and closing pull requests, comments, and reading checks and issues.

Branches are pushed by workspace.push, which never touches anything but `agent/<run-id>` branches.
Merging goes through GitHub, so its branch protection decides.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote, urlsplit

from . import github_auth
from .db import Run

API = "https://api.github.com"
TIMEOUT = 30


class GitHubError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # GitHub's HTTP status, when it answered


def repo_slug(url: str) -> tuple[str, str]:
    """("owner", "repo") of a https://github.com/owner/repo[.git] URL."""
    parts = urlsplit(url)
    m = re.fullmatch(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", parts.path)
    if parts.hostname != "github.com" or not m:
        raise GitHubError("Pull requests can only be opened for github.com repositories")
    return m.group(1), m.group(2)


def request(method: str, path: str, body: dict[str, Any] | None = None, *, token: str | None = None) -> Any:
    """One GitHub REST call with `token`. Kept as a module function so tests can replace it."""
    if not token:
        raise GitHubError("No GitHub access is set up on the server (a GitHub App: python -m app.set_github_app, "
                          "or a token: python -m app.set_secret github)")
    req = urllib.request.Request(
        API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "kiln",
                 **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310  (fixed https host)
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b"{}")
        except ValueError:
            data = {}
        detail = "; ".join(str(x.get("message", x)) if isinstance(x, dict) else str(x)
                           for x in data.get("errors", [])) or data.get("message") or e.reason
        raise GitHubError(f"GitHub said {e.code}: {detail}", e.code) from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise GitHubError(f"Couldn't reach GitHub: {e}") from e


def pr_title(run: Run) -> str:
    first = (run.prompt.strip().splitlines() or [""])[0].strip()
    return (first[:100] + ("…" if len(first) > 100 else "")) or f"Agent run {run.id}"


def pr_body(run: Run) -> str:
    report: dict[str, Any] = {}
    try:
        report = json.loads(run.report) if run.report else {}
    except ValueError:
        pass
    out = ["**Task**", "", run.prompt.strip()[:3000], ""]
    sections = report.get("sections") or {}
    if sections:
        for name, text in sections.items():
            out += [f"**{name}**", "", text.strip()[:3000], ""]
    elif report.get("summary"):
        out += ["**Agent's summary**", "", report["summary"].strip()[:6000], ""]
    facts = []
    if run.verify:
        facts.append(f"Checks (`{run.verify_cmd}`): {run.verify}")
    stats = report.get("facts") or {}
    if stats.get("files"):
        facts.append(f"{stats['files']} files changed, +{stats.get('insertions', 0)} −{stats.get('deletions', 0)}")
    if run.cost_est:
        facts.append(f"Estimated cost ${run.cost_est:.2f}")
    if shots := stats.get("screenshots"):
        facts.append(f"{shots} screenshot{'s' if shots != 1 else ''} of the running app, in Kiln (run `{run.id}`; "
                     "they stay private there)")
    if facts:
        out += ["**Measured by Kiln**", "", *[f"- {f}" for f in facts], ""]
    out += ["---", f"Opened from Kiln run `{run.id}`, branch `{run.branch}`."]
    return "\n".join(out)[:60000]


def open_pull_request(repo_url: str, run: Run, draft: bool = False, title: str | None = None,
                      extra: str = "") -> str:
    """Open a pull request of the run's branch into its base branch; if one is already open for
    that branch, return it instead. Returns the pull request's URL. `extra` is added to the body
    (e.g. "Closes #12")."""
    owner, repo = repo_slug(repo_url)
    if not (run.branch and run.base_branch):
        raise GitHubError("This run has no branch to open a pull request for")
    base = f"/repos/{quote(owner)}/{quote(repo)}/pulls"
    try:
        token = github_auth.token_for(repo_url, "pr")
    except github_auth.GitHubAuthError as e:
        raise GitHubError(str(e)) from e
    try:
        body = pr_body(run) + (f"\n\n{extra}" if extra else "")
        pr = request("POST", base, {"title": title or pr_title(run), "head": run.branch, "base": run.base_branch,
                                    "body": body, "draft": draft}, token=token)
    except GitHubError as e:
        if "already exists" not in str(e):
            raise
        found = request("GET", f"{base}?state=open&head={quote(owner)}:{quote(run.branch, safe='')}",
                        token=token)
        if not found:
            raise
        pr = found[0]
    url = pr.get("html_url") if isinstance(pr, dict) else None
    if not url or not str(url).startswith("https://github.com/"):
        raise GitHubError("GitHub didn't return the pull request's address")
    return str(url)


def paged(path: str, *, token: str | None, max_pages: int = 5) -> tuple[list[Any], bool]:
    """Every item of a listing, 100 a page, up to `max_pages` pages. Returns (items, complete)."""
    out: list[Any] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        got = request("GET", f"{path}{sep}per_page=100&page={page}", token=token)
        if not isinstance(got, list):
            raise GitHubError("GitHub sent something other than a list")
        out += got
        if len(got) < 100:
            return out, True
    return out, False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def text_tail(path: str, *, token: str | None, keep: int = 20_000, max_bytes: int = 50 * 2**20) -> str:
    """The last `keep` bytes of a plain-text download such as a job's log. GitHub answers with a
    redirect to short-lived storage; the token goes to api.github.com only, never to where it
    redirects."""
    if not token:
        raise GitHubError("No GitHub access is set up on the server")
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {token}", "User-Agent": "kiln",
                                                      "X-GitHub-Api-Version": "2022-11-28"})
    try:
        resp = opener.open(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        if not location:
            raise GitHubError(f"GitHub said {e.code} for the log", e.code) from e
        if urlsplit(location).scheme != "https":
            raise GitHubError("GitHub sent the log to a non-HTTPS address") from e
        try:
            resp = urllib.request.urlopen(urllib.request.Request(location, headers={"User-Agent": "kiln"}),  # noqa: S310
                                          timeout=TIMEOUT)
        except (urllib.error.URLError, TimeoutError) as e2:
            raise GitHubError(f"Couldn't download the log: {e2}") from e2
    except (urllib.error.URLError, TimeoutError) as e:
        raise GitHubError(f"Couldn't reach GitHub: {e}") from e
    tail, total = b"", 0
    with resp:
        while total < max_bytes:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            tail = (tail + chunk)[-keep:]
    return tail.decode("utf-8", "replace")


def comment(repo_url: str, number: int, body: str, access: github_auth.Access) -> None:
    """A plain comment on an issue or pull request (they share the issues API)."""
    owner, repo = repo_slug(repo_url)
    try:
        token = github_auth.token_for(repo_url, access)
    except github_auth.GitHubAuthError as e:
        raise GitHubError(str(e)) from e
    request("POST", f"/repos/{quote(owner)}/{quote(repo)}/issues/{int(number)}/comments",
            {"body": body[:60000]}, token=token)


PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]{1,9})/?")
MERGE_METHODS = ("squash", "merge", "rebase")


def pr_number(repo_url: str, pr_url: str) -> int:
    """The number of a pull request of the repository at `repo_url`, from its address."""
    owner, repo = repo_slug(repo_url)
    m = PR_URL_RE.fullmatch(pr_url or "")
    if not m or (m.group(1).lower(), m.group(2).lower()) != (owner.lower(), repo.lower()):
        raise GitHubError("The run's pull request isn't in this sandbox's repository")
    return int(m.group(3))


def _pulls(repo_url: str, number: int, access: github_auth.Access) -> tuple[str, str]:
    owner, repo = repo_slug(repo_url)
    try:
        token = github_auth.token_for(repo_url, access)
    except github_auth.GitHubAuthError as e:
        raise GitHubError(str(e)) from e
    return f"/repos/{quote(owner)}/{quote(repo)}/pulls/{int(number)}", token or ""


def get_pull_request(repo_url: str, number: int) -> dict[str, Any]:
    path, token = _pulls(repo_url, number, "merge")
    pr = request("GET", path, token=token)
    if not isinstance(pr, dict):
        raise GitHubError("GitHub didn't return the pull request")
    return pr


def merge_pull_request(repo_url: str, number: int, method: str, sha: str | None) -> dict[str, Any]:
    """Merge it with `method`. `sha`: the head commit that was checked, so a push in between makes
    GitHub refuse instead of merging something nobody looked at."""
    if method not in MERGE_METHODS:
        raise GitHubError(f"Unknown merge method {method!r}")
    path, token = _pulls(repo_url, number, "merge")
    body: dict[str, Any] = {"merge_method": method}
    if sha:
        body["sha"] = sha
    out = request("PUT", f"{path}/merge", body, token=token)
    if not isinstance(out, dict) or not out.get("merged"):
        msg = out.get("message") if isinstance(out, dict) else None
        raise GitHubError(f"GitHub didn't merge it{': ' + str(msg) if msg else ''}")
    return out


def close_pull_request(repo_url: str, number: int) -> dict[str, Any]:
    path, token = _pulls(repo_url, number, "pr")
    out = request("PATCH", path, {"state": "closed"}, token=token)
    return out if isinstance(out, dict) else {}
