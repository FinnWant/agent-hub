"""Claude accounts as lanes: up to two subscriptions, each sandbox's runs on one of them.

The plan's rule: lanes, not a pool. Anthropic's terms allow more than one subscription, and the
Claude Code legal page assumes "ordinary, individual usage". So Kiln never spreads one piece of
work across accounts or moves a run to the other account when one is at its limit. Each
sandbox names its account, and its runs use that one.

Hitting a limit pauses that lane:
  * the gateway records the rate-limit headers of each account's latest response
    (gateway_proxy.record_limits); a 429, or a unified status of "rejected", means the account is
    at its limit until the reset the headers name (else retry-after; else 5 minutes);
  * the account's running agents are held at the gateway (their requests wait) and their time
    limits stop;
  * no run starts on the account until the reset: new runs are refused with the time it lifts,
    and queued tasks wait instead of pausing the queue;
  * a run that ended because of the limit gets a task at the front of its sandbox's queue to
    continue it (same branch and agent session), so the work picks up at the reset by itself.

Usage per account is what the gateway metered for the account's runs (estimated at API prices,
see usage.py), over the last 5 hours and 7 days: the windows subscription limits work in.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from . import config
from .sandboxes import CapacityError, SandboxError
from .usage import RunUsage

if TYPE_CHECKING:
    from .db import Run
    from .runs import RunManager

log = logging.getLogger(__name__)

ACCOUNTS = ("1", "2")
DEFAULT_WAIT = 300          # seconds, when a limit names no reset
INTERVAL = 10               # seconds between checks
RESUME_PROMPT = ("[Kiln] Your Claude account's usage limit stopped you before you finished. It has reset "
                 "now: carry on where you stopped.")


def label(account: str) -> str:
    return f"Account {account}"


def _reset_time(value: str, now: float) -> float | None:
    """A reset header: Unix seconds (or ms), seconds from now, or an ISO time."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        n = float(value)
    except ValueError:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    if n > 1e12:
        return n / 1000
    if n > 1e9:
        return n
    return now + n


def limit_until(status: dict[str, Any] | None, now: float | None = None) -> float | None:
    """When the account's limit lifts, from its latest status record; None: not limited."""
    if not status:
        return None
    now = time.time() if now is None else now
    headers = {str(k).lower(): str(v) for k, v in (status.get("h") or {}).items()}
    t = float(status.get("t") or now)
    rejected = headers.get("anthropic-ratelimit-unified-status", "").lower() == "rejected"
    if status.get("s") != 429 and not rejected:
        return None
    until = (_reset_time(headers.get("anthropic-ratelimit-unified-reset", ""), t)
             or _reset_time(headers.get("retry-after", ""), t) or t + DEFAULT_WAIT)
    return until if until > now else None


def utilization(status: dict[str, Any] | None) -> dict[str, float]:
    """Utilization figures the headers report (0..1), by header name minus the common prefix."""
    out: dict[str, float] = {}
    for k, v in ((status or {}).get("h") or {}).items():
        k = str(k).lower()
        if "utilization" in k:
            try:
                out[k.removeprefix("anthropic-ratelimit-unified-")] = float(v)
            except ValueError:
                pass
    return out


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%a %H:%M")


