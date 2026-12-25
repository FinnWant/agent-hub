"""Evidence: screenshots the agent takes of its running app, kept for the owner.

In the sandbox the agent runs `kiln-shot` (kiln_shot.py, copied in root-owned at the start of each
run), which saves PNGs under /workspace/.kiln/evidence/<run id>/ with a small JSON note beside
each (page name, URL, title). When a run ends, a finish listener collects them:

- Everything from the sandbox is untrusted. Only PNG and JPEG files are taken, decided from the
  bytes, at most MAX_FILE each and KEEP per run (the newest). Each image is rebuilt from its
  pixels in a separate, limited process (uploads.rebuild_image), so nothing but pixels survives;
  junk and lookalikes are refused and the run log says so. The notes are parsed as data, cut to
  size and stripped of control characters, and only ever shown as text.
- A mission builder's screenshots go to its lead's run, which is the one the owner reviews.
- Stored under data/evidence by a random id, mode 0600, with a small thumbnail; served only to
  the logged-in owner with a fixed type, `nosniff` and a CSP that runs nothing.
- Removed with the run's other leftovers: when Tidy up removes the run's branch, when its
  sandbox is destroyed, and by a periodic sweep that also catches files a crash left behind.

The optional gate (quality setting `screenshots`): when the agent wants to stop and the run's
changes touch files that decide what a page shows, but there are no screenshots, Kiln sends it
back once to take some.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config
from .docker_backend import BackendError
from .hooks import HookCall, HookReply
from .uploads import CHILD_CPU, CHILD_MEMORY, CHILD_TIMEOUT, UploadError, image_format, rebuild_image

if TYPE_CHECKING:
    from .db import Run
    from .runs import RunManager

log = logging.getLogger(__name__)

SANDBOX_ROOT = "/workspace/.kiln/evidence"
KEEP = 20                       # screenshots kept per run, the newest
MAX_FILE = 8 * 2**20            # bytes of one screenshot as the sandbox has it
MAX_NOTE = 8 * 1024             # bytes of the JSON note beside it
THUMB = (480, 300)
SWEEP_INTERVAL = 3600
ID_RE = re.compile(r"^[0-9a-f]{16}$")
RUN_ID_RE = re.compile(r"^[0-9a-f]{12}$")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(png|jpe?g)$", re.I)
LISTING_RE = re.compile(r"^(\d{1,12}(?:\.\d+)?) (\d{1,12}) (\S+)$")
URL_RE = re.compile(r"^(https?|file)://", re.I)
_UNSAFE_TEXT = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")

# Files whose change can alter what a page looks like.
UI_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte", ".astro", ".html", ".htm", ".css", ".scss", ".sass",
               ".less", ".styl", ".pcss", ".mdx", ".hbs", ".handlebars", ".ejs", ".njk", ".jinja", ".jinja2",
               ".j2", ".liquid", ".erb", ".twig", ".pug")

SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    sandbox_id  TEXT NOT NULL,
    source_run  TEXT NOT NULL,
    file        TEXT NOT NULL,
    name        TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    viewport    TEXT NOT NULL DEFAULT '',
    mime        TEXT NOT NULL,
    width       INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    taken_at    REAL NOT NULL,
    created_at  REAL NOT NULL,
    UNIQUE (run_id, source_run, file)
);
CREATE INDEX IF NOT EXISTS evidence_run ON evidence(run_id, taken_at);
CREATE INDEX IF NOT EXISTS evidence_sandbox ON evidence(sandbox_id);
"""

LIST_SCRIPT = (f'd={SANDBOX_ROOT}/"$0"; [ -d "$d" ] || exit 0; cd "$d" || exit 0; '
               "find . -maxdepth 1 -type f \\( -iname '*.png' -o -iname '*.jpg' -o -iname '*.jpeg' \\) "
               "-printf '%T@ %s %f\\n'")
CLEAN_SCRIPT = f'rm -rf -- {SANDBOX_ROOT}/"$0"'

