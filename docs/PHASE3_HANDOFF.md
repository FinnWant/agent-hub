# Phase 3 (multi-process missions): where it stands

Work in progress on branch `claude/blissful-wozniak-4icn93`. The first commit lays the
groundwork. Nothing is switched on yet: no run gets `role` set, so Kiln behaves exactly as before.

## Done (foundations)
- **Shared hooks.** `hooks.managed_settings` takes its run from `$KILN_RUN_DIR`/`$KILN_REPLY_DIR`,
  so one settings file serves every agent in a sandbox. `RunManager._share_hooks` merges the hooks of
  the other running runs in the sandbox, and `_handle_hook` answers at once any hook that no handler
  of its run wants.
- **Run fields** (`db.py`): `role` (lead|builder), `lead_run_id`, `task_id`, `workdir`, `owns`.
  `list_runs` leaves builders out unless `builders=True`; `builder_runs(lead_id)`.
  Startup reconciliation and hook sharing include builders.
- **`mission_log` table** with `add_mission_log` (numbered Q-n/D-n) and `mission_log`;
  `delete_row("tasks", id)`.
- **Run root.** `quality.run_root(run)` and `in_root(run, cmd)` are used by the fast check, the
  protected guard, git diffs, coverage, `verify.run_check`, and the team fingerprint (which now takes
  the root as `$2`).
- **Worktrees** (`workspace.py`, Git and Fake): `prepare_worktree`, `merge` (gate 3:
  no-ff, aborts on conflict), `unmerge`, `remove_worktree`. `_sh(cwd=)` and `finalize` work inside
  `run.workdir`.
- **Runner.** `RunSpec.role`/`workdir`/`brief`; `LAUNCH_SCRIPT` changes into `$AH_CWD`. `argv` imports
  `orchestrator.builder_prompt` for builders and `orchestrator.MISSION_PROMPT` for leads (**that
  module doesn't exist yet**).
- **Config:** `TEAM_BUILDER_MODEL` (sonnet), `MISSION_MAX_BUILDERS` (3), `MISSION_MAX_TASKS` (12),
  `MISSION_PLAN_GATE` (3).

## Next: `app/orchestrator.py` (design agreed)
- **The `kiln` CLI in the sandbox**, installed in `hooks.provision_entries` like `kiln-ask`. Its
  payload is `$PWD\0arg\0...` sent through kiln-hook as event `KilnTool`. The handler has
  `installed=False` and waits `verify_timeout+120`; add `KILN_TOOL_WAIT` to `kiln_env`.
  Commands by role:
  - Lead: `plan FILE.json`, `delegate T..`, `tasks`, `merge T`, `retry T`, `cancel T`,
    `answer Q-n text`, `decide text`, `message T text`.
  - Builder: `ask "q"` (doesn't block), `report FILE.json`.
  - Both: `note`, `log`.
- **Plan schema:** {id, title, objective, owns[], contracts[], acceptance_tests[], done_when[],
  out_of_scope[], depends_on[]}.
  - Checks: unique ids; `owns` not empty; no overlap of literal prefixes between tasks; every
    dependency exists; no cycles; at most `MISSION_MAX_TASKS`.
  - If the mission would have more than `MISSION_PLAN_GATE` tasks, the owner approves the plan first:
    an owner request of a new kind, `plan` (Approve/Reject, no expiry). Add it to `owner.KINDS`,
    `create`'s "what" map, `answer`'s choice check and `_deliver` (`orchestrator.plan_decided`), and to
    the frontend `Requests.tsx`.
- **Tasks** are rows in the `tasks` table: id `"{lead}:{T}"`, the key in `brief`, the dependencies in
  `depends_on`. States: proposed, planned, running, done, failed, conflict, gate_failed, merged,
  cancelled.
- **Delegate.** Refuse unless the lead's tree is clean (add `workspace.is_clean`; Fake returns True)
  and the task's dependencies are merged; at most `MISSION_MAX_BUILDERS` at once. Then:
  - Builder Run: `role=builder`, `team=True`, branch `agent/<id>`, workdir `/workspace/.kiln/wt/<id>`.
  - Its `quality.protected` adds the task's contracts and acceptance tests.
  - Its prompt is the rendered brief plus the decisions in force.
  - Add an agents row (parent: the lead's agent), then `manager.launch`.
- **`_execute` for builders:**
  - Prepare with `prepare_worktree` instead of `prepare`.
  - Skip the ledger, the checkpoint loop, restore, push, `on_finished`, `lanes.run_ended` and
    `queue.after_run`.
  - Then `orchestrator.run_finished`:
    - Task state from the outcome, plus the verify result.
    - A crash retries automatically once.
    - Always send the lead a message (`proc.send`).
  - When the lead ends, cancel its active builders.
- **Ownership guard** (PreToolUse on edit tools):
  - A builder may edit only what its `owns` patterns match (relative to its worktree), and nothing
    else under /workspace. Paths outside /workspace are allowed.
  - The lead is denied edits under `.kiln/wt/`.
- **Stop.** At the top of `verify.check_before_stop`, when `run.role` is set:
  - Builder: block until a report has been accepted.
  - Lead: let it stop (it waits) while builders run or a plan awaits approval.
  - Lead: block while tasks are done but not merged.
- **Report** (`report.v1`: summary, files_changed, tests, assumptions, open_questions, risks).
  `files_changed` must equal `quality.changed_paths(run)`, and every changed path must match `owns`.
- **Merge:** a per-lead lock, then `workspace.merge`.
  - Conflict: task state `conflict`.
  - Otherwise run `run_check(lead)`. If it fails: `unmerge(prev)`, state `gate_failed`.
  - If it passes: state `merged`, then `remove_worktree`.
- **Keep the lead's input open:** `DetachedProcess._maybe_close` consults a `keep_open` callable,
  which is true while builders are active or a plan is pending.
- **API:** `StartRun.mode` "single"|"mission" (a mission sets `role=lead`, `team=True`; the mission
  `mode` is "mission"). `GET /api/runs/{id}/mission`: tasks, builders, log, plan request.
- **UI:** a Single/Mission choice in the composer, and a mission panel on lead runs (task board,
  links to the builders' runs, Q&A and decisions).
- **Evals:** `--mission`. Plus tests (FakeWorkspace) and README docs.

## Deferred (tell the user)
Lead rotation, Auto routing, and an Opus reviewer for the merged result.
