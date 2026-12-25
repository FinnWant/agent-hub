"""Sandbox lifecycle: state machine, capacity checks, and auditing around the backend."""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable

from . import config
from .capacity import HostState, start_blockers
from .db import Database, Sandbox
from .docker_backend import Backend, BackendError, ExecResult
from .templates import TEMPLATES

log = logging.getLogger(__name__)

# creating → running → stopped → destroyed, plus error. Destroyed is terminal.
TRANSITIONS: dict[str, set[str]] = {
    "creating": {"running", "error", "destroyed"},
    "running": {"stopped", "error", "destroyed"},
    "stopped": {"running", "error", "destroyed"},
    "error": {"running", "stopped", "destroyed"},
    "destroyed": set(),
}


class SandboxError(Exception):
    status_code = 400


class NotFound(SandboxError):
    status_code = 404


class InvalidTransition(SandboxError):
    status_code = 409


class CapacityError(SandboxError):
    status_code = 409

    def __init__(self, reasons: list[str]) -> None:
        super().__init__(" ".join(reasons))
        self.reasons = reasons


class UnavailableError(SandboxError):
    status_code = 503


def check_transition(current: str, new: str) -> None:
    if new not in TRANSITIONS.get(current, set()):
        raise InvalidTransition(f"Can't go from {current} to {new}")


