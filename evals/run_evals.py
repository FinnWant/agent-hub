#!/usr/bin/env python3
"""Kiln's eval set: real tasks, run by Kiln's agents, scored by hidden acceptance tests.

Every change to how agents work (checks, helpers, missions, model and effort choices) is
judged against the same tasks, so "better" means measured, not felt. See evals/README.md.

    python3 evals/run_evals.py run --label baseline              # every task in evals/tasks
    python3 evals/run_evals.py run --label baseline --task kiln-format-size
    python3 evals/run_evals.py validate                          # the hidden tests fail on the base
    python3 evals/run_evals.py summary evals/results/baseline-*.jsonl
    python3 evals/run_evals.py compare evals/results/baseline-X.jsonl evals/results/phase1-Y.jsonl

Connection: KILN_URL (default http://127.0.0.1:8090) and KILN_PASSWORD (asked for if unset).
Standard library only; talks to a running Kiln over its API, like the web UI does.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import glob
import http.cookiejar
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
RESULTS = HERE / "results"
PIN_BRANCH = "kiln-eval-base"
FINAL = {"succeeded", "failed", "cancelled", "timed_out"}
REQUIRED = ("id", "repo_url", "base_commit", "template", "kind", "prompt", "acceptance")
KINDS = ("single-file", "multi-file", "parallel")


# ---------------------------------------------------------------------------
# Kiln API
# ---------------------------------------------------------------------------

class KilnError(Exception):
    pass


class Kiln:
    def __init__(self, url: str, password: str) -> None:
        self.url = url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.call("POST", "/auth/login", {"password": password})

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 120):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.url}/api{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Requested-With": "agent-hub"})
        try:
            with self.opener.open(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise KilnError(f"{method} {path}: {e.code} {detail}") from None
        return json.loads(raw) if raw else None

    def sh(self, sandbox_id: str, argv: list[str], timeout: int = 600) -> dict:
        return self.call("POST", f"/sandboxes/{sandbox_id}/exec", {"cmd": argv, "timeout": timeout},
                         timeout=timeout + 30)

    def put(self, sandbox_id: str, path: str, text: str) -> None:
        """Write a file into /workspace as the sandbox user (hidden tests: copied in after the run)."""
        b64 = base64.b64encode(text.encode()).decode()
        r = self.sh(sandbox_id, ["sh", "-c", 'mkdir -p "$(dirname "$0")" && printf %s "$1" | base64 -d > "$0"',
                                 path, b64], 60)
        if r["exit_code"] != 0:
            raise KilnError(f"couldn't write {path}: {r['output'][-300:]}")


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

def load_tasks(only: list[str] | None = None) -> list[dict]:
    tasks = []
    for path in sorted(TASKS.glob("*.json")):
        t = json.loads(path.read_text())
        missing = [k for k in REQUIRED if k not in t]
        if missing or t["kind"] not in KINDS or "command" not in t["acceptance"]:
            raise SystemExit(f"{path.name}: missing {missing or 'acceptance.command'} or bad kind")
        if t["id"] != path.stem:
            raise SystemExit(f"{path.name}: id must match the file name")
        if not only or t["id"] in only:
            tasks.append(t)
    if only and len(tasks) != len(set(only)):
        raise SystemExit(f"unknown task(s): {sorted(set(only) - {t['id'] for t in tasks})}")
    return tasks


# The quality gates a `run --gates` attempt turns on (Kiln's Phase 1), unless a task sets its own
# "gates". A syntax check after every edit, and coverage of the run's changed lines.
VENV = ("cd backend && python3 -m venv /tmp/kiln-eval-venv && "
        "/tmp/kiln-eval-venv/bin/pip install -q -r requirements-dev.txt pytest-cov && ")
DEFAULT_GATES = {
    "python": {
        "fast_cmd": "case {file} in *.py) python3 -m py_compile {file};; esac",
        "coverage_cmd": VENV + "/tmp/kiln-eval-venv/bin/python -m pytest -q -p no:cacheprovider --cov=app "
                               "--cov-report=xml:../coverage.xml",
        "coverage_file": "coverage.xml",
        "coverage_floor": 80,
    },
}


def setup_sandbox(k: Kiln, task: dict, account: str | None, gates: bool = False, team: bool = False) -> str:
    """A fresh sandbox with the repository cloned and a local branch pinned to base_commit, so
    every attempt starts from the same code however the repository moves on."""
    name = f"eval-{task['id']}"[:40]
    sb = k.call("POST", "/sandboxes", {"name": name, "template": task["template"], "repo_url": task["repo_url"],
                                       "memory": task.get("memory", "2g")})
    sid = sb["id"]
    if sb["state"] != "running":
        raise KilnError(f"sandbox {name} is {sb['state']}: {sb.get('error')}")
    k.call("POST", f"/sandboxes/{sid}/clone", timeout=600)
    commit = task["base_commit"]
    r = k.sh(sid, ["sh", "-c", 'git cat-file -e "$0^{commit}" && git branch -f "$1" "$0"', commit, PIN_BRANCH], 60)
    if r["exit_code"] != 0:
        raise KilnError(f"base commit {commit} isn't in {task['repo_url']}: {r['output'][-300:]}")
    settings: dict = {"base_branch": PIN_BRANCH, "verify_cmd": task.get("checks", "")}
    if account:
        settings["account"] = account
    if gates:
        settings["quality"] = task.get("gates", DEFAULT_GATES.get(task["template"], {}))
    if team:
        settings["team"] = True
    k.call("PATCH", f"/sandboxes/{sid}", settings)
    return sid


def run_command(k: Kiln, sid: str, spec: dict | str | None) -> dict | None:
    if not spec:
        return None
    if isinstance(spec, str):
        spec = {"command": spec}
    for path, text in (spec.get("files") or {}).items():
        k.put(sid, path, text)
    r = k.sh(sid, ["bash", "-lc", spec["command"]], int(spec.get("timeout", 600)))
    return {"passed": r["exit_code"] == 0 and not r["timed_out"], "exit_code": r["exit_code"],
            "timed_out": r["timed_out"], "output": r["output"][-3000:]}


def wait_run(k: Kiln, rid: str, limit_s: float) -> dict:
    deadline = time.monotonic() + limit_s
    while True:
        run = k.call("GET", f"/runs/{rid}")
        if run["state"] in FINAL:
            return run
        if time.monotonic() > deadline:
            k.call("POST", f"/runs/{rid}/cancel")
            raise KilnError(f"run {rid} still {run['state']} after {limit_s / 60:.0f} min; cancelled")
        time.sleep(10)


def attempt(k: Kiln, task: dict, label: str, account: str | None, keep: bool, gates: bool = False,
            team: bool = False, mission: bool = False) -> dict:
    rec: dict = {"task": task["id"], "kind": task["kind"], "label": label, "started_at": time.time(),
                 "gates": gates, "team": team, "mission": mission}
    sid = None
    try:
        sid = setup_sandbox(k, task, account, gates, team)
        run = k.call("POST", f"/sandboxes/{sid}/runs", {
            "prompt": task["prompt"], "fresh": True, "timeout_minutes": task.get("timeout_minutes", 30),
            "max_turns": task.get("max_turns", 100), **({"mode": "mission"} if mission else {})})
        print(f"  run {run['id']} in sandbox {sid}", flush=True)
        # Owner waits (approvals, budgets) pause a run's clock, so allow some slack.
        run = wait_run(k, run["id"], task.get("timeout_minutes", 30) * 60 + 1800)
        rec.update({"run": run["id"], "state": run["state"], "error": run["error"], "checks": run["verify"],
                    "fix_rounds": run["verify_attempts"], "num_turns": run["num_turns"],
                    "account": run.get("account"), "mission_id": run.get("mission_id"),
                    "roles_version": run.get("roles_version"),
                    "pinned": run.get("start_sha") == task["base_commit"],
                    "duration_s": round((run["finished_at"] or time.time()) - (run["started_at"] or time.time()), 1),
                    "cost_est": run["cost_est"], "usage": run["usage"],
                    "files": ((run.get("report") or {}).get("facts") or {}).get("files")})
        rec["findings"] = findings_of(k, sid, run["id"])
        if mission:
            rec.update(mission_of(k, run["id"]))
            rec["cost_est"] = round((rec["cost_est"] or 0) + rec["builder_cost"], 4)  # the whole mission
        if run.get("branch") and run.get("commit_sha"):
            k.sh(sid, ["git", "checkout", "-q", run["branch"]], 60)
        rec["acceptance"] = run_command(k, sid, task["acceptance"])
        rec["regression"] = run_command(k, sid, task.get("regression"))
    except KilnError as e:
        rec["harness_error"] = str(e)
    finally:
        if sid and not keep:
            try:
                k.call("DELETE", f"/sandboxes/{sid}", timeout=300)
            except KilnError as e:
                print(f"  couldn't remove sandbox {sid}: {e}", file=sys.stderr)
    rec["verified"] = verified(rec)
    return rec


def findings_of(k: Kiln, sid: str, run_id: str) -> dict[str, int]:
    """What Kiln's gates caught during the run, counted by kind (empty before Phase 1)."""
    try:
        recent = k.call("GET", f"/sandboxes/{sid}/findings").get("recent", [])
    except KilnError:
        return {}
    out: dict[str, int] = {}
    for f in recent:
        if f.get("run_id") == run_id:
            out[f["kind"]] = out.get(f["kind"], 0) + 1
    return out


