"""GitHub App credentials: the app's signed request, per-repository tokens, and where they go."""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from app import config, github, github_auth, set_github_app, workspace as ws_mod
from app.db import Run
from app.redact import Redactor
from app.workspace import GitWorkspace, WorkspaceError

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption())
KEY_B64 = base64.b64encode(PEM).decode()
TOKEN = "ghs_" + "A" * 36


def unb64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@pytest.fixture
def app_mode(settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        settings, github_app_id="424242", github_app_key=KEY_B64, github_token="github_pat_" + "x" * 60))
    github_auth.clear_cache()
    yield
    github_auth.clear_cache()


class FakeGitHub:
    """Stands in for github_auth.call: one installation, on the repositories in `installed`."""

    def __init__(self, installed=("example/playground",)):
        self.installed = set(installed)
        self.calls: list[tuple[str, str, dict | None]] = []
        self.minted = 0

    def __call__(self, method, path, auth, body=None):
        self.calls.append((method, path, body))
        head, claims, sig = auth.removeprefix("Bearer ").split(".")
        KEY.public_key().verify(unb64(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        assert json.loads(unb64(claims))["iss"] == "424242"
        if method == "GET" and path.endswith("/installation"):
            repo = path.removeprefix("/repos/").removesuffix("/installation")
            return (200, {"id": 77}) if repo in self.installed else (404, {"message": "Not Found"})
        if method == "POST" and path == "/app/installations/77/access_tokens":
            self.minted += 1
            return 201, {"token": TOKEN, "expires_at": "2999-01-01T00:00:00Z"}
        if method == "GET" and path == "/app":
            return 200, {"name": "kiln-agent", "slug": "kiln-agent",
                         "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read"}}
        return 500, {}


def test_the_app_jwt_is_signed_and_short_lived():
    jwt = github_auth.app_jwt("424242", KEY_B64, now=1_000_000)
    head, claims, sig = jwt.split(".")
    assert json.loads(unb64(head)) == {"alg": "RS256", "typ": "JWT"}
    body = json.loads(unb64(claims))
    assert body == {"iat": 1_000_000 - 60, "exp": 1_000_000 + 540, "iss": "424242"}
    KEY.public_key().verify(unb64(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_only_rsa_pem_keys_are_accepted():
    with pytest.raises(github_auth.GitHubAuthError, match="isn't a GitHub App private key"):
        github_auth.load_key(b"-----BEGIN NONSENSE-----\nabc\n")
    other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    with pytest.raises(github_auth.GitHubAuthError, match="RSA"):
        github_auth.load_key(other)
    with pytest.raises(github_auth.GitHubAuthError, match="damaged"):
        github_auth.app_jwt("1", "not base64!!")


def test_a_token_covers_one_repository_and_one_permission(app_mode, monkeypatch):
    gh = FakeGitHub()
    monkeypatch.setattr(github_auth, "call", gh)
    assert github_auth.token_for("https://github.com/example/playground.git", "write") == TOKEN
    method, path, body = gh.calls[-1]
    assert (method, path) == ("POST", "/app/installations/77/access_tokens")
    assert body == {"repositories": ["playground"], "permissions": {"contents": "write"}}

    github_auth.token_for("https://github.com/example/playground", "pr")
    assert gh.calls[-1][2] == {"repositories": ["playground"], "permissions": {"pull_requests": "write"}}
    github_auth.token_for("https://github.com/example/playground", "read")
    assert gh.calls[-1][2]["permissions"] == {"contents": "read"}

    # Cached per repository and permission until near expiry.
    n = gh.minted
    github_auth.token_for("https://github.com/Example/Playground", "write")
    assert gh.minted == n


def test_a_cached_token_near_expiry_is_replaced(app_mode, monkeypatch):
    gh = FakeGitHub()
    monkeypatch.setattr(github_auth, "call", gh)
    github_auth.token_for("https://github.com/example/playground", "write")
    for c in github_auth._cache.values():
        c.expires = time.time() + 60
    github_auth.token_for("https://github.com/example/playground", "write")
    assert gh.minted == 2


def test_a_repository_without_the_app(app_mode, monkeypatch):
    gh = FakeGitHub(installed=())
    monkeypatch.setattr(github_auth, "call", gh)
    # Reading: no credential, so a public repository still clones.
    assert github_auth.token_for("https://github.com/someone/public-lib", "read") is None
    # Writing: a clear error that says what to do.
    with pytest.raises(github_auth.NotInstalled, match="isn't installed on someone/public-lib"):
        github_auth.token_for("https://github.com/someone/public-lib", "write")
    # Nothing negative is cached: once installed, the next try works.
    gh.installed.add("someone/public-lib")
    assert github_auth.token_for("https://github.com/someone/public-lib", "write") == TOKEN


def test_other_hosts_and_token_mode(settings, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no GitHub call expected")

    monkeypatch.setattr(github_auth, "call", boom)
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, github_token="github_pat_" + "t" * 60))
    assert github_auth.mode() == "token"
    assert github_auth.token_for("https://github.com/a/b", "write") == "github_pat_" + "t" * 60
    assert github_auth.token_for("https://gitlab.com/a/b", "write") is None
    assert github_auth.token_for("file:///tmp/x", "read") is None
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, github_token=""))
    assert github_auth.mode() is None and github_auth.token_for("https://github.com/a/b", "read") is None


