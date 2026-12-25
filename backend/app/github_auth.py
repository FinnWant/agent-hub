"""Which GitHub credential a host-side git or API call gets.

Two ways to give Kiln GitHub access, both held on the server only (never in a sandbox):

* A **GitHub App** (GITHUB_APP_ID + GITHUB_APP_KEY, set with `python -m app.set_github_app`).
  For every clone, push or pull request Kiln asks GitHub for an installation token that works
  for that one repository, with only the permission that step needs, and that expires within an
  hour. The app's private key never leaves this process; GitHub sees only a signed request.
* A **fine-grained token** (GITHUB_TOKEN), used as-is for every repository it covers.

The app wins when both are set. Tokens are cached per (repository, permission) until shortly
before they expire; nothing about a repository the app can't see is cached, so installing the
app on a new repository works on the next try.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from . import config

API = "https://api.github.com"
TIMEOUT = 30
REFRESH_BEFORE = 600  # seconds: a cached token this close to expiry is replaced

Access = Literal["read", "write", "pr", "merge", "ci", "issues"]
# The only permissions a token is ever asked for; the app should be given exactly these.
# "ci" reads a pull request's checks, commit statuses and Actions job logs; "issues" reads issues
# and comments on them.
PERMISSIONS: dict[str, dict[str, str]] = {
    "read": {"contents": "read"},
    "write": {"contents": "write"},
    "pr": {"pull_requests": "write"},
    # Merging a pull request writes to its base branch, so GitHub wants both.
    "merge": {"contents": "write", "pull_requests": "write"},
    "ci": {"checks": "read", "statuses": "read", "actions": "read"},
    "issues": {"issues": "write"},
}
# What the app needs, for its settings page and set_github_app's check: the highest level of each.
APP_PERMISSIONS: dict[str, str] = {"contents": "write", "pull_requests": "write", "checks": "read",
                                   "statuses": "read", "actions": "read", "issues": "write"}
# The same for a fine-grained token, in the words of GitHub's token settings page.
TOKEN_NEEDS: dict[str, str] = {
    "read": "Contents: read",
    "write": "Contents: read and write",
    "pr": "Pull requests: read and write",
    "ci": "Commit statuses: read and Actions: read (and Checks: read, if your token settings offer it)",
    "merge": "Contents: read and write, and Pull requests: read and write",
    "issues": "Issues: read and write",
}
SLUG_RE = re.compile(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")


class GitHubAuthError(Exception):
    pass


class NotInstalled(GitHubAuthError):
    pass


def slug(url: str) -> tuple[str, str] | None:
    """("owner", "repo") of a https://github.com/owner/repo[.git] URL, else None."""
    parts = urlsplit(url)
    m = SLUG_RE.fullmatch(parts.path)
    if parts.hostname != "github.com" or not m:
        return None
    return m.group(1), m.group(2)


def mode() -> Literal["app", "token"] | None:
    s = config.settings
    if s.github_app_id and s.github_app_key:
        return "app"
    if s.github_token:
        return "token"
    return None


