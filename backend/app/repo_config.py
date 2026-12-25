"""kiln.toml: a repository's own setup and checks, so they don't have to be typed into each
sandbox's settings.

    version = 1
    [setup]                       a command run in /workspace before the agent starts, again
    run = "npm ci"                whenever the watched files change (default: the usual lockfiles)
    watch = ["package-lock.json"]
    timeout = 900
    [checks]
    run = "npm test"              the checks (the sandbox's Checks setting)
    fast = "npx eslint {file}"    after each edit
    protected = ["migrations/**"] added to the protected files
    coverage = { run = "...", file = "coverage.xml", floor = 80 }

Kiln reads it from the base branch only, never from a run's branch, so an agent can't change
the commands Kiln runs until the owner merges its work, and once a repository has one, the file
itself is protected. A setting made in the sandbox beats the file; protected files add up.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import tomllib
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from .docker_backend import BackendError
from .quality import MAX_PATTERNS, Quality, parse_patterns
from .redact import Redactor
from .sandboxes import InvalidTransition, SandboxError
from .templates import TEMPLATES
from .workspace import BASE_FILE_RE, WorkspaceError

if TYPE_CHECKING:
    from .db import Database, Run, Sandbox
    from .runs import RunManager

FILE = "kiln.toml"
MAX_FILE = 32 * 1024
MAX_COMMAND = 1000
MAX_WATCH = 20
SETUP_TIMEOUT = 900
SETUP_TIMEOUT_MAX = 3600
# Lockfiles and dependency lists: when one changes, the dependencies probably did.
DEFAULT_WATCH = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
                 "requirements.txt", "requirements-dev.txt", "pyproject.toml", "poetry.lock", "uv.lock",
                 "Pipfile.lock", "Gemfile.lock", "go.sum", "Cargo.lock", "composer.lock")
SETUP_OUTPUT = 64 * 1024     # the end of the setup output kept for the Settings tab
STREAM_LIMIT = 16 * 1024     # setup output copied into a run's log as it comes
TAIL = 3000
PIDFILE = "/tmp/kiln-setup.pid"
COVERAGE_FILE_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}$")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS repo_setup (
    sandbox_id  TEXT PRIMARY KEY,
    state       TEXT NOT NULL,          -- running | passed | failed | cancelled
    run_id      TEXT,                   -- the run it ran before; NULL when started from Settings
    command     TEXT NOT NULL,
    reason      TEXT,
    started_at  REAL NOT NULL,
    finished_at REAL,
    exit_code   INTEGER,
    timed_out   INTEGER NOT NULL DEFAULT 0,
    output      TEXT NOT NULL DEFAULT '',
    hash        TEXT
);
"""


class ConfigError(ValueError):
    """kiln.toml can't be used; the message names the key."""


@dataclass
class Setup:
    run: str
    watch: list[str] | None = None  # None: whichever of DEFAULT_WATCH exist
    timeout: int = SETUP_TIMEOUT

    def watched(self) -> list[str]:
        return list(self.watch) if self.watch is not None else list(DEFAULT_WATCH)


@dataclass
class RepoConfig:
    setup: Setup | None = None
    checks: str = ""
    fast: str = ""
    protected: list[str] = field(default_factory=list)
    coverage_run: str = ""
    coverage_file: str = "coverage.xml"
    coverage_floor: int = 80

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RepoConfig:
        setup = d.get("setup")
        return cls(setup=Setup(**setup) if setup else None, checks=d.get("checks", ""), fast=d.get("fast", ""),
                   protected=list(d.get("protected", [])), coverage_run=d.get("coverage_run", ""),
                   coverage_file=d.get("coverage_file", "coverage.xml"),
                   coverage_floor=int(d.get("coverage_floor", 80)))


def _command(key: str, v: Any) -> str:
    if not isinstance(v, str):
        raise ConfigError(f"{key} must be a string (a shell command)")
    v = v.strip()
    if len(v) > MAX_COMMAND:
        raise ConfigError(f"{key} is longer than {MAX_COMMAND} characters")
    if "\x00" in v:
        raise ConfigError(f"{key} has a NUL character")
    return v