def mission_of(k: Kiln, lead_id: str) -> dict:
    """A mission's shape: its tasks by final state, its builder runs and what they cost."""
    try:
        view = k.call("GET", f"/runs/{lead_id}/mission")
    except KilnError:
        return {"tasks": {}, "builders": 0, "builder_cost": 0.0}
    states: dict[str, int] = {}
    cost, builders = 0.0, 0
    for t in view.get("tasks", []):
        states[t["state"]] = states.get(t["state"], 0) + 1
        for rid in t.get("runs", []):
            builders += 1
            try:
                cost += k.call("GET", f"/runs/{rid}").get("cost_est") or 0.0
            except KilnError:
                pass
    return {"tasks": states, "builders": builders, "builder_cost": round(cost, 4)}


def verified(rec: dict) -> bool:
    """The task is done right: the hidden tests pass, nothing else broke, and the run started
    from the pinned commit."""
    acc, reg = rec.get("acceptance"), rec.get("regression")
    return bool(acc and acc["passed"] and (reg is None or reg["passed"]) and rec.get("pinned")
                and not rec.get("harness_error"))


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def load_results(paths: list[str]) -> list[dict]:
    recs = []
    for pattern in paths:
        for p in sorted(glob.glob(pattern)) or [pattern]:
            recs += [json.loads(line) for line in Path(p).read_text().splitlines() if line.strip()]
    return recs