# /usr/local/bin/kiln-shot: the image's own Python, never one the agent put earlier on PATH.
WRAPPER = """#!/bin/sh
for py in /usr/local/bin/python3 /usr/bin/python3; do
  [ -x "$py" ] && exec "$py" -I /usr/local/lib/kiln/kiln_shot.py "$@"
done
echo "kiln-shot needs Python 3 and a browser, which this sandbox's image doesn't have." >&2
echo "Say in your summary that screenshots weren't possible, and suggest recreating the sandbox from a current image." >&2
exit 69
"""

# A thumbnail of an image that was already rebuilt: the top of the page, in a limited process too.
THUMB_SCRIPT = r"""
import io, resource, sys
from PIL import Image
resource.setrlimit(resource.RLIMIT_AS, ({mem}, {mem}))
resource.setrlimit(resource.RLIMIT_CPU, ({cpu}, {cpu}))
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
im = Image.open(io.BytesIO(sys.stdin.buffer.read()))
im.load()
w, h = im.size
im = im.crop((0, 0, w, min(h, max(1, w * {th} // {tw})))).convert("RGB")
im.thumbnail(({tw}, {th}))
out = io.BytesIO()
im.save(out, "JPEG", quality=80, optimize=True)
sys.stdout.buffer.write(out.getvalue())
"""


def shot_entries() -> list[tuple[str, bytes | None, int]]:
    """kiln-shot for a run's sandbox, root-owned (Backend.put_tree paths: no leading slash)."""
    script = (Path(__file__).parent / "kiln_shot.py").read_bytes()
    return [("usr/local/lib/kiln", None, 0o755), ("usr/local/lib/kiln/kiln_shot.py", script, 0o644),
            ("usr/local/bin/kiln-shot", WRAPPER.encode(), 0o755)]


def is_ui_file(path: str) -> bool:
    return path.lower().endswith(UI_SUFFIXES)


def clean_text(value: Any, limit: int) -> str:
    return _UNSAFE_TEXT.sub(" ", value if isinstance(value, str) else "").strip()[:limit]


def parse_note(raw: bytes | None, file: str) -> dict[str, Any]:
    """The JSON note kiln-shot writes beside a screenshot, as safe display text. Anything missing
    or odd falls back to what the file name says."""
    fallback = re.sub(r"^\d+-", "", file.rsplit(".", 1)[0]).replace("-", " ").replace("_", " ").strip()
    note: dict[str, Any] = {}
    if raw and len(raw) <= MAX_NOTE:
        try:
            data = json.loads(raw.decode("utf-8"))
            note = data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, ValueError):
            note = {}
    url = clean_text(note.get("url"), 500)
    viewport = note.get("viewport") if isinstance(note.get("viewport"), str) else ""
    return {"name": clean_text(note.get("name"), 80) or fallback[:80] or "Screenshot",
            "title": clean_text(note.get("title"), 120),
            "url": url if URL_RE.match(url) else "",
            "viewport": viewport if re.fullmatch(r"\d{2,4}x\d{2,4}", viewport or "") else ""}