def configured() -> bool:
    return mode() is not None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def load_key(pem: bytes):
    """The app's RSA private key from PEM bytes; GitHubAuthError if it isn't one."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError) as e:
        raise GitHubAuthError("That isn't a GitHub App private key (a .pem file from the app's settings)") from e
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubAuthError("GitHub App keys are RSA keys; this one isn't")
    return key


def app_jwt(app_id: str, key_b64: str, now: float | None = None) -> str:
    """The short JWT that identifies the app to GitHub (RS256, valid for at most 10 minutes)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    try:
        pem = base64.b64decode(key_b64, validate=True)
    except ValueError as e:
        raise GitHubAuthError("GITHUB_APP_KEY is damaged; set it again with python -m app.set_github_app") from e
    key = load_key(pem)
    t = int(now if now is not None else time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    # iat a minute back for clock drift; exp under GitHub's 10-minute limit.
    body = _b64(json.dumps({"iat": t - 60, "exp": t + 540, "iss": str(app_id)}, separators=(",", ":")).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


def call(method: str, path: str, auth: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    """One GitHub REST call with the given Authorization value. Returns (status, json).
    Kept as a module function so tests can replace it."""
    req = urllib.request.Request(
        API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": auth, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "kiln",
                 **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310  (fixed https host)
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b"{}")
        except ValueError:
            data = {}
        return e.code, data
    except (urllib.error.URLError, TimeoutError) as e:
        raise GitHubAuthError(f"Couldn't reach GitHub: {e}") from e


def app_info() -> dict[str, Any]:
    """The app as GitHub describes it (name, slug, permissions); checks the ID and key work."""
    s = config.settings
    status, data = call("GET", "/app", f"Bearer {app_jwt(s.github_app_id, s.github_app_key)}")
    if status != 200 or not isinstance(data, dict):
        msg = data.get("message") if isinstance(data, dict) else None
        raise GitHubAuthError(f"GitHub didn't accept the app's ID and key ({status}: {msg or 'no detail'})")
    return data


@dataclass
class _Cached:
    token: str
    expires: float


_cache: dict[tuple[str, str, str], _Cached] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _expiry(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time() + 3000  # GitHub's are an hour; assume a little less


def installation_token(owner: str, repo: str, access: Access) -> str:
    """A token for exactly owner/repo with only `access`'s permission. NotInstalled if the app
    can't see that repository."""
    s = config.settings
    key = (owner.lower(), repo.lower(), access)
    with _lock:
        hit = _cache.get(key)
        if hit and hit.expires - time.time() > REFRESH_BEFORE:
            return hit.token
    jwt = f"Bearer {app_jwt(s.github_app_id, s.github_app_key)}"
    status, inst = call("GET", f"/repos/{quote(owner)}/{quote(repo)}/installation", jwt)
    if status == 404:
        raise NotInstalled(f"The Kiln GitHub App isn't installed on {owner}/{repo}. Install it on that "
                           "repository (or on all repositories of its owner) in the app's settings on GitHub.")
    if status != 200 or not isinstance(inst, dict) or not isinstance(inst.get("id"), int):
        msg = inst.get("message") if isinstance(inst, dict) else None
        raise GitHubAuthError(f"GitHub said {status} looking up the app for {owner}/{repo}: {msg or 'no detail'}")
    status, out = call("POST", f"/app/installations/{inst['id']}/access_tokens", jwt,
                       {"repositories": [repo], "permissions": PERMISSIONS[access]})
    token = out.get("token") if isinstance(out, dict) else None
    if status != 201 or not isinstance(token, str) or not token:
        msg = out.get("message") if isinstance(out, dict) else None
        needs = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in PERMISSIONS[access].items())
        hint = (f" This step needs {needs}. Check that the app has it, and that you accepted the app's "
                "permissions on the installation." if status in (403, 422) else "")
        raise GitHubAuthError(f"GitHub wouldn't give a token for {owner}/{repo} ({status}: "
                              f"{msg or 'no detail'}).{hint}")
    with _lock:
        _cache[key] = _Cached(token, _expiry(out.get("expires_at")))
    return token


def token_for(url: str, access: Access) -> str | None:
    """The credential for a call to the repository at `url`, or None when there's none to give:
    not a github.com repository, nothing configured, or (for reading only) the app can't see it,
    in which case a public repository still clones without one."""
    m = mode()
    where = slug(url)
    if not m or not where:
        return None
    if m == "token":
        return config.settings.github_token
    try:
        return installation_token(*where, access)
    except NotInstalled:
        if access == "read":
            return None
        raise


def status() -> dict[str, Any]:
    """For the settings page: how Kiln reaches GitHub, never any secret."""
    return {"mode": mode(), "app_id": config.settings.github_app_id or None}