def of_kind(recs: list[dict], kinds: list[str] | None) -> list[dict]:
    return [r for r in recs if not kinds or r.get("kind") in kinds]


def metrics(recs: list[dict]) -> dict:
    scored = [r for r in recs if not r.get("harness_error")]
    n = len(scored)
    ok = [r for r in scored if r["verified"]]
    cost = sum(r.get("cost_est") or 0 for r in scored)
    toks = sum(((r.get("usage") or {}).get("input", 0) + (r.get("usage") or {}).get("output", 0)) for r in scored)
    durations = [r["duration_s"] for r in scored if r.get("duration_s")]
    caught: dict[str, int] = {}
    for r in scored:
        for kind, count in (r.get("findings") or {}).items():
            caught[kind] = caught.get(kind, 0) + count
    return {
        "tasks": len(recs), "scored": n, "harness_errors": len(recs) - n,
        "verified": len(ok), "success": len(ok) / n if n else 0.0,
        "run_succeeded": sum(r.get("state") == "succeeded" for r in scored) / n if n else 0.0,
        # A run that says it succeeded but fails the hidden tests: the defect Kiln must catch.
        "false_success": sum(r.get("state") == "succeeded" and not r["verified"] for r in scored) / n if n else 0.0,
        "checks_passed": sum(r.get("checks") == "passed" for r in scored),
        # Defects that got through: the run finished as a success but the hidden tests or the
        # regression suite fail. The Phase 1 exit check wants fewer of these than the baseline.
        "escaped": sum(r.get("state") == "succeeded" and not r["verified"] for r in scored),
        # Defects Kiln's gates caught (and sent back) during the runs, by kind.
        "caught": dict(sorted(caught.items())),
        "cost_est": round(cost, 2),
        "cost_per_verified": round(cost / len(ok), 2) if ok else None,
        "tokens_per_verified": round(toks / len(ok)) if ok else None,
        "median_minutes": round(statistics.median(durations) / 60, 1) if durations else None,
    }


