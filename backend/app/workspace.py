"""The git side of a run: get the repo into the sandbox, branch, commit, and (optionally) push.

The GitHub token never enters a sandbox. Cloning and pushing happen on the host, in a fresh
temporary repository with an isolated git config, and code moves in and out of the sandbox as
git bundles:

    clone:  host `git clone --bare` (token) -> bundle -> copied in -> `git clone` from the bundle
    push:   `git bundle` of agent/<run-id> in the sandbox -> copied out -> fetched into a fresh
            host repo -> `git push` (token) of exactly that branch, never forced
    review: the same export, and the diff is computed on the host from it so
            what you review is exactly what gets pushed, whatever the agent did to git in the sandbox

So nothing the agent writes (hooks, `.git/config`, credential helpers, `insteadOf` rewrites)
is ever executed or read by a git process that holds the token.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from . import config, github_auth
from .db import Run, Sandbox
from .docker_backend import Backend, BackendError

BRANCH_RE = re.compile(r"^agent/[0-9a-f]{12}$")
MAX_BUNDLE = 2**30
HOST_GIT_TIMEOUT = 600
IN_BUNDLE = "/tmp/ah-repo.bundle"

# Credential helper for host git: answers only for github.com, with the token from the env.
CRED_HELPER = ('!f() { test "$1" = get || exit 0; ok=; while read -r l; do '
               'case "$l" in host=github.com) ok=1;; esac; done; '
               '[ -n "$ok" ] && printf "username=x-access-token\\npassword=%s\\n" "$AH_GITHUB_TOKEN"; }; f')


class WorkspaceError(Exception):
    pass


@dataclass
class Finalized:
    commit_sha: str | None
    commits: int        # commits on the run branch beyond the base
    committed_now: bool  # Kiln made a commit of leftover changes
    new_commits: int = -1  # commits made during this run (beyond where it started); -1: as `commits`

    @property
    def changed(self) -> bool:
        return (self.commits if self.new_commits < 0 else self.new_commits) > 0


@dataclass
class BaseFile:
    """A file as the base branch has it. `data` is None when the branch has no such file."""
    commit: str
    data: bytes | None
    origin: str          # "remote": the host's copy of the remote branch; "sandbox": the sandbox's branch
    stale: bool = False  # the remote couldn't be reached, so this is the copy fetched last time


class Workspace(Protocol):
    def prepare(self, sb: Sandbox, run: Run, log, start_from: str | None = None,
                build_on: str | None = None) -> str: ...
    def sync(self, sb: Sandbox, base: str | None, log) -> str: ...
    def clone(self, sb: Sandbox, log) -> str: ...
    def finalize(self, sb: Sandbox, run: Run, log) -> Finalized: ...
    def push(self, sb: Sandbox, run: Run, log, explicit: bool = False) -> bool: ...


def parse_stats(out: str) -> dict:
    first, _, names = out.strip("\n").partition("\n")
    nums = {k: int(v) for v, k in re.findall(r"(\d+) (file|insertion|deletion)", first)}
    return {"files": nums.get("file", 0), "insertions": nums.get("insertion", 0),
            "deletions": nums.get("deletion", 0), "names": [n for n in names.splitlines() if n.strip()]}


def github_repo(url: str) -> bool:
    return urlsplit(url).hostname == "github.com"


def commit_message(run: Run) -> str:
    first = (run.prompt.strip().splitlines() or [""])[0][:72]
    return f"Agent run {run.id}: {first}\n\nPrompt:\n{run.prompt.strip()[:4000]}\n\nRun-Id: {run.id}\n"


# Shell steps run inside the sandbox as `agent`, in /workspace.
STATE_SCRIPT = 'if [ -d .git ]; then echo git; elif [ -z "$(ls -A)" ]; then echo empty; else echo files; fi'

CLONE_SCRIPT = """set -e
git clone -q {bundle} .
git remote set-url origin "$AH_REPO_URL"
rm -f {bundle}
git symbolic-ref --short HEAD
"""

INIT_SCRIPT = """set -e
git init -q -b main
git add -A
git -c core.hooksPath=/dev/null commit -q --allow-empty -m "Initial commit"
echo main
"""

BRANCH_SCRIPT = """set -e
git config user.name "$AH_GIT_NAME"
git config user.email "$AH_GIT_EMAIL"
mkdir -p .git/info
grep -qxF '/.kiln/' .git/info/exclude 2>/dev/null || echo '/.kiln/' >> .git/info/exclude
if [ -n "$(git status --porcelain)" ]; then
  echo "DIRTY $(git symbolic-ref --short -q HEAD || git rev-parse --short HEAD)"; exit 0
fi
prev=$(git symbolic-ref --short -q HEAD || git rev-parse HEAD)
if ! git rev-parse -q --verify "refs/heads/$AH_BASE" >/dev/null; then
  if git rev-parse -q --verify "refs/remotes/origin/$AH_BASE" >/dev/null; then
    git branch -q --track "$AH_BASE" "origin/$AH_BASE"
  else
    echo "NOBASE"; exit 0
  fi
fi
mode=base
if [ -n "$AH_FROM" ]; then
  git rev-parse -q --verify "refs/heads/$AH_FROM" >/dev/null || { echo "NOFROM"; exit 0; }
  git checkout -q -b "$AH_BRANCH" "$AH_FROM"; mode=continue
elif [ -n "$AH_ON" ] && git rev-parse -q --verify "refs/heads/$AH_ON" >/dev/null; then
  # Build on an earlier run's work, unless it's already in the base branch (merged).
  if git merge-base --is-ancestor "refs/heads/$AH_ON" "refs/heads/$AH_BASE"; then
    git checkout -q -b "$AH_BRANCH" "$AH_BASE"; mode=merged
  else
    git checkout -q -b "$AH_BRANCH" "$AH_ON"; mode=on
  fi
else
  [ -n "$AH_ON" ] && mode=gone
  git checkout -q -b "$AH_BRANCH" "$AH_BASE"
fi
echo "OK $mode $(git rev-parse HEAD) $prev"
"""

FINALIZE_SCRIPT = """set -e
cur=$(git symbolic-ref --short -q HEAD || echo DETACHED)
if [ "$cur" != "$AH_BRANCH" ]; then git checkout -q "$AH_BRANCH" 2>/dev/null || true; fi
git add -A
made=0
if ! git diff --cached --quiet; then
  git -c core.hooksPath=/dev/null commit -q -m "$AH_MSG"; made=1
