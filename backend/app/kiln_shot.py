"""kiln-shot: screenshots of pages in the sandbox, for the agent to look at and for the owner.

This file runs inside a sandbox, never in Kiln. Kiln copies it in root-owned at the start of each
run, with a small wrapper as /usr/local/bin/kiln-shot, and when the run ends it collects what was
saved under /workspace/.kiln/evidence/<run id>/ (and rebuilds every image before keeping it).
Standard library only, and Python 3.9 or later, so it runs on whichever Python the image has.

It drives the image's Chromium over the DevTools protocol on a pipe (--remote-debugging-pipe):
no port that could collide with a dev server, nothing to install.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

EVIDENCE_ROOT = "/workspace/.kiln/evidence"
KEEP = 20                     # Kiln keeps this many of a run's screenshots, the newest
MIN_FREE_MB = 200             # below this the browser is likely to be killed mid-page
MAX_HEIGHT = 4096             # pixels; a full-page shot is cut here (Kiln scales larger images down)
DESKTOP = (1280, 800, 1, False)
PHONE = (390, 844, 2, True)
MAX_WAIT = 10                 # seconds a "wait" step may pause
BROWSERS = ("/usr/bin/chromium-headless-shell", "/usr/bin/chromium", "/usr/lib/chromium/chromium",
            "/usr/bin/google-chrome")
RUN_ID = re.compile(r"[0-9a-f]{12}")

EXIT_FAIL, EXIT_USAGE, EXIT_NO_BROWSER, EXIT_MEMORY = 1, 64, 69, 75

USAGE = """\
kiln-shot URL [--name NAME] [--width W --height H | --phone] [--full-page] [--wait-for TARGET]
kiln-shot [URL] --steps FILE      (FILE can be - for standard input)

Saves PNG screenshots under /workspace/.kiln/evidence/<run>/ and prints where. Open each one
with the Read tool and look at it.