def print_summary(recs: list[dict]) -> None:
    for r in recs:
        acc = r.get("acceptance") or {}
        mark = "PASS" if r["verified"] else "fail"
        why = r.get("harness_error") or ("" if r["verified"] else
                                         f"run {r.get('state')}, hidden tests {'pass' if acc.get('passed') else 'fail'}"
                                         + ("" if r.get("pinned", True) else ", NOT from the pinned commit"))
        print(f"  {mark}  {r['task']:<32} {r.get('kind', ''):<12} ${r.get('cost_est') or 0:>6.2f}  {why}")
    m = metrics(recs)
    per = f", ~${m['cost_per_verified']} per verified task" if m["cost_per_verified"] is not None else ""
    errors = f" · {m['harness_errors']} harness errors" if m["harness_errors"] else ""
    print(f"\n  verified {m['verified']}/{m['scored']} ({m['success']:.0%})"
          f" · false successes {m['false_success']:.0%}"
          f" · ~${m['cost_est']} at API prices{per}"
          f" · median {m['median_minutes']} min{errors}")
    if m["caught"]:
        print("  caught by the gates: " + ", ".join(f"{k} {v}" for k, v in m["caught"].items()))


def compare(a: list[dict], b: list[dict]) -> None:
    ma, mb = metrics(a), metrics(b)
    print(f"{'':<22}{'A':>12}{'B':>12}")
    for key in ("verified", "success", "false_success", "escaped", "cost_per_verified", "tokens_per_verified",
                "median_minutes"):
        va, vb = ma[key], mb[key]
        fmt = (lambda v: f"{v:.0%}") if key in ("success", "false_success") else (lambda v: f"{v}")
        print(f"{key:<22}{fmt(va) if va is not None else '-':>12}{fmt(vb) if vb is not None else '-':>12}")
    for kind in sorted(set(ma["caught"]) | set(mb["caught"])):
        print(f"{'caught: ' + kind:<22}{ma['caught'].get(kind, 0):>12}{mb['caught'].get(kind, 0):>12}")
    fa, fb = 1 - ma["success"], 1 - mb["success"]
    # The plan's gate for multi-agent missions: B's failure rate over A's must stay <= 1.0.
    amp = f"{fb / fa:.2f}" if fa else ("1.00" if not fb else "inf")
    print(f"\nerror amplification (B failures / A failures): {amp}")
    by_a, by_b = {r["task"]: r for r in a}, {r["task"]: r for r in b}
    flips = [(t, by_a[t]["verified"], by_b[t]["verified"]) for t in sorted(set(by_a) & set(by_b))
             if by_a[t]["verified"] != by_b[t]["verified"]]
    for t, va, vb in flips:
        print(f"  {t}: {'pass' if va else 'fail'} -> {'pass' if vb else 'fail'}")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def connect() -> Kiln:
    url = os.environ.get("KILN_URL", "http://127.0.0.1:8090")
    password = os.environ.get("KILN_PASSWORD") or getpass.getpass(f"Kiln password for {url}: ")
    return Kiln(url, password)