fi
start=${AH_START:-$AH_BASE}
echo "$made $(git rev-parse "$AH_BRANCH") $(git rev-list --count "$AH_BASE..$AH_BRANCH") $(git rev-list --count "$start..$AH_BRANCH")"
"""

# A run that changed nothing: put /workspace back on the branch it was on before the run, so
# its work (e.g. the run before) is what the preview serves again.
RESTORE_SCRIPT = """set -e
[ -z "$(git status --porcelain)" ] || { echo DIRTY; exit 0; }
git rev-parse -q --verify "$AH_PREV^{commit}" >/dev/null || { echo GONE; exit 0; }
git checkout -q "$AH_PREV"
echo OK
"""

# Switch /workspace to another branch (Preview tab), only from a clean tree.
CHECKOUT_SCRIPT = """set -e
git rev-parse -q --verify "refs/heads/$AH_TO" >/dev/null || { echo GONE; exit 0; }
[ -z "$(git status --porcelain)" ] || { echo "DIRTY $(git symbolic-ref --short -q HEAD || echo HEAD)"; exit 0; }
git checkout -q "$AH_TO"
echo OK
"""

# A checkpoint: the whole working tree (untracked files too, ignored ones not) as a commit on top
# of HEAD, via a temporary index so the agent's own index and branch are untouched. Kept as
# refs/kiln/<run>/<n> (never pushed); skipped when nothing changed since the last one.
CHECKPOINT_SCRIPT = """set -e
[ -d .git ] || { echo NOREPO; exit 0; }
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
export GIT_INDEX_FILE="$tmp"
git read-tree HEAD 2>/dev/null || true
git add -A
tree=$(git write-tree)
prev=$(git rev-parse -q --verify "refs/kiln/$AH_RUN/last" 2>/dev/null || git rev-parse HEAD)
if [ "$tree" = "$(git rev-parse "$prev^{tree}")" ]; then echo SAME; exit 0; fi
c=$(git commit-tree "$tree" -p "$(git rev-parse HEAD)" -m "Kiln checkpoint $AH_N of run $AH_RUN")
git update-ref "refs/kiln/$AH_RUN/$AH_N" "$c"
git update-ref "refs/kiln/$AH_RUN/last" "$c"
echo "SNAP $c"
git diff --name-only "$prev" "$c" | head -n 50
"""

# Put the run's branch back to a checkpoint (the run has ended; ignored files such as the
# ledger stay).
REWIND_SCRIPT = """set -e
git rev-parse -q --verify "$AH_SHA^{commit}" >/dev/null || { echo NOSHA; exit 0; }
git checkout -q -f "$AH_BRANCH"
git reset -q --hard "$AH_SHA"
git clean -q -fd
echo OK
"""

# Missions: a builder works in its own worktree under /workspace/.kiln/wt
# (ignored by git), on its own branch, started from the lead's last commit. An attempt's worktree
# starts from a given commit (AH_START) instead, so what /workspace has uncommitted doesn't matter.
WORKTREE_SCRIPT = """set -e
[ -n "$AH_START" ] || [ -z "$(git status --porcelain)" ] || { echo DIRTY; exit 0; }
start=${AH_START:-HEAD}
git rev-parse -q --verify "$start^{commit}" >/dev/null || { echo NOSTART; exit 0; }
mkdir -p "${AH_DIR%/*}"
git worktree prune
git worktree add -q -b "$AH_BRANCH" "$AH_DIR" "$start" >/dev/null
echo "OK $(git rev-parse "$start^{commit}")"
"""

# Point a run's branch at another commit (the attempt the owner picked). Where /workspace has
# that branch checked out, its tree follows, but only from a clean tree.
MOVE_BRANCH_SCRIPT = """set -e
git rev-parse -q --verify "$AH_SHA^{commit}" >/dev/null || { echo NOSHA; exit 0; }
if [ "$(git symbolic-ref --short -q HEAD)" = "$AH_BRANCH" ]; then
  [ -z "$(git status --porcelain)" ] || { echo DIRTY; exit 0; }
  git reset -q --hard "$AH_SHA"
else
  git branch -q -f "$AH_BRANCH" "$AH_SHA"
fi
echo OK
"""

# Gate 3: the builder's branch into the lead's, in /workspace, only from a clean tree. A conflict
# leaves nothing behind.
MERGE_SCRIPT = """set -e
[ -z "$(git status --porcelain)" ] || { echo DIRTY; exit 0; }
cur=$(git symbolic-ref --short -q HEAD || echo DETACHED)
[ "$cur" = "$AH_LEAD" ] || { echo "ELSEWHERE $cur"; exit 0; }
before=$(git rev-parse HEAD)
if git -c core.hooksPath=/dev/null merge -q --no-ff --no-edit -m "$AH_MSG" "$AH_BRANCH" >/dev/null 2>&1; then
  echo "OK $before $(git rev-parse HEAD)"
else
  files=$(git diff --name-only --diff-filter=U || true)
  git merge --abort 2>/dev/null || git reset -q --hard "$before"
  echo CONFLICT
  printf '%s\n' "$files" | head -n 50
fi
"""

# Review: a run's branch into the base branch, in a sandbox without a repository (one with a
# repository merges through a pull request instead). Only from a clean tree; a fast-forward when
# the base hasn't moved, else a merge commit. /workspace ends up on the base branch; a conflict
# puts it back as it was.
MERGE_BASE_SCRIPT = """set -e
git rev-parse -q --verify "refs/heads/$AH_BRANCH^{commit}" >/dev/null || { echo NOBRANCH; exit 0; }
git rev-parse -q --verify "refs/heads/$AH_BASE^{commit}" >/dev/null || { echo NOBASE; exit 0; }
[ -z "$(git status --porcelain)" ] || { echo "DIRTY $(git symbolic-ref --short -q HEAD || echo HEAD)"; exit 0; }
before=$(git rev-parse "refs/heads/$AH_BASE")
tip=$(git rev-parse "refs/heads/$AH_BRANCH")
if git merge-base --is-ancestor "$tip" "$before"; then echo "ALREADY $before"; exit 0; fi
orig=$(git symbolic-ref --short -q HEAD || git rev-parse HEAD)
if git merge-base --is-ancestor "$before" "$tip"; then
  if [ "$orig" = "$AH_BASE" ]; then
    git -c core.hooksPath=/dev/null merge -q --ff-only "$tip"
  else
    git update-ref "refs/heads/$AH_BASE" "$tip" "$before"
    git checkout -q "$AH_BASE"
  fi
  echo "FF $before $tip"; exit 0
fi
git checkout -q "$AH_BASE"
if git -c core.hooksPath=/dev/null merge -q --no-ff --no-edit -m "$AH_MSG" "$tip" >/dev/null 2>&1; then
  echo "MERGED $before $(git rev-parse HEAD)"
else
  files=$(git diff --name-only --diff-filter=U || true)
  git merge --abort 2>/dev/null || git reset -q --hard "$before"
  git checkout -q "$orig"
  echo CONFLICT
  printf '%s\\n' "$files" | head -n 50