def test_minting_errors_say_what_to_fix(app_mode, monkeypatch):
    def refuse(method, path, auth, body=None):
        return (200, {"id": 77}) if method == "GET" else (422, {"message": "permissions not granted"})

    monkeypatch.setattr(github_auth, "call", refuse)
    with pytest.raises(github_auth.GitHubAuthError, match="Contents and Pull requests"):
        github_auth.token_for("https://github.com/example/playground", "write")


def test_git_gets_the_token_for_its_repository_and_step(app_mode, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(ws_mod, "host_git", lambda args, home, cwd=None, token=None: seen.append((args[0], token)) or "")
    asked = []

    def token_for(url, access):
        asked.append((url, access))
        return f"tok-{access}"

    monkeypatch.setattr(github_auth, "token_for", token_for)
    w = GitWorkspace.__new__(GitWorkspace)
    w._git(["push", "x"], home=str(tmp_path), url="https://github.com/example/playground", access="write")
    w._git(["clone", "x"], home=str(tmp_path), url="https://github.com/example/playground")
    w._git(["init"], home=str(tmp_path))
    assert asked == [("https://github.com/example/playground", "write"), ("https://github.com/example/playground", "read")]
    assert seen == [("push", "tok-write"), ("clone", "tok-read"), ("init", None)]


def test_private_clone_without_the_app_explains(app_mode, monkeypatch, tmp_path):
    monkeypatch.setattr(github_auth, "call", FakeGitHub(installed=()))

    def fail(args, home, cwd=None, token=None):
        assert token is None
        raise WorkspaceError("git clone failed: could not read Username")

    monkeypatch.setattr(ws_mod, "host_git", fail)
    w = GitWorkspace.__new__(GitWorkspace)
    with pytest.raises(WorkspaceError, match="install the Kiln GitHub App"):
        w._git(["clone"], home=str(tmp_path), url="https://github.com/example/secret")
    with pytest.raises(WorkspaceError, match="isn't installed"):
        w._git(["push"], home=str(tmp_path), url="https://github.com/example/secret", access="write")


def test_pull_requests_use_a_pr_token(app_mode, monkeypatch):
    monkeypatch.setattr(github_auth, "call", FakeGitHub())
    used = []

    def fake(method, path, body=None, token=None):
        used.append(token)
        return {"html_url": "https://github.com/example/playground/pull/1"}

    monkeypatch.setattr(github, "request", fake)
    run = Run(id="0123456789ab", sandbox_id="s", runner="claude-code", prompt="x", timeout=1, max_turns=1,
              branch="agent/0123456789ab", base_branch="main")
    assert github.open_pull_request("https://github.com/example/playground", run).endswith("/pull/1")
    assert used == [TOKEN]
    assert github_auth._cache[("example", "playground", "pr")].token == TOKEN


def test_the_key_and_minted_tokens_are_redacted(app_mode):
    r = Redactor.from_settings()
    assert KEY_B64 not in r.text(f"oops {KEY_B64}")
    assert TOKEN not in r.text(f"remote: https://x-access-token:{TOKEN}@github.com/x")


def test_set_github_app_checks_then_saves(settings, monkeypatch, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("ADMIN_PASSWORD_HASH=x\n")
    monkeypatch.setattr(github_auth, "call", FakeGitHub())

    class Stdin(io.BytesIO):
        def isatty(self):
            return False

        @property
        def buffer(self):
            return self

    monkeypatch.setattr("sys.stdin", Stdin(b"not a key"))
    assert set_github_app.main(["424242", str(env)]) == 1
    assert "GITHUB_APP" not in env.read_text()

    monkeypatch.setattr("sys.stdin", Stdin(PEM))
    assert set_github_app.main(["424242", str(env)]) == 0
    text = env.read_text()
    assert "GITHUB_APP_ID=424242\n" in text
    saved = text.split("GITHUB_APP_KEY=")[1].splitlines()[0]
    assert base64.b64decode(saved).strip() == PEM.strip()
    assert (env.stat().st_mode & 0o777) == 0o600
    assert "kiln-agent" in capsys.readouterr().out

    assert set_github_app.main(["--check", str(env)]) == 0
    assert set_github_app.main(["--clear", str(env)]) == 0
    assert "GITHUB_APP_ID=\n" in env.read_text() and "GITHUB_APP_KEY=\n" in env.read_text()


def test_system_info_reports_the_mode_not_the_secret(app_mode, admin):
    info = admin.get("/api/system").json()["agent"]
    assert info["github_token"] is True
    assert info["github"] == {"mode": "app", "app_id": "424242"}
    assert KEY_B64 not in json.dumps(info)