class Lanes:
    def __init__(self, manager: RunManager) -> None:
        self.m = manager
        self.status: dict[str, dict[str, Any] | None] = {}
        self.until: dict[str, float | None] = {}
        self.held: dict[str, str] = {}     # run id -> account, held for the account's limit
        self.lane_stopped: set[str] = set()  # runs that ended because their account hit its limit
        self._notified: dict[str, float] = {}

    # ---- queries -------------------------------------------------------------

    @staticmethod
    def configured() -> list[str]:
        return [a for a in ACCOUNTS if a in config.settings.claude_tokens]

    def account_of(self, sandbox) -> str:
        return sandbox.account or "1"

    def limited_until(self, account: str) -> float | None:
        until = self.until.get(account)
        return until if until and until > time.time() else None

    def check_start(self, account: str) -> None:
        """Raise unless a run may start on the account now."""
        if config.settings.demo_mode:
            return
        if account not in ACCOUNTS:
            raise SandboxError(f"Unknown Claude account {account!r}")
        tokens = config.settings.claude_tokens
        if tokens and account not in tokens:  # (none at all: the runner's own problem() says so)
            raise SandboxError(f"{label(account)} has no Claude token. On the server run "
                               f"`python -m app.set_secret {'claude' if account == '1' else 'claude2'}`, "
                               "or pick the other account in the sandbox's settings.")
        if until := self.limited_until(account):
            raise CapacityError([f"{label(account)} is at its usage limit until {_clock(until)}. Queue the task "
                                 "to start it then, or switch the sandbox to another account."])

    def _gateway(self):
        runner = self.m.runners.get("claude-code")
        if runner is None or not getattr(runner, "via_gateway", False):
            return None
        return getattr(runner, "gateway", None)

    # ---- the loop ------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001  (the gateway may be restarting)
                log.warning("checking the Claude accounts failed", exc_info=True)
            await asyncio.sleep(INTERVAL)

    async def tick(self) -> None:
        gw = self._gateway()
        if gw is None:
            return
        freed = False
        for account in self.configured():
            status = await asyncio.to_thread(gw.account_status, account)
            before = self.limited_until(account)
            self.status[account] = status
            self.until[account] = limit_until(status)
            after = self.limited_until(account)
            if after and not before:
                self._limit_hit(account, after)
            elif before and not after:
                freed = True
        await self._apply(gw)
        if freed:
            await self.m.queue.kick_all()

    def _limit_hit(self, account: str, until: float) -> None:
        log.info("Claude account %s is at its usage limit until %s", account, _clock(until))
        if self.m.owner.notify and self._notified.get(account) != until:
            self._notified[account] = until
            self.m.owner.notify({"kind": "account.limit", "title": f"{label(account)} is at its usage limit",
                                 "body": f"Its runs are paused until {_clock(until)}, then carry on by themselves.",
                                 "url": "/settings"})

    async def _apply(self, gw) -> None:
        """Hold the running agents of limited accounts; release them once the limit lifts."""
        active = {}
        for run_id in list(self.m._procs):
            run = self.m.db.get_run(run_id)
            if run is not None and run.active:
                active[run_id] = run
        for run_id, run in active.items():
            account = run.account or "1"
            until = self.limited_until(account)
            if until and run_id not in self.held:
                _, digest = self.m._gateway_for(run, self.m._procs.get(run_id))
                if digest:
                    await asyncio.to_thread(gw.hold, digest, True, "lane")
                self.held[run_id] = account
                self.m.pause_clock(run, +1)
                self.m._sys(run, f"{label(account)} is at its usage limit: the agent is paused until "
                                 f"{_clock(until)} (its time limit is paused too)")
        for run_id, account in list(self.held.items()):
            run = active.get(run_id)
            if run is not None and self.limited_until(account):
                continue
            del self.held[run_id]
            if run is None:
                continue  # it ended; its key (and hold) went with it
            _, digest = self.m._gateway_for(run, self.m._procs.get(run_id))
            if digest:
                await asyncio.to_thread(gw.hold, digest, False, "lane")
            self.m.pause_clock(run, -1)
            self.m._sys(run, f"{label(account)}'s usage limit has reset: the agent carries on")

    # ---- runs that the limit stopped -------------------------------------------

    async def run_ended(self, run: Run) -> bool:
        """After a run ends: if its account hit its limit during the run and the run didn't
        succeed, queue a task to continue it at the front of the queue. True if it did."""
        self.held.pop(run.id, None)
        account = run.account or "1"
        if run.state == "failed" and run.runner == "claude-code" and (gw := self._gateway()) is not None:
            try:  # the latest status, not the last tick's: the limit may be seconds old
                self.status[account] = await asyncio.to_thread(gw.account_status, account)
                self.until[account] = limit_until(self.status[account])
            except Exception:  # noqa: BLE001
                log.warning("couldn't read the status of Claude account %s", account, exc_info=True)
        status = self.status.get(account)
        if run.state != "failed" or not status or not self.limited_until(account):
            return False
        if float(status.get("t") or 0) < (run.started_at or 0):
            return False
        try:
            self.m.queue.add(run.sandbox_id, prompt=RESUME_PROMPT, runner=run.runner, timeout=run.timeout,
                             max_turns=run.max_turns, continue_previous=True, ip="system")
        except SandboxError as e:
            self.m._sys(run, f"Stopped by {label(account)}'s usage limit; couldn't queue its continuation: {e}")
            return False
        items = self.m.db.queued_tasks(run.sandbox_id)
        if items:
            self.m.db.set_queued_position(items[-1]["id"], min(t["position"] for t in items) - 1)
        self.lane_stopped.add(run.id)
        self.m._sys(run, f"Stopped by {label(account)}'s usage limit. It continues by itself at "
                         f"{_clock(self.limited_until(account) or time.time())} (queued first).")
        return True

    # ---- for the API -----------------------------------------------------------

    def summary(self) -> list[dict[str, Any]]:
        now = time.time()
        windows = {"5h": now - 5 * 3600, "7d": now - 7 * 86400}
        runs = self.m.db.runs_started_since(windows["7d"])
        sandboxes = {sb.id: sb for sb in self.m.db.list_sandboxes()}
        out = []
        for account in ACCOUNTS:
            mine = [r for r in runs if (r.account or "1") == account]
            usage = {}
            for name, since in windows.items():
                total = {"runs": 0, "requests": 0, "input": 0, "output": 0, "cache_read": 0, "cost_est": 0.0}
                for r in mine:
                    if (r.started_at or 0) < since:
                        continue
                    u = RunUsage.load(r.usage)
                    total["runs"] += 1
                    total["requests"] += u.requests
                    total["input"] += u.input + u.cache_write
                    total["output"] += u.output
                    total["cache_read"] += u.cache_read
                    total["cost_est"] += u.cost
                total["cost_est"] = round(total["cost_est"], 2)
                usage[name] = total
            status = self.status.get(account)
            out.append({
                "id": account, "label": label(account),
                "configured": account in config.settings.claude_tokens,
                "limited_until": self.limited_until(account),
                "utilization": utilization(status),
                "checked_at": status.get("t") if status else None,
                "usage": usage,
                "running": sum(1 for r in mine if r.active),
                "sandboxes": [{"id": sb.id, "name": sb.name} for sb in sandboxes.values()
                              if self.account_of(sb) == account],
            })
        return out