fi
"""

UNMERGE_SCRIPT = """set -e
[ "$(git symbolic-ref --short -q HEAD)" = "$AH_LEAD" ] || { echo ELSEWHERE; exit 0; }
git reset -q --hard "$AH_SHA"
echo OK
"""

REMOVE_WORKTREE_SCRIPT = """git worktree remove --force "$AH_DIR" 2>/dev/null || rm -rf -- "$AH_DIR"
git worktree prune
echo OK
"""

STATS_SCRIPT = """git diff --shortstat "$AH_BASE...$AH_BRANCH" 2>/dev/null; echo; git diff --name-only "$AH_BASE...$AH_BRANCH" 2>/dev/null | head -n 200"""

# Keeping the base branch up to date with the remote. The sandbox never talks to the remote
# itself: the host fetches into its own cache (sync_cache) and only the new commits come in, as a
# bundle. First the commits the sandbox already has, so the bundle can leave them out:
SYNC_HAVE_SCRIPT = """git rev-parse -q --verify "refs/remotes/origin/$AH_BASE^{commit}" || echo -
git rev-parse -q --verify "refs/heads/$AH_BASE^{commit}" || echo -
"""

# Then bring the remote's branch in as origin/<base> and fast-forward the local base branch to it.
# A local base branch with commits of its own is left alone (AHEAD / DIVERGED).
SYNC_SCRIPT = """set -e
if [ -n "$AH_BUNDLE" ]; then
  git fetch -q --no-tags "$AH_BUNDLE" "+refs/heads/$AH_BASE:refs/remotes/origin/$AH_BASE"
  rm -f "$AH_BUNDLE"
fi
git update-ref "refs/remotes/origin/$AH_BASE" "$AH_TIP"
remote=$(git rev-parse "refs/remotes/origin/$AH_BASE")
local=$(git rev-parse -q --verify "refs/heads/$AH_BASE") || { echo NEW; exit 0; }
[ "$local" = "$remote" ] && { echo SAME; exit 0; }
if git merge-base --is-ancestor "$local" "$remote"; then
  if [ "$(git symbolic-ref --short -q HEAD)" = "$AH_BASE" ]; then
    [ -z "$(git status --porcelain)" ] || { echo DIRTY; exit 0; }
    git -c core.hooksPath=/dev/null merge -q --ff-only "$remote"
  else
    git update-ref "refs/heads/$AH_BASE" "$remote" "$local"
  fi
  echo "FF $(git rev-list --count "$local..$remote")"; exit 0
fi
if git merge-base --is-ancestor "$remote" "$local"; then echo AHEAD; else echo DIVERGED; fi
"""

DEFAULT_BRANCH_SCRIPT = """b=$(git symbolic-ref --short -q refs/remotes/origin/HEAD) && echo "${b#origin/}" && exit 0
git symbolic-ref --short HEAD"""

# The run branch, plus its base branch if asked for and still there. Run with the system git
# (Kiln's commands use a PATH of system directories only) and without replace objects.
EXPORT_SCRIPT = """set -e
rm -f "$AH_OUT"
git rev-parse -q --verify "refs/heads/$AH_BRANCH" >/dev/null || { echo NOBRANCH; exit 3; }
refs="refs/heads/$AH_BRANCH"
if [ -n "$AH_BASE" ] && git rev-parse -q --verify "refs/heads/$AH_BASE" >/dev/null; then
  refs="$refs refs/heads/$AH_BASE"