Steps, one per line (# starts a comment; quote arguments that have spaces):
  open URL            go to a page
  click TARGET        click it
  type TARGET TEXT    replace what's in a field with TEXT
  press KEY           Enter, Tab, Escape, Backspace, Space, Delete, Home, End,
                      ArrowUp, ArrowDown, ArrowLeft, ArrowRight, PageUp, PageDown
  wait-for TARGET     wait until it's visible
  wait SECONDS        pause (at most 10)
  size W H | size phone | size desktop
  shot NAME [full]    save a screenshot (full: the whole page, not just the window)

TARGET is a CSS selector, or text=Words to find an element by what it says.
"""

# Chromium's own sandbox needs user namespaces or a setuid helper, which a sandbox running as a
# non-root user with no capabilities doesn't allow; the container is the isolation boundary.
FLAGS = [
    "--headless", "--no-sandbox", "--no-zygote", "--remote-debugging-pipe",
    "--disable-gpu", "--disable-dev-shm-usage",  # Docker gives /dev/shm only 64 MB
    "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
    "--disable-background-networking", "--disable-component-update", "--disable-default-apps",
    "--disable-crash-reporter", "--disable-breakpad", "--metrics-recording-only", "--mute-audio",
    "--hide-scrollbars", "--force-color-profile=srgb", "--password-store=basic", "--use-mock-keychain",
    "--disable-client-side-phishing-detection", "--disable-domain-reliability", "--no-pings",
    "--disable-field-trial-config",
    "--disable-features=Translate,MediaRouter,OptimizationHints,OptimizationGuideModelDownloading,"
    "AutofillServerCommunication,CertificateTransparencyComponentUpdater",
    "--renderer-process-limit=2",
]

KEYS = {
    "Enter": ("Enter", "Enter", 13, "\r"), "Tab": ("Tab", "Tab", 9, ""), "Escape": ("Escape", "Escape", 27, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""), "Space": (" ", "Space", 32, " "),
    "Delete": ("Delete", "Delete", 46, ""), "Home": ("Home", "Home", 36, ""), "End": ("End", "End", 35, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""), "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""), "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""), "PageDown": ("PageDown", "PageDown", 34, ""),
}

# Finds the element a step means and scrolls it into view. text= prefers clickable elements and
# exact matches, and among matches the innermost, so "text=Save" is the button, not its form.
FIND_JS = r"""
(function (target, action) {
  function visible(e) {
    const r = e.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(e);
    return s.visibility !== "hidden" && s.display !== "none" && Number(s.opacity) > 0;
  }
  const norm = (t) => (t || "").replace(/\s+/g, " ").trim().toLowerCase();
  let el = null;
  if (target.startsWith("text=")) {
    const want = norm(target.slice(5));
    const label = (e) => norm(e.innerText || e.value || e.getAttribute("aria-label") || e.getAttribute("title")
      || e.getAttribute("placeholder"));
    const clickable = "a,button,input,select,textarea,summary,label,option,[role=button],[role=link],[role=tab]," +
      "[role=menuitem],[role=option],[role=checkbox],[role=switch],[contenteditable=true]";
    const pools = [document.querySelectorAll(clickable), document.querySelectorAll("body *")];
    search: for (const exact of [true, false]) {
      for (const pool of pools) {
        let best = null;
        for (const e of pool) {
          if (pool === pools[1] && !norm(e.textContent).includes(want)) continue;
          if (!visible(e)) continue;
          const l = label(e);
          if (exact ? l === want : l.includes(want)) {
            if (!best || best.contains(e)) best = e;
          }
        }
        if (best) { el = best; break search; }
      }
    }
  } else {
    let all;
    try { all = document.querySelectorAll(target); } catch (err) { return {error: "not a valid CSS selector"}; }
    el = Array.from(all).find(visible) || null;
  }
  if (!el) return null;
  el.scrollIntoView({block: "center", inline: "center"});
  if (action === "focus") {
    el.focus();
    if (typeof el.select === "function") el.select();
    else if (el.isContentEditable) document.execCommand("selectAll");
  }
  const r = el.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2, tag: el.tagName.toLowerCase()};
})
"""


class ShotError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAIL) -> None:
        super().__init__(message)
        self.code = code


class BrowserGone(ShotError):
    pass


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _stat_value(text: str | None, key: str) -> int:
    for line in (text or "").splitlines():
        name, _, value = line.partition(" ")
        if name == key and value.strip().isdigit():
            return int(value)
    return 0


def memory_mb(root: str = "/sys/fs/cgroup", meminfo: str = "/proc/meminfo") -> tuple[int, int] | None:
    """(available, limit) in MB for this sandbox: its cgroup's limit (v2, else v1) less what it
    uses, page cache that can be dropped counted as free; without a limit, the machine's."""
    MB = 2**20
    for limit_f, usage_f, stat_f, cache_key in (
            ("memory.max", "memory.current", "memory.stat", "inactive_file"),
            ("memory/memory.limit_in_bytes", "memory/memory.usage_in_bytes", "memory/memory.stat",
             "total_inactive_file")):
        limit, usage = _read(f"{root}/{limit_f}"), _read(f"{root}/{usage_f}")
        if limit and usage and limit.isdigit() and usage.isdigit() and int(limit) < 2**50:
            free = int(limit) - int(usage) + _stat_value(_read(f"{root}/{stat_f}"), cache_key)
            return max(0, free) // MB, int(limit) // MB
    info = {}
    for line in (_read(meminfo) or "").splitlines():
        name, _, rest = line.partition(":")
        if rest.split() and rest.split()[0].isdigit():
            info[name] = int(rest.split()[0]) * 1024
    if "MemAvailable" in info and "MemTotal" in info:
        return info["MemAvailable"] // MB, info["MemTotal"] // MB
    return None


def check_memory() -> None:
    mem = memory_mb()
    if mem is not None and mem[0] < MIN_FREE_MB:
        raise ShotError(
            f"Not enough memory for the browser: about {mem[0]} MB is free in this sandbox (of {mem[1]} MB), and "
            f"it needs about {MIN_FREE_MB} MB. Stop a process you don't need (an extra dev server, a watcher) and "
            "try again, or say in your summary that the sandbox needs more memory for screenshots.", EXIT_MEMORY)