class SandboxService:
    def __init__(self, db: Database, backend: Backend,
                 host_state: Callable[[], HostState] = HostState.read) -> None:
        self.db = db
        self.backend = backend
        self.host_state = host_state
        # Serialises capacity check + start so two requests can't both squeeze past a cap.
        self._lock = threading.Lock()
        self._term_lock = threading.Lock()
        self.open_terminals = 0
        # Called (from any thread) when a sandbox dies on its own: OOM, crash, removed outside.
        self.on_problem: Callable[[Sandbox, str], None] | None = None
        self._stopping: set[str] = set()  # sandboxes you're stopping/destroying: not a problem

    def get(self, sandbox_id: str) -> Sandbox:
        sb = self.db.get_sandbox(sandbox_id)
        if sb is None or sb.state == "destroyed":
            raise NotFound("No such sandbox")
        return self.sync(sb)

    def list(self) -> list[Sandbox]:
        return [self.sync(sb) for sb in self.db.list_sandboxes()]

    def running(self) -> list[Sandbox]:
        return [sb for sb in self.db.list_sandboxes() if sb.state == "running"]

    def sync(self, sb: Sandbox) -> Sandbox:
        """Reconcile stored state with the container (it may have exited or been OOM-killed)."""
        if sb.state not in ("running", "stopped") or not sb.container_id or sb.id in self._stopping:
            return sb
        try:
            status = self.backend.status(sb.container_id)
        except BackendError as e:
            log.warning("status check failed for %s: %s", sb.id, e)
            return sb
        if status == "running" and sb.state != "running":
            return self.db.update_sandbox(sb, state="running", error=None)
        if status in ("exited", "created", "dead") and sb.state == "running":
            info = self.backend.exit_info(sb.container_id)
            if info.get("oom"):
                why = f"Killed for using too much memory (limit {sb.memory / 2**30:.1f} GB)"
            else:
                why = f"Stopped unexpectedly (exit code {info.get('exit_code')})"
            self.db.update_sandbox(sb, state="stopped", error=why)
            self._problem(sb, why)
            return sb
        if status == "missing":
            self.db.update_sandbox(sb, state="error", error="Container no longer exists")
            self._problem(sb, "Container no longer exists")
        return sb

    def _problem(self, sb: Sandbox, why: str) -> None:
        if self.on_problem:
            try:
                self.on_problem(sb, why)
            except Exception:  # noqa: BLE001  (a notification must never break state tracking)
                log.exception("problem notification failed")

    def _free_preview_port(self) -> int | None:
        """Lowest port in the pool not held by a sandbox that still exists. None when previews
        are off or the pool is used up (the sandbox then works without a preview)."""
        if not config.settings.previews_enabled:
            return None
        used = {sb.preview_port for sb in self.db.list_sandboxes()}
        try:
            used |= self.backend.published_ports()
        except Exception:  # noqa: BLE001  (Docker trouble shows up at create; don't fail here)
            log.warning("couldn't list published ports", exc_info=True)
        return next((p for p in config.settings.preview_ports if p not in used), None)

    def blockers(self, memory: int, exclude: str | None = None) -> list[str]:
        running = [sb.memory for sb in self.running() if sb.id != exclude]
        return start_blockers(memory, running, self.host_state())

    def create(self, *, name: str, template: str, repo_url: str | None, base_branch: str | None,
               memory: int | None, cpus: float | None, ip: str) -> Sandbox:
        s = config.settings
        tpl = TEMPLATES[template]
        memory = memory or s.default_sandbox_memory
        cpus = cpus or s.default_sandbox_cpus
        if memory > s.max_sandbox_memory:
            raise SandboxError(f"Memory is capped at {s.max_sandbox_memory // 2**20} MiB per sandbox")
        if cpus > s.max_sandbox_cpus:
            raise SandboxError(f"CPUs are capped at {s.max_sandbox_cpus:g} per sandbox")
        if not self.backend.image_exists(tpl.image):
            raise UnavailableError(f"Image {tpl.image} isn't built. Run deploy/install.sh.")

        with self._lock:
            reasons = self.blockers(memory)
            if reasons:
                self.db.audit(ip, "sandbox.create", None, ok=False, detail={"name": name, "blocked": reasons})
                raise CapacityError(reasons)
            sid = secrets.token_hex(6)
            sb = Sandbox(id=sid, name=name, template=template, volume=f"ah-{sid}", memory=memory,
                         cpus=cpus, repo_url=repo_url, base_branch=base_branch,
                         preview_port=self._free_preview_port())
            self.db.insert_sandbox(sb)
            try:
                cid = self.backend.create(sb, tpl)
                self.db.update_sandbox(sb, container_id=cid)
                self.backend.start(cid)
                self.db.update_sandbox(sb, state="running")
            except Exception as e:  # leave a visible error row rather than half-created junk
                log.exception("create failed for %s", sid)
                self.db.update_sandbox(sb, state="error", error=str(e)[:500])
                self.db.audit(ip, "sandbox.create", sid, ok=False, detail={"name": name, "error": str(e)[:200]})
                return sb
        self.db.audit(ip, "sandbox.create", sid, detail={"name": name, "template": template,
                                                         "memory": memory, "cpus": cpus})
        return sb

    def start(self, sandbox_id: str, ip: str) -> Sandbox:
        sb = self.get(sandbox_id)
        if sb.state == "running":
            return sb
        check_transition(sb.state, "running")
        if not sb.container_id:
            raise InvalidTransition("Sandbox has no container; destroy it and create a new one")
        with self._lock:
            reasons = self.blockers(sb.memory, exclude=sb.id)
            if reasons:
                self.db.audit(ip, "sandbox.start", sb.id, ok=False, detail={"blocked": reasons})
                raise CapacityError(reasons)
            try:
                self.backend.start(sb.container_id)
            except BackendError as e:
                self.db.update_sandbox(sb, state="error", error=str(e)[:500])
                self.db.audit(ip, "sandbox.start", sb.id, ok=False, detail={"error": str(e)[:200]})
                raise SandboxError(str(e)) from e
            self.db.update_sandbox(sb, state="running", error=None)
        self.db.audit(ip, "sandbox.start", sb.id)
        return sb

    def stop(self, sandbox_id: str, ip: str) -> Sandbox:
        sb = self.get(sandbox_id)
        if sb.state == "stopped":
            return sb
        check_transition(sb.state, "stopped")
        self._stopping.add(sb.id)
        try:
            if sb.container_id:
                self.backend.stop(sb.container_id)
            self.db.update_sandbox(sb, state="stopped", error=None)
        finally:
            self._stopping.discard(sb.id)
        self.db.audit(ip, "sandbox.stop", sb.id)
        return sb

    def destroy(self, sandbox_id: str, ip: str) -> None:
        sb = self.get(sandbox_id)
        check_transition(sb.state, "destroyed")
        self._stopping.add(sb.id)
        try:
            self.backend.remove(sb.container_id, sb.volume)
            self.db.update_sandbox(sb, state="destroyed", container_id=None)
        finally:
            self._stopping.discard(sb.id)
        self.db.audit(ip, "sandbox.destroy", sb.id, detail={"name": sb.name})

    def exec(self, sandbox_id: str, cmd: str | list[str], timeout: int | None, ip: str) -> ExecResult:
        s = config.settings
        sb = self.get(sandbox_id)
        if sb.state != "running" or not sb.container_id:
            raise InvalidTransition("Sandbox is not running")
        timeout = min(timeout or s.exec_timeout_default, s.exec_timeout_max)
        shown = cmd if isinstance(cmd, str) else " ".join(cmd)
        try:
            result = self.backend.exec(sb.container_id, cmd, timeout)
        except BackendError as e:
            self.db.audit(ip, "sandbox.exec", sb.id, ok=False, detail={"cmd": shown[:200], "error": str(e)[:200]})
            raise SandboxError(str(e)) from e
        self.db.audit(ip, "sandbox.exec", sb.id, ok=result.exit_code == 0,
                      detail={"cmd": shown[:200], "exit_code": result.exit_code})
        return result

    def update_settings(self, sandbox_id: str, ip: str, *, allow_push: bool | None = None,
                        verify_cmd: str | None = None, budget_usd: float | None = None,
                        approval_rules: str | None = None, base_branch: str | None = None,
                        account: str | None = None, quality: dict | None = None,
                        team: bool | None = None, follow_prs: bool | None = None,
                        take_issues: bool | None = None) -> Sandbox:
        """verify_cmd: None leaves it, "" removes the checks. quality: the fields given change
        (protected is text, one pattern per line)."""
        sb = self.get(sandbox_id)
        changes: dict = {}
        if allow_push is not None and allow_push != sb.allow_push:
            changes["allow_push"] = allow_push
        if verify_cmd is not None and (verify_cmd.strip() or None) != sb.verify_cmd:
            changes["verify_cmd"] = verify_cmd.strip() or None
        if budget_usd is not None and (budget_usd or None) != sb.budget_usd:
            changes["budget_usd"] = round(budget_usd, 2) or None
        if approval_rules is not None and (approval_rules.strip() or None) != sb.approval_rules:
            changes["approval_rules"] = approval_rules.strip() or None
        if base_branch is not None and (base_branch.strip() or None) != sb.base_branch:
            b = base_branch.strip()
            if b and (".." in b or b.endswith((".", "/", ".lock")) or "//" in b):
                raise SandboxError(f"Not a valid branch name: {b!r}")
            changes["base_branch"] = b or None
        if account is not None and account != (sb.account or "1"):
            if account not in config.settings.claude_tokens and not config.settings.demo_mode:
                raise SandboxError(f"Claude account {account} has no token configured on the server")
            changes["account"] = account
        if team is not None and team != sb.team:
            changes["team"] = team
        if follow_prs is not None and follow_prs != sb.follow_prs:
            changes["follow_prs"] = follow_prs
        if take_issues is not None and take_issues != sb.take_issues:
            changes["take_issues"] = take_issues
        if quality:
            from dataclasses import replace

            from .quality import Quality, parse_patterns

            q = Quality.load(sb.quality)
            fields = {k: v for k, v in quality.items() if v is not None}
            try:
                if "protected" in fields:
                    fields["protected"] = parse_patterns(fields["protected"])
            except ValueError as e:
                raise SandboxError(str(e)) from e
            for k in ("fast_cmd", "coverage_cmd", "coverage_file"):
                if k in fields:
                    fields[k] = fields[k].strip()
            if fields.get("coverage_file") == "":
                fields["coverage_file"] = "coverage.xml"
            if (cf := fields.get("coverage_file")) and (cf.startswith("/") or ".." in cf.split("/")):
                raise SandboxError("The coverage report must be a path inside /workspace")
            new = replace(q, **fields)
            if new != q:
                changes["quality"] = new.dump()
        if changes:
            self.db.update_sandbox(sb, **changes)
            self.db.audit(ip, "sandbox.settings", sb.id, detail=changes)
        return sb

    def reserve_terminal(self, sandbox_id: str, ip: str) -> Sandbox:
        """Check the sandbox can take a shell and claim one of the global terminal slots.
        Pair every successful call with `release_terminal()`."""
        sb = self.get(sandbox_id)
        if sb.state != "running" or not sb.container_id:
            raise InvalidTransition("Sandbox is not running")
        limit = config.settings.max_terminals
        with self._term_lock:
            if self.open_terminals >= limit:
                self.db.audit(ip, "terminal.open", sb.id, ok=False, detail={"error": "too many terminals"})
                raise CapacityError([f"At most {limit} terminals can be open at once. Close one first."])
            self.open_terminals += 1
        return sb

    def release_terminal(self) -> None:
        with self._term_lock:
            self.open_terminals = max(0, self.open_terminals - 1)

    def reconcile_on_startup(self) -> None:
        """A crash mid-create leaves rows in 'creating'; mark them so the user can destroy them."""
        for sb in self.db.list_sandboxes():
            if sb.state == "creating":
                self.db.update_sandbox(sb, state="error", error="Interrupted while creating")
