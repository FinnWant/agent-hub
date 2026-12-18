# Phase 3 (multi-process missions): where it stands

Built on branch `claude/blissful-wozniak-4icn93`. The README section "Missions: a lead with
builders" describes how missions work.

## Done
- **Shared hooks:** one settings file for every agent in a sandbox. Each run's own fields: role,
  lead, task, worktree, owned paths. A `mission_log` table.
- **Quality gates, checks, coverage and the reviewer's fingerprint** run in the run's root (a
  builder's worktree).
- **Workspace:** worktree, merge (gate 3), undo merge, remove worktree, clean check. Checked
  against real git: a clean merge, a conflict aborted cleanly, the undo, a refused dirty tree.
- **`app/orchestrator.py`:**
  - the `kiln` command, with authority by role;
  - plan validation and the owner's plan approval (request kind `plan`);
  - delegating, builder runs and the ownership guard;
  - the merge queue with the checks;
  - retry, cancel, and questions, answers, decisions and notes;
  - checking a report against the diff;
  - stop rules for the lead (wait, or merge first) and builders (report first);
  - the lead's input kept open, one automatic retry after a crash, and builders cancelled with
    their lead.
- **API:** `mode: "mission"`, `GET /api/runs/{id}/mission`.
- **UI:** a Single agent/Mission choice, the mission panel (task board, builder links, Q&A and
  decisions), builder runs opened by link, and Approve/Reject on a plan.
- **Evals:** `--mission` (the cost includes builders).
- **Tests:** `backend/tests/test_mission.py` (20) and `evals/test_run_evals.py`.

## Not verified
- No real mission has run. Nothing has checked with a real Claude Code CLI:
  - that the lead stays idle while waiting and wakes up on Kiln's messages;
  - that builders find their way in a worktree;
  - how plans look in practice.
- Claude Code's own session files go per working directory, so a builder's session is separate
  (as intended), but a resumed builder after a Kiln restart hasn't been tried.

## Deferred
Lead rotation (token thresholds, handoff), Auto routing (single vs mission), an Opus reviewer for
the merged result, and keeping mission mode when a mission run is continued.