def image_size(data: bytes) -> tuple[int, int]:
    """Width and height of a PNG or JPEG (one Pillow wrote, so the headers are regular)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return w, h
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            break
        marker, length = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + length
    return 0, 0


def thumbnail(data: bytes) -> bytes:
    code = THUMB_SCRIPT.format(mem=CHILD_MEMORY, cpu=CHILD_CPU, tw=THUMB[0], th=THUMB[1])
    try:
        r = subprocess.run([sys.executable, "-I", "-c", code], input=data, capture_output=True,
                           timeout=CHILD_TIMEOUT, env={"LC_ALL": "C.UTF-8"}, check=False)
    except subprocess.TimeoutExpired:
        raise UploadError("Making a thumbnail took too long") from None
    if r.returncode != 0 or not r.stdout:
        raise UploadError("Couldn't make a thumbnail")
    return r.stdout


def parse_listing(output: str) -> list[tuple[float, int, str]]:
    """`find -printf '%T@ %s %f'` lines -> (mtime, size, file), oldest first; anything that isn't a
    plain screenshot file name is left out."""
    out = []
    for line in output.splitlines():
        m = LISTING_RE.match(line.strip())
        if m and FILE_RE.match(m.group(3)):
            out.append((float(m.group(1)), int(m.group(2)), m.group(3)))
    return sorted(out)


def public(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("id", "run_id", "source_run", "name", "title", "url", "viewport", "width",
                                "height", "size", "taken_at")}


class Evidence:
    def __init__(self, manager: RunManager, root: Path | str | None = None) -> None:
        from .runs import HookHandler

        self.m = manager
        self.db = manager.db
        self._root = Path(root) if root else None
        self._lock = threading.Lock()
        self.db.ensure(SCHEMA)
        manager.finish_listeners.append(self.run_finished)
        manager.hooks.append(HookHandler("Stop", ask_for_screenshots, wait=90, applies=gate_applies))
        manager.jobs.add("evidence-sweep", SWEEP_INTERVAL, self._sweep_job)

    @property
    def root(self) -> Path:
        """data/evidence, next to the database (looked up each time, so tests can move it)."""
        return self._root or Path(config.settings.db_path).parent / "evidence"

    def path(self, evidence_id: str, thumb: bool = False) -> Path:
        if not ID_RE.fullmatch(evidence_id or ""):
            raise ValueError("bad evidence id")
        return self.root / f"{evidence_id}.{'thumb' if thumb else 'bin'}"

    def list(self, run_id: str) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM evidence WHERE run_id = ? ORDER BY taken_at, file", (run_id,))

    def count(self, run_id: str) -> int:
        row = self.db.query_one("SELECT COUNT(*) AS n FROM evidence WHERE run_id = ?", (run_id,))
        return int(row["n"]) if row else 0

    def get(self, evidence_id: str) -> dict[str, Any] | None:
        if not ID_RE.fullmatch(evidence_id or ""):
            return None
        return self.db.query_one("SELECT * FROM evidence WHERE id = ?", (evidence_id,))

    def read(self, row: dict[str, Any], thumb: bool = False) -> bytes:
        data = self.path(row["id"], thumb).read_bytes()
        if not thumb and hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("a screenshot changed on disk after it was checked")
        return data

    def _write(self, path: Path, data: bytes) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    def store(self, run: Run, source_run: str, file: str, data: bytes, note: bytes | None,
              taken_at: float) -> dict[str, Any]:
        """Check, rebuild and keep one screenshot for `run`. Raises UploadError if refused."""
        fmt = image_format(data[:16])
        if fmt not in ("PNG", "JPEG"):
            raise UploadError("not a PNG or JPEG image")
        clean = rebuild_image(data, fmt)
        thumb = thumbnail(clean)
        width, height = image_size(clean)
        meta = parse_note(note, file)
        eid = secrets.token_hex(8)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self._write(self.path(eid), clean)
        self._write(self.path(eid, thumb=True), thumb)
        row = {"id": eid, "run_id": run.id, "sandbox_id": run.sandbox_id, "source_run": source_run, "file": file,
               **meta, "mime": "image/jpeg" if fmt == "JPEG" else "image/png", "width": width, "height": height,
               "size": len(clean), "sha256": hashlib.sha256(clean).hexdigest(), "taken_at": taken_at,
               "created_at": time.time()}
        cols = ", ".join(row)
        changed = self.db.execute(f"INSERT OR IGNORE INTO evidence ({cols}) VALUES ({', '.join('?' * len(row))})",
                                  tuple(row.values()))
        if not changed:
            self._unlink(eid)
            raise UploadError("already kept")
        return row

    def _unlink(self, evidence_id: str) -> None:
        for thumb in (False, True):
            self.path(evidence_id, thumb).unlink(missing_ok=True)

    def delete_rows(self, rows: list[dict[str, Any]]) -> int:
        for row in rows:
            self.db.execute("DELETE FROM evidence WHERE id = ?", (row["id"],))
            self._unlink(row["id"])
        return len(rows)

    def move(self, from_run: str, to_run: str) -> int:
        """Give one run's screenshots to another: a picked attempt's go to its group's run."""
        return self.db.execute("UPDATE evidence SET run_id = ? WHERE run_id = ?", (to_run, from_run))

    def delete_for_run(self, run_id: str) -> int:
        return self.delete_rows(self.db.query("SELECT id FROM evidence WHERE run_id = ?", (run_id,)))

    def delete_for_sandbox(self, sandbox_id: str) -> int:
        return self.delete_rows(self.db.query("SELECT id FROM evidence WHERE sandbox_id = ?", (sandbox_id,)))

    def sweep(self, now: float | None = None) -> int:
        """Screenshots of destroyed sandboxes and of runs whose branch Tidy up removed, and files
        on disk with no row (a crash between writing and recording). Returns how many went."""
        gone = self.delete_rows(self.db.query(
            "SELECT e.id FROM evidence e LEFT JOIN runs r ON r.id = e.run_id "
            "LEFT JOIN sandboxes s ON s.id = e.sandbox_id "
            "WHERE r.id IS NULL OR r.tidied_at IS NOT NULL OR s.id IS NULL OR s.state = 'destroyed'"))
        cutoff = (now or time.time()) - 3600
        if self.root.is_dir():
            for p in list(self.root.iterdir()):
                if p.suffix in (".bin", ".thumb") and p.stat().st_mtime < cutoff and self.get(p.stem) is None:
                    p.unlink(missing_ok=True)
                    gone += 1
        return gone

    async def _sweep_job(self) -> None:
        await asyncio.to_thread(self.sweep)

    def _exec(self, sb, script: str, run_id: str, timeout: int = 60):
        return self.m.sandboxes.backend.exec(sb.container_id or "", ["sh", "-c", script, run_id], timeout)

    def pending(self, sb, run_ids: list[str]) -> int:
        """Screenshots waiting in the sandbox for these runs (not collected yet)."""
        n = 0
        for rid in run_ids:
            if RUN_ID_RE.fullmatch(rid):
                n += len(parse_listing(self._exec(sb, LIST_SCRIPT, rid).output))
        return n

    def collect(self, run: Run) -> dict[str, Any]:
        """Take a finished run's screenshots out of its sandbox (a builder's go to its lead's run).
        Blocking: call from a thread."""
        target = self.db.get_run(run.lead_run_id) if run.role == "builder" and run.lead_run_id else run
        if target is None:
            return {"kept": 0, "refused": []}
        sources = [run.id] + ([b.id for b in self.db.builder_runs(run.id)] if run.role == "lead" else [])
        sb = self.db.get_sandbox(run.sandbox_id)
        if sb is None or sb.state != "running" or not sb.container_id:
            return {"kept": 0, "refused": []}
        kept, refused = 0, []
        with self._lock:
            found: list[tuple[float, int, str, str]] = []
            listed: list[str] = []
            for src in sources:
                if not RUN_ID_RE.fullmatch(src):
                    continue
                try:
                    r = self._exec(sb, LIST_SCRIPT, src)
                except BackendError:
                    log.info("couldn't list the screenshots of run %s", src, exc_info=True)
                    continue
                if r.exit_code == 0:
                    listed.append(src)
                    found += [(mtime, size, file, src) for mtime, size, file in parse_listing(r.output)]
            have = {(row["source_run"], row["file"]) for row in self.list(target.id)}
            fresh = sorted(f for f in found if (f[3], f[2]) not in have)
            room = max(0, KEEP - len(have))
            skipped = max(0, len(fresh) - room)
            for mtime, size, file, src in fresh[max(0, len(fresh) - room):] if room else []:
                why = self._collect_one(target, sb, src, file, size, mtime)
                if why:
                    refused.append(f"{file} ({why})")
                else:
                    kept += 1
            for src in listed:
                try:
                    self._exec(sb, CLEAN_SCRIPT, src)
                except BackendError:
                    pass
        total = self.count(target.id)
        if kept or refused or skipped:
            self._tell(target, kept, total, refused, skipped)
            self.db.audit("system", "evidence.collect", run.sandbox_id,
                          detail={"run": target.id, "from": run.id, "kept": kept, "refused": refused[:10],
                                  "over_limit": skipped})
        self._update_report(target, total)
        return {"kept": kept, "refused": refused, "over_limit": skipped}

    def _collect_one(self, target: Run, sb, src: str, file: str, size: int, mtime: float) -> str | None:
        """Keep one file; returns why it was refused, or None."""
        if size > MAX_FILE:
            return f"larger than {MAX_FILE // 2**20} MB"
        if size == 0:
            return "empty"
        path = f"{SANDBOX_ROOT}/{src}/{file}"
        backend = self.m.sandboxes.backend
        try:
            data = backend.get_file(sb.container_id or "", path, MAX_FILE)
        except BackendError as e:
            return "couldn't be read" if "larger" not in str(e) else f"larger than {MAX_FILE // 2**20} MB"
        try:
            note = backend.get_file(sb.container_id or "", path.rsplit(".", 1)[0] + ".json", MAX_NOTE)
        except BackendError:
            note = None
        taken = mtime if 0 < mtime < time.time() + 86400 else time.time()
        try:
            self.store(target, src, file, data, note, taken)
        except UploadError as e:
            return str(e).rstrip(".")
        except (OSError, ValueError) as e:
            log.warning("couldn't keep screenshot %s of run %s: %s", file, src, e)
            return "couldn't be stored"
        return None

    def _tell(self, run: Run, kept: int, total: int, refused: list[str], skipped: int) -> None:
        parts = []
        if kept:
            parts.append(f"Kept {kept} screenshot{'s' if kept != 1 else ''} the agent took"
                         + (f" ({total} for this run)" if total != kept else ""))
        if refused:
            parts.append(f"Refused {len(refused)} file{'s' if len(refused) != 1 else ''} in the screenshot folder: "
                         + "; ".join(refused[:5]) + (" …" if len(refused) > 5 else ""))
        if skipped:
            parts.append(f"Left out the {skipped} oldest: Kiln keeps {KEEP} per run")
        self.m.emit(run, {"type": "log", "kind": "system", "text": ". ".join(parts), "evidence": total})

    def _update_report(self, run: Run, total: int) -> None:
        from .report import with_screenshots

        fresh = self.db.get_run(run.id)
        if fresh is not None and fresh.report:
            updated = with_screenshots(fresh.report, total)
            if updated != fresh.report:
                self.db.update_run(fresh, report=updated)

    async def run_finished(self, run: Run) -> None:
        try:
            await asyncio.to_thread(self.collect, run)
        except Exception:  # noqa: BLE001  (the run is recorded; screenshots are a bonus)
            log.exception("collecting the screenshots of run %s failed", run.id)