def _int(key: str, v: Any, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ConfigError(f"{key} must be a whole number")
    if not lo <= v <= hi:
        raise ConfigError(f"{key} must be between {lo} and {hi}")
    return v


def _strings(key: str, v: Any, most: int) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ConfigError(f"{key} must be a list of strings")
    if len(v) > most:
        raise ConfigError(f"{key} has more than {most} entries")
    return [x.strip() for x in v]


def _table(key: str, v: Any) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise ConfigError(f"{key} must be a table ([{key}])")
    return v


def _unknown(where: str, table: dict[str, Any], known: set[str], warnings: list[str]) -> None:
    for k in table:
        if k not in known:
            name = f"{where}.{k}" if where else k
            if name == "preview":
                warnings.append("[preview] is ignored: Kiln's preview has no start command yet. Start the server "
                                "from the terminal, or let the agent start it.")
            else:
                warnings.append(f"Unknown key {name}; Kiln ignores it.")


def parse(text: str) -> tuple[RepoConfig, list[str]]:
    """kiln.toml's text -> the config and warnings (unknown keys). Raises ConfigError."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"kiln.toml isn't valid TOML: {e}") from e
    warnings: list[str] = []
    _unknown("", data, {"version", "setup", "checks"}, warnings)
    if "version" in data and (isinstance(data["version"], bool) or data["version"] != 1):
        raise ConfigError("version must be 1 (the only version Kiln understands)")
    cfg = RepoConfig()
    if "setup" in data:
        t = _table("setup", data["setup"])
        _unknown("setup", t, {"run", "watch", "timeout"}, warnings)
        run = _command("setup.run", t.get("run", ""))
        watch = None
        if "watch" in t:
            watch = _strings("setup.watch", t["watch"], MAX_WATCH)
            for p in watch:
                if not BASE_FILE_RE.fullmatch(p):
                    raise ConfigError(f"setup.watch: {p!r} isn't a file path in the repository (no patterns, "
                                      "no leading /, no ..)")
        timeout = _int("setup.timeout", t.get("timeout", SETUP_TIMEOUT), 10, SETUP_TIMEOUT_MAX)
        if run:
            cfg.setup = Setup(run, watch, timeout)
        elif "watch" in t or "timeout" in t:
            raise ConfigError("setup.run is missing (setup.watch and setup.timeout need it)")
    if "checks" in data:
        t = _table("checks", data["checks"])
        _unknown("checks", t, {"run", "fast", "protected", "coverage"}, warnings)
        cfg.checks = _command("checks.run", t.get("run", ""))
        cfg.fast = _command("checks.fast", t.get("fast", ""))
        if "protected" in t:
            patterns = _strings("checks.protected", t["protected"], MAX_PATTERNS)
            if any("\n" in p for p in patterns):
                raise ConfigError("checks.protected: one pattern per string")
            try:
                cfg.protected = parse_patterns("\n".join(patterns))
            except ValueError as e:
                raise ConfigError(f"checks.protected: {e}") from e
        if "coverage" in t:
            c = _table("checks.coverage", t["coverage"])
            _unknown("checks.coverage", c, {"run", "file", "floor"}, warnings)
            cfg.coverage_run = _command("checks.coverage.run", c.get("run", ""))
            if not cfg.coverage_run:
                raise ConfigError("checks.coverage.run is missing (the command that writes the report)")
            f = c.get("file", "coverage.xml")
            if not isinstance(f, str) or not COVERAGE_FILE_RE.fullmatch(f) or ".." in f.split("/"):
                raise ConfigError("checks.coverage.file must be a path inside /workspace, such as coverage.xml")
            cfg.coverage_file = f
            cfg.coverage_floor = _int("checks.coverage.floor", c.get("floor", 80), 0, 100)
    return cfg, warnings


def stored(sb: Sandbox) -> dict[str, Any] | None:
    """What was read last (sandboxes.repo_config): where from, any error or warnings, and the config."""
    try:
        data = json.loads(sb.repo_config or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def config_of(sb: Sandbox) -> RepoConfig | None:
    """The config in force: None when there's no kiln.toml, or it has an error."""
    data = stored(sb)
    if not data or not data.get("found") or data.get("error") or not isinstance(data.get("config"), dict):
        return None
    try:
        return RepoConfig.from_dict(data["config"])
    except (TypeError, ValueError):
        return None


def _dump(cfg: RepoConfig) -> dict[str, Any]:
    d = asdict(cfg)
    if cfg.setup is None:
        d.pop("setup")
    return d


def refresh(db: Database, workspace: Any, sb: Sandbox, fetch: bool = False) -> dict[str, Any]:
    """Read kiln.toml from the base branch and store it. Raises WorkspaceError or BackendError
    when it can't be read; the copy read before stays in force then."""
    base = sb.base_branch
    if not base:
        raise WorkspaceError("The base branch isn't known yet: it is once the repository is cloned (at the "
                             "first run, or with Clone now), or set it below")
    if not sb.repo_url and (sb.state != "running" or not sb.container_id):
        raise WorkspaceError("Start the sandbox first: without a remote, kiln.toml is read from the sandbox's copy")
    got = workspace.read_base_file(sb, base, FILE, MAX_FILE, fetch=fetch)
    info: dict[str, Any] = {"found": got.data is not None, "branch": base, "commit": got.commit,
                            "origin": got.origin, "stale": got.stale, "read_at": time.time(),
                            "error": None, "warnings": [], "config": {}, "text": None}
    if got.data is not None:
        try:
            text = got.data.decode("utf-8")
        except UnicodeDecodeError:
            info["error"] = "kiln.toml isn't UTF-8 text"
        else:
            info["text"] = text
            try:
                cfg, info["warnings"] = parse(text)
                info["config"] = _dump(cfg)
            except ConfigError as e:
                info["error"] = str(e)
    db.update_sandbox(sb, repo_config=json.dumps(info))
    return info


@dataclass
class Effective:
    """The settings runs use, and where each comes from: "sandbox" (set in its Settings), "file"
    (kiln.toml), "default" or "" (not set)."""
    verify_cmd: str | None
    quality: Quality
    setup: Setup | None
    sources: dict[str, str]
    protected: list[tuple[str, str]]


def effective(sb: Sandbox) -> Effective:
    """A sandbox's setting beats kiln.toml, which beats the default. Protected patterns add up.
    Every run takes its checks and quality gates from here."""
    own = Quality.load(sb.quality)
    cfg = config_of(sb)
    data = stored(sb) or {}
    file = cfg or RepoConfig()
    sources: dict[str, str] = {}

    if sb.verify_cmd:
        verify, sources["checks"] = sb.verify_cmd, "sandbox"
    elif file.checks:
        verify, sources["checks"] = file.checks, "file"
    else:
        verify, sources["checks"] = None, ""

    q = Quality()
    if own.fast_cmd:
        q.fast_cmd, sources["fast"] = own.fast_cmd, "sandbox"
    elif file.fast:
        q.fast_cmd, sources["fast"] = file.fast, "file"
    else:
        sources["fast"] = ""
    # The report and floor belong to the command that writes the report, so they come with it.
    if own.coverage_cmd:
        q.coverage_cmd, q.coverage_file, q.coverage_floor = own.coverage_cmd, own.coverage_file, own.coverage_floor
        sources["coverage"] = "sandbox"
    elif file.coverage_run:
        q.coverage_cmd, q.coverage_file, q.coverage_floor = file.coverage_run, file.coverage_file, file.coverage_floor
        sources["coverage"] = "file"
    else:
        sources["coverage"] = ""

    protected: list[tuple[str, str]] = []
    seen: set[str] = set()
    defaults = [FILE] if data.get("found") else []
    for patterns, source in ((own.protected, "sandbox"), (file.protected, "file"), (defaults, "default")):
        for p in patterns:
            if p not in seen:
                seen.add(p)
                protected.append((p, source))
    q.protected = [p for p, _ in protected]
    sources["setup"] = "file" if file.setup else ""
    return Effective(verify, q, file.setup, sources, protected)


def describe(sb: Sandbox, db: Database) -> dict[str, Any]:
    """For the Settings tab: the file as read, each effective value with its source, and setup."""
    eff = effective(sb)
    own = Quality.load(sb.quality)
    cfg = config_of(sb) or RepoConfig()
    tpl = TEMPLATES.get(sb.template)
    hints = dict(tpl.quality_hints) if tpl else {}
    if tpl and tpl.check_hint:
        hints["checks"] = tpl.check_hint

    def entry(key: str, value: str, own_value: str, file_value: str) -> dict[str, Any]:
        return {"value": value, "source": eff.sources[key], "sandbox": own_value, "file": file_value,
                "hint": hints.get({"checks": "checks", "fast": "fast_cmd", "coverage": "coverage_cmd"}[key], "")}

    cov = entry("coverage", eff.quality.coverage_cmd, own.coverage_cmd, cfg.coverage_run)
    cov.update(report=eff.quality.coverage_file if eff.quality.coverage_cmd else "",
               floor=eff.quality.coverage_floor if eff.quality.coverage_cmd else None)
    data = stored(sb)
    if data:
        data = {k: v for k, v in data.items() if k != "config"}
    return {
        "file": data,
        "effective": {
            "checks": entry("checks", eff.verify_cmd or "", sb.verify_cmd or "", cfg.checks),
            "fast": entry("fast", eff.quality.fast_cmd, own.fast_cmd, cfg.fast),
            "coverage": cov,
            "protected": [{"pattern": p, "source": s} for p, s in eff.protected],
        },
        "setup": {
            "configured": eff.setup is not None,
            "run": eff.setup.run if eff.setup else "",
            "watch": eff.setup.watch if eff.setup else None,
            "default_watch": list(DEFAULT_WATCH),
            "timeout": eff.setup.timeout if eff.setup else SETUP_TIMEOUT,
            "done": bool(sb.setup_hash),
            "last": last_setup(db, sb.id),
        },
    }


def due(workspace: Any, sb: Sandbox) -> bool | None:
    """Whether setup would run before a run starting from what /workspace has checked out now;
    None when that can't be told (no setup, the sandbox stopped, nothing cloned yet)."""
    setup = effective(sb).setup
    if setup is None or sb.state != "running" or not sb.container_id:
        return None
    try:
        digest, _ = setup_hash(workspace, sb, setup, "HEAD")
    except (WorkspaceError, BackendError):
        return None
    return digest != sb.setup_hash


def ensure_schema(db: Database) -> None:
    if not getattr(db, "_repo_setup_ready", False):
        db.ensure(SCHEMA_SQL)
        db._repo_setup_ready = True  # type: ignore[attr-defined]


def last_setup(db: Database, sandbox_id: str) -> dict[str, Any] | None:
    ensure_schema(db)
    row = db.query_one("SELECT * FROM repo_setup WHERE sandbox_id = ?", (sandbox_id,))
    if row:
        row["timed_out"] = bool(row["timed_out"])
    return row


def setup_hash(workspace: Any, sb: Sandbox, setup: Setup, rev: str) -> tuple[str, list[str]]:
    """What setup depends on: its command, the watched files at `rev`, and the container (a new one
    has lost whatever setup installed outside /workspace). Also returns the watched files found."""
    ids = workspace.blob_ids(sb, rev, setup.watched())
    payload = json.dumps({"v": 1, "run": setup.run, "files": ids, "container": sb.container_id or ""},
                         sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest(), sorted(ids)


class SetupError(SandboxError):
    """Setup failed, so the agent didn't start."""


@dataclass
class SetupResult:
    passed: bool
    exit_code: int | None
    timed_out: bool
    cancelled: bool
    seconds: float
    tail: str


def setup_argv(command: str, timeout: int) -> list[str]:
    """Setup in its own session (so it can be killed as a whole, even after a Kiln restart),
    in a login shell like the agent's, in /workspace, ended by `timeout` inside the sandbox."""
    script = ('echo $$ > "$1"; cd /workspace || exit 1; '
              '/usr/bin/timeout -k 5 "$2" /bin/bash -lc "$3"; code=$?; rm -f "$1"; exit $code')
    return ["/usr/bin/setsid", "-w", "/bin/bash", "-c", script, "kiln-setup", PIDFILE, str(int(timeout)), command]


def kill_argv() -> list[str]:
    return ["sh", "-c", f'f={PIDFILE}; [ -f "$f" ] && pkill -KILL -s "$(cat "$f")"; rm -f "$f"; true']


class Setups:
    """Setup jobs of one RunManager: at most one per sandbox, a run's or one started from Settings."""

    def __init__(self) -> None:
        self.locks: dict[str, asyncio.Lock] = {}
        self.jobs: dict[str, SetupJob] = {}
        self.tasks: set[asyncio.Task] = set()
        self.busy: set[str] = set()  # sandboxes with setup started from Settings, from the click to the end

    def running(self, sandbox_id: str) -> bool:
        return sandbox_id in self.busy or sandbox_id in self.jobs or self.lock(sandbox_id).locked()

    def lock(self, sandbox_id: str) -> asyncio.Lock:
        return self.locks.setdefault(sandbox_id, asyncio.Lock())


def setups(manager: RunManager) -> Setups:
    s = manager.__dict__.get("_repo_setups")
    if s is None:
        s = manager.__dict__["_repo_setups"] = Setups()
    return s


class SetupJob:
    def __init__(self, manager: RunManager, sb: Sandbox) -> None:
        self.manager = manager
        self.sb = sb
        self.stream: Any = None
        self.cancelled = False
        self.can_send = False

    async def cancel(self) -> None:
        """Also what RunManager.cancel calls while a run is in its setup step."""
        self.cancelled = True
        try:
            await asyncio.to_thread(self.manager.sandboxes.backend.exec, self.sb.container_id or "", kill_argv(), 30)
        except BackendError:
            pass
        if self.stream is not None:
            self.stream.close()


async def run_setup(manager: RunManager, sb: Sandbox, setup: Setup, digest: str | None,
                    run: Run | None = None, reason: str = "") -> SetupResult:
    """Run the setup command now, recording it for the Settings tab and, for a run, in its log.
    Stores `digest` as the sandbox's setup hash when it passes. Call with the sandbox's lock held."""
    db = manager.db
    ensure_schema(db)
    redact = Redactor.from_settings()
    reg = setups(manager)
    job = SetupJob(manager, sb)
    reg.jobs[sb.id] = job
    if run is not None:
        manager._procs[run.id] = job  # so cancelling the run stops its setup
    t0 = time.time()
    db.execute("INSERT OR REPLACE INTO repo_setup (sandbox_id, state, run_id, command, reason, started_at, output) "
               "VALUES (?, 'running', ?, ?, ?, ?, '')", (sb.id, run.id if run else None, setup.run, reason, t0))
    out = bytearray()
    streamed = 0
    pending = bytearray()
    last_flush = time.monotonic()

    def flush(final: bool = False) -> None:
        nonlocal streamed, last_flush
        last_flush = time.monotonic()
        text = redact.text(out[-SETUP_OUTPUT:].decode("utf-8", "replace"))
        db.execute("UPDATE repo_setup SET output = ? WHERE sandbox_id = ?", (text, sb.id))
        if run is None or not pending:
            return
        chunk = bytes(pending)
        pending.clear()
        if streamed >= STREAM_LIMIT:
            return
        piece = chunk[:STREAM_LIMIT - streamed].decode("utf-8", "replace").rstrip()
        streamed += len(chunk)
        if piece:
            manager.emit(run, {"type": "log", "kind": "stdout", "text": piece})
        if streamed >= STREAM_LIMIT and not final:
            manager._sys(run, "Setup is still going; the end of its output is shown when it finishes")

    code: int | None = None
    timed_out = False
    backend = manager.sandboxes.backend
    try:
        await asyncio.to_thread(backend.exec, sb.container_id or "", kill_argv(), 30)  # left by a restart
        job.stream = await backend.exec_stream(sb.container_id or "", setup_argv(setup.run, setup.timeout), {})
        try:
            async with asyncio.timeout(setup.timeout + 30):
                async for _, data in job.stream.chunks():
                    out.extend(data)
                    pending.extend(data)
                    if len(out) > 2 * SETUP_OUTPUT:
                        del out[:len(out) - SETUP_OUTPUT]
                    if time.monotonic() - last_flush > 1.0 or len(pending) > 4096:
                        flush()
                code = None if job.cancelled else await job.stream.exit_code()
        except TimeoutError:
            timed_out = True
            await job.cancel()
            job.cancelled = False
    except BackendError as e:
        out.extend(f"\nCouldn't run setup: {e}\n".encode())
    finally:
        reg.jobs.pop(sb.id, None)
        if run is not None and manager._procs.get(run.id) is job:
            manager._procs.pop(run.id, None)
    flush(final=True)
    timed_out = timed_out or (code in (124, 137) and not job.cancelled)
    passed = code == 0 and not job.cancelled
    seconds = time.time() - t0
    state = "passed" if passed else "cancelled" if job.cancelled else "failed"
    from .verify import tail

    text = redact.text(tail(out.decode("utf-8", "replace"), TAIL))
    db.execute("UPDATE repo_setup SET state = ?, finished_at = ?, exit_code = ?, timed_out = ?, hash = ? "
               "WHERE sandbox_id = ?", (state, time.time(), code, int(timed_out), digest if passed else None, sb.id))
    if passed and digest:
        fresh = manager.sandboxes.get(sb.id)
        db.update_sandbox(fresh, setup_hash=digest)
        sb.setup_hash = digest
    if run is not None and not job.cancelled:
        manager.emit(run, {"type": "log", "kind": "check", "phase": "setup", "step": "setup", "passed": passed,
                           "exit_code": code, "timed_out": timed_out, "seconds": round(seconds, 1), "text": text})
    return SetupResult(passed, code, timed_out, job.cancelled, seconds, text)


def _why(files: list[str], previous: str | None) -> str:
    if not previous:
        return "it hasn't run in this sandbox yet"
    return "the command, " + (", ".join(files[:5]) if files else "the watched files") + " or the container changed"


async def before_run(manager: RunManager, sb: Sandbox, run: Run) -> None:
    """After the run's branch is checked out, before its agent starts: read kiln.toml from the
    base branch, give the run the effective settings, and run setup if it's due. Raises SetupError
    if setup fails, asyncio.CancelledError if the run was cancelled meanwhile."""
    db = manager.db
    before = stored(sb)
    try:
        info = await asyncio.to_thread(refresh, db, manager.workspace, sb)
    except (WorkspaceError, BackendError) as e:
        info = None
        if before and before.get("found"):
            manager._sys(run, f"Couldn't read kiln.toml from {sb.base_branch}, so the copy read earlier applies: {e}")
    if info and info["found"]:
        where = f"{info['branch']} at {info['commit'][:10]}" + (" (the remote couldn't be reached; the copy "
                                                                "fetched last time)" if info["stale"] else "")
        if info["error"]:
            manager._sys(run, f"kiln.toml on {where} has an error, so Kiln ignores it: {info['error']}")
        else:
            manager._sys(run, f"Using kiln.toml from {where}"
                         + "".join(f"\nkiln.toml: {w}" for w in info["warnings"]))
    eff = effective(sb)
    changes: dict[str, Any] = {}
    if eff.verify_cmd != run.verify_cmd:
        changes["verify_cmd"] = eff.verify_cmd
    if (q := eff.quality.dump()) != run.quality:
        changes["quality"] = q
    if changes:
        db.update_run(run, **changes)
    if eff.setup is not None:
        await ensure_setup(manager, sb, run, eff.setup)


async def ensure_setup(manager: RunManager, sb: Sandbox, run: Run, setup: Setup) -> None:
    """Run setup before `run`'s agent if the command or the watched files at its start changed."""
    reg = setups(manager)
    lock = reg.lock(sb.id)
    if lock.locked():
        manager._sys(run, "Waiting for the setup that's already running in this sandbox")
    async with lock:
        if run.id in manager._cancel_reason:
            raise asyncio.CancelledError
        digest, files = await asyncio.to_thread(setup_hash, manager.workspace, sb, setup, run.start_sha or "HEAD")
        previous = (manager.sandboxes.db.get_sandbox(sb.id) or sb).setup_hash
        if digest == previous:
            return
        why = _why(files, previous)
        manager._sys(run, f"Setting up before the agent starts ({why}): {setup.run}")
        res = await run_setup(manager, sb, setup, digest, run, why)
    if res.cancelled or run.id in manager._cancel_reason:
        raise asyncio.CancelledError
    if not res.passed:
        lines = "\n".join(res.tail.strip().splitlines()[-12:])
        how = f"took longer than {setup.timeout} s" if res.timed_out else f"failed (exit {res.exit_code})"
        raise SetupError(f"Setup {how}, so the agent didn't start. The end of its output:\n{lines}\n"
                         f"Fix the setup command in kiln.toml on {sb.base_branch}, or run it in the terminal and "
                         "choose Mark as done in Settings; then rerun.")


def _check_free(manager: RunManager, sb: Sandbox) -> None:
    if sb.state != "running" or not sb.container_id:
        raise InvalidTransition("Start the sandbox first")
    if active := manager.active_for(sb.id):
        raise InvalidTransition(f"Run {active.id} is going in this sandbox; setup runs before the next one if it's due")
    if setups(manager).running(sb.id):
        raise InvalidTransition("Setup is already running in this sandbox")


def start_now(manager: RunManager, sb: Sandbox) -> None:
    """Run setup now, from the Settings tab, on what /workspace has checked out (in the background)."""
    setup = effective(sb).setup
    if setup is None:
        raise InvalidTransition("kiln.toml on the base branch has no [setup] to run")
    _check_free(manager, sb)
    reg = setups(manager)
    reg.busy.add(sb.id)
    ensure_schema(manager.db)
    manager.db.execute("INSERT OR REPLACE INTO repo_setup (sandbox_id, state, command, reason, started_at, output) "
                       "VALUES (?, 'running', ?, 'started from Settings', ?, '')", (sb.id, setup.run, time.time()))

    async def go() -> None:
        try:
            async with reg.lock(sb.id):
                try:
                    digest, _ = await asyncio.to_thread(setup_hash, manager.workspace, sb, setup, "HEAD")
                except (WorkspaceError, BackendError):
                    digest = None  # e.g. nothing cloned yet: run it anyway, but don't count it as done
                await run_setup(manager, sb, setup, digest, None, "started from Settings")
        finally:
            reg.busy.discard(sb.id)

    task = asyncio.create_task(go())
    reg.tasks.add(task)
    task.add_done_callback(reg.tasks.discard)


async def stop(manager: RunManager, sandbox_id: str) -> bool:
    job = setups(manager).jobs.get(sandbox_id)
    if job is None:
        return False
    await job.cancel()
    return True


def interrupted(manager: RunManager, sandbox_id: str) -> None:
    """A setup recorded as running that no job of this process runs: Kiln restarted during it."""
    db = manager.db
    row = last_setup(db, sandbox_id)
    if row and row["state"] == "running" and not setups(manager).running(sandbox_id):
        db.execute("UPDATE repo_setup SET state = 'failed', finished_at = ?, output = output || ? "
                   "WHERE sandbox_id = ? AND state = 'running'",
                   (time.time(), "\n(Kiln restarted while setup ran)", sandbox_id))


async def mark_done(manager: RunManager, sb: Sandbox) -> str:
    """Count setup as done for what /workspace has checked out, e.g. after running it by hand."""
    setup = effective(sb).setup
    if setup is None:
        raise InvalidTransition("kiln.toml on the base branch has no [setup]")
    _check_free(manager, sb)
    try:
        digest, _ = await asyncio.to_thread(setup_hash, manager.workspace, sb, setup, "HEAD")
    except (WorkspaceError, BackendError) as e:
        raise SandboxError(f"Couldn't read the watched files: {e}") from e
    manager.db.update_sandbox(sb, setup_hash=digest)
    return digest