def cmd_run(args) -> int:
    tasks = [t for t in load_tasks(args.task) if not args.kind or t["kind"] in args.kind]
    k = connect()
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{args.label}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    recs = []
    for i, task in enumerate(tasks, 1):
        print(f"[{i}/{len(tasks)}] {task['id']}", flush=True)
        rec = attempt(k, task, args.label, args.account, args.keep, args.gates, args.team, args.mission)
        recs.append(rec)
        with out.open("a") as f:
            f.write(json.dumps(rec) + "\n")
    print(f"\nresults: {out.relative_to(HERE.parent)}")
    print_summary(recs)
    return 0


def cmd_validate(args) -> int:
    """No agent: on the untouched base, the hidden tests must fail and the regression pass."""
    k = connect()
    bad = 0
    for task in load_tasks(args.task):
        sid = None
        try:
            sid = setup_sandbox(k, task, None)
            k.sh(sid, ["git", "checkout", "-q", PIN_BRANCH], 60)
            acc = run_command(k, sid, task["acceptance"])
            reg = run_command(k, sid, task.get("regression"))
            ok = not acc["passed"] and (reg is None or reg["passed"])
            bad += not ok
            print(f"  {'ok ' if ok else 'BAD'} {task['id']}: hidden tests {'pass (should fail!)' if acc['passed'] else 'fail'}"
                  + ("" if reg is None else f", regression {'passes' if reg['passed'] else 'FAILS'}"))
            if reg is not None and not reg["passed"]:
                print("      " + reg["output"][-800:].replace("\n", "\n      "))
        except KilnError as e:
            bad += 1
            print(f"  BAD {task['id']}: {e}")
        finally:
            if sid:
                k.call("DELETE", f"/sandboxes/{sid}", timeout=300)
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run tasks and record results")
    r.add_argument("--label", required=True, help="e.g. baseline, phase1")
    r.add_argument("--task", action="append", help="only this task (repeatable)")
    r.add_argument("--account", choices=["1", "2"], help="Claude account for the runs")
    r.add_argument("--keep", action="store_true", help="keep the sandboxes for inspection")
    r.add_argument("--gates", action="store_true",
                   help="turn on the quality gates (fast checks, coverage of changed lines)")
    r.add_argument("--team", action="store_true",
                   help="runs are a lead with helpers (scouts, a reviewer) instead of a single agent")
    r.add_argument("--mission", action="store_true",
                   help="runs are missions: a lead that plans tasks for builders in worktrees (Phase 3)")
    r.add_argument("--kind", action="append", help="only tasks of this kind (repeatable), e.g. multi-file")
    v = sub.add_parser("validate", help="check the tasks themselves, without an agent")
    v.add_argument("--task", action="append")
    s = sub.add_parser("summary", help="summarise results files")
    s.add_argument("files", nargs="+")
    s.add_argument("--kind", action="append", help="only tasks of this kind, e.g. multi-file")
    c = sub.add_parser("compare", help="compare two results files (A: before, B: after)")
    c.add_argument("a")
    c.add_argument("b")
    c.add_argument("--kind", action="append", help="only tasks of this kind, e.g. multi-file")
    sub.add_parser("list", help="list the tasks")
    args = p.parse_args(argv)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "validate":
        return cmd_validate(args)
    if args.cmd == "summary":
        print_summary(of_kind(load_results(args.files), args.kind))
        return 0
    if args.cmd == "compare":
        compare(of_kind(load_results([args.a]), args.kind), of_kind(load_results([args.b]), args.kind))
        return 0
    for t in load_tasks():
        print(f"{t['id']:<32} {t['kind']:<12} {t.get('title', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
