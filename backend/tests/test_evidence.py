"""Evidence: kiln-shot in the sandbox, collecting its screenshots, serving them, the gate."""

from __future__ import annotations

import asyncio
import dataclasses
import glob
import http.server
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PIL import Image

from app import config, evidence, kiln_shot
from app.db import Run
from app.docker_backend import ExecResult
from app.evidence import CLEAN_SCRIPT, KEEP, LIST_SCRIPT, Evidence, ask_for_screenshots, gate_applies
from app.github import pr_body
from app.hooks import HookCall
from app.quality import Quality
from app.report import with_screenshots
from app.team import REVIEWER_BODY, plugin_entries
from tests.conftest import CSRF
from tests.test_runs import make_sandbox

APP = Path(evidence.__file__).parent


def png(w=320, h=200, color=(200, 80, 40)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, "PNG")
    return out.getvalue()


def jpeg(w=320, h=200) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), (10, 120, 200)).save(out, "JPEG")
    return out.getvalue()


def ok(output: str = "", code: int = 0) -> ExecResult:
    return ExecResult(exit_code=code, output=output, truncated=False, timed_out=False)


@pytest.fixture
def data_dir(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, db_path=tmp_path / "t.db"))
    return tmp_path


class Sandbox:
    """The evidence folders of a fake sandbox: what `find` lists and the files `get_file` reads."""

    def __init__(self, backend, container_id: str) -> None:
        self.backend, self.cid = backend, container_id
        self.listing: dict[str, list[str]] = {}
        self.cleaned: list[str] = []
        original = backend.exec

        def exec_(cid, cmd, timeout, env=None):
            if isinstance(cmd, list) and cmd[:2] == ["sh", "-c"] and cmd[2] == LIST_SCRIPT:
                backend.exec_calls.append((cmd, env))
                return ok("\n".join(self.listing.get(cmd[3], [])) + "\n")
            if isinstance(cmd, list) and cmd[:2] == ["sh", "-c"] and cmd[2] == CLEAN_SCRIPT:
                self.cleaned.append(cmd[3])
                self.listing.pop(cmd[3], None)
                return ok()
            return original(cid, cmd, timeout, env)

        backend.exec = exec_

    def add(self, run_id: str, file: str, data: bytes, mtime: float, note: dict | bytes | None = None,
            size: int | None = None) -> None:
        self.listing.setdefault(run_id, []).append(f"{mtime} {len(data) if size is None else size} {file}")
        base = f"/workspace/.kiln/evidence/{run_id}/{file}"
        self.backend.files[(self.cid, base)] = data
        if note is not None:
            raw = note if isinstance(note, bytes) else json.dumps(note).encode()
            self.backend.files[(self.cid, base.rsplit(".", 1)[0] + ".json")] = raw


@pytest.fixture
def box(admin, svc, runs, backend, data_dir):
    sb = make_sandbox(admin)
    sandbox = svc.get(sb["id"])
    assert sandbox.state == "running" and sandbox.container_id
    return Sandbox(backend, sandbox.container_id), sandbox


def finished(svc, sandbox, rid="abcabc000001", **kw) -> Run:
    report = json.dumps({"summary": "", "sections": {}, "facts": {"files": 1, "screenshots": 0}})
    run = Run(id=rid, sandbox_id=sandbox.id, runner="claude-code", prompt="Make the pricing page", timeout=60,
              max_turns=5, state="succeeded", branch=f"agent/{rid}", base_branch="main", report=report, **kw)
    svc.db.insert_run(run)
    return run


# kiln-shot, the command in the sandbox

def test_steps_are_parsed_and_bad_ones_refused():
    steps = kiln_shot.parse_steps("""
        # a walkthrough
        open localhost:5173/pricing
        click text=Choose Team
        type "#email" ada@example.com
        press Enter
        wait-for .thanks
        wait 0.5
        size phone
        shot "After choosing" full
        shot Home
    """)
    assert steps == [["open", "http://localhost:5173/pricing"], ["click", "text=Choose Team"],
                     ["type", "#email", "ada@example.com"], ["press", "Enter"], ["wait-for", ".thanks"],
                     ["wait", "0.5"], ["size", "phone"], ["shot", "After choosing", "full"], ["shot", "Home", ""]]
    for bad in ("fly away", "press Hyper", "wait 99", "size 10 10", "type #only", "open", "open javascript:alert(1)",
                "", "# nothing"):
        with pytest.raises(kiln_shot.ShotError) as e:
            kiln_shot.parse_steps(bad)
        assert e.value.code == kiln_shot.EXIT_USAGE


