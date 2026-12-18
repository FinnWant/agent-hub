"""The harness's own logic, without a Kiln: task files, scoring, comparison.

    python3 -m pytest -q evals
"""

import json

import run_evals as ev


def rec(task, ok, state="succeeded", cost=1.0, pinned=True, regression=True):
    return {"task": task, "kind": "single-file", "state": state, "pinned": pinned, "cost_est": cost,
            "duration_s": 600, "usage": {"input": 1000, "output": 100},
            "acceptance": {"passed": ok}, "regression": {"passed": regression}}


def scored(*recs):
    for r in recs:
        r["verified"] = ev.verified(r)
    return list(recs)


def test_task_files_are_valid():
    tasks = ev.load_tasks()
    assert len(tasks) >= 5 and len({t["id"] for t in tasks}) == len(tasks)
    for t in tasks:
        assert len(t["base_commit"]) == 40 and t["acceptance"]["files"]
        assert all(p.startswith("backend/tests/test_eval_hidden_") for p in t["acceptance"]["files"])


def test_verified_needs_hidden_tests_regression_and_the_pinned_commit():
    assert ev.verified(rec("a", True))
    assert not ev.verified(rec("a", False))
    assert not ev.verified(rec("a", True, regression=False))
    assert not ev.verified(rec("a", True, pinned=False))
    assert not ev.verified({**rec("a", True), "harness_error": "boom"})


def test_metrics_and_amplification(capsys):
    a = scored(rec("t1", True), rec("t2", True), rec("t3", False), rec("t4", True))
    b = scored(rec("t1", True, cost=2), rec("t2", False), rec("t3", False), rec("t4", True, cost=2))
    m = ev.metrics(a)
    assert m["verified"] == 3 and m["success"] == 0.75 and m["false_success"] == 0.25
    assert m["cost_per_verified"] == round(4 / 3, 2)
    ev.compare(a, b)
    out = capsys.readouterr().out
    assert "error amplification (B failures / A failures): 2.00" in out and "t2: pass -> fail" in out


def test_results_round_trip(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in scored(rec("t1", True))))
    assert ev.load_results([str(p)])[0]["task"] == "t1"


def test_defects_escaped_and_caught_are_counted(capsys):
    a = scored(rec("t1", True), rec("t2", False))
    b = scored({**rec("t1", True), "findings": {"fast_check": 2, "check_failed": 1}},
               {**rec("t2", True), "findings": {"coverage_below_floor": 1}})
    ma, mb = ev.metrics(a), ev.metrics(b)
    assert ma["escaped"] == 1 and ma["caught"] == {}
    assert mb["escaped"] == 0 and mb["caught"] == {"check_failed": 1, "coverage_below_floor": 1, "fast_check": 2}
    ev.compare(a, b)
    out = capsys.readouterr().out
    assert "escaped" in out and "caught: fast_check" in out


def test_gates_have_a_default_for_python_tasks():
    g = ev.DEFAULT_GATES["python"]
    assert "{file}" in g["fast_cmd"] and "--cov-report=xml" in g["coverage_cmd"] and g["coverage_floor"] == 80


def test_results_can_be_narrowed_to_a_kind():
    recs = scored(rec("t1", True), {**rec("t2", False), "kind": "multi-file"})
    assert [r["task"] for r in ev.of_kind(recs, ["multi-file"])] == ["t2"] and len(ev.of_kind(recs, None)) == 2


def test_a_missions_cost_includes_its_builders():
    class FakeKiln:
        def call(self, method, path, body=None, timeout=60):
            if path == "/runs/lead/mission":
                return {"tasks": [{"state": "merged", "runs": ["b1", "b2"]}, {"state": "cancelled", "runs": []},
                                  {"state": "merged", "runs": ["b3"]}]}
            return {"cost_est": {"/runs/b1": 0.5, "/runs/b2": 0.25, "/runs/b3": None}[path]}

    assert ev.mission_of(FakeKiln(), "lead") == {"tasks": {"merged": 2, "cancelled": 1}, "builders": 3,
                                                 "builder_cost": 0.75}
