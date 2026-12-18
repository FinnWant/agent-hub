# Evals

Real tasks that Kiln's agents run the normal way, scored by **hidden acceptance tests** the
agent never sees. Every change to how agents work is measured against the same tasks:
checks, helpers, missions, models, effort, team size. Phase 0 of the multi-agent plan records
today's single-agent **baseline**, and each later phase has to beat it.

## Running

On a machine that can reach Kiln (the server itself, or over Tailscale):

```bash
export KILN_URL=http://127.0.0.1:8090      # or your PUBLIC_URL
python3 evals/run_evals.py validate        # once: checks the tasks themselves, no agent, no usage
python3 evals/run_evals.py run --label baseline
```

Each task runs in turn: a fresh sandbox, the repository cloned and pinned to the task's
commit, one run with the task's prompt, then the hidden tests and the regression suite, then
the sandbox is removed. Results go to `evals/results/<label>-<time>.jsonl`, one line per task.

- **Capacity:** each task needs a free sandbox slot (Kiln allows 2 at a time), so stop one
  first if both are in use.
- **Usage:** a full run uses real subscription usage, about one ordinary run per task.
  `--account 2` puts the runs on your second account. `--task <id>` runs only some tasks.
- **Inspecting:** `--keep` leaves the sandboxes in place so you can look at them.

To measure the quality gates (Phase 1), run the same tasks with them on and compare:

```bash
python3 evals/run_evals.py run --label phase1 --gates
```

`--gates` sets a syntax check after each edit and coverage of changed lines (80% floor) on each
task's sandbox; a task's own `"gates"` object (the same fields as the Settings card:
`fast_cmd`, `protected`, `coverage_cmd`, `coverage_file`, `coverage_floor`) replaces the default.

To measure teams (Phase 2) against Phase 1 on the tasks that span several files:

```bash
python3 evals/run_evals.py run --label phase2 --gates --team --kind multi-file
python3 evals/run_evals.py compare evals/results/phase1-*.jsonl evals/results/phase2-*.jsonl --kind multi-file
```

Phase 2 is done when it verifies more multi-file tasks than Phase 1 at a cost per verified task
you find acceptable.

Missions (Phase 3) against teams, on the same tasks:

```bash
python3 evals/run_evals.py run --label phase3 --gates --mission --kind multi-file
python3 evals/run_evals.py compare evals/results/phase2-*.jsonl evals/results/phase3-*.jsonl --kind multi-file
```

A mission's `cost_est` includes its builders (`builder_cost`); `tasks` counts its tasks by final
state. Phase 3 is done when missions verify more of these tasks than teams, and error
amplification (escaped defects of B ÷ escaped defects of A) is 1.0 or below. Both suites need tasks
with parts that really are independent; only two of today's tasks span several files.

```bash
python3 evals/run_evals.py summary evals/results/baseline-*.jsonl
python3 evals/run_evals.py compare evals/results/baseline-A.jsonl evals/results/phase1-B.jsonl
```

## What's measured

| Metric | Meaning |
|---|---|
| **verified** | Hidden tests pass, the regression suite passes, and the run started from the pinned commit. This is the headline number. |
| false successes | The run said it succeeded but isn't verified. These are the defects the quality gates have to catch. |
| cost per verified task | Gateway-metered usage at API list prices ÷ verified tasks. A subscription isn't billed per token; this is for comparing approaches. |
| **escaped** | Defects that got through: the run finished as a success, but the hidden tests or the regression suite fail. Phase 1's exit check wants fewer than the baseline. |
| caught by the gates | Problems Kiln's gates caught and sent back during the runs, by kind (fast check, checks failed, coverage, protected files). |
| tokens per verified task | The same, in tokens. |
| median minutes | Run time, not counting time spent waiting on you. |
| **error amplification** | `compare` only: B's failure rate ÷ A's. The plan's gate for multi-agent missions is ≤ 1.0 against the single-agent baseline. |

Run a phase two or three times before trusting a small difference. Agents vary from run to run.

## Adding tasks

The plan calls for about 20 tasks, drawn from real work in your repositories. Five seed tasks on
this repository are included (`evals/tasks/kiln-*.json`). Add the rest from your other projects,
mixing kinds:

- `single-file`: a focused change in one place.
- `multi-file`: touches several modules, and some judgment about where things go.
- `parallel`: splits naturally into independent parts. These are the tasks that missions should
  speed up, and where error amplification shows first.

A task is one JSON file whose name is its `id`:

```json
{
  "id": "myapp-csv-export",
  "title": "Export reports as CSV",
  "repo_url": "https://github.com/you/myapp",
  "base_commit": "<full 40-character sha on the repository>",
  "template": "python",
  "kind": "multi-file",
  "timeout_minutes": 30,
  "max_turns": 80,
  "prompt": "What you'd type into Kiln, with enough detail that the hidden tests are fair.",
  "checks": "optional: the sandbox's Checks command during the run, as you'd normally set it",
  "acceptance": {
    "files": {"tests/test_eval_hidden_csv.py": "...hidden test source..."},
    "command": "pip install -q -r requirements-dev.txt && python -m pytest -q tests/test_eval_hidden_csv.py",
    "timeout": 600
  },
  "regression": {"command": "python -m pytest -q", "timeout": 600}
}
```

Rules that keep the numbers honest:

1. **Pin a commit, not a branch.** The harness puts a local branch on `base_commit` in the
   sandbox, so a task always starts from the same code. The commit must be reachable from a
   branch on the remote.
2. **The prompt states the interface the tests use** (names, routes, settings). Hidden tests
   judge whether the behaviour is right, not whether the agent guessed the same names.
3. **Run `validate` after adding a task.** On the untouched base, the hidden tests must fail
   and the regression suite must pass. A task that passes before any work measures nothing.
4. **Prove the task can be passed:** apply a reference fix to the base commit by hand and
   check the hidden tests pass. The seed tasks were checked this way.
5. **Never put hidden tests in the repository at `base_commit`.** The harness copies them in
   only after the run.