def find_browser() -> str:
    override = os.environ.get("KILN_SHOT_BROWSER", "")
    for path in ((override,) if override else BROWSERS):
        if path and os.access(path, os.X_OK):
            return path
    raise ShotError("This sandbox has no browser (its image is older than kiln-shot). Say in your summary that "
                    "screenshots weren't possible, and suggest recreating the sandbox from a current image.",
                    EXIT_NO_BROWSER)


def slug(text: str, fallback: str = "page") -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()[:60].strip("-")
    return s or fallback


def label(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()[:80]


def name_from_url(url: str) -> str:
    path = re.sub(r"^[a-z]+://[^/]*", "", url).split("?")[0].split("#")[0].strip("/")
    return slug(path, "home") if path else "home"


def normalize_url(url: str) -> str:
    url = url.strip()
    if re.match(r"^(https?|file)://", url, re.I) or url == "about:blank":
        return url
    if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I) and not re.match(r"^[\w.-]+:\d", url):
        raise ShotError(f"Only http, https and file addresses can be opened, not {url!r}", EXIT_USAGE)
    return "http://" + url


def evidence_dir() -> tuple[str, bool]:
    """Where screenshots go, and whether Kiln will collect them (only inside a run)."""
    run = os.environ.get("KILN_RUN_ID", "")
    if RUN_ID.fullmatch(run):
        return f"{EVIDENCE_ROOT}/{run}", True
    return f"{EVIDENCE_ROOT}/manual", False


def next_path(directory: str, name: str) -> str:
    n = 0
    try:
        for f in os.listdir(directory):
            if m := re.match(r"^(\d{1,4})-", f):
                n = max(n, int(m.group(1)))
    except FileNotFoundError:
        pass
    return os.path.join(directory, f"{n + 1:02d}-{slug(name)}.png")


def count_shots(directory: str) -> int:
    try:
        return sum(1 for f in os.listdir(directory) if f.endswith(".png"))
    except FileNotFoundError:
        return 0


def parse_steps(text: str) -> list[list[str]]:
    """One step per line, as [command, args...]; raises ShotError on the first bad line."""
    steps = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            words = line.split()
        cmd, args = words[0].lower(), words[1:]
        where = f"line {n} ({line[:60]})"
        if cmd in ("open", "click", "wait-for"):
            if not args:
                raise ShotError(f"{where}: {cmd} needs a {'URL' if cmd == 'open' else 'target'}", EXIT_USAGE)
            steps.append([cmd, normalize_url(" ".join(args)) if cmd == "open" else " ".join(args)])
        elif cmd == "type":
            if len(args) < 2:
                raise ShotError(f"{where}: type needs a target and the text", EXIT_USAGE)
            steps.append([cmd, args[0], " ".join(args[1:])])
        elif cmd == "press":
            if len(args) != 1 or args[0] not in KEYS:
                raise ShotError(f"{where}: press takes one key: {', '.join(KEYS)}", EXIT_USAGE)
            steps.append([cmd, args[0]])
        elif cmd == "wait":
            try:
                seconds = float(args[0]) if len(args) == 1 else -1
            except ValueError:
                seconds = -1
            if not 0 <= seconds <= MAX_WAIT:
                raise ShotError(f"{where}: wait takes a number of seconds, at most {MAX_WAIT}", EXIT_USAGE)
            steps.append([cmd, str(seconds)])
        elif cmd == "size":
            if args in (["phone"], ["desktop"]):
                steps.append([cmd, args[0]])
            elif len(args) == 2 and all(a.isdigit() and 200 <= int(a) <= 3000 for a in args):
                steps.append([cmd, *args])
            else:
                raise ShotError(f"{where}: size takes phone, desktop, or a width and height (200 to 3000)",
                                EXIT_USAGE)
        elif cmd == "shot":
            full = bool(args) and args[-1].lower() in ("full", "--full-page")
            name = " ".join(args[:-1] if full else args)
            steps.append([cmd, name, "full" if full else ""])
        else:
            raise ShotError(f"{where}: unknown step {cmd!r}; see kiln-shot --help", EXIT_USAGE)
    if not steps:
        raise ShotError("No steps given", EXIT_USAGE)
    return steps