fi
git bundle create -q "$AH_OUT" $refs
"""


def host_git(args: list[str], home: str, cwd: str | None = None, token: str | None = None) -> str:
    """git on the host, with no system/global config, no hooks, and a GitHub credential only when
    one is given (it's then offered to github.com only)."""
    env = {"PATH": "/usr/bin:/bin", "HOME": home, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
           "LANG": "C.UTF-8"}
    if token:
        env["AH_GITHUB_TOKEN"] = token
    cmd = ["git", "-c", "credential.helper=", "-c", f"credential.helper={CRED_HELPER}",
           "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never",
           "-c", "protocol.https.allow=always", "-c", "protocol.file.allow=always", *args]
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=HOST_GIT_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise WorkspaceError(f"git {args[0]} timed out") from e
    if r.returncode != 0:
        raise WorkspaceError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def host_git_bytes(args: list[str], home: str, cwd: str | None = None) -> bytes:
    """host_git for a command whose output is file content (bytes, not text); no credential."""
    env = {"PATH": "/usr/bin:/bin", "HOME": home, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, env=env,
                           capture_output=True, timeout=HOST_GIT_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise WorkspaceError(f"git {args[0]} timed out") from e
    if r.returncode != 0:
        raise WorkspaceError(f"git {args[0]} failed: {r.stderr.decode(errors='replace').strip()[-400:]}")
    return r.stdout


# A file at the root or in a folder of the repository, by a plain name (no patterns, no "..").
BASE_FILE_RE = re.compile(r"^(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._@+-][A-Za-z0-9._@+/-]{0,199}$")


def _blob_of(listing: str, path: str, base: str, max_size: int) -> str | None:
    """The blob id from `git ls-tree -l` output for `path`; None if it isn't there."""
    for line in listing.splitlines():
        meta, _, name = line.partition("\t")
        if name != path:
            continue
        parts = meta.split()
        if len(parts) != 4 or parts[1] != "blob" or parts[0] not in ("100644", "100755"):
            raise WorkspaceError(f"{path} on {base} isn't a regular file")
        if int(parts[3]) > max_size:
            raise WorkspaceError(f"{path} on {base} is larger than {max_size // 1024} KB")
        return parts[2]
    return None


def export_branch(backend: Backend, sb: Sandbox, branch: str, base: str | None, tmp: str) -> str:
    """Copy `branch` (and `base`, if given and present) out of the sandbox as a git bundle,
    streamed to disk, and fetch it into a fresh bare repository under `tmp`. Returns its path."""
    out = f"/tmp/ah-export-{secrets.token_hex(6)}.bundle"
    env = {"AH_OUT": out, "AH_BRANCH": branch, "AH_BASE": base or "", "GIT_NO_REPLACE_OBJECTS": "1"}
    cid = sb.container_id or ""
    r = backend.exec(cid, ["bash", "-c", EXPORT_SCRIPT], 600, env)
    try:
        if r.exit_code != 0:
            if "NOBRANCH" in r.output:
                raise WorkspaceError(f"Branch {branch} no longer exists in this sandbox")
            raise WorkspaceError(r.output.strip()[-400:] or "git bundle failed")
        backend.get_file_to(cid, out, f"{tmp}/out.bundle", MAX_BUNDLE)
    finally:
        try:
            backend.exec(cid, ["rm", "-f", out], 30)
        except BackendError:
            pass
    repo = f"{tmp}/repo.git"
    host_git(["init", "--quiet", "--bare", repo], home=tmp)
    host_git(["fetch", "--quiet", "--no-tags", f"{tmp}/out.bundle", "refs/heads/*:refs/heads/*"], home=tmp, cwd=repo)
    return repo


BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]{0,99}$")


def valid_branch(name: str) -> bool:
    return bool(BRANCH_NAME_RE.fullmatch(name)) and ".." not in name and "//" not in name \
        and not name.endswith((".", "/", ".lock"))


class GitWorkspace:
    wt_root = "/workspace/.kiln/wt/"  # where attempts' worktrees may be made

    def __init__(self, backend: Backend, in_bundle: str = IN_BUNDLE, cache_dir: str | Path | None = None) -> None:
        self.backend = backend
        self.in_bundle = in_bundle
        self._cache_dir = Path(cache_dir) if cache_dir else None

    @property
    def cache_dir(self) -> Path:
        """Host-side mirrors of each sandbox's remote base branch (only what came from the remote;
        nothing from a sandbox is ever written here)."""
        return self._cache_dir or Path(config.settings.db_path).parent / "upstream"

    def _sh(self, sb: Sandbox, script: str, env: dict[str, str] | None = None, timeout: int = 300,
            cwd: str | None = None) -> str:
        s = config.settings
        # Kiln's own commits (initial commit, saving the agent's work) always carry this
        # identity; the sandbox user has none for git to fall back on.
        ident = {"GIT_AUTHOR_NAME": s.git_author_name, "GIT_AUTHOR_EMAIL": s.git_author_email,
                 "GIT_COMMITTER_NAME": s.git_author_name, "GIT_COMMITTER_EMAIL": s.git_author_email}
        if cwd:
            script = 'cd -- "$AH_CWD"\n' + script
            env = {**(env or {}), "AH_CWD": cwd}
        r = self.backend.exec(sb.container_id or "", ["bash", "-c", script], timeout, {**ident, **(env or {})})
        if r.exit_code != 0:
            raise WorkspaceError(r.output.strip()[-500:] or f"git step failed ({r.exit_code})")
        return r.output.strip()

    def prepare(self, sb: Sandbox, run: Run, log, start_from: str | None = None,
                build_on: str | None = None) -> str:
        """Clone or init /workspace if needed and check out the run's branch: from the base
        branch, from `start_from` (a previous run's branch, when continuing it), or from
        `build_on` (an earlier run's branch whose work isn't in the base yet). Returns the base
        branch, which the diff and push compare against either way. Sets run.start_sha (where the
        branch started), run.prev_head (what was checked out before) and run.start_mode."""
        s = config.settings
        state, base = self._ensure_repo(sb, log)
        if start_from and not BRANCH_RE.fullmatch(start_from):
            raise WorkspaceError(f"Can't continue from branch {start_from!r}")
        if build_on and not BRANCH_RE.fullmatch(build_on):
            build_on = None
        if state == "git" and sb.repo_url:
            # Cloned earlier: bring the base branch up to date with the remote first (or fetch
            # it, if it was made there since). Not reaching the remote isn't fatal.
            try:
                self.sync(sb, base, log)
            except WorkspaceError as e:
                log(f"Couldn't update {base} from {sb.repo_url}, so the run starts from the sandbox's copy: {e}")
        branch_env = {"AH_BASE": base, "AH_BRANCH": run.branch or "", "AH_FROM": start_from or "",
                      "AH_ON": build_on or "", "AH_GIT_NAME": s.git_author_name, "AH_GIT_EMAIL": s.git_author_email}
        last = self._sh(sb, BRANCH_SCRIPT, branch_env).splitlines()[-1]
        if last.startswith("DIRTY"):
            raise WorkspaceError(f"/workspace has uncommitted changes on {last[6:]}. Commit or discard "
                                 "them in the terminal first, so the agent starts from a clean tree.")
        if last == "NOBASE":
            raise WorkspaceError(f"Base branch {base!r} doesn't exist in the sandbox"
                                 + (f" or in {sb.repo_url}. Push it there first, or change the sandbox's "
                                    "base branch in Settings." if sb.repo_url else "."))
        if last == "NOFROM":
            raise WorkspaceError(f"The previous run's branch {start_from} no longer exists in the sandbox.")
        _, mode, sha, prev = (last.split() + ["", "", ""])[:4]
        run.start_mode, run.start_sha, run.prev_head = mode, sha or None, prev or None
        if mode == "on":
            log(f"On branch {run.branch}, building on the work of {build_on}")
        elif mode == "merged":
            log(f"{build_on}'s work is already in {base}; on branch {run.branch} from {base}")
        elif mode == "gone":
            log(f"{build_on} is no longer in the sandbox; on branch {run.branch} from {base}")
        else:
            log(f"On branch {run.branch} from {start_from or base}")
        return base

    def _ensure_repo(self, sb: Sandbox, log) -> tuple[str, str]:
        """Clone the repository into /workspace (or init one) if there's none yet. Returns the
        workspace's state before ("git", "empty", "files") and the base branch."""
        state = self._sh(sb, STATE_SCRIPT).splitlines()[-1]
        base = sb.base_branch
        if state != "git":
            if sb.repo_url:
                if state == "files":
                    raise WorkspaceError("/workspace has files but no git repository, so the repo can't be "
                                         "cloned into it. Clear it in the terminal or create a new sandbox.")
                log(f"Cloning {sb.repo_url}")
                bundle = self._host_clone_bundle(sb.repo_url)
                p = Path(self.in_bundle)
                self.backend.put_file(sb.container_id or "", str(p.parent), p.name, bundle)
                head = self._sh(sb, CLONE_SCRIPT.format(bundle=self.in_bundle), {"AH_REPO_URL": sb.repo_url})
                base = base or head.splitlines()[-1]
            else:
                log("No repository: initialising one in /workspace")
                base = base or self._sh(sb, INIT_SCRIPT).splitlines()[-1]
        elif not base:
            base = self._sh(sb, DEFAULT_BRANCH_SCRIPT).splitlines()[-1]
        return state, base

    def clone(self, sb: Sandbox, log) -> str:
        """Clone the sandbox's repository now, before any run (runs do it themselves otherwise).
        Returns the base branch. Nothing happens if /workspace is a repository already."""
        return self._ensure_repo(sb, log)[1]

    def sync(self, sb: Sandbox, base: str | None, log) -> str:
        """Bring `base` (default: the sandbox's base branch) up to date with the remote. Returns a
        sentence saying what happened. Raises WorkspaceError if the remote can't be reached or
        doesn't have the branch."""
        if not sb.repo_url:
            raise WorkspaceError("This sandbox has no repository to sync with")
        base = base or sb.base_branch
        if not base:
            raise WorkspaceError("Run the agent once first, so the repository is cloned")
        if not valid_branch(base):
            raise WorkspaceError(f"Not a valid branch name: {base!r}")
        if self._sh(sb, STATE_SCRIPT).splitlines()[-1] != "git":
            raise WorkspaceError("/workspace has no repository yet; it's cloned at the first run")
        env = {"AH_BASE": base}
        have = [x for x in self._sh(sb, SYNC_HAVE_SCRIPT, env).splitlines() if re.fullmatch(r"[0-9a-f]{40}", x)]
        bundle, tip = self.sync_cache(sb, base, have)
        if bundle is not None:
            p = Path(self.in_bundle)
            self.backend.put_file(sb.container_id or "", str(p.parent), p.name, bundle)
        out = self._sh(sb, SYNC_SCRIPT, {**env, "AH_TIP": tip,
                                         "AH_BUNDLE": self.in_bundle if bundle is not None else ""})
        last = out.splitlines()[-1]
        msg = {
            "NEW": f"Fetched {base} from {sb.repo_url}",
            "SAME": f"{base} is up to date with {sb.repo_url}",
            "DIRTY": f"{base} has new commits on the remote, but /workspace has uncommitted changes on it; "
                     "not updated",
            "AHEAD": f"{base} in the sandbox has commits the remote doesn't; kept as it is",
            "DIVERGED": f"{base} in the sandbox and on the remote have both changed; kept the sandbox's copy. "
                        "Reset it in the terminal (git reset --hard origin/" + base + ") to use the remote's.",
        }.get(last)
        if msg is None and last.startswith("FF "):
            n = int(last[3:])
            msg = f"Updated {base} with {n} new commit{'s' if n != 1 else ''} from {sb.repo_url}"
        log(msg or f"Sync of {base} said: {last}")
        return msg or last

    def sync_cache(self, sb: Sandbox, base: str, have: list[str]) -> tuple[bytes | None, str]:
        """Fetch `base` from the remote into this sandbox's host cache. Returns a bundle of what the
        sandbox is missing (None: it has every commit already) and the remote's tip."""
        with tempfile.TemporaryDirectory(prefix="ah-sync-") as tmp:
            repo = self._fetch_cache(sb, base, tmp)
            ref = f"refs/heads/{base}"
            tip = host_git(["rev-parse", ref], home=tmp, cwd=str(repo)).strip()
            if tip in have:
                return None, tip
            known = []
            for sha in have:
                try:
                    host_git(["cat-file", "-e", f"{sha}^{{commit}}"], home=tmp, cwd=str(repo))
                    known.append(f"^{sha}")
                except WorkspaceError:
                    pass
            out = f"{tmp}/sync.bundle"
            try:
                host_git(["bundle", "create", "--quiet", out, ref, *known], home=tmp, cwd=str(repo))
            except WorkspaceError as e:
                if "empty bundle" not in str(e):
                    raise
                return None, tip  # the sandbox already has every commit (e.g. the remote went back)
            if Path(out).stat().st_size > MAX_BUNDLE:
                raise WorkspaceError("Update is larger than 1 GB")
            return Path(out).read_bytes(), tip

    def _fetch_cache(self, sb: Sandbox, base: str, tmp: str) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        repo = self.cache_dir / f"{sb.id}.git"
        if not (repo / "HEAD").exists():
            host_git(["init", "--quiet", "--bare", str(repo)], home=tmp)
        ref = f"refs/heads/{base}"
        try:
            self._git(["fetch", "--quiet", "--no-tags", "--", sb.repo_url or "", f"+{ref}:{ref}"],
                      home=tmp, cwd=str(repo), url=sb.repo_url or "")
        except WorkspaceError as e:
            if "couldn't find remote ref" in str(e):
                raise WorkspaceError(f"{sb.repo_url} has no branch {base!r}") from e
            raise
        return repo

    def read_base_file(self, sb: Sandbox, base: str, path: str, max_size: int, fetch: bool = False) -> BaseFile:
        """`path` as the base branch has it, never as a run's branch has it. With a remote, from the
        host's copy of the remote branch: what the owner merged there, which nothing in the sandbox
        can change (an agent can move the sandbox's own base branch). Without one, from the
        sandbox's base branch. `fetch`: update the host's copy first (it's kept from the last sync)."""
        if not valid_branch(base):
            raise WorkspaceError(f"Not a valid branch name: {base!r}")
        if not BASE_FILE_RE.fullmatch(path):
            raise WorkspaceError(f"Not a file path Kiln reads: {path!r}")
        if sb.repo_url:
            return self._read_cached(sb, base, path, max_size, fetch)
        return self._read_in_sandbox(sb, base, path, max_size)

    def _read_cached(self, sb: Sandbox, base: str, path: str, max_size: int, fetch: bool) -> BaseFile:
        repo = self.cache_dir / f"{sb.id}.git"
        ref = f"refs/heads/{base}"
        with tempfile.TemporaryDirectory(prefix="ah-read-") as tmp:
            def have() -> str | None:
                if not (repo / "HEAD").exists():
                    return None
                try:
                    return host_git(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], home=tmp,
                                    cwd=str(repo)).strip() or None
                except WorkspaceError:
                    return None

            stale = False
            if fetch or have() is None:
                try:
                    self._fetch_cache(sb, base, tmp)
                except WorkspaceError:
                    if have() is None:
                        raise
                    stale = True
            commit = have()
            if commit is None:
                raise WorkspaceError(f"{base} hasn't been fetched from {sb.repo_url}")
            listing = host_git(["ls-tree", "-l", commit, "--", path], home=tmp, cwd=str(repo))
            blob = _blob_of(listing, path, base, max_size)
            data = None if blob is None else host_git_bytes(["cat-file", "blob", blob], home=tmp, cwd=str(repo))
        return BaseFile(commit, data, "remote", stale)

    def _read_in_sandbox(self, sb: Sandbox, base: str, path: str, max_size: int) -> BaseFile:
        from .quality import GIT, GIT_ENV

        def git(*args: str) -> str:
            r = self.backend.exec(sb.container_id or "", [*GIT, *args], 60, GIT_ENV)
            if r.exit_code != 0:
                raise WorkspaceError(r.output.strip()[-300:] or f"git {args[0]} failed")
            return r.output

        try:
            commit = git("rev-parse", "-q", "--verify", f"refs/heads/{base}^{{commit}}").strip()
        except WorkspaceError as e:
            raise WorkspaceError(f"Base branch {base!r} isn't in the sandbox yet") from e
        if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise WorkspaceError(f"Couldn't resolve {base}")
        blob = _blob_of(git("ls-tree", "-l", commit, "--", path), path, base, max_size)
        data = None if blob is None else git("cat-file", "blob", blob).encode()
        return BaseFile(commit, data, "sandbox")

    def blob_ids(self, sb: Sandbox, rev: str, paths: list[str]) -> dict[str, str]:
        """The git object id of each of `paths` that exists at `rev` in /workspace, e.g. to tell
        whether a lockfile changed. `rev`: a commit id or HEAD."""
        from .quality import GIT, GIT_ENV

        if not (rev == "HEAD" or re.fullmatch(r"[0-9a-f]{40,64}", rev)):
            raise WorkspaceError(f"Not a commit: {rev!r}")
        paths = [p for p in paths if BASE_FILE_RE.fullmatch(p)]
        if not paths:
            return {}
        r = self.backend.exec(sb.container_id or "", [*GIT, "ls-tree", rev, "--", *paths], 60, GIT_ENV)
        if r.exit_code != 0:
            raise WorkspaceError(r.output.strip()[-300:] or "git ls-tree failed")
        out = {}
        for line in r.output.splitlines():
            meta, _, name = line.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and name in paths:
                out[name] = f"{parts[0]} {parts[2]}"
        return out

    def forget(self, sb: Sandbox) -> None:
        import shutil

        shutil.rmtree(self.cache_dir / f"{sb.id}.git", ignore_errors=True)

    def finalize(self, sb: Sandbox, run: Run, log) -> Finalized:
        out = self._sh(sb, FINALIZE_SCRIPT, {"AH_BRANCH": run.branch or "", "AH_BASE": run.base_branch or "",
                                             "AH_START": getattr(run, "start_sha", None) or "",
                                             "AH_MSG": commit_message(run)}, cwd=run.workdir or None)
        made, sha, count, new = out.splitlines()[-1].split()
        if made == "1":
            log(f"Committed the agent's changes as {sha[:10]}")
        return Finalized(commit_sha=sha, commits=int(count), committed_now=made == "1", new_commits=int(new))

    def restore(self, sb: Sandbox, run: Run, log) -> None:
        """After a run that changed nothing: back to what was checked out before it."""
        prev = getattr(run, "prev_head", None)
        if not prev or prev == run.branch or not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", prev):
            return
        if self._sh(sb, RESTORE_SCRIPT, {"AH_PREV": prev}).splitlines()[-1] == "OK":
            log(f"/workspace is back on {prev}, as before the run")

    def prepare_worktree(self, sb: Sandbox, lead: Run, run: Run, log) -> str:
        """The builder `run`'s worktree (run.workdir) on its branch, from the lead's last commit.
        Sets run.start_sha and run.start_mode; returns the base branch (the lead's)."""
        if not BRANCH_RE.fullmatch(run.branch or "") or not run.workdir:
            raise WorkspaceError("Bad builder branch or worktree")
        last = self._sh(sb, WORKTREE_SCRIPT, {"AH_BRANCH": run.branch or "", "AH_DIR": run.workdir}).splitlines()[-1]
        if last == "DIRTY":
            raise WorkspaceError("The lead has uncommitted changes; builders start from its last commit, so "
                                 "commit them first")
        run.start_sha, run.start_mode, run.prev_head = last.split()[1], "worktree", None
        log(f"Worktree {run.workdir} on {run.branch}, from the lead's {run.start_sha[:10]}")
        return lead.branch or ""

    def worktree_at(self, sb: Sandbox, run: Run, start: str, log) -> str:
        """`run`'s worktree (run.workdir) on its branch, from commit `start`. Returns that commit."""
        if not BRANCH_RE.fullmatch(run.branch or "") or not (run.workdir or "").startswith(self.wt_root):
            raise WorkspaceError("Bad branch or worktree")
        if not re.fullmatch(r"[0-9a-f]{40}", start or ""):
            raise WorkspaceError("Bad start commit")
        last = self._sh(sb, WORKTREE_SCRIPT, {"AH_BRANCH": run.branch or "", "AH_DIR": run.workdir or "",
                                              "AH_START": start}).splitlines()[-1]
        if last == "NOSTART":
            raise WorkspaceError(f"Commit {start[:10]} is no longer in the sandbox's repository")
        log(f"Worktree {run.workdir} on {run.branch}, from {start[:10]}")
        return last.split()[1]

    def move_branch(self, sb: Sandbox, run: Run, sha: str) -> None:
        """Point run.branch at commit `sha`."""
        if not BRANCH_RE.fullmatch(run.branch or "") or not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
            raise WorkspaceError("Bad branch or commit")
        last = self._sh(sb, MOVE_BRANCH_SCRIPT, {"AH_BRANCH": run.branch or "", "AH_SHA": sha}).splitlines()[-1]
        if last == "NOSHA":
            raise WorkspaceError(f"Commit {sha[:10]} is no longer in the sandbox's repository")
        if last == "DIRTY":
            raise WorkspaceError(f"/workspace has uncommitted changes on {run.branch}; commit or discard them "
                                 "in the terminal first")

    def merge(self, sb: Sandbox, lead: Run, run: Run, message: str) -> tuple[str, str | list[str]]:
        """("ok", previous head) | ("conflict", files) | ("dirty", "") | ("elsewhere", branch)."""
        out = self._sh(sb, MERGE_SCRIPT, {"AH_LEAD": lead.branch or "", "AH_BRANCH": run.branch or "",
                                          "AH_MSG": message}).splitlines()
        i = next((n for n, line in enumerate(out) if line.split()[:1] and line.split()[0] in
                  ("OK", "CONFLICT", "DIRTY", "ELSEWHERE")), None)
        if i is None:
            raise WorkspaceError("The merge said nothing")
        word, *rest = out[i].split()
        if word == "OK":
            return "ok", rest[0]
        if word == "CONFLICT":
            return "conflict", [f for f in out[i + 1:] if f.strip()]
        return word.lower(), " ".join(rest)

    def merge_into_base(self, sb: Sandbox, run: Run, message: str) -> tuple[str, str | list[str]]:
        """The run's branch into its base branch in /workspace (a sandbox without a repository).
        ("ff", new head) | ("merged", merge commit) | ("already", base head) |
        ("conflict", files) | ("dirty", branch checked out) | ("nobranch", "") | ("nobase", "")."""
        branch, base = run.branch or "", run.base_branch or ""
        if not BRANCH_RE.fullmatch(branch) or not valid_branch(base):
            raise WorkspaceError("Unexpected branch name")
        out = self._sh(sb, MERGE_BASE_SCRIPT, {"AH_BRANCH": branch, "AH_BASE": base, "AH_MSG": message}).splitlines()
        i = next((n for n, line in enumerate(out) if line.split()[:1] and line.split()[0] in
                  ("FF", "MERGED", "ALREADY", "CONFLICT", "DIRTY", "NOBRANCH", "NOBASE")), None)
        if i is None:
            raise WorkspaceError("The merge said nothing")
        word, *rest = out[i].split()
        if word == "CONFLICT":
            return "conflict", [f for f in out[i + 1:] if f.strip()]
        if word in ("FF", "MERGED"):
            return word.lower(), rest[-1]
        return word.lower(), " ".join(rest)

    def is_clean(self, sb: Sandbox) -> bool:
        return self._sh(sb, '[ -z "$(git status --porcelain)" ] && echo CLEAN || echo DIRTY',
                        timeout=60).splitlines()[-1] == "CLEAN"

    def unmerge(self, sb: Sandbox, lead: Run, sha: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise WorkspaceError("Bad commit")
        if self._sh(sb, UNMERGE_SCRIPT, {"AH_LEAD": lead.branch or "", "AH_SHA": sha}).splitlines()[-1] != "OK":
            raise WorkspaceError("/workspace is no longer on the lead's branch")

    def remove_worktree(self, sb: Sandbox, run: Run) -> None:
        if run.workdir and run.workdir.startswith("/workspace/.kiln/wt/"):
            self._sh(sb, REMOVE_WORKTREE_SCRIPT, {"AH_DIR": run.workdir})

    def head(self, sb: Sandbox) -> str | None:
        """The branch /workspace has checked out (None: detached or no repository)."""
        out = self._sh(sb, "[ -d .git ] && git symbolic-ref --short -q HEAD; true", timeout=15)
        return out.splitlines()[-1].strip() if out.strip() else None

    def checkout(self, sb: Sandbox, branch: str) -> None:
        if not valid_branch(branch):
            raise WorkspaceError(f"Not a valid branch name: {branch!r}")
        last = self._sh(sb, CHECKOUT_SCRIPT, {"AH_TO": branch}).splitlines()[-1]
        if last == "GONE":
            raise WorkspaceError(f"Branch {branch} isn't in the sandbox")
        if last.startswith("DIRTY"):
            raise WorkspaceError(f"/workspace has uncommitted changes on {last[6:]}; commit or discard them first")

    def checkpoint(self, sb: Sandbox, run: Run, n: int) -> tuple[str, list[str]] | None:
        """(commit, files changed since the previous checkpoint), or None if nothing changed."""
        out = self._sh(sb, CHECKPOINT_SCRIPT, {"AH_RUN": run.id, "AH_N": str(int(n))}, timeout=120).splitlines()
        snap = next((i for i, line in enumerate(out) if line.startswith("SNAP ")), None)
        if snap is None:
            return None
        return out[snap].split()[1], [f for f in out[snap + 1:] if f]

    def rewind(self, sb: Sandbox, run: Run, sha: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or not BRANCH_RE.fullmatch(run.branch or ""):
            raise WorkspaceError("Bad checkpoint")
        if self._sh(sb, REWIND_SCRIPT, {"AH_SHA": sha, "AH_BRANCH": run.branch or ""}).splitlines()[-1] != "OK":
            raise WorkspaceError("That checkpoint is no longer in the sandbox's repository")

    def stats(self, sb: Sandbox, run: Run) -> dict:
        """Files changed, insertions and deletions of the run's branch against its base."""
        out = self._sh(sb, STATS_SCRIPT, {"AH_BASE": run.base_branch or "", "AH_BRANCH": run.branch or ""})
        return parse_stats(out)

    def push(self, sb: Sandbox, run: Run, log, explicit: bool = False) -> bool:
        """`explicit`: the owner asked for this push (e.g. to open a pull request), so the
        sandbox's automatic-push setting doesn't apply. A run with `push_to` (fixing a pull
        request) goes to that existing branch instead of its own, only as a fast-forward."""
        branch = run.branch or ""
        target = run.push_to or branch
        if not ((sb.allow_push or explicit) and sb.repo_url):
            return False
        if not github_auth.configured():
            log("Push is on, but no GitHub access is configured (a GitHub App or token); skipped")
            return False
        if not github_repo(sb.repo_url):
            log("Push is only supported for github.com repositories; skipped")
            return False
        if not (BRANCH_RE.fullmatch(branch) and BRANCH_RE.fullmatch(target)):  # never main/master or anything else
            raise WorkspaceError(f"Refusing to push unexpected branch {branch!r} to {target!r}")
        with tempfile.TemporaryDirectory(prefix="ah-push-") as tmp:
            try:
                repo = export_branch(self.backend, sb, branch, None, tmp)
            except BackendError as e:
                raise WorkspaceError(str(e)) from e
            if target != branch:
                self._fast_forward_only(sb.repo_url, repo, tmp, branch, target)
            log(f"Pushing {branch} to {sb.repo_url}" + (f" as {target}" if target != branch else ""))
            # Exactly one branch, no force, explicit URL (no remotes or config from the sandbox).
            try:
                self._git(["push", "--quiet", "--no-verify", sb.repo_url, f"refs/heads/{branch}:refs/heads/{target}"],
                          home=tmp, cwd=repo, url=sb.repo_url, access="write")
            except WorkspaceError as e:
                if target != branch and ("non-fast-forward" in str(e) or "fetch first" in str(e)):
                    raise WorkspaceError(f"{target} changed on GitHub meanwhile; Kiln never force-pushes, so "
                                         f"the work stays on {branch}") from e
                raise
        log(f"Pushed {branch}" + (f" to {target}" if target != branch else ""))
        return True

    def _fast_forward_only(self, url: str, repo: str, tmp: str, branch: str, target: str) -> None:
        """Before pushing `branch` onto the remote `target`: `target` must exist there and be an
        ancestor of `branch`, so the push only adds commits."""
        try:
            self._git(["fetch", "--quiet", "--no-tags", url, f"refs/heads/{target}:refs/kiln/target"],
                      home=tmp, cwd=repo, url=url, access="read")
        except WorkspaceError as e:
            if "couldn't find remote ref" in str(e).lower():
                raise WorkspaceError(f"{target} is no longer on GitHub (merged or deleted?); not pushing") from e
            raise
        try:
            host_git(["merge-base", "--is-ancestor", "refs/kiln/target", f"refs/heads/{branch}"], home=tmp, cwd=repo)
        except WorkspaceError as e:
            raise WorkspaceError(f"{target} on GitHub has commits that {branch} doesn't have, so pushing it would "
                                 f"not be a fast-forward; Kiln never force-pushes, so the work stays on {branch}") from e

    def _git(self, args: list[str], home: str, cwd: str | None = None, url: str = "",
             access: github_auth.Access = "read") -> str:
        """Host git with the credential for `url` (a token for that repository and `access` only,
        when a GitHub App is set up)."""
        try:
            token = github_auth.token_for(url, access) if url else None
        except github_auth.GitHubAuthError as e:
            raise WorkspaceError(str(e)) from e
        try:
            return host_git(args, home, cwd, token=token)
        except WorkspaceError as e:
            if token is None and github_auth.mode() == "app" and github_auth.slug(url):
                raise WorkspaceError(f"{e} (If {url} is private, install the Kiln GitHub App on it.)") from e
            raise

    def _host_clone_bundle(self, url: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix="ah-clone-") as tmp:
            self._git(["clone", "--quiet", "--bare", url, f"{tmp}/repo.git"], home=tmp, url=url)
            host_git(["bundle", "create", "--quiet", f"{tmp}/repo.bundle", "--all"], home=tmp, cwd=f"{tmp}/repo.git")
            path = Path(f"{tmp}/repo.bundle")
            if path.stat().st_size > MAX_BUNDLE:
                raise WorkspaceError("Repository is larger than 1 GB")
            return path.read_bytes()


class FakeWorkspace:
    """DEMO_MODE and unit tests: simulates the git steps."""

    def __init__(self) -> None:
        self.pushed: list[str] = []
        self.fail_prepare: str | None = None
        self.started_from: str | None = None
        self.built_on: str | None = None
        self.head_branch: str | None = "main"
        self.finalize_changes = True  # False: the agent changed nothing
        self.base_files: dict[str, dict[str, str]] = {}  # base branch -> path -> content
        self.blobs: dict[str, str] = {}  # path -> object id, the same at every commit

    def prepare(self, sb: Sandbox, run: Run, log, start_from: str | None = None,
                build_on: str | None = None) -> str:
        if self.fail_prepare:
            raise WorkspaceError(self.fail_prepare)
        if sb.repo_url and not start_from:
            log(f"Cloning {sb.repo_url}")
        base = sb.base_branch or "main"
        self.started_from = start_from
        self.built_on = build_on
        run.start_mode = "continue" if start_from else "on" if build_on else "base"
        run.start_sha, run.prev_head = "f" * 40, self.head_branch
        self.head_branch = run.branch
        log(f"On branch {run.branch} from {start_from or build_on or base}")
        return base

    def sync(self, sb: Sandbox, base: str | None, log) -> str:
        if not sb.repo_url:
            raise WorkspaceError("This sandbox has no repository to sync with")
        msg = f"{base or sb.base_branch or 'main'} is up to date with {sb.repo_url}"
        log(msg)
        return msg

    def clone(self, sb: Sandbox, log) -> str:
        if sb.repo_url:
            log(f"Cloning {sb.repo_url}")
        return sb.base_branch or "main"

    def forget(self, sb: Sandbox) -> None:
        pass

    def read_base_file(self, sb: Sandbox, base: str, path: str, max_size: int, fetch: bool = False) -> BaseFile:
        import hashlib

        files = self.base_files.get(base, {})
        commit = hashlib.sha1(repr(sorted(files.items())).encode()).hexdigest()
        text = files.get(path)
        return BaseFile(commit, None if text is None else text.encode(), "remote" if sb.repo_url else "sandbox")

    def blob_ids(self, sb: Sandbox, rev: str, paths: list[str]) -> dict[str, str]:
        return {p: self.blobs[p] for p in paths if p in self.blobs}

    def checkpoint(self, sb: Sandbox, run: Run, n: int) -> tuple[str, list[str]] | None:
        self.checkpoints = getattr(self, "checkpoints", 0)
        if not getattr(self, "changes", True):
            return None
        self.checkpoints += 1
        return (f"{n:02d}" * 20)[:40], [f"src/file{n}.py"]

    def rewind(self, sb: Sandbox, run: Run, sha: str) -> None:
        self.rewound = sha

    def stats(self, sb: Sandbox, run: Run) -> dict:
        if run.role == "attempt":  # attempts differ, so the demo has something to compare
            n = int(run.id[:4], 16) if re.fullmatch(r"[0-9a-f]{4}.*", run.id) else 0
            names = ["README.md", "src/app.py", "tests/test_app.py", "pyproject.toml"][:1 + n % 4]
            return {"files": len(names), "insertions": 8 + n % 60, "deletions": n % 9, "names": names}
        return {"files": 2, "insertions": 30, "deletions": 4, "names": ["README.md", "src/app.py"]}

    def finalize(self, sb: Sandbox, run: Run, log) -> Finalized:
        sha = (run.id * 4)[:40]
        if not self.finalize_changes:
            return Finalized(commit_sha=sha, commits=0, committed_now=False, new_commits=0)
        log(f"Committed the agent's changes as {sha[:10]}")
        return Finalized(commit_sha=sha, commits=1, committed_now=True, new_commits=1)

    def restore(self, sb: Sandbox, run: Run, log) -> None:
        if run.prev_head and run.prev_head != run.branch:
            self.head_branch = run.prev_head
            log(f"/workspace is back on {run.prev_head}, as before the run")

    def prepare_worktree(self, sb: Sandbox, lead: Run, run: Run, log) -> str:
        if self.fail_prepare:
            raise WorkspaceError(self.fail_prepare)
        run.start_sha, run.start_mode, run.prev_head = "e" * 40, "worktree", None
        self.worktrees = getattr(self, "worktrees", set()) | {run.workdir}
        log(f"Worktree {run.workdir} on {run.branch}, from the lead's {run.start_sha[:10]}")
        return lead.branch or ""

    def worktree_at(self, sb: Sandbox, run: Run, start: str, log) -> str:
        if self.fail_prepare:
            raise WorkspaceError(self.fail_prepare)
        self.worktrees = getattr(self, "worktrees", set()) | {run.workdir}
        log(f"Worktree {run.workdir} on {run.branch}, from {start[:10]}")
        return start

    def move_branch(self, sb: Sandbox, run: Run, sha: str) -> None:
        self.moved = getattr(self, "moved", []) + [(run.branch, sha)]

    merge_result: tuple[str, str | list[str]] = ("ok", "d" * 40)

    def merge(self, sb: Sandbox, lead: Run, run: Run, message: str) -> tuple[str, str | list[str]]:
        self.merged = getattr(self, "merged", []) + [run.branch]
        return self.merge_result

    merge_base_result: tuple[str, str | list[str]] | None = None  # None: a fast-forward

    def merge_into_base(self, sb: Sandbox, run: Run, message: str) -> tuple[str, str | list[str]]:
        self.merged_into_base = getattr(self, "merged_into_base", []) + [run.branch]
        if self.merge_base_result is not None:
            return self.merge_base_result
        self.head_branch = run.base_branch
        return "ff", (run.commit_sha or "c" * 40)

    clean = True

    def is_clean(self, sb: Sandbox) -> bool:
        return self.clean

    def unmerge(self, sb: Sandbox, lead: Run, sha: str) -> None:
        self.unmerged = getattr(self, "unmerged", []) + [sha]

    def remove_worktree(self, sb: Sandbox, run: Run) -> None:
        self.worktrees = getattr(self, "worktrees", set()) - {run.workdir}

    def head(self, sb: Sandbox) -> str | None:
        return self.head_branch

    def checkout(self, sb: Sandbox, branch: str) -> None:
        self.head_branch = branch

    def push(self, sb: Sandbox, run: Run, log, explicit: bool = False) -> bool:
        if not ((sb.allow_push or explicit) and sb.repo_url):
            return False
        if not BRANCH_RE.fullmatch(run.branch or "") or (run.push_to and not BRANCH_RE.fullmatch(run.push_to)):
            raise WorkspaceError("bad branch")
        self.pushed.append(run.branch or "")
        if run.push_to:
            self.pushed_to = getattr(self, "pushed_to", []) + [(run.branch, run.push_to)]
        log(f"Pushed {run.branch}" + (f" to {run.push_to}" if run.push_to else ""))
        return True


def default_workspace(backend: Backend) -> Workspace:
    if config.settings.demo_mode:
        from .demo import KILN_TOML

        fake = FakeWorkspace()
        fake.base_files = {"main": {"kiln.toml": KILN_TOML}}
        fake.blobs = {"requirements.txt": "100644 " + "a" * 40}
        return fake
    return GitWorkspace(backend)


__all__ = ["BackendError", "BaseFile", "BRANCH_RE", "Finalized", "GitWorkspace", "FakeWorkspace", "Workspace",
           "WorkspaceError", "commit_message", "default_workspace"]
