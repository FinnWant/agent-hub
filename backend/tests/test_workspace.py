"""GitWorkspace against real git: the sandbox scripts run in a temp directory (standing in
for /workspace) and a local bare repository stands in for GitHub."""

from __future__ import annotations

import dataclasses
import os
import subprocess
from pathlib import Path

import pytest

from app import config, workspace as ws_mod
from app.db import Run, Sandbox
from app.docker_backend import ExecResult
from app.workspace import GitWorkspace, WorkspaceError, commit_message

GH_TOKEN = "github_pat_" + "T" * 60


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1",
                               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()


class LocalBackend:
    """Runs the 'container' commands in a local directory."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ws = root / "workspace"
        self.ws.mkdir(parents=True)
        self.calls: list[tuple[list[str], dict]] = []

    def exec(self, container_id, cmd, timeout, env=None):
        self.calls.append((cmd, env or {}))
        # Like the sandbox user: no git identity to fall back on (git must not guess one).
        e = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "1",
             "GIT_CONFIG_KEY_0": "user.useConfigOnly", "GIT_CONFIG_VALUE_0": "true", **(env or {})}
        r = subprocess.run(cmd, cwd=self.ws, env=e, capture_output=True, text=True, timeout=timeout)
        return ExecResult(exit_code=r.returncode, output=r.stdout + r.stderr, truncated=False, timed_out=False)

    def put_file(self, container_id, directory, name, data):
        Path(directory, name).write_bytes(data)

    def get_file(self, container_id, path, max_size):
        return Path(path).read_bytes()

    def get_file_to(self, container_id, path, dest, max_size):
        data = Path(path).read_bytes()
        Path(dest).write_bytes(data)
        return len(data)


@pytest.fixture
def origin(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "trunk", cwd=seed)
    (seed / "README.md").write_text("# Playground\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "first", cwd=seed)
    bare = tmp_path / "origin.git"
    git("clone", "-q", "--bare", str(seed), str(bare), cwd=tmp_path)
    return bare


@pytest.fixture
def env(tmp_path, settings, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(settings, github_token=GH_TOKEN))
    backend = LocalBackend(tmp_path / "box")
    (tmp_path / "box").mkdir(exist_ok=True)
    w = GitWorkspace(backend, in_bundle=str(tmp_path / "box" / "in.bundle"), cache_dir=tmp_path / "cache")
    return w, backend


def sandbox(url=None, base=None, allow_push=False):
    return Sandbox(id="s1", name="s", template="python", volume="v", memory=1, cpus=1, state="running",
                   container_id="c1", repo_url=url, base_branch=base, allow_push=allow_push)


def run(rid="0123456789ab"):
    return Run(id=rid, sandbox_id="s1", runner="claude-code", prompt="Add a README section\nwith detail",
               timeout=60, max_turns=5, state="running", branch=f"agent/{rid}")


def test_clone_branch_commit_push(env, origin, monkeypatch):
    w, b = env
    sb, r, logs = sandbox(url=f"file://{origin}", allow_push=True), run(), []
    r.base_branch = w.prepare(sb, r, logs.append)
    assert r.base_branch == "trunk"  # the repo's default branch
    assert git("symbolic-ref", "--short", "HEAD", cwd=b.ws) == r.branch
    assert git("remote", "get-url", "origin", cwd=b.ws) == f"file://{origin}"
    assert any("Cloning" in line for line in logs)

    (b.ws / "README.md").write_text("# Playground\n\n## About\nA test.\n")
    fin = w.finalize(sb, r, logs.append)
    assert fin.committed_now and fin.commits == 1
    assert git("log", "-1", "--format=%an <%ae>%n%s", cwd=b.ws).splitlines() == [
        "Kiln <agent-hub@users.noreply.github.com>", "Agent run 0123456789ab: Add a README section"]

    # The agent plants traps in its repo; none of them may matter for the push.
    marker = b.root / "hook-ran"
    hook = b.ws / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git("config", "url.file:///nonexistent/.insteadOf", f"file://{origin}", cwd=b.ws)
    git("config", "credential.helper", f"!touch {marker}", cwd=b.ws)

    monkeypatch.setattr(ws_mod, "github_repo", lambda url: True)
    assert w.push(sb, r, logs.append) is True
    assert git("rev-parse", r.branch, cwd=origin) == fin.commit_sha
    assert git("rev-parse", "trunk", cwd=origin) != fin.commit_sha  # main branch untouched
    assert not marker.exists()
    assert all(GH_TOKEN not in str(env_) for _, env_ in b.calls)  # token never sent into the sandbox


def test_push_rules(env, origin, monkeypatch):
    w, b = env
    sb, r = sandbox(url=f"file://{origin}", allow_push=True), run()
    r.base_branch = w.prepare(sb, r, lambda _: None)
    (b.ws / "x").write_text("x")
    w.finalize(sb, r, lambda _: None)
    logs = []
    assert w.push(sb, r, logs.append) is False and "github.com" in logs[-1]  # not a GitHub URL
    monkeypatch.setattr(ws_mod, "github_repo", lambda url: True)
    assert w.push(dataclasses.replace(sb, allow_push=False), r, logs.append) is False
    bad = dataclasses.replace(r, branch="main")
    with pytest.raises(WorkspaceError, match="Refusing"):
        w.push(sb, bad, logs.append)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, github_token=""))
    assert w.push(sb, r, logs.append) is False and "no GitHub access" in logs[-1]


def test_no_repo_initialises_one(env):
    w, b = env
    (b.ws / "notes.txt").write_text("hi")
    sb, r = sandbox(), run()
    r.base_branch = w.prepare(sb, r, lambda _: None)
    assert r.base_branch == "main"
    assert "notes.txt" in git("show", "--stat", "main", cwd=b.ws)
    fin = w.finalize(sb, r, lambda _: None)
    assert fin.commits == 0 and not fin.committed_now  # agent changed nothing


def test_second_run_starts_from_base_and_dirty_tree_is_refused(env, origin):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    (b.ws / "a.txt").write_text("a")
    w.finalize(sb, r1, lambda _: None)
    r2 = run("bbbbbbbbbbbb")
    r2.base_branch = w.prepare(sb, r2, lambda _: None)
    assert not (b.ws / "a.txt").exists()  # branched from trunk, not from the previous run
    (b.ws / "dirty.txt").write_text("d")
    with pytest.raises(WorkspaceError, match="uncommitted"):
        w.prepare(sb, run("cccccccccccc"), lambda _: None)


def test_files_without_repo_block_clone(env, origin):
    w, b = env
    (b.ws / "stuff").write_text("x")
    with pytest.raises(WorkspaceError, match="no git repository"):
        w.prepare(sandbox(url=f"file://{origin}"), run(), lambda _: None)


def test_missing_base_branch(env, origin):
    w, _ = env
    with pytest.raises(WorkspaceError, match="doesn't exist"):
        w.prepare(sandbox(url=f"file://{origin}", base="nope"), run(), lambda _: None)


def test_commit_message_is_bounded():
    r = run()
    r.prompt = "x" * 10_000
    msg = commit_message(r)
    assert len(msg.splitlines()[0]) <= 100 and len(msg) < 4300 and "Run-Id: 0123456789ab" in msg


def test_continuing_branches_from_the_previous_run(env, origin):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    (b.ws / "a.txt").write_text("a")
    w.finalize(sb, r1, lambda _: None)
    r2 = run("bbbbbbbbbbbb")
    r2.base_branch = w.prepare(sb, r2, lambda _: None, start_from=r1.branch)
    assert r2.base_branch == "trunk"  # the diff and push still compare against the base branch
    assert (b.ws / "a.txt").read_text() == "a"  # the previous run's work is there
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=b.ws).strip() == r2.branch
    with pytest.raises(WorkspaceError, match="no longer exists"):
        w.prepare(sb, run("cccccccccccc"), lambda _: None, start_from="agent/dddddddddddd")
    with pytest.raises(WorkspaceError, match="Can't continue"):
        w.prepare(sb, run("eeeeeeeeeeee"), lambda _: None, start_from="main; rm -rf /")


def test_checkpoints_rewind_and_stats(env, origin):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r = run("aaaaaaaaaaaa")
    r.base_branch = sb.base_branch = w.prepare(sb, r, lambda _: None)
    (b.ws / "a.txt").write_text("one")
    (b.ws / "new.txt").write_text("untracked files count too")
    git("add", "a.txt", cwd=b.ws)  # the agent's own index: left alone by checkpoints
    sha1, files = w.checkpoint(sb, r, 1)
    assert sorted(files) == ["a.txt", "new.txt"]
    assert w.checkpoint(sb, r, 2) is None  # nothing changed since
    assert git("diff", "--cached", "--name-only", cwd=b.ws).split() == ["a.txt"]
    (b.ws / "a.txt").write_text("two")
    sha2, files = w.checkpoint(sb, r, 2)
    assert files == ["a.txt"] and sha2 != sha1
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=b.ws).strip() == r.branch  # the branch didn't move
    assert git("rev-parse", "refs/kiln/aaaaaaaaaaaa/1", cwd=b.ws).strip() == sha1

    (b.ws / "a.txt").write_text("three, bad")
    w.finalize(sb, r, lambda _: None)
    st = w.stats(sb, r)
    assert st["files"] == 2 and st["insertions"] == 2 and sorted(st["names"]) == ["a.txt", "new.txt"]

    (b.ws / "stray.txt").write_text("made after the run")
    w.rewind(sb, r, sha1)
    assert (b.ws / "a.txt").read_text() == "one" and not (b.ws / "stray.txt").exists()
    assert git("rev-parse", r.branch, cwd=b.ws).strip() == sha1
    with pytest.raises(WorkspaceError):
        w.rewind(sb, r, "0" * 40)
    with pytest.raises(WorkspaceError):
        w.rewind(sb, r, "HEAD; rm -rf /")


def test_kiln_folder_never_counts_as_a_change(env, origin):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    (b.ws / ".kiln").mkdir()
    (b.ws / ".kiln" / "LEDGER.md").write_text("# notes")
    fin = w.finalize(sb, r1, lambda _: None)
    assert fin.commits == 0  # the ledger isn't committed
    w.prepare(sb, run("bbbbbbbbbbbb"), lambda _: None)  # and doesn't make the tree dirty
    assert (b.ws / ".kiln" / "LEDGER.md").exists()


def push_upstream(origin, tmp_path, branch, name, start=None):
    """Commit `name` on `branch` of the remote, as the owner would from elsewhere."""
    work = tmp_path / f"work-{name}"
    git("clone", "-q", str(origin), str(work), cwd=tmp_path)
    if start is not None or branch != "trunk":
        git("checkout", "-q", "-B", branch, f"origin/{start or branch}" if start else "HEAD", cwd=work)
    (work / name).write_text(name)
    git("add", "-A", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name, cwd=work)
    git("push", "-q", "origin", branch, cwd=work)


def test_base_branch_made_upstream_after_the_clone_is_fetched(env, origin, tmp_path):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = w.prepare(sb, r1, lambda _: None)  # clones trunk
    push_upstream(origin, tmp_path, "feature/new", "feature.txt", start="trunk")

    sb2, r2, logs = dataclasses.replace(sb, base_branch="feature/new"), run("bbbbbbbbbbbb"), []
    assert w.prepare(sb2, r2, logs.append) == "feature/new"
    assert (b.ws / "feature.txt").exists()
    assert any("Fetched feature/new" in line for line in logs)

    logs = []
    with pytest.raises(WorkspaceError, match="doesn't exist in the sandbox or in"):
        w.prepare(dataclasses.replace(sb, base_branch="nope"), run("cccccccccccc"), logs.append)
    assert any("has no branch 'nope'" in line for line in logs)


def test_new_commits_on_the_remote_base_reach_the_next_run(env, origin, tmp_path):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    w.finalize(sb, r1, lambda _: None)
    push_upstream(origin, tmp_path, "trunk", "one.txt")
    push_upstream(origin, tmp_path, "trunk", "two.txt")

    r2, logs = run("bbbbbbbbbbbb"), []
    w.prepare(sb, r2, logs.append)
    assert (b.ws / "one.txt").exists() and (b.ws / "two.txt").exists()
    assert any("2 new commits" in line for line in logs)
    assert git("rev-parse", "trunk", cwd=b.ws) == git("rev-parse", "trunk", cwd=origin)
    # Nothing new: no download, and it says so.
    assert "up to date" in w.sync(sb, None, lambda _: None)


def test_a_base_branch_changed_in_the_sandbox_is_kept(env, origin, tmp_path):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    git("checkout", "-q", "trunk", cwd=b.ws)
    (b.ws / "local.txt").write_text("l")
    git("add", "-A", cwd=b.ws)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "local", cwd=b.ws)
    assert "doesn't" in w.sync(sb, None, lambda _: None)  # ahead: "commits the remote doesn't"
    push_upstream(origin, tmp_path, "trunk", "remote.txt")
    assert "both changed" in w.sync(sb, None, lambda _: None)
    assert (b.ws / "local.txt").exists() and not (b.ws / "remote.txt").exists()


def test_remote_unreachable_still_runs_from_the_sandbox_copy(env, origin, tmp_path):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    gone = dataclasses.replace(sb, repo_url=f"file://{tmp_path}/missing.git")
    logs = []
    assert w.prepare(gone, run("bbbbbbbbbbbb"), logs.append) == "trunk"
    assert any("Couldn't update trunk" in line for line in logs)


def test_a_new_run_builds_on_the_last_runs_work_until_it_is_merged(env, origin, tmp_path):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    (b.ws / "ticker.js").write_text("ticker")
    assert w.finalize(sb, r1, lambda _: None).changed

    r2, logs = run("bbbbbbbbbbbb"), []
    r2.base_branch = w.prepare(sb, r2, logs.append, None, r1.branch)
    assert r2.start_mode == "on" and (b.ws / "ticker.js").exists()
    assert any("building on the work of agent/aaaaaaaaaaaa" in line for line in logs)
    fin = w.finalize(sb, r2, lambda _: None)
    assert fin.commits == 1 and fin.new_commits == 0 and not fin.changed  # r1's commit isn't r2's

    # r2 changed nothing: /workspace goes back to what it had before (r1's branch).
    logs = []
    w.restore(sb, r2, logs.append)
    assert git("symbolic-ref", "--short", "HEAD", cwd=b.ws) == r1.branch and "back on" in logs[-1]

    # Once r1's work is merged on the remote, the next run starts from the base again.
    git("push", "-q", str(origin), f"{r1.branch}:trunk", cwd=b.ws)
    r3 = run("cccccccccccc")
    w.prepare(sb, r3, lambda _: None, None, r1.branch)
    assert r3.start_mode == "merged" and (b.ws / "ticker.js").exists()  # it's in trunk now


def test_checkout_switches_the_workspace_branch(env, origin):
    w, b = env
    sb = sandbox(url=f"file://{origin}")
    r1 = run("aaaaaaaaaaaa")
    r1.base_branch = sb.base_branch = w.prepare(sb, r1, lambda _: None)
    (b.ws / "page.html").write_text("p")
    w.finalize(sb, r1, lambda _: None)
    w.checkout(sb, "trunk")
    assert w.head(sb) == "trunk" and not (b.ws / "page.html").exists()
    w.checkout(sb, r1.branch)
    assert w.head(sb) == r1.branch and (b.ws / "page.html").exists()
    (b.ws / "dirty.txt").write_text("d")
    with pytest.raises(WorkspaceError, match="uncommitted"):
        w.checkout(sb, "trunk")
    with pytest.raises(WorkspaceError, match="isn't in the sandbox"):
        (b.ws / "dirty.txt").unlink() or w.checkout(sb, "agent/ffffffffffff")


def test_clone_now_and_a_run_from_a_branch_only_the_sandbox_has(env, origin, tmp_path):
    """What the eval harness does: clone before any run, pin a local branch to a commit, run on it."""
    w, b = env
    sb, logs = sandbox(url=f"file://{origin}"), []
    assert w.clone(sb, logs.append) == "trunk" and (b.ws / "README.md").exists()
    assert w.clone(sb, logs.append) == "trunk"                     # a repository already: nothing to do
    pinned = git("rev-parse", "HEAD", cwd=b.ws)
    seed = tmp_path / "seed"                                        # the remote moves on
    (seed / "later.txt").write_text("later\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "later", cwd=seed)
    git("push", "-q", str(origin), "trunk", cwd=seed)
    git("branch", "eval-base", pinned, cwd=b.ws)
    sb.base_branch = "eval-base"
    r = run()
    assert w.prepare(sb, r, logs.append) == "eval-base"
    assert r.start_sha == pinned and not (b.ws / "later.txt").exists()
    assert any("starts from the sandbox's copy" in line for line in logs)