def test_shot_helpers():
    assert kiln_shot.normalize_url("localhost:3000") == "http://localhost:3000"
    assert kiln_shot.normalize_url("file:///workspace/index.html") == "file:///workspace/index.html"
    assert kiln_shot.name_from_url("http://localhost:5173/") == "home"
    assert kiln_shot.name_from_url("http://localhost:5173/pricing/plans?x=1") == "pricing-plans"
    assert kiln_shot.slug("Pricing page / phone!") == "pricing-page-phone"
    assert kiln_shot.label("a\x1b[31mb\nc") == "a [31mb c"


def test_numbering_and_where_screenshots_go(tmp_path, monkeypatch):
    assert kiln_shot.next_path(str(tmp_path / "none"), "Home") == str(tmp_path / "none" / "01-home.png")
    (tmp_path / "01-home.png").write_bytes(b"")
    (tmp_path / "07-x.png").write_bytes(b"")
    assert kiln_shot.next_path(str(tmp_path), "Pricing page") == str(tmp_path / "08-pricing-page.png")
    monkeypatch.setenv("KILN_RUN_ID", "abcdef123456")
    assert kiln_shot.evidence_dir() == ("/workspace/.kiln/evidence/abcdef123456", True)
    monkeypatch.setenv("KILN_RUN_ID", "../../etc")
    assert kiln_shot.evidence_dir() == ("/workspace/.kiln/evidence/manual", False)


def test_memory_is_read_from_the_cgroup(tmp_path):
    v2 = tmp_path / "v2"
    v2.mkdir()
    (v2 / "memory.max").write_text(str(512 * 2**20))
    (v2 / "memory.current").write_text(str(400 * 2**20))
    (v2 / "memory.stat").write_text(f"anon 1\ninactive_file {50 * 2**20}\n")
    assert kiln_shot.memory_mb(str(v2), "/nonexistent") == (162, 512)
    v1 = tmp_path / "v1" / "memory"
    v1.mkdir(parents=True)
    (v1 / "memory.limit_in_bytes").write_text(str(2 * 2**30))
    (v1 / "memory.usage_in_bytes").write_text(str(2**30))
    assert kiln_shot.memory_mb(str(tmp_path / "v1"), "/nonexistent") == (1024, 2048)
    (v2 / "memory.max").write_text("max")  # no limit: the machine's memory
    info = tmp_path / "meminfo"
    info.write_text("MemTotal:  4096000 kB\nMemAvailable:  1024000 kB\n")
    assert kiln_shot.memory_mb(str(v2), str(info)) == (1000, 4000)


def test_too_little_memory_fails_at_once_with_a_clear_message(monkeypatch, capsys):
    monkeypatch.setattr(kiln_shot, "memory_mb", lambda: (120, 512))
    code = kiln_shot.main(["http://localhost:3000/"])
    err = capsys.readouterr().err
    assert code == kiln_shot.EXIT_MEMORY and "about 120 MB is free" in err and "512 MB" in err


def test_no_browser_says_so(monkeypatch, capsys):
    monkeypatch.setattr(kiln_shot, "memory_mb", lambda: None)
    monkeypatch.setenv("KILN_SHOT_BROWSER", "/nonexistent/chromium")
    assert kiln_shot.main(["http://localhost:3000/"]) == kiln_shot.EXIT_NO_BROWSER
    assert "no browser" in capsys.readouterr().err


def test_usage_errors(capsys):
    assert kiln_shot.main([]) == kiln_shot.EXIT_USAGE
    assert kiln_shot.main(["--width", "50", "http://x/"]) == kiln_shot.EXIT_USAGE
    assert kiln_shot.main(["--help"]) == 0 and "--steps" in capsys.readouterr().out


def _browser() -> str | None:
    for path in [os.environ.get("KILN_SHOT_BROWSER", ""), *kiln_shot.BROWSERS,
                 *sorted(glob.glob("/opt/pw-browsers/chromium-*/chrome-linux64/chrome"))]:
        if path and os.access(path, os.X_OK):
            return path
    return None


