"""Keeps the real Claude token out of sandboxes.

A small `kiln-gateway` container (see gateway_proxy.py) holds the token. Each sandbox has its
own Docker network, and the gateway is attached to the network of a sandbox while it has a run,
reachable there as http://kiln-gateway:8080. Each run gets a random key that Kiln registers
with the gateway when the run starts and removes when it ends, so a key copied out of a
sandbox (or a process left running after its run) stops working at the end of the run.

Each key belongs to one Claude account (accounts.py); the gateway holds every configured
account's token and sends a key's requests with its account's token only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
from pathlib import Path
from typing import Any

from . import config
from .docker_backend import GATEWAY_LABEL, GATEWAY_NAME, GATEWAY_NETWORK, MANAGED_LABEL, Backend, BackendError
from .templates import TEMPLATES

log = logging.getLogger(__name__)

GATEWAY_PORT = 8080
GATEWAY_URL = f"http://{GATEWAY_NAME}:{GATEWAY_PORT}"
KEYS_DIR = "/keys"
USAGE_DIR = "/tmp/usage"   # gateway_proxy.py: <digest>.jsonl, one line per Messages API call
MAX_USAGE_READ = 256 * 1024
SOURCE = (Path(__file__).parent / "gateway_proxy.py").read_text()


def _is_digest(d: str) -> bool:
    return len(d) == 64 and all(c in "0123456789abcdef" for c in d)


def key_digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


HOLD_SUFFIX = {"owner": ".hold", "lane": ".hold-lane"}
ACCOUNT_ID = frozenset({"1", "2"})


def gateway_spec(tokens: dict[str, str]) -> dict[str, Any]:
    image = TEMPLATES["python"].image
    blob = json.dumps(tokens, sort_keys=True)
    # Changes to the tokens, the proxy code or the image replace the container.
    version = hashlib.sha256(f"{blob}\0{SOURCE}\0{image}".encode()).hexdigest()[:16]
    return {
        "image": image,
        "name": GATEWAY_NAME,
        "command": ["python3", "-I", "-c", SOURCE],
        "user": "agent",
        "environment": {"KILN_UPSTREAM_TOKENS": blob, "KILN_KEYS_DIR": KEYS_DIR,
                        "KILN_LISTEN_PORT": str(GATEWAY_PORT)},
        "labels": {MANAGED_LABEL: "true", GATEWAY_LABEL: version},
        "privileged": False,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "tmpfs": {KEYS_DIR: "size=1m,mode=1777", "/tmp": "size=8m,mode=1777"},
        "mem_limit": 128 * 2**20,
        "memswap_limit": 128 * 2**20,
        "nano_cpus": 500_000_000,
        "pids_limit": 64,
        "network": GATEWAY_NETWORK,
        "log_config": {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}},
        "restart_policy": {"Name": "unless-stopped"},
        "detach": True,
    }


class Gateway:
    def __init__(self, backend: Backend) -> None:
        self.backend = backend
        self._lock = threading.Lock()
        self._keys: dict[str, str] = {}  # run id -> key digest

    @staticmethod
    def _tokens(account: str) -> dict[str, str]:
        tokens = config.settings.claude_tokens
        if account not in ACCOUNT_ID:
            raise BackendError(f"Unknown Claude account {account!r}")
        if account not in tokens:
            raise BackendError(f"Claude account {account} has no token configured")
        return tokens

    def _register(self, sandbox_id: str, run_id: str, digest: str, account: str) -> None:
        tokens = self._tokens(account)
        with self._lock:
            self.backend.ensure_gateway(gateway_spec(tokens))
            self.backend.attach_gateway(sandbox_id)
            # The key's file names its account (the gateway reads it for each request).
            r = self.backend.gateway_exec(["sh", "-c", 'printf %s "$2" > "$0/$1"', KEYS_DIR, digest, account])
            if r.exit_code != 0:
                raise BackendError(f"Couldn't register the run with the Claude gateway: {r.output.strip()[-200:]}")
            self._keys[run_id] = digest

    def issue(self, sandbox_id: str, run_id: str, account: str = "1") -> str:
        """Start the gateway if needed, connect it to the sandbox's network, and register a new
        key for this run (its agent), on `account`. Returns the key to give the agent."""
        key = "sk-ant-oat01-kiln-" + secrets.token_urlsafe(32)
        self._register(sandbox_id, run_id, key_digest(key), account)
        return key

    def digest(self, run_id: str) -> str | None:
        with self._lock:
            return self._keys.get(run_id)

    def restore(self, sandbox_id: str, run_id: str, digest: str, account: str = "1") -> None:
        """After a Kiln restart: the run's agent is still running with its key. Make sure the
        gateway is up and on the sandbox's network, and that the key is registered."""
        if not _is_digest(digest):
            raise BackendError("The run has no gateway key to restore")
        self._register(sandbox_id, run_id, digest, account)

    def account_status(self, account: str) -> dict[str, Any] | None:
        """The rate-limit headers of the account's latest response (gateway_proxy.record_limits)."""
        if account not in ACCOUNT_ID:
            return None
        r = self.backend.gateway_exec(["sh", "-c", 'head -c 8192 "$0" 2>/dev/null; true',
                                       f"{USAGE_DIR}/_account-{account}.json"])
        try:
            data = json.loads(r.output or "null")
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def read_usage(self, digest: str, offset: int) -> tuple[list[dict[str, Any]], int]:
        """New usage records of a run's key since byte `offset`, and the offset after them."""
        if not _is_digest(digest):
            return [], offset
        r = self.backend.gateway_exec(["sh", "-c", 'tail -c "+$1" "$0" 2>/dev/null | head -c "$2"; true',
                                       f"{USAGE_DIR}/{digest}.jsonl", str(offset + 1), str(MAX_USAGE_READ)])
        data = r.output.encode()
        end = data.rfind(b"\n") + 1  # whole lines only
        records = []
        for line in data[:end].splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                records.append(rec)
        return records, offset + end

    def hold(self, digest: str, on: bool, reason: str = "owner") -> None:
        """While held, the key's new requests wait in the gateway (see gateway_proxy.py). Holds
        are kept per reason ("owner": budget, stuck; "lane": the account's usage limit), so
        lifting one never lifts the other."""
        if not _is_digest(digest):
            return
        suffix = HOLD_SUFFIX[reason]
        if on:
            self.backend.gateway_exec(["sh", "-c", 'touch "$0/$1"', KEYS_DIR, f"{digest}{suffix}"])
        else:
            self.backend.gateway_exec(["rm", "-f", f"{KEYS_DIR}/{digest}{suffix}"])

    def revoke(self, run_id: str) -> None:
        with self._lock:
            digest = self._keys.pop(run_id, None)
            if digest is None:
                return
            try:
                self.backend.gateway_exec(["rm", "-f", f"{KEYS_DIR}/{digest}",
                                           *(f"{KEYS_DIR}/{digest}{s}" for s in HOLD_SUFFIX.values()),
                                           f"{USAGE_DIR}/{digest}.jsonl"])
            except Exception:  # noqa: BLE001  (a stopped gateway has no keys anyway)
                log.warning("couldn't revoke the gateway key of run %s", run_id, exc_info=True)

    def revoke_all(self, keep: set[str] | frozenset[str] = frozenset()) -> None:
        """At startup: remove the keys of every run except those Kiln re-attaches to (`keep`:
        key digests). Account-limit holds go too: Kiln puts them back if the limit still holds."""
        keep = {d for d in keep if _is_digest(d)}
        with self._lock:
            self._keys = {r: d for r, d in self._keys.items() if d in keep}
            # Kept runs keep their key, any owner hold (re-checked by Kiln) and their usage so far;
            # the accounts' latest rate-limit headers stay.
            for root, names, extra in ((KEYS_DIR, lambda d: (d, f"{d}.hold"), []),
                                       (USAGE_DIR, lambda d: (f"{d}.jsonl",), ["!", "-name", "_account-*"])):
                argv = ["find", root, "-type", "f", *extra]
                for d in sorted(keep):
                    for name in names(d):
                        argv += ["!", "-name", name]
                try:
                    self.backend.gateway_exec([*argv, "-delete"])
                except Exception:  # noqa: BLE001
                    pass