class Page:
    """One Chromium with one tab, spoken to over the DevTools pipe."""

    def __init__(self, browser: str, deadline: float) -> None:
        self.deadline = deadline
        self.profile = tempfile.mkdtemp(prefix="kiln-shot-")
        self.log_path = os.path.join(self.profile, "browser.log")
        self.buf = bytearray()
        self.scanned = 0
        self.next_id = 0
        self.session: str | None = None
        self.frame: str | None = None
        self.inflight: dict[str, str] = {}  # request id -> URL
        self.last_net = time.monotonic()
        self.loading = False
        self.problems: list[str] = []
        self.size = DESKTOP
        cmd_r, self.cmd_w = os.pipe()
        self.out_r, out_w = os.pipe()

        def wire_pipes() -> None:  # in the child: the DevTools pipe is fds 3 (in) and 4 (out)
            a = fcntl.fcntl(cmd_r, fcntl.F_DUPFD, 10)
            b = fcntl.fcntl(out_w, fcntl.F_DUPFD, 10)
            os.dup2(a, 3)
            os.dup2(b, 4)

        env = {k: v for k, v in os.environ.items() if not k.startswith("KILN_")}
        env["HOME"] = self.profile
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen(
                [browser, *FLAGS, f"--user-data-dir={self.profile}", "about:blank"], stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, preexec_fn=wire_pipes, close_fds=False, start_new_session=True, env=env)
        os.close(cmd_r)
        os.close(out_w)

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.deadline = time.monotonic() + 2
                self.call("Browser.close", page=False)
                self.proc.wait(2)
        except (ShotError, subprocess.TimeoutExpired, OSError):
            pass
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)  # renderers and helpers too
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        for fd in (self.cmd_w, self.out_r):
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(self.profile, ignore_errors=True)

    def _gone(self) -> BrowserGone:
        code = self.proc.poll()
        if code is None:
            try:
                code = self.proc.wait(1)
            except subprocess.TimeoutExpired:
                code = None
        mem = memory_mb()
        free = f" (about {mem[0]} MB of {mem[1]} MB is free now)" if mem else ""
        if code == -signal.SIGKILL:
            return BrowserGone("The browser was killed, most likely because the sandbox ran out of memory" + free +
                               ". Stop a process you don't need and try again, or take a smaller screenshot "
                               "(no --full-page).", EXIT_MEMORY)
        tail = ""
        try:
            with open(self.log_path, "rb") as f:
                lines = [ln for ln in f.read()[-4000:].decode("utf-8", "replace").splitlines() if ln.strip()]
            tail = "\n".join(lines[-5:])
        except OSError:
            pass
        return BrowserGone(f"The browser stopped unexpectedly (exit {code}){free}." + (f"\n{tail}" if tail else ""))

    def _left(self, until: float | None) -> float:
        left = min(until or self.deadline, self.deadline) - time.monotonic()
        if left <= 0:
            if until is not None and until < self.deadline:
                raise TimeoutError
            raise ShotError("kiln-shot ran out of time (--timeout); the page or the browser is too slow")
        return left

    def _write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            _, ready, _ = select.select([], [self.cmd_w], [], self._left(None))
            if ready:
                try:
                    view = view[os.write(self.cmd_w, view):]
                except BrokenPipeError:
                    raise self._gone() from None

    def _next(self, until: float | None = None) -> dict:
        while True:
            end = self.buf.find(b"\0", self.scanned)
            if end >= 0:
                raw = bytes(self.buf[:end])
                del self.buf[:end + 1]
                self.scanned = 0
                msg = json.loads(raw)
                self._observe(msg)
                return msg
            self.scanned = len(self.buf)
            ready, _, _ = select.select([self.out_r], [], [], self._left(until))
            if ready:
                chunk = os.read(self.out_r, 1 << 20)
                if not chunk:
                    raise self._gone()
                self.buf += chunk

    def _observe(self, msg: dict) -> None:
        method, p = msg.get("method"), msg.get("params") or {}
        if not method:
            return
        if method == "Network.requestWillBeSent":
            self.inflight[p.get("requestId", "")] = str((p.get("request") or {}).get("url", ""))[:200]
            self.last_net = time.monotonic()
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            url = self.inflight.pop(p.get("requestId", ""), "")
            self.last_net = time.monotonic()
            if method == "Network.loadingFailed" and not p.get("canceled") and p.get("type") != "Ping":
                self._problem(f"failed to load ({p.get('errorText', 'error')}) {url}".rstrip())
        elif method == "Network.responseReceived":
            r = p.get("response") or {}
            if int(r.get("status") or 0) >= 400:
                self._problem(f"{r.get('status')} {r.get('url', '')[:200]}")
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails") or {}
            self._problem("error: " + ((d.get("exception") or {}).get("description") or d.get("text") or "")
                          .split("\n")[0])
        elif method == "Runtime.consoleAPICalled" and p.get("type") == "error":
            parts = [str(a.get("value", a.get("description", ""))) for a in p.get("args") or []]
            self._problem("console.error: " + " ".join(parts).split("\n")[0])
        elif method == "Page.frameStartedLoading" and p.get("frameId") == self.frame:
            self.loading = True
        elif method == "Page.loadEventFired":
            self.loading = False
        elif method in ("Inspector.targetCrashed", "Target.targetCrashed"):
            raise ShotError("The page crashed in the browser, often because the sandbox ran out of memory.",
                            EXIT_MEMORY)

    def _problem(self, text: str) -> None:
        text = text[:300]
        if len(self.problems) < 20 and text not in self.problems:
            self.problems.append(text)

    def call(self, method: str, params: dict | None = None, until: float | None = None, page: bool = True) -> dict:
        self.next_id += 1
        mid = self.next_id
        msg: dict = {"id": mid, "method": method, "params": params or {}}
        if page and self.session:
            msg["sessionId"] = self.session
        self._write(json.dumps(msg).encode() + b"\0")
        while True:
            reply = self._next(until)
            if reply.get("id") == mid:
                if "error" in reply:
                    raise ShotError(f"The browser refused {method}: {reply['error'].get('message', '')}")
                return reply.get("result") or {}

    def pump(self, seconds: float) -> None:
        """Take in events for a while (network activity, loads)."""
        until = time.monotonic() + seconds
        try:
            while True:
                self._next(until)
        except TimeoutError:
            pass

    def start(self) -> None:
        target = self.call("Target.createTarget", {"url": "about:blank"}, page=False)["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True},
                                 page=False)["sessionId"]
        for method in ("Page.enable", "Runtime.enable", "Network.enable"):
            self.call(method)
        self.frame = self.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
        self.resize(*DESKTOP)

    def resize(self, width: int, height: int, scale: int, mobile: bool) -> None:
        self.size = (width, height, scale, mobile)
        self.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height,
                                                         "deviceScaleFactor": scale, "mobile": mobile})
        self.call("Emulation.setTouchEmulationEnabled", {"enabled": mobile})

    def evaluate(self, expression: str, until: float | None = None):
        r = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True},
                      until=until)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise ShotError("A script on the page failed: " +
                            str((d.get("exception") or {}).get("description") or d.get("text") or "")[:300])
        return (r.get("result") or {}).get("value")

    def settle(self, quiet: float = 0.5, longest: float = 5.0) -> None:
        """Wait for the page to finish loading and go quiet on the network, within reason: a page
        that polls or streams never goes quiet, so this gives up after `longest` seconds."""
        stop = min(time.monotonic() + longest, self.deadline - 1)
        while time.monotonic() < stop:
            idle = not self.inflight and not self.loading
            if idle and time.monotonic() - self.last_net >= quiet:
                break
            self.pump(0.1)
        until = min(time.monotonic() + 3, self.deadline - 0.5)
        try:
            self.evaluate("(document.fonts ? document.fonts.ready.then(() => true) : true)", until)
            self.evaluate("new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))",
                          until)
        except TimeoutError:
            pass

    def open(self, url: str) -> None:
        url = normalize_url(url)
        self.loading = True
        self.inflight.clear()
        r = self.call("Page.navigate", {"url": url})
        if err := r.get("errorText"):
            self.loading = False
            hint = ""
            if "CONNECTION_REFUSED" in err or "ADDRESS_UNREACHABLE" in err:
                hint = (" Nothing is listening there: start the preview server first (in the background, on "
                        "0.0.0.0), then try again.")
            elif "NAME_NOT_RESOLVED" in err:
                hint = " That host name doesn't resolve from the sandbox."
            raise ShotError(f"Couldn't open {url}: {err}.{hint}")
        until = time.monotonic() + 20
        while self.loading:
            try:
                self.pump(min(0.2, max(0.01, until - time.monotonic())))
            except TimeoutError:
                pass
            if time.monotonic() >= until:
                break
        self.settle()

    def find(self, target: str, action: str = "", timeout: float = 10.0) -> dict:
        stop = min(time.monotonic() + timeout, self.deadline - 1)
        expr = f"({FIND_JS})({json.dumps(target)}, {json.dumps(action)})"
        while True:
            hit = self.evaluate(expr)
            if isinstance(hit, dict) and hit.get("error"):
                raise ShotError(f"{target!r} is {hit['error']}", EXIT_USAGE)
            if hit:
                return hit
            if time.monotonic() >= stop:
                raise ShotError(f"Nothing visible on the page matches {target!r} (waited {timeout:.0f} s).")
            self.pump(0.2)

    def click(self, target: str) -> None:
        hit = self.find(target)
        x, y = hit["x"], hit["y"]
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for kind in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left",
                                                   "buttons": 1 if kind == "mousePressed" else 0, "clickCount": 1})
        self.pump(0.15)
        self.settle(longest=4)

    def type(self, target: str, text: str) -> None:
        self.find(target, "focus")
        self.call("Input.insertText", {"text": text})
        self.pump(0.1)

    def press(self, key: str) -> None:
        name, code, vk, text = KEYS[key]
        down = {"type": "keyDown" if text else "rawKeyDown", "key": name, "code": code,
                "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        if text:
            down["text"] = down["unmodifiedText"] = text
        self.call("Input.dispatchKeyEvent", down)
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": name, "code": code,
                                             "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})
        self.pump(0.15)
        self.settle(longest=4)

    def capture(self, full: bool) -> tuple[bytes, int, int]:
        width, height, scale, _ = self.size
        params: dict = {"format": "png"}
        if full:
            m = self.call("Page.getLayoutMetrics")
            content = m.get("cssContentSize") or m.get("contentSize") or {}
            height = max(height, min(math.ceil(content.get("height") or height), MAX_HEIGHT // scale))
            params.update(captureBeyondViewport=True, clip={"x": 0, "y": 0, "width": width, "height": height,
                                                             "scale": 1})
        data = base64.b64decode(self.call("Page.captureScreenshot", params)["data"])
        return data, width * scale, height * scale

    def shot(self, directory: str, name: str, full: bool) -> str:
        info = self.evaluate("({url: location.href, title: document.title})") or {}
        data, w, h = self.capture(full)
        name = label(name) or name_from_url(info.get("url", ""))
        os.makedirs(directory, exist_ok=True)
        path = next_path(directory, name)
        wv, hv = self.size[0], self.size[1]
        meta = {"name": name, "url": str(info.get("url", ""))[:500], "title": label(str(info.get("title", ""))),
                "width": w, "height": h, "viewport": f"{wv}x{hv}", "phone": self.size[3], "full_page": full,
                "taken_at": time.time()}
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        with open(path[:-4] + ".json", "w") as f:
            json.dump(meta, f)
        os.replace(tmp, path)
        title = f' "{meta["title"]}"' if meta["title"] else ""
        print(f"Saved {path} ({w}x{h}) of {meta['url']}{title}", flush=True)
        return path


def remove_stale_profiles(older_than: float = 3600) -> None:
    """Profiles left by a kiln-shot that was killed outright (the browser itself exits when its
    pipe closes, but nothing removes its profile)."""
    root = tempfile.gettempdir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        path = os.path.join(root, name)
        try:
            if name.startswith("kiln-shot-") and time.time() - os.lstat(path).st_mtime > older_than:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def run(steps: list[list[str]], timeout: float) -> int:
    directory, collected = evidence_dir()
    remove_stale_profiles()
    check_memory()
    browser = find_browser()
    page = Page(browser, time.monotonic() + timeout)
    saved: list[str] = []
    step = ["start"]
    try:
        page.start()
        for step in steps:
            cmd = step[0]
            if cmd == "open":
                page.open(step[1])
            elif cmd == "click":
                page.click(step[1])
            elif cmd == "type":
                page.type(step[1], step[2])
            elif cmd == "press":
                page.press(step[1])
            elif cmd == "wait-for":
                page.find(step[1], timeout=max(1.0, page.deadline - time.monotonic() - 1))
            elif cmd == "wait":
                page.pump(float(step[1]))
            elif cmd == "size":
                page.resize(*(PHONE if step[1] == "phone" else DESKTOP if step[1] == "desktop"
                              else (int(step[1]), int(step[2]), 1, False)))
            elif cmd == "shot":
                saved.append(page.shot(directory, step[1], step[2] == "full"))
    except ShotError as e:
        where = "" if step[0] == "start" else f" (at: {' '.join(step)[:120]})"
        print(f"kiln-shot: {e}{where}", file=sys.stderr, flush=True)
        if not isinstance(e, BrowserGone) and page.session and page.proc.poll() is None:
            try:
                page.deadline = time.monotonic() + 10
                data, _, _ = page.capture(False)
                with open("/tmp/kiln-shot-failed.png", "wb") as f:
                    f.write(data)
                print("What the page looked like then: /tmp/kiln-shot-failed.png (open it with the Read tool; "
                      "it isn't kept for the owner)", file=sys.stderr)
            except (ShotError, OSError):
                pass
        report(page.problems)
        return e.code
    finally:
        page.close()
    if saved:
        print("Open each screenshot with the Read tool and look at it before you rely on it.")
        if not collected:
            print("(Not inside a Kiln run, so Kiln won't collect these for the owner.)")
        elif count_shots(directory) > KEEP:
            print(f"This run has more than {KEEP} screenshots; Kiln keeps the {KEEP} newest for the owner.")
    report(page.problems)
    return 0


def report(problems: list[str]) -> None:
    if problems:
        print("The page reported problems:", *(f"  {p}" for p in problems), sep="\n")


def build_steps(args: argparse.Namespace, steps_text: str | None) -> list[list[str]]:
    steps: list[list[str]] = []
    if args.phone:
        steps.append(["size", "phone"])
    elif args.width or args.height:
        w, h = args.width or DESKTOP[0], args.height or DESKTOP[1]
        if not (200 <= w <= 3000 and 200 <= h <= 3000):
            raise ShotError("--width and --height must be between 200 and 3000", EXIT_USAGE)
        steps.append(["size", str(w), str(h)])
    if args.url:
        steps.append(["open", normalize_url(args.url)])
    if steps_text is not None:
        steps += parse_steps(steps_text)
        return steps
    if not args.url:
        raise ShotError("Give a URL, or --steps", EXIT_USAGE)
    if args.wait_for:
        steps.append(["wait-for", args.wait_for])
    steps.append(["shot", args.name or "", "full" if args.full_page else ""])
    return steps


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kiln-shot", usage=USAGE, add_help=False)
    p.add_argument("url", nargs="?")
    p.add_argument("--name", default="")
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--phone", action="store_true")
    p.add_argument("--full-page", action="store_true")
    p.add_argument("--wait-for", default="")
    p.add_argument("--steps")
    p.add_argument("--timeout", type=float, default=90)
    p.add_argument("-h", "--help", action="store_true")
    try:
        args = p.parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    if args.help:
        print(USAGE, end="")
        return 0
    os.umask(0o022)
    try:
        text = None
        if args.steps is not None:
            if args.steps == "-":
                text = sys.stdin.read()
            else:
                with open(args.steps) as f:
                    text = f.read()
        steps = build_steps(args, text)
        return run(steps, min(max(args.timeout, 10), 600))
    except ShotError as e:
        print(f"kiln-shot: {e}", file=sys.stderr)
        return e.code
    except OSError as e:
        print(f"kiln-shot: {e}", file=sys.stderr)
        return EXIT_FAIL


def _stop(signum, frame):  # the Bash tool's timeout: still clean up the browser (run's finally)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, _stop)
    sys.exit(main())