def gate_applies(run: Run) -> bool:
    from .quality import Quality

    from .runs import SUB_ROLES

    # A builder's lead takes the screenshots; attempts share one preview port and may not start it.
    return Quality.load(run.quality).screenshots and run.role not in SUB_ROLES


GATE_MESSAGE = (
    "This run changed files that decide what pages look like ({files}), and there are no screenshots of the "
    "result. Start the preview if it isn't running, take screenshots of the pages you changed with `kiln-shot` "
    "(the kiln:screenshots skill says how), open each one and look at it, and fix anything that's wrong. If "
    "screenshots really aren't possible here, say why in your summary. Kiln asks only once.")


async def ask_for_screenshots(manager: RunManager, run: Run, call: HookCall) -> HookReply | None:
    """Stop hook (optional gate): a run whose changes touch the UI, with no screenshots, is sent
    back once to take some."""
    from .quality import changed_paths

    if any(e.get("screenshot_gate") for e in manager.db.run_events(run.id) if e.get("kind") == "system"):
        return None
    evidence: Evidence | None = getattr(manager, "evidence", None)
    if evidence is None:
        return None
    try:
        ui = [p for p in await asyncio.to_thread(changed_paths, manager, run) if is_ui_file(p)]
        if not ui:
            return None
        sb = manager.sandboxes.get(run.sandbox_id)
        sources = [run.id] + [b.id for b in manager.db.builder_runs(run.id)]
        if evidence.count(run.id) or await asyncio.to_thread(evidence.pending, sb, sources):
            return None
    except BackendError:
        return None  # a check that couldn't run says nothing about the work
    shown = ", ".join(ui[:5]) + (f" and {len(ui) - 5} more" if len(ui) > 5 else "")
    manager.emit(run, {"type": "log", "kind": "system", "screenshot_gate": True,
                       "text": f"The change touches the UI ({shown}) and there are no screenshots; the agent is "
                               "asked to take some"})
    return HookReply(code=2, stderr=GATE_MESSAGE.format(files=shown))