@pytest.mark.skipif(_browser() is None, reason="no Chromium on this machine")
def test_kiln_shot_against_a_real_page(tmp_path, data_dir, box, svc, runs):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text(
        "<!doctype html><meta charset=utf-8><title>Plans</title><h1>Plans</h1>"
        "<input id=email><button onclick=\"document.getElementById('ok').hidden=false;"
        "document.getElementById('ok').textContent='Thanks '+document.getElementById('email').value\">Choose</button>"
        "<p id=ok hidden></p><img src=missing.png>")
    handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(site), **k)  # noqa: E731
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    out_root = tmp_path / "evidence"
    steps = f'open {url}\ntype "#email" ada\nclick text=Choose\nwait-for "#ok"\nshot "After choosing"\nsize phone\nshot Phone full\n'
    wrapper = (f"import sys; sys.path.insert(0, {str(APP)!r}); import kiln_shot; "
               f"kiln_shot.EVIDENCE_ROOT = {str(out_root)!r}; sys.exit(kiln_shot.main(sys.argv[1:]))")
    env = {**os.environ, "KILN_SHOT_BROWSER": _browser(), "KILN_RUN_ID": "abcdef123456"}
    try:
        r = subprocess.run([sys.executable, "-I", "-c", wrapper, "--steps", "-"], input=steps, env=env,
                           capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert r.returncode == 0, r.stderr + r.stdout
    assert "404" in r.stdout and "missing.png" in r.stdout  # the page's problems are reported
    folder = out_root / "abcdef123456"
    assert sorted(p.name for p in folder.iterdir()) == ["01-after-choosing.json", "01-after-choosing.png",
                                                       "02-phone.json", "02-phone.png"]
    note = json.loads((folder / "01-after-choosing.json").read_text())
    assert note["name"] == "After choosing" and note["url"] == url and note["title"] == "Plans"
    assert Image.open(folder / "01-after-choosing.png").size == (1280, 800)
    assert Image.open(folder / "02-phone.png").size[0] == 780 and note["viewport"] == "1280x800"

    # and Kiln takes it from there
    sandbox_box, sandbox = box
    run = finished(svc, sandbox)
    for p in sorted(folder.glob("*.png")):
        sandbox_box.add(run.id, p.name, p.read_bytes(), p.stat().st_mtime,
                        (folder / p.name.replace(".png", ".json")).read_bytes())
    assert runs.evidence.collect(run)["kept"] == 2
    assert [e["name"] for e in runs.evidence.list(run.id)] == ["After choosing", "Phone"]


# Kiln in the run

def test_kiln_shot_is_installed_with_each_run_and_knows_its_run(box):
    from app.runners import ClaudeCodeRunner, RunSpec

    sandbox_box, sandbox = box
    runner = ClaudeCodeRunner(sandbox_box.backend, gateway=object())
    spec = RunSpec(run_id="abcdef123456", container_id=sandbox.container_id, prompt="x", timeout=60, max_turns=5,
                   branch="agent/abcdef123456")
    asyncio.run(runner.provision_hooks(spec))
    files, modes = sandbox_box.backend.files, sandbox_box.backend.file_modes
    wrapper = files[(sandbox.container_id, "/usr/local/bin/kiln-shot")]
    assert modes[(sandbox.container_id, "/usr/local/bin/kiln-shot")] == 0o755
    assert b"/usr/local/lib/kiln/kiln_shot.py" in wrapper and b"-I" in wrapper
    assert files[(sandbox.container_id, "/usr/local/lib/kiln/kiln_shot.py")] == (APP / "kiln_shot.py").read_bytes()
    assert ClaudeCodeRunner.kiln_env(spec)["KILN_RUN_ID"] == "abcdef123456"


def test_the_agent_is_told_when_to_take_screenshots():
    from app.runners import SYSTEM_PROMPT

    skills = {p: d.decode() for p, d, _ in plugin_entries() if p.endswith("SKILL.md")}
    skill = skills["usr/local/lib/kiln/plugins/kiln/skills/screenshots/SKILL.md"]
    assert "kiln-shot" in skill and "--steps" in skill and "Read tool" in skill
    assert "kiln:screenshots" in SYSTEM_PROMPT
    assert "/workspace/.kiln/evidence/$KILN_RUN_ID/" in REVIEWER_BODY


# Collecting

def test_collect_rebuilds_images_and_refuses_junk(box, svc, runs, backend):
    sandbox_box, sandbox = box
    run = finished(svc, sandbox)
    payload = b"<script>alert(document.cookie)</script>PK\x03\x04zip-inside"
    polyglot = png() + payload
    sandbox_box.add(run.id, "01-home.png", polyglot, 100.0, {"name": "Home \u202eevil", "url": "http://localhost:5173/",
                                                            "title": "Acme\x07", "viewport": "1280x800"})
    sandbox_box.add(run.id, "02-photo.jpg", jpeg(), 101.0, b"{not json")
    sandbox_box.add(run.id, "03-fake.png", b"<html><body>not an image</body></html>", 102.0)
    sandbox_box.add(run.id, "04-anim.png", b"GIF89a" + png()[6:], 103.0)
    sandbox_box.add(run.id, "05-huge.png", b"x", 104.0, size=evidence.MAX_FILE + 1)
    sandbox_box.add(run.id, "06-broken.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 200, 105.0)
    sandbox_box.listing[run.id] += ["106.0 10 ../../etc/passwd.png", "107.0 10 .hidden.png", "junk line"]

    result = runs.evidence.collect(run)
    assert result["kept"] == 2
    assert {r.split(" ")[0] for r in result["refused"]} == {"03-fake.png", "04-anim.png", "05-huge.png", "06-broken.png"}
    rows = runs.evidence.list(run.id)
    assert [r["file"] for r in rows] == ["01-home.png", "02-photo.jpg"]
    home, photo = rows
    stored = runs.evidence.read(home)
    assert payload not in stored and stored.startswith(b"\x89PNG") and stored != polyglot
    assert Image.open(io.BytesIO(stored)).size == (320, 200) and (home["width"], home["height"]) == (320, 200)
    assert home["name"] == "Home  evil" and home["title"] == "Acme" and home["url"] == "http://localhost:5173/"
    assert photo["name"] == "photo" and photo["url"] == "" and photo["mime"] == "image/jpeg"
    assert Image.open(io.BytesIO(runs.evidence.read(photo, thumb=True))).format == "JPEG"
    assert oct(runs.evidence.path(home["id"]).stat().st_mode & 0o777) == "0o600"
    # nothing outside the run's folder was read, and the folder was emptied afterwards
    assert not any("passwd" in path for _, path in backend.files if path.endswith("passwd.png"))
    assert sandbox_box.cleaned == [run.id]
    # the owner can tell, and the report counts them
    note = [e for e in svc.db.run_events(run.id) if e.get("evidence") is not None][-1]
    assert "Kept 2 screenshots" in note["text"] and "Refused 4 files" in note["text"] and note["evidence"] == 2
    assert json.loads(svc.db.get_run(run.id).report)["facts"]["screenshots"] == 2
    [audit] = [a for a in svc.db.list_audit() if a["action"] == "evidence.collect"]
    assert audit["detail"]["kept"] == 2 and len(audit["detail"]["refused"]) == 4
    # collecting again keeps nothing twice
    assert runs.evidence.collect(run)["kept"] == 0 and runs.evidence.count(run.id) == 2


def test_only_the_newest_are_kept(box, svc, runs):
    sandbox_box, sandbox = box
    run = finished(svc, sandbox)
    small = png(40, 30)
    for i in range(KEEP + 5):
        sandbox_box.add(run.id, f"{i + 1:02d}-page.png", small, 1000.0 + i)
    result = runs.evidence.collect(run)
    assert result["kept"] == KEEP and result["over_limit"] == 5
    files = [r["file"] for r in runs.evidence.list(run.id)]
    assert files[0] == "06-page.png" and files[-1] == f"{KEEP + 5}-page.png"


def test_a_builders_screenshots_go_to_its_lead(box, svc, runs):
    sandbox_box, sandbox = box
    lead = finished(svc, sandbox, "abcabc00000a", role="lead")
    builder = finished(svc, sandbox, "abcabc00000b", role="builder", lead_run_id=lead.id)
    sandbox_box.add(builder.id, "01-form.png", png(), 50.0)
    asyncio.run(runs.evidence.run_finished(svc.db.get_run(builder.id)))
    assert [r["source_run"] for r in runs.evidence.list(lead.id)] == [builder.id]
    assert runs.evidence.list(builder.id) == []
    # a builder that finished after its lead's collection is still picked up by the lead's
    sandbox_box.add(builder.id, "02-later.png", png(), 60.0)
    sandbox_box.add(lead.id, "01-merged.png", png(), 70.0)
    runs.evidence.collect(lead)
    assert [r["file"] for r in runs.evidence.list(lead.id)] == ["01-form.png", "02-later.png", "01-merged.png"]
    assert json.loads(svc.db.get_run(lead.id).report)["facts"]["screenshots"] == 3


def test_collection_runs_when_a_run_finishes(box, svc, runs, admin):
    from tests.test_runs import start, wait_final

    sandbox_box, sandbox = box
    calls = []
    original = runs.evidence.collect
    runs.evidence.collect = lambda run: calls.append(run.id) or original(run)
    r = start(admin, sandbox.id)
    rid = r.json()["id"]
    wait_final(admin, rid)
    for _ in range(100):
        if calls:
            break
        asyncio.run(asyncio.sleep(0.02))
    assert calls == [rid]


def test_a_stopped_sandbox_is_left_alone(box, svc, runs):
    sandbox_box, sandbox = box
    run = finished(svc, sandbox)
    sandbox_box.add(run.id, "01-a.png", png(), 1.0)
    svc.db.update_sandbox(sandbox, state="stopped")
    assert runs.evidence.collect(run) == {"kept": 0, "refused": []}


# Serving

def test_the_api_lists_and_serves_with_strict_headers(box, svc, runs, admin, client):
    sandbox_box, sandbox = box
    run = finished(svc, sandbox)
    sandbox_box.add(run.id, "01-home.png", png(), 10.0, {"name": "Home", "url": "http://localhost:8000/"})
    runs.evidence.collect(run)
    r = admin.get(f"/api/runs/{run.id}/evidence")
    assert r.status_code == 200
    body = r.json()
    [item] = body["items"]
    assert body["keep"] == KEEP and item["name"] == "Home" and item["url"] == "http://localhost:8000/"
    assert "sha256" not in item and "file" not in item
    for suffix, kind in (("", "image/png"), ("?thumb=1", "image/jpeg")):
        img = admin.get(f"/api/evidence/{item['id']}{suffix}")
        assert img.status_code == 200 and img.headers["content-type"] == kind
        assert img.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in img.headers["content-security-policy"]
        assert "default-src 'none'" in img.headers["content-security-policy"]
        assert img.headers["cross-origin-resource-policy"] == "same-origin"
        assert img.headers["cache-control"].startswith("private")
    assert admin.get("/api/evidence/..%2F..%2Ft.db").status_code == 404
    assert admin.get("/api/evidence/0123456789abcdef").status_code == 404
    assert admin.get("/api/runs/nope00000000/evidence").status_code == 404
    client.post("/api/auth/logout", headers=CSRF)
    assert client.get(f"/api/evidence/{item['id']}").status_code == 401
    assert client.get(f"/api/runs/{run.id}/evidence").status_code == 401


def test_a_file_changed_on_disk_is_not_served(box, svc, runs, admin):
    sandbox_box, sandbox = box
    run = finished(svc, sandbox)
    sandbox_box.add(run.id, "01-home.png", png(), 10.0)
    runs.evidence.collect(run)
    [row] = runs.evidence.list(run.id)
    runs.evidence.path(row["id"]).write_bytes(b"<html>")
    assert admin.get(f"/api/evidence/{row['id']}").status_code == 404


# Deleting

def test_screenshots_go_with_the_runs_other_leftovers(box, svc, runs, admin):
    sandbox_box, sandbox = box
    kept = finished(svc, sandbox, "abcabc000001")
    tidied = finished(svc, sandbox, "abcabc000002")
    for run in (kept, tidied):
        sandbox_box.add(run.id, "01-a.png", png(), 1.0)
        runs.evidence.collect(run)
    files = {r["id"]: runs.evidence.path(r["id"]) for r in runs.evidence.list(tidied.id)}
    svc.db.update_run(tidied, tidied_at=1.0)
    orphan = runs.evidence.root / "fedcba9876543210.bin"
    orphan.write_bytes(b"left by a crash")
    os.utime(orphan, (1, 1))
    assert asyncio.run(runs.jobs.run_now("evidence-sweep")) is None
    assert runs.evidence.list(tidied.id) == [] and not any(p.exists() for p in files.values())
    assert not orphan.exists() and runs.evidence.count(kept.id) == 1
    # destroying the sandbox removes the rest at once
    assert admin.delete(f"/api/sandboxes/{sandbox.id}", headers=CSRF).status_code == 204
    assert runs.evidence.count(kept.id) == 0
    assert list(runs.evidence.root.iterdir()) == []


def test_tidy_up_removes_a_runs_screenshots_with_its_branch(box, svc, runs):
    sandbox_box, sandbox = box
    run = finished(svc, sandbox, "abcabc000003")
    sandbox_box.add(run.id, "01-a.png", png(), 1.0)
    runs.evidence.collect(run)
    plan = {"groups": {"merged": [{"run": run.id, "branch": run.branch}], "archived": [], "leftovers": [],
                       "old": []}}
    runs.housekeeping.plan = lambda sandbox_id: plan
    original = sandbox_box.backend.exec
    sandbox_box.backend.exec = lambda cid, cmd, t, env=None: (
        ok(f"deleted {run.branch}\nDONE\n") if env and "AH_DEL_BRANCHES" in env else original(cid, cmd, t, env))
    runs.housekeeping.apply(sandbox.id, ["merged"], "test")
    assert runs.evidence.count(run.id) == 0


# Report and pull request

def test_the_report_and_pull_request_count_screenshots():
    report = json.dumps({"summary": "", "sections": {}, "facts": {"files": 2, "insertions": 3, "deletions": 1}})
    updated = with_screenshots(report, 4)
    assert json.loads(updated)["facts"]["screenshots"] == 4
    assert with_screenshots("not json", 3) == "not json"
    run = Run(id="abcabc000009", sandbox_id="s", runner="claude-code", prompt="Pricing page", timeout=60,
              max_turns=5, branch="agent/abcabc000009", report=updated)
    body = pr_body(run)
    assert "4 screenshots of the running app, in Kiln" in body and "abcabc000009" in body
    assert "screenshot" not in pr_body(dataclasses.replace(run, report=report))


# The gate

@pytest.fixture
def gated(box, svc):
    sandbox_box, sandbox = box
    q = Quality(screenshots=True)
    run = Run(id="abcabc0000aa", sandbox_id=sandbox.id, runner="claude-code", prompt="x", timeout=60, max_turns=5,
              state="running", start_sha="a" * 40, quality=q.dump())
    svc.db.insert_run(run)
    return sandbox_box, run


def stop(runs, run):
    return asyncio.run(ask_for_screenshots(runs, run, HookCall("Stop", "1-1", {"stop_hook_active": False})))


def test_gate_is_off_by_default_and_installed_when_on(gated, runs, svc):
    _, run = gated
    assert gate_applies(run)
    plain = dataclasses.replace(run, quality=None)
    assert not gate_applies(plain) and not gate_applies(dataclasses.replace(run, role="builder"))
    assert not gate_applies(dataclasses.replace(run, role="attempt"))  # attempts may not start the preview
    sb = svc.get(run.sandbox_id)
    assert "Stop" in runs._spec(run, sb).hooks and "Stop" not in runs._spec(plain, sb).hooks


def test_gate_asks_once_when_the_ui_changed_without_screenshots(gated, runs, backend, svc):
    _, run = gated
    backend.exec_replies = [("--name-only", ok("src/App.tsx\nsrc/api.py\n")), ("ls-files", ok("src/new.css\n"))]
    r = stop(runs, run)
    assert r is not None and r.code == 2 and "src/App.tsx" in r.stderr and "src/new.css" in r.stderr
    assert "kiln-shot" in r.stderr and "src/api.py" not in r.stderr
    assert any(e.get("screenshot_gate") for e in svc.db.run_events(run.id))
    assert stop(runs, run) is None  # only once


def test_gate_passes_with_screenshots_or_without_ui_changes(gated, runs, backend):
    sandbox_box, run = gated
    backend.exec_replies = [("--name-only", ok("src/api.py\nREADME.md\n")), ("ls-files", ok(""))]
    assert stop(runs, run) is None
    backend.exec_replies = [("--name-only", ok("templates/index.html\n")), ("ls-files", ok(""))]
    sandbox_box.add(run.id, "01-home.png", png(), 1.0)
    assert stop(runs, run) is None
    sandbox_box.listing.clear()
    assert stop(runs, run).code == 2


def test_the_settings_api_turns_the_gate_on(admin):
    sb = make_sandbox(admin)
    assert sb["quality"]["screenshots"] is False
    r = admin.patch(f"/api/sandboxes/{sb['id']}", json={"quality": {"screenshots": True}}, headers=CSRF)
    assert r.status_code == 200 and r.json()["quality"]["screenshots"] is True
    assert r.json()["quality"]["coverage_floor"] == 80


def test_evidence_table_survives_a_restart(runs, svc, data_dir):
    again = Evidence(runs)  # ensure() is idempotent
    assert again.list("abcabc000001") == []
