"""Runtime configuration, loaded from environment variables / a .env file."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def parse_size(value: str | int) -> int:
    """'2g' -> bytes. Accepts plain integers (bytes) and k/m/g suffixes (binary units)."""
    if isinstance(value, int):
        return value
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgb]?)i?b?\s*", str(value).lower())
    if not m:
        raise ValueError(f"Invalid size: {value!r} (use e.g. 512m or 2g)")
    return int(float(m.group(1)) * _UNITS[m.group(2)])


def format_size(n: int) -> str:
    for unit, factor in (("g", 1024**3), ("m", 1024**2), ("k", 1024)):
        if n >= factor and n % factor == 0:
            return f"{n // factor}{unit}"
    return str(n)


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value else default


def _float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value else default


def _size(name: str, default: str) -> int:
    return parse_size(os.getenv(name) or default)


def _list(name: str, default: str) -> list[str]:
    return [p.strip() for p in (os.getenv(name) or default).split(",") if p.strip()]


@dataclass(frozen=True)
class Settings:
    # Network. Each host is bound with IP_FREEBIND, so the Tailscale IP may come up after us.
    bind_hosts: list[str] = field(default_factory=lambda: _list("BIND_HOSTS", "127.0.0.1"))
    port: int = _int("PORT", 8090)
    # The address you open Kiln at, when it sits behind HTTPS (`tailscale serve`), e.g.
    # https://myserver.tailnet.ts.net. Enables Secure cookies, the installable app and Web Push.
    public_url: str = os.getenv("PUBLIC_URL", "").rstrip("/")
    # Host names Kiln answers to besides PUBLIC_URL's, BIND_HOSTS and localhost (comma-separated).
    extra_allowed_hosts: list[str] = field(default_factory=lambda: _list("ALLOWED_HOSTS", ""))
    # Behind `tailscale serve` (requests arrive from 127.0.0.1): take the client's address from
    # X-Forwarded-For and its Tailscale login from Tailscale-User-Login (Serve strips forged ones).
    trust_proxy: bool = _bool("TRUST_PROXY", False)

    preview_port_range: str = os.getenv("PREVIEW_PORT_RANGE", "8200-8299")
    # Previews are published on this address only (the Tailscale IP; never 0.0.0.0) ...
    preview_bind: str = os.getenv("PREVIEW_BIND", "")
    # ... and linked by this hostname (MagicDNS), which must differ from the one you use for
    # Kiln: browsers send cookies to every port of a host, so a preview on the same host
    # would receive the session cookie. Logins on this hostname are refused.
    preview_host: str = os.getenv("PREVIEW_HOST", "")

    # Docker: the agenthub user's rootless daemon.
    docker_host: str = os.getenv("DOCKER_HOST", "")
    network_name: str = os.getenv("SANDBOX_NETWORK", "agent-sandboxes")
    image_version: str = os.getenv("IMAGE_VERSION", "4")
    container_runtime: str = os.getenv("CONTAINER_RUNTIME", "")

    # Auth. Everything stays locked until both are set (python -m app.set_password).
    admin_password_hash: str = os.getenv("ADMIN_PASSWORD_HASH", "")
    session_secret: str = os.getenv("SESSION_SECRET", "")
    session_days: int = _int("SESSION_DAYS", 7)

    # Capacity: protects everything else on the host (Minecraft first).
    max_concurrent_sandboxes: int = _int("MAX_CONCURRENT_SANDBOXES", 2)
    default_sandbox_memory: int = _size("DEFAULT_SANDBOX_MEMORY", "2g")
    max_sandbox_memory: int = _size("MAX_SANDBOX_MEMORY", "4g")
    total_sandbox_memory: int = _size("TOTAL_SANDBOX_MEMORY", "6g")
    memory_reserve: int = _size("MEMORY_RESERVE", "3g")
    default_sandbox_cpus: float = _float("DEFAULT_SANDBOX_CPUS", 2)
    max_sandbox_cpus: float = _float("MAX_SANDBOX_CPUS", 4)
    pids_limit: int = _int("SANDBOX_PIDS_LIMIT", 512)
    min_free_disk: int = _size("MIN_FREE_DISK", "15g")
    # Below this much free disk, running sandboxes are stopped so a runaway agent can't fill
    # the disk the rest of the server (Minecraft, ...) needs.
    disk_emergency_free: int = _size("DISK_EMERGENCY_FREE", "5g")
    disk_path: str = os.getenv("DISK_CHECK_PATH", "/")
    # Kernel OOM killer picks sandboxes before anything else (rootless may only raise it).
    oom_score_adj: int = _int("SANDBOX_OOM_SCORE_ADJ", 800)
    # Disk I/O throttling (needs the cgroup io controller delegated). Empty device = off.
    io_device: str = os.getenv("SANDBOX_IO_DEVICE", "")
    io_read_bps: int = _size("SANDBOX_IO_READ_BPS", "200m")
    io_write_bps: int = _size("SANDBOX_IO_WRITE_BPS", "100m")

    stats_interval: int = _int("STATS_INTERVAL", 15)               # seconds, memory use
    workspace_size_interval: int = _int("WORKSPACE_SIZE_INTERVAL", 300)  # seconds, du of /workspace

    exec_timeout_default: int = _int("EXEC_TIMEOUT_DEFAULT", 60)
    exec_timeout_max: int = _int("EXEC_TIMEOUT_MAX", 600)
    exec_output_limit: int = _int("EXEC_OUTPUT_LIMIT", 64 * 1024)

    # Browser terminals (docker exec with a TTY, one shell per WebSocket)
    max_terminals: int = _int("MAX_TERMINALS", 4)
    terminal_idle_timeout: int = _int("TERMINAL_IDLE_TIMEOUT", 3600)

    run_timeout_default: int = _int("RUN_TIMEOUT_DEFAULT", 30 * 60)
    # Checks (a sandbox's verify command): how long one may take, and how many times a run's
    # agent is sent back to fix failing checks before it may stop anyway.
    verify_timeout: int = _int("VERIFY_TIMEOUT", 10 * 60)
    verify_max_repairs: int = _int("VERIFY_MAX_REPAIRS", 3)
    # Quality gates: how long a fast check after an edit may take, and in how many
    # runs the same problem must come up before it counts as recurring (and the owner is asked
    # to turn it into a check).
    fast_check_timeout: int = _int("FAST_CHECK_TIMEOUT", 60)
    correction_threshold: int = _int("CORRECTION_THRESHOLD", 2)
    # Owner requests: how long an approval waits before it is denied, how long a run
    # over its budget waits before it is stopped, how long `kiln-ask` waits before the agent
    # carries on (a later answer arrives as a message), and how often usage is read.
    approval_timeout: int = _int("APPROVAL_TIMEOUT", 10 * 60)
    budget_wait: int = _int("BUDGET_WAIT", 30 * 60)
    ask_wait: int = _int("ASK_WAIT", 90)
    meter_interval: float = float(os.getenv("METER_INTERVAL", "3"))
    # Checkpoints (snapshots of the work while a run goes): at most this often, plus shortly
    # after the agent edits files.
    checkpoint_interval: float = float(os.getenv("CHECKPOINT_INTERVAL", "60"))
    checkpoint_debounce: float = float(os.getenv("CHECKPOINT_DEBOUNCE", "15"))
    # Loop breaker: the same failing tool call this many times among the last LOOP_WINDOW calls.
    loop_repeats: int = _int("LOOP_REPEATS", 3)
    loop_window: int = _int("LOOP_WINDOW", 10)
    run_timeout_max: int = _int("RUN_TIMEOUT_MAX", 4 * 60 * 60)
    run_max_turns_default: int = _int("RUN_MAX_TURNS_DEFAULT", 50)
    run_max_turns_max: int = _int("RUN_MAX_TURNS_MAX", 500)
    run_max_events: int = _int("RUN_MAX_EVENTS", 20_000)  # per run; later output is dropped
    agent_model: str = os.getenv("AGENT_MODEL", "")  # empty = the CLI's default model
    # Teams: the lead's model and effort ("" = the CLI's default), and the helpers' models.
    team_lead_model: str = os.getenv("TEAM_LEAD_MODEL", "opus")
    team_lead_effort: str = os.getenv("TEAM_LEAD_EFFORT", "")
    team_scout_model: str = os.getenv("TEAM_SCOUT_MODEL", "haiku")
    team_reviewer_model: str = os.getenv("TEAM_REVIEWER_MODEL", "sonnet")
    # Missions: builders' model, how many at once, how many tasks a plan may have
    # and from how many tasks the owner approves the plan first.
    team_builder_model: str = os.getenv("TEAM_BUILDER_MODEL", "sonnet")
    # A mission's lead runs while its builders do: planning, builders, merges and a final review all
    # count against one clock, so it gets more time than a single run.
    mission_timeout_default: int = _int("MISSION_TIMEOUT_DEFAULT", 2 * 60 * 60)
    # Attachments: screenshots and plain-text files sent with a prompt
    upload_max_image: int = _int("UPLOAD_MAX_IMAGE", 20 * 2**20)     # bytes, before the image is rebuilt
    upload_max_text: int = _int("UPLOAD_MAX_TEXT", 1 * 2**20)        # bytes
    upload_max_pending: int = _int("UPLOAD_MAX_PENDING", 40)         # uploaded but not yet sent with a request
    upload_ttl: int = _int("UPLOAD_TTL", 24 * 60 * 60)               # unsent uploads are deleted after this
    run_max_attachments: int = _int("RUN_MAX_ATTACHMENTS", 10)
    tidy_archive_days: int = _int("TIDY_ARCHIVE_DAYS", 30)          # Tidy up offers to archive older runs
    housekeeping_interval: int = _int("HOUSEKEEPING_INTERVAL", 60 * 60)  # seconds; 0: no background pass
    background_jobs: bool = _bool("BACKGROUND_JOBS", True)  # schedules, following PRs, taking issues
    # Following pull requests: how often (seconds) their state, checks and reviews are read, and how
    # many fixes Kiln queues for one pull request before it leaves it to you.
    pr_poll_interval: int = _int("PR_POLL_INTERVAL", 120)
    pr_max_fixes: int = _int("PR_MAX_FIXES", 3)
    issue_poll_interval: int = _int("ISSUE_POLL_INTERVAL", 300)  # seconds, for sandboxes that take issues
    mission_max_builders: int = _int("MISSION_MAX_BUILDERS", 3)
    mission_max_tasks: int = _int("MISSION_MAX_TASKS", 12)
    mission_plan_gate: int = _int("MISSION_PLAN_GATE", 3)
    # Attempts: agents given the same prompt at once, in one sandbox. Each gets a share of the
    # sandbox's memory, so a sandbox fits memory // attempt_memory of them.
    attempts_max: int = _int("ATTEMPTS_MAX", 4)
    attempt_memory: int = _size("ATTEMPT_MEMORY", "512m")
    # "gateway" (default): agents get a per-run key, the token stays in the Claude gateway.
    # "direct": the token itself goes into the sandbox (only if the gateway doesn't work for you).
    claude_token_mode: str = os.getenv("CLAUDE_TOKEN_MODE", "gateway")
    git_author_name: str = os.getenv("AGENT_GIT_NAME", "Kiln")
    git_author_email: str = os.getenv("AGENT_GIT_EMAIL", "agent-hub@users.noreply.github.com")

    # Secrets (only in .env, mode 600; set with: python -m app.set_secret). Never sent to the
    # browser and redacted from every stored or streamed log. The Claude token is passed to the
    # agent process only; the GitHub token never enters a sandbox (clone/push happen host-side).
    claude_code_oauth_token: str = os.getenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    # A second Claude subscription (optional): another lane, never a pool. Each sandbox uses one
    # account; a run on an account at its usage limit waits for the reset, it never moves to the
    # other account.
    claude_code_oauth_token_2: str = os.getenv("CLAUDE_CODE_OAUTH_TOKEN_2", "")
    github_token: str = os.getenv("GITHUB_TOKEN", "")
    # Or a GitHub App (preferred; python -m app.set_github_app): Kiln makes a token per clone, push
    # or pull request, for that one repository, expiring within an hour.
    # GITHUB_APP_KEY is the app's private key, base64 of the .pem, on one line.
    github_app_id: str = os.getenv("GITHUB_APP_ID", "")
    github_app_key: str = os.getenv("GITHUB_APP_KEY", "")
    # How Merge merges a run's pull request on GitHub: squash, merge or rebase.
    merge_method: str = os.getenv("MERGE_METHOD", "squash")

    # Built web UI (frontend/dist); served at / when present.
    frontend_dir: Path = Path(os.getenv("FRONTEND_DIR", str(Path(__file__).resolve().parents[2] / "frontend" / "dist")))

    db_path: Path = Path(os.getenv("DB_PATH", "data/agent-hub.db")).expanduser()
    demo_mode: bool = _bool("DEMO_MODE", False)

    @property
    def claude_tokens(self) -> dict[str, str]:
        """Configured Claude accounts: id ("1", "2") -> token."""
        return {k: v for k, v in (("1", self.claude_code_oauth_token), ("2", self.claude_code_oauth_token_2)) if v}

    @property
    def https(self) -> bool:
        return self.public_url.startswith("https://")

    def host_allowed(self, host: str) -> bool:
        """Requests must name a host Kiln is meant to be reached at, so a web page can't reach it
        through a hostname of its own that resolves here (DNS rebinding)."""
        from urllib.parse import urlsplit

        name = host.rsplit(":", 1)[0] if host.count(":") <= 1 else host.rsplit("]:", 1)[0] + "]"
        name = name.strip("[]").lower().rstrip(".")
        allowed = {"localhost", "127.0.0.1", "::1", *self.bind_hosts, *self.extra_allowed_hosts,
                   self.preview_host, urlsplit(self.public_url).hostname or ""}
        allowed = {h.strip("[]").lower().rstrip(".") for h in allowed if h}
        return "0.0.0.0" in allowed or "::" in allowed or name in allowed

    @property
    def preview_ports(self) -> range:
        lo, _, hi = self.preview_port_range.partition("-")
        return range(int(lo), int(hi or lo) + 1)

    @property
    def previews_enabled(self) -> bool:
        return bool(self.preview_bind and self.preview_host)


settings = Settings()
