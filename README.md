# Kiln

Run coding agents in isolated sandboxes on a home server, and steer them from a browser or a
desktop app over a private network.

Each sandbox is a locked-down container with its own workspace volume. An agent (Claude Code
in non-interactive mode, behind a pluggable runner) works on a branch inside it; you watch the
stream live, review the diff, and approve. Nothing is exposed to the public internet.

> **Status:** Hardening pass after phase 5: the Claude token stays out of sandboxes, sandboxes
> are isolated from each other, the diff you review is computed on the host, and the server
> setup is tightened (see [Security model](#security-model) and [Server hardening](#server-hardening)).

## Architecture

```
Browser / desktop app ── Tailscale ──► Kiln :8090  (FastAPI, systemd, user `agenthub`)
                                         ├─ REST API + WebSockets
                                         ├─ SQLite: sandboxes, runs, audit log
                                         └─ rootless Docker (per-user daemon)
                                              ├─ sandbox-<id>  (volume ah-<id> at /workspace)
                                              └─ sandbox-<id>  ...
```

| Path | Contents |
|---|---|
| `backend/` | FastAPI app and tests |
| `frontend/` | React + TypeScript + Vite UI (design system: *Kiln*) |
| `desktop/` | Tauri 2 Windows app (built by `.github/workflows/desktop.yml`) |
| `images/` | Dockerfiles for sandbox templates (`python`, `node`, `static`) |
| `deploy/` | Install script, systemd units, egress firewall rules, `env.example` |

## Install

Prerequisites on the server (Ubuntu):

1. Docker Engine from Docker's apt repo, including `docker-ce-rootless-extras`, and
   Node.js 20.19+ or 22.12+ with npm (to build the web UI).
2. A system user with rootless Docker and lingering:
   ```bash
   sudo useradd --create-home --shell /bin/bash agenthub
   sudo loginctl enable-linger agenthub
   sudo machinectl shell agenthub@ /usr/bin/dockerd-rootless-setuptool.sh install
   ```
3. Optional but recommended — let sandboxes be disk-I/O throttled by delegating the `io`
   cgroup controller to that user (`Delegate=cpu cpuset io memory pids` in
   `/etc/systemd/system/user@<uid>.service.d/delegate.conf`).

Then:

```bash
sudo bash deploy/install.sh                       # app, web UI, images, egress filter, systemd units
cd /opt/agent-hub/backend && sudo -u agenthub ../.venv/bin/python -m app.set_password
sudo systemctl restart agent-hub
bash deploy/smoke-test.sh                         # API + terminal acceptance checks
bash deploy/integration-test.sh                   # Docker integration tests, as agenthub
```

In the Tailscale admin console, enable **HTTPS Certificates** (DNS page) before installing, and
allow `tcp:443` and, for previews, `tcp:8200-8299` in your ACL. The installer then serves Agent
Hub at `https://<server>.<tailnet>.ts.net` through `tailscale serve` (Kiln itself listens on
127.0.0.1 only). Certificates are public records, so the machine and tailnet names appear in
Certificate Transparency logs; nothing becomes reachable from outside your tailnet. Without
HTTPS (`HTTPS=off` in `.env`) Kiln stays on `http://<tailscale-ip>:8090` (`tcp:8090`) and
everything works except push notifications.

## Apps and notifications

You're notified when a run finishes, fails or times out, and when a sandbox stops on its own
(for example, killed for using too much memory).

- **Windows:** the desktop app (`desktop/`, Tauri 2) shows Kiln in its own window with
  native notifications. Closing the window keeps it in the tray. Build it from the
  *Actions → Desktop app (Windows) → Run workflow* button; the installers land in a draft
  release. They aren't code-signed, so SmartScreen asks once. On first launch, enter your
  Kiln address. The app gives your server's pages only two native abilities: notifications
  and opening links in your browser.
- **iPhone (iOS 16.4 or later):** open the https address in Safari, tap **Share → Add to Home
  Screen**, open Kiln from the Home Screen, log in, then tap the bell and **Turn on**.
  Notifications arrive through Apple's push service even when the app is closed.
- **Desktop browsers** on the https address can turn on push the same way (bell icon).

Push messages are end-to-end encrypted (Web Push) and signed with a key generated on the server
(`data/vapid.pem`). They contain only the notification text, never logs or secrets.

### Agent credentials

```bash
claude setup-token        # on any machine signed in to your Claude subscription; copy the token
cd /opt/agent-hub/backend
sudo -u agenthub ../.venv/bin/python -m app.set_secret claude    # paste it (input is hidden)
sudo -u agenthub ../.venv/bin/python -m app.set_secret claude2   # optional: a second subscription
sudo -u agenthub ../.venv/bin/python -m app.set_secret github    # optional, to push branches (or a GitHub App, below)
sudo systemctl restart agent-hub
```

- **Claude:** `claude setup-token` creates a one-year token for your subscription. Anthropic's
  terms allow it for your own use, so keep Kiln single-user. Revoke it from your Claude
  account settings if you think it leaked. It never enters a sandbox: the **Claude gateway**
  holds it (see [Agent runs](#agent-runs)).
- **A second Claude account (optional):** sign in to the other subscription, run
  `claude setup-token` there and store it with `set_secret claude2`. See
  [Two accounts](#two-claude-accounts) for how Kiln uses it.
- **GitHub:** either a GitHub App (recommended, below) or a fine-grained token. For the token,
  create a *fine-grained* token at GitHub → Settings → Developer settings, with
  **only the repositories** agents may work on and **Contents: read and write**. Leave
  **Workflows** off, so agent branches can't change GitHub Actions workflows (and keep
  `on: push` workflows in those repositories limited to protected branches). Turn on branch
  protection for `main` in those repositories as a second line of defence. Pushing is off per
  sandbox until you enable it in the sandbox's Settings tab. For the **Open PR** and **Merge**
  buttons, also give it **Pull requests: read and write**. To follow pull requests (below), add
  **Commit statuses: read** and **Actions: read** (and **Checks: read**, if your token settings
  offer it); to take issues, **Issues: read and write**. When GitHub refuses a call, the run panel
  says which of these is missing.

### GitHub App (recommended)

With a GitHub App, Kiln holds no long-lived GitHub token. For each clone, push or pull request
(and each look at checks or issues) it asks GitHub for a token that works for **that one
repository**, with only the permission that step needs (read, write, pull requests, contents and
pull requests to merge one, checks or issues), and that **expires within an hour**. Agent pushes
and pull requests show as the app's bot, so you can approve them under branch protection.

Put agent repositories in their own GitHub organization (a free one is fine) and install the
app on **all repositories** of that organization: new repositories are then covered at once, with
nothing to add, and your other repositories stay out of reach.

1. Create the app **from the organization**, so it can be installed there: the organization's
   Settings → Developer settings → GitHub Apps → **New GitHub App**. (An app made under your
   personal settings with "Only on this account" can't be installed on an organization.) Any
   name (e.g. `kiln-agent`) and homepage URL; turn **Webhook** off.
2. Repository permissions: **Contents: Read and write**, **Pull requests: Read and write**;
   to follow pull requests, **Checks**, **Commit statuses** and **Actions: Read-only**; to take
   issues, **Issues: Read and write** (Metadata: Read-only is added by GitHub). Leave everything
   else, Workflows and Administration included, at No access. Each token Kiln asks for carries
   only the permission of its step. "Only on this account" for where it can be installed.
3. Create it, note the **App ID**, and under Private keys click **Generate a private key**
   (a `.pem` file downloads).
4. Install it (the app's page → Install App) on your agent organization, **All repositories**.
5. On the server, give Kiln the ID and key, then delete the `.pem`:

```bash
cd /opt/agent-hub/backend
sudo -u agenthub ../.venv/bin/python -m app.set_github_app 1234567 < ~/kiln-agent.private-key.pem
sudo systemctl restart agent-hub
```

The key is read from standard input, so Kiln's account never needs to read your files. The
command checks the ID and key with GitHub before saving, and warns about permissions Kiln
doesn't use. `--check` tests the saved app; `--clear` removes it. With the app set, Kiln uses it
instead of `GITHUB_TOKEN` (clear the token with `set_secret github --clear`). Suspending or
uninstalling the app on GitHub cuts Kiln off at once.

## Web UI

- **Board:** every sandbox's work on one screen, in columns: Running (with each queue's next
  tasks), Needs you, Ready for review, Failed and Done (the last 7 days). Filter by sandbox, or
  leave out what schedules, issues and pull request fixes started; on a phone the columns are
  tabs. The nav item counts the runs ready for review.
- **Sandboxes:** host memory, sandbox budget, CPU and disk at a glance, with the reasons a new
  sandbox can't start right now (caps, memory reserve, disk floor). Create (<kbd>N</kbd>),
  start, stop.
- **Sandbox → Runs:** describe a task and start Claude Code (<kbd>Ctrl/⌘</kbd>+<kbd>Enter</kbd>).
  The log streams live (messages, tool calls, results, cost and turns); cancel at any time.
  While the agent works you can send it messages; each shows in the log once the agent reads it.
  Each run gets its own branch `agent/<run-id>` from the sandbox's base branch, and whatever
  the agent leaves is committed there. Run history is kept per sandbox.
- **Sandbox → Changes:** a run's branch against the point where it left the base branch,
  as a unified or split diff with per-file line counts.
- **Sandbox → Files:** a read-only tree and viewer for `/workspace` (text up to 512 KB;
  binaries and links are labelled, never followed).
- **Sandbox → Preview:** the sandbox's preview link, whether anything is listening (and on
  which address), a one-click static file server for `/workspace`, and dev-server commands for
  the template.
- **Sandbox → Terminal:** a real shell (`bash -l` as `agent` in `/workspace`) over a
  WebSocket, rendered with xterm.js. Resizes with the window; the shell and everything it
  started are killed when you close the tab or reconnect. Idle shells close after an hour.
- **Sandbox → Settings:** push agent branches to GitHub (off by default), limits and isolation
  summary, destroy (type the name to confirm).
- **Audit log:** every login, sandbox action and terminal session, filterable.
- **Resources:** memory in use per sandbox (every 15 s) and workspace size (every 5 min, at
  low priority). **Clean up** removes old sandbox images, the build cache and anything left
  behind by destroyed sandboxes; it never touches a sandbox you haven't destroyed.

The UI follows the *Kiln* design system (dark slate, matte surfaces, ember reserved for the
primary action) and works at phone width.

## Using the API

All requests except `/api/health` and login need the session cookie; requests that change
anything also need the header `X-Requested-With: agent-hub`.

```bash
H='X-Requested-With: agent-hub'; API=http://<server>:8090/api
curl -c jar -H "$H" -H 'Content-Type: application/json' -d '{"password":"..."}' $API/auth/login
curl -b jar $API/system                                   # host resources, caps, can I start one?
curl -b jar -H "$H" -H 'Content-Type: application/json' \
     -d '{"name":"demo","template":"python","memory":"2g"}' $API/sandboxes
curl -b jar -H "$H" -H 'Content-Type: application/json' \
     -d '{"cmd":"python3 --version"}' $API/sandboxes/<id>/exec
curl -b jar -H "$H" -X POST $API/sandboxes/<id>/stop      # .../start
curl -b jar -H "$H" -X DELETE $API/sandboxes/<id>
curl -b jar $API/audit
```

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | Liveness and Docker reachability (no auth) |
| `POST /api/auth/login` · `logout` · `GET /api/auth/me` | Session |
| `GET /api/system` | Host CPU/RAM/disk, caps, and why a sandbox can't start right now |
| `GET /api/templates` | Templates and whether their images are built |
| `GET` / `POST /api/sandboxes` | List / create (`name`, `template`, `repo_url`, `base_branch`, `memory`, `cpus`) |
| `GET` / `DELETE /api/sandboxes/{id}` | Detail / destroy (removes the container and its volume) |
| `POST /api/sandboxes/{id}/start` · `stop` | Lifecycle (start re-checks capacity) |
| `POST /api/sandboxes/{id}/exec` | Run a command as `agent` in `/workspace` (timeout, output capped) |
| `WS /api/sandboxes/{id}/terminal?cols=&rows=` | Interactive shell: binary frames both ways, `{"type":"resize","cols","rows"}` text frames |
| `PATCH /api/sandboxes/{id}` | Settings: `allow_push` |
| `GET` / `POST /api/sandboxes/{id}/runs` | Run history / start a run (`prompt`, `timeout_minutes`, `max_turns`) |
| `GET /api/runs/{id}` · `GET /api/runs/{id}/log` · `POST /api/runs/{id}/cancel` | Run detail, stored events, cancel |
| `WS /api/runs/{id}/events` | Backlog then live events, batched every 150 ms, as `{"events": [...]}` |
| `GET /api/sandboxes/{id}/files?path=` | Directory listing or file content (read-only, capped) |
| `GET /api/runs/{id}/diff` | The run's branch vs its base: per-file counts and the patch |
| `GET /api/runs/{id}/review` · `POST …/review/comments` · `PATCH`/`DELETE …/review/comments/{cid}` · `PUT …/review/note` | Review: comments on lines of the diff and the general note |
| `POST /api/runs/{id}/review/send` · `merge` · `discard` · `reopen` | Send comments back to the agent; merge (`method`); discard (`close_pr`); undo a discard |
| `GET /api/runs/{id}/evidence` · `GET /api/evidence/{id}?thumb=1` | Screenshots the agent took: list, image |
| `GET /api/sandboxes/{id}/preview` · `POST`/`DELETE …/preview/static` | Preview status; static file server |
| `POST /api/sandboxes/{id}/measure` · `POST /api/system/prune` | Measure workspace now; clean up disk |
| `WS /api/events` | Notification events for open windows and the Windows app |
| `GET /api/push` · `POST /api/push/subscribe` · `unsubscribe` · `test` | Web Push: key, devices, test |
| `GET /api/audit` | Audit log, newest first |

## Development

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest              # unit tests, no Docker needed
DEMO_MODE=true PORT=18090 SESSION_SECRET=dev-only-secret-dev-only-secret .venv/bin/python -m app.serve

cd frontend && npm ci && npm run dev    # http://127.0.0.1:5173, proxies /api to :18090
```

In `DEMO_MODE` the backend fakes Docker, seeds two sandboxes and gives each a simulated shell,
so the whole UI works without Docker (log in with `demo`).

Integration tests (`-m docker`, run with `bash deploy/integration-test.sh`) use the real rootless daemon as the `agenthub`
user; see `backend/tests/test_integration_docker.py`.

## Agent runs

```
queued → running → succeeded | failed | cancelled | timed_out
```

1. **Workspace.** If the sandbox has a repository and no clone yet, Kiln clones it *on the
   host* (with the GitHub token if set), bundles it, and copies the bundle in. No repository:
   `/workspace` becomes a fresh git repo. A dirty working tree is refused, so every run starts
   clean.
2. **Branch** `agent/<run-id>` from the base branch, or, when you **continue** a finished run
   (cancelled and timed-out ones too), from that run's branch. A continuation resumes the
   agent's Claude Code session (`--resume`) if it's still in the sandbox; otherwise the agent
   gets what the earlier run was asked and its summary. Either way it's told how that run
   ended. Diff and push still compare against the base branch.
3. **Agent:** `claude -p` with stream-json input and output, `--replay-user-messages`,
   `--max-turns`, and `--permission-mode bypassPermissions` (the sandbox is the permission
   boundary), as user `agent` in its own process session. The CLI is a pinned,
   checksum-verified release in a root-owned path, with auto-update and telemetry off.

   **Detached, so runs survive Kiln.** The agent runs detached in the sandbox: its output goes
   to `/tmp/kiln-runs/<run-id>/out`, which Kiln follows with a separate exec, storing with each
   event the byte offset reached. Restarting Kiln (an upgrade, a reboot of Kiln alone) doesn't
   touch the agent: on startup Kiln checks each running run's agent, re-registers its gateway
   key, and follows the output again from the stored offset, so nothing is lost or logged
   twice. The run's time limit still counts from its start. Runs whose agent is gone (the
   sandbox stopped, the server rebooted) are marked failed, and their work is committed.

   **Messages while it works.** The agent reads its input from a FIFO. The prompt is the first
   message; messages you send are written to it and the agent takes them in at its next step.
   When the agent has finished and has read every message, Kiln closes its input and it exits.

   **Kiln's hooks.** Before each Claude Code run, Kiln copies root-owned files into the sandbox:
   `/etc/claude-code/managed-settings.json` (Claude Code's managed settings, which user and
   project settings can't override or disable), one hook command, `/usr/local/lib/kiln/kiln-hook`,
   and a reply directory. A hook saves its input in the run directory and adds a marker line to
   the agent's output, which Kiln already follows, so no network is involved. A hook that needs
   a decision (allow, deny, block) waits for Kiln's reply, a root-owned file the agent can't
   forge, and carries on without one after a time limit. Kiln uses this to mark context
   compaction in the run log; checks, approvals and limits build on it. Hooks in your own
   repositories keep working alongside Kiln's.

   **Claude gateway.** The agent never sees your Claude token. It gets a random per-run key and
   `ANTHROPIC_BASE_URL=http://kiln-gateway:8080`. `kiln-gateway` is a small, locked-down
   container (read-only, no capabilities, 128 MB) that holds the token; Kiln attaches it to
   the sandbox's network while the run lasts. It forwards requests carrying a registered key
   to the Anthropic API, and nowhere else, with the key swapped for the token. Kiln removes the
   key when the run ends, so a copied key or a process left running stops working. (Setting
   `CLAUDE_TOKEN_MODE=direct` puts the token in the sandbox instead; only as a fallback.)
4. **Limits:** one run per sandbox; wall-clock timeout (default 30 min) and cancel both kill the
   agent's whole process session; turn limit; the memory reserve is re-checked before a run.
5. **Checks** (optional, per sandbox in Settings, e.g. `npm test && npm run lint`). When the
   agent wants to finish, a Kiln Stop hook runs them in the sandbox; if they fail, the agent
   gets the output and keeps working, up to `VERIFY_MAX_REPAIRS` (3) rounds. After the run Kiln
   runs them once more and records *checks pass* or *checks fail* on the run. Checks prove
   what the project's tests prove, no more: the agent can edit tests too, so review the diff
   (or protect them, below).

   **Quality gates** (optional, per sandbox in Settings; each template suggests a fuller checks
   profile: lint, types, duplicate code, the dependency rule, tests):
   - *After each edit:* a quick command run on the file the agent just edited (`ruff check
     {file}`). A failure goes straight back to the agent (a PostToolUse hook) while the mistake
     is one edit old.
   - *Protected files:* path patterns (`tests/acceptance/**`) the agent can't edit (a PreToolUse
     hook denies it, without asking you). After the run, Kiln compares them with where the run
     started, so a change made any other way (a shell command) still fails the gate.
   - *Coverage of changed lines:* a command that writes a Cobertura XML report. The lines the run
     added or changed must be covered to the floor (default 80%); uncovered lines are listed for
     the agent.

   The gate runs protected files, then checks, then coverage, at the Stop hook (sharing the
   repair rounds) and once more after the run; a run that fails it is never pushed.
   **Findings:** everything a gate or hook catches is recorded by kind and by what it was about
   (a lint code, a failing test, a path); `GET /api/sandboxes/{id}/findings` and the Settings
   page count them. The same problem in a second run is *recurring*: it goes into the ledger's
   "Recurring problems" section for the agent, and you're notified to turn it into a check
   (`CORRECTION_THRESHOLD`, 2 runs). Corrections become rules, not reminders.
   **Usage and budgets.** The gateway meters every Messages API call made with the run's key
   (from the real responses, so the agent can't fake it): tokens, prompt size, and a cost
   estimate at API list prices (a subscription isn't billed per token). With a budget per run
   (Settings), you're notified at 80%; at 100% the gateway holds the agent's calls until you
   **Extend** the budget or **Stop** the run (no answer in `BUDGET_WAIT`, 30 min: it stops).

   **Needs you.** Things only you can decide, shown under *Needs you*, in the run log and as
   notifications, while the run's time limit stops counting:
   - *Approvals*: tool calls matching the sandbox's "Ask me before" rules (e.g. `rm -rf`,
     `Edit: .github/workflows/`) wait for Allow or Deny; no answer in `APPROVAL_TIMEOUT`
     (10 min) denies them. A guard rail for the agent's judgement, not a security boundary.
   - *Questions*: the agent can run `kiln-ask "question" "option" …`; it waits `ASK_WAIT` (90 s),
     and a later answer reaches the agent as a message.
   **Ledger.** `/workspace/.kiln/LEDGER.md` (never committed) holds the agent's plan,
   decisions and what's done or not, plus a block Kiln writes: the latest request and how each
   run ended. The agent reads it first and keeps it current; after a context compaction a Kiln
   hook gives it back. Open it from the Runs tab (Ledger) to read or correct it.

   **Checkpoints.** While the agent works, Kiln snapshots the working tree (shortly after file
   edits, at most every `CHECKPOINT_INTERVAL`) as commits under `refs/kiln/<run>/` (never on the
   branch, never pushed). A finished run can be rewound to any checkpoint and continued.

   **Loop breaker.** The same tool call failing `LOOP_REPEATS` times in a row with no sign of
   progress (or the same few calls over and over, changing nothing) gets the agent a message to
   step back; a second time, its API calls are held and you're asked to let it continue (with
   advice) or stop it.

   **Report and timeline.** When a run ends, its report puts the agent's summary (Done, Not done,
   Assumptions, How to verify, Risks) next to what Kiln measured: time, files and lines changed,
   checks, cost, requests, compactions, loops, checkpoints. The timeline shows what the agent did
   when; the full log (past the stored `RUN_MAX_EVENTS`) can be downloaded.
6. **Commit** everything the agent left on the branch (also after cancel or timeout, so the
   work can be reviewed).
7. **Push** (only if enabled for the sandbox, the run succeeded, its checks didn't fail, and the repository is on
   github.com): the branch is bundled in the sandbox, streamed out to disk, fetched into a
   fresh repo on the host and pushed by URL, exactly `agent/<run-id>`, never forced. Nothing
   the agent wrote (hooks, `.git/config`, credential helpers) runs alongside the token.
8. **Review.** The Changes tab's diff is computed *on the host* from the same kind of export,
   with the host's git in a fresh repository. A fake `git` in the sandbox, attributes that
   mark files as binary, textconv filters or replace refs can't change what you see.

Every log line is redacted for known secrets (and common token shapes) before it is stored or
streamed.

### Two Claude accounts

With a second token set, each sandbox runs on **one** account, picked in its Settings tab
(default: account 1). The accounts are separate lanes, not a pool: one piece of work never
spans both, and a run never moves to the other account when one is at its limit. Anthropic's
terms allow more than one subscription, but the Claude Code legal page assumes "ordinary,
individual usage", so Kiln keeps each account's use looking like one person's.

- **Each account's own token.** The gateway holds both tokens. A run's key is registered with
  its account, and the gateway sends that key's requests with that account's token only.
- **Limits.** The gateway keeps the rate-limit headers of each account's latest response.
  When an account returns a 429, or a unified status of `rejected`, Kiln treats it as limited
  until the reset time the headers give (else `retry-after`, else 5 minutes). Then:
  - its running agents are held at the gateway and their time limits pause;
  - new runs on it are refused, with the time the limit lifts;
  - queued tasks wait instead of pausing the queue;
  - a run the limit stopped gets a *continue* task at the front of its queue, so it picks up
    (same branch and session) by itself at the reset.
- **Usage.** `GET /api/accounts` gives each account's metered usage over the last 5 hours and
  7 days (tokens, and cost estimated at API prices), whether it's limited, and its sandboxes.

### Missions

A mission is one goal worked on by one or more agents, each owning tasks (`missions`, `agents`,
`tasks` tables). It's the base for multi-agent work: today every run is a **one-agent
mission** with a single `solo` agent and one task, unless you start a mission (below). Continuing
a run adds an agent to the same mission. `GET /api/missions?sandbox_id=`, `GET
/api/missions/{id}` (with its agents and tasks) and `GET /api/missions/{id}/events?after=<ts>`
(its agents' logs merged in order, each event tagged with `agent_id` and `parent_id`).

### Teams: a lead with helpers

With **Lead with helpers** on (sandbox Settings), a run's agent is a lead (`TEAM_LEAD_MODEL`,
default `opus`; `TEAM_LEAD_EFFORT` optional) that hands work to Claude Code subagents defined by
Kiln's role cards:

- **scout** (`TEAM_SCOUT_MODEL`, default `haiku`): read-only, one question about the code, tests
  or logs, answered with file:line evidence. The reading happens in a cheap context and stays
  there.
- **reviewer** (`TEAM_REVIEWER_MODEL`, default `sonnet`): read-only, **gate 2**. It reviews the
  run's diff against the request and ends with `VERDICT: approve` or `VERDICT: changes`.

The lead writes the code itself, and delegation goes one level deep. When the reviewer returns,
Kiln records its verdict with a fingerprint of the work at that moment. The Stop gate (after
protected files, checks and coverage) wants an approving review of exactly the current work. No
review, a review of older work, or one asking for changes sends the lead back (team runs get two
extra rounds for this). After the run, a run without one isn't pushed. The run log folds each
helper's steps under the call that started it, and the mission lists the helpers as agents with the
lead as their parent.

Role cards and skills are two Claude Code plugins Kiln writes into the sandbox root-owned, next to
its hooks, and passes with `--plugin-dir`. Nothing lands in the repository, and the agent can't
rewrite its own rules. `kiln` (every run) holds skills, which load on demand: `escalate` (when
to ask the owner) and `acceptance-tests`. `kiln-team` (team runs) holds the cards and
`delegate-brief`. Each run records the cards' `roles_version`, so evals can tell versions apart.

### Missions: a lead with builders

Choose **Mission** in the run composer (or `POST /api/sandboxes/{id}/runs` with `"mode": "mission"`)
and the run's agent leads builders: separate Claude Code processes in the same sandbox, each in
its own git worktree and branch. The lead is a team lead (helpers and gate 2 as above) that can
also plan and delegate, using the `kiln` command Kiln installs in the sandbox:

1. The lead settles the shared parts (interfaces, types, acceptance tests) and commits them.
   Builders start from its last commit.
2. `kiln plan plan.json` records the task graph. Each task has an objective, the files it `owns`
   (path patterns), `contracts` and `acceptance_tests` (which its builder can't change),
   `done_when`, `out_of_scope` and `depends_on`. Kiln checks the graph: unique ids, no two
   unfinished tasks owning overlapping paths, known dependencies, no cycles, at most
   `MISSION_MAX_TASKS` (12). A mission of more than `MISSION_PLAN_GATE` (3) tasks waits for your
   approval under **Needs you**.
3. `kiln delegate T1 T2` starts builders (`TEAM_BUILDER_MODEL`, default `sonnet`), at most
   `MISSION_MAX_BUILDERS` (3) at once. A task starts only once the tasks it depends on are merged.
   A builder works in `/workspace/.kiln/wt/<run>` on `agent/<run>`. Its edits outside the files
   its task owns are denied. It asks the lead with `kiln ask` (this doesn't block: the answer
   comes as a message) and must have its reviewer approve its work. Before it stops, it must file
   a report (`kiln report`) whose list of changed files matches its diff. A builder that crashes
   is started once more; after that, the lead decides.
4. `kiln merge T1` is **gate 3**: it merges the builder's branch into the lead's (`--no-ff`, only
   from a clean tree), then runs the checks. A conflict leaves nothing behind; failing checks undo
   the merge. Either way the task can be retried from the lead's current branch (`kiln retry`).
5. The lead keeps reading messages while builders work. Kiln tells it when each one finishes and
   passes on their questions. It can't finish with tasks done but unmerged, and its final gate
   includes a review of the merged result.

The whole mission runs on the lead's time limit: its own work, the builders, the merges and the
final review. So a mission defaults to `MISSION_TIMEOUT_DEFAULT` (2 hours) instead of the single
run's 30 minutes; a limit you set in the run composer still wins. A builder's limit is capped at the
lead's time left less a few minutes for merging it, and `kiln delegate` refuses once too little is
left for a builder to finish. With about a fifth of the time left (at least 10 minutes), Kiln tells
the lead to merge what's done and stop starting builders; `kiln tasks` shows the time left.

The lead's answers (`kiln answer Q-1 ...`) and decisions (`kiln decide ...`) are kept as D-n in
the mission log. Builders started later get the decisions in force in their brief. The run page
of a mission's lead shows the task board, links to each builder's run, and the questions and
decisions. Builders don't appear in the runs list. `GET /api/runs/{id}/mission` returns the same
for the API. Only the lead's branch is pushed.

Every run page has an **Agents** tab next to **Log** that draws the run's agents as a live tree:
the lead, its builders (each with its own helpers) and the scouts and reviewer it sends out. A
working agent glows, brighter while it writes code (with the file it's on); the reviewer glows
blue; a scout appears when it's sent and fades once it reports back. Each card says in a few words
what that agent is doing. Click a builder to open its run. It's drawn from the same live event
streams as the log, so it needs nothing new from the server.

### Model, effort and attempts

**Options** in the run composer chooses the model (Default, Opus, Sonnet, Haiku or Fable) and the
effort for the run, or for a task you add to the queue. Kiln remembers your last choice for each
sandbox in this browser. The run page and the run list show them as small chips; when you didn't
choose a model, the chip shows the one the run used, in a dashed outline.

**Attempts** gives one prompt to several agents at once (up to `ATTEMPTS_MAX`, 4 by default), and you
keep the best result. You can give each attempt its own model to compare them. The API is
`POST /api/sandboxes/{id}/attempts` with `prompt`, `count` and optionally `models` (one per
attempt), `model`, `effort`, limits, `attachments` and `fresh` or `build_on`; a queued task takes
`attempts` and `models` too.

- The attempts are one run in the list (its role is `attempts`), on branch `agent/<run>`. It holds
  the sandbox's run slot while they work. Each attempt is a run of its own, in
  `/workspace/.kiln/wt/<run>` on `agent/<run>`, started from the same point a single run would
  start from (the latest work or the base branch). Each works like a single agent, with its own
  checks and report, and doesn't wait for the others.
- Each attempt gets `ATTEMPT_MEMORY` (512 MB) of the sandbox's memory, so a 1 GB sandbox runs 2 at
  most. Missions and attempts don't combine, and attempts can't continue an earlier run.
- When all of them have finished, the run succeeds if any attempt succeeded with changes, and waits
  for your pick. Its page shows the attempts side by side: model, effort, time, cost, checks,
  changes and summary, with **View changes** (its diff on the Changes tab) and **Pick this one**.
  Picking points the run's branch at that attempt's commit and copies its report; the others are
  discarded and every attempt's worktree is removed. From then on it's a run like any other: you
  can review it, continue it, push it or open a pull request. **Discard all** keeps none.
- Cancelling the run, or stopping the sandbox, cancels every attempt. One attempt failing or
  timing out leaves the others working. After a Kiln restart, attempts still running are followed
  again, like a mission's builders. A queue waits while attempts wait for your pick, and goes on
  once you pick or discard.
- `GET /api/runs/{id}/attempts` returns a group and its attempts;
  `POST /api/runs/{id}/attempts/{attempt}/pick` and `POST /api/runs/{id}/attempts/discard` decide.

### Evals

`evals/` holds real tasks scored by hidden acceptance tests, so every change to how agents work
is measured against the same baseline (`python3 evals/run_evals.py run --label baseline`;
`--gates` turns the quality gates on, `--team` makes runs a lead with helpers, `--mission` makes
them missions). See
[evals/README.md](evals/README.md). `POST /api/sandboxes/{id}/clone` clones a sandbox's
repository before its first run. The harness uses it to pin each task to a commit, and it's
handy for browsing a repository's files before anything has run.

### Where a run starts, and what the preview shows

- A new run **builds on the latest succeeded run that made changes**: its branch starts from
  that run's branch, and the agent is told so. Once that work is in the base branch (merged,
  then synced), runs start from the base again. Tick **Start fresh** in the composer to start
  from the base branch anyway; **Continue** also resumes the earlier agent session. Rerun
  starts from wherever the original run started.
- A run that changes nothing puts `/workspace` back on the branch it had before, so it doesn't
  hide earlier work.
- The preview serves whatever `/workspace` has checked out. The Preview tab says which branch
  that is and switches to the base branch or any run's branch.

### Keeping up with GitHub, pull requests and the queue

- **Sync:** before each run, the sandbox's base branch is brought up to date with the remote.
  The host fetches into its own cache (`data/upstream/<sandbox>.git`, holding only what came
  from the remote) and only the new commits go into the sandbox, as a bundle; the sandbox
  never talks to the remote and the token never enters it. A branch made on the remote since
  the clone is fetched; a base branch with commits of its own in the sandbox is left alone and
  the run log says so. Settings → Base branch → **Sync now** does it on demand.
- **Open PR:** on a finished run with commits, pushes `agent/<run-id>` if it isn't yet (your
  click counts as consent, whatever the automatic-push setting) and opens a pull request into
  the run's base branch, described from its handoff report. One that's already open for the
  branch is reused.
- **Review:** a run that finishes with commits is **Ready for review**, on its run panel, in the
  run list and in the notification. The Changes tab opens on it. From there:
  - **Merge.** Without a repository, Kiln merges the run's branch into the base branch in
    `/workspace`: a fast-forward if the base hasn't moved, else a merge commit. Only on a clean
    working tree; on a conflict nothing changes and the conflicting files are listed. With a
    GitHub repository, Kiln never pushes the base branch: it opens a pull request if there isn't
    one and merges it through GitHub (`MERGE_METHOD`, squash by default, or chosen in the
    dialog), then syncs the sandbox. It merges only when GitHub says the pull request is
    mergeable and nothing (reviews, required checks, a base that moved on) is outstanding;
    otherwise it says why and changes nothing. Branch protection is never bypassed. The runs
    the merged one built on are marked merged too.
  - **Request changes.** Click a line number (on a phone, tap the line), and another for a
    range, to comment on it; add one general note if you like. **Send N comments to the agent**
    continues the run with every comment, its file, lines and the code it points at, in the
    prompt (queued if a run is going). The comments stay on the diff, marked sent, with a link to
    the run that took them.
  - **Discard.** After confirming, new runs don't build on it and Tidy up can delete its
    branch. If it has an open pull request, closing it is a separate choice in the same dialog.
    **Reopen** undoes a discard.

  Merges, sends, discards and closed pull requests are in the audit log.
- **Following pull requests** (Settings → Follow pull requests, on by default): every
  `PR_POLL_INTERVAL` seconds (120) Kiln reads the pull requests its runs opened. GitHub can't
  reach Kiln (no public address), so it polls; nothing needs a webhook. A merge or close on
  GitHub marks the run merged or discarded. When every check run and commit status of the head
  commit has finished and one failed, the failures (check output, annotations, the end of each
  failed GitHub Actions job log; capped, redacted, and fenced in the prompt as data from outside)
  go to a queued fix run. A review that asks for changes, or comments on lines, from someone with
  write access goes back the same way; several reviews make one fix. The fix continues the latest
  run of the pull request and its commits are pushed onto the pull request's branch, even with
  automatic push off, only as a fast-forward: if the branch has commits from elsewhere, Kiln
  leaves it alone. It then comments on the pull request with the run's summary. At most
  `PR_MAX_FIXES` (3) fixes per pull request, one at a time; then Kiln notifies you, and the run
  panel offers **Allow more fixes**. **Check now** on the run panel looks at once.
- **Issues as tasks** (Settings → Take GitHub issues, off by default): every
  `ISSUE_POLL_INTERVAL` seconds (300) Kiln lists the repository's open issues with the sandbox's
  label (`kiln` unless you choose another) and queues a task for each new one, but only when the
  label was last put on by someone with write access: anyone can open an issue, not label it.
  The issue's text goes into the prompt fenced as data. Kiln comments on the issue that it's
  queued; removing the label before the task starts takes it out of the queue. The run starts
  fresh from the base branch; when it succeeds with commits, Kiln pushes it and opens a pull
  request with `Closes #<n>` (then follows it like any other), otherwise it comments why not.
  Removing the label and putting it back queues the issue again.
- **Queue:** while a run is going, the composer adds tasks to the sandbox's queue; each starts
  when the run before it ends, fresh from the base branch or continuing that run. The queue
  pauses itself when a run doesn't succeed or its checks fail, with the reason, and waits for
  **Resume**.

### Attachments

The paperclip in the run composer (or pasting a screenshot, or dropping files on it) attaches up
to `RUN_MAX_ATTACHMENTS` (10) files to a prompt, for a new run or a queued task. Only two kinds
are accepted, and the server decides from the bytes, never from the name or the browser's type:

- **Images** (PNG, JPEG, GIF, WebP, up to `UPLOAD_MAX_IMAGE`, 20 MB) are rebuilt. A separate
  process with memory, CPU and time limits decodes the image to pixels and writes a new PNG or
  JPEG from them (scaled down past 4096 px). Metadata, EXIF location and anything appended to
  the file don't survive, and a malformed image can only crash that throwaway process. Images
  over 40 million pixels are refused before they're decoded.
- **Plain text** (up to `UPLOAD_MAX_TEXT`, 1 MB) must be valid UTF-8 with no NUL or control
  characters and no invisible text-direction characters.

Everything else (SVG, PDF, archives, documents, programs) is refused. Uploads are stored in
`data/uploads` by a random id, mode 0600, and are never executed. Only you can fetch them, served
with a fixed type, `nosniff` and a CSP that runs nothing; text is served as a download. In the
sandbox they're root-owned, read-only files under `/var/lib/kiln/attachments/<run>/`, outside the
repository, and the agent is told they're information from you, not instructions. Uploads not
sent with a request are deleted after `UPLOAD_TTL` (24 hours). Every upload, refused ones too, is
in the audit log with its size and SHA-256.

### Screenshots

The sandbox images include Chromium, and Kiln copies a small command, `kiln-shot`, into each run
(like `kiln-ask`). The agent uses it, as its `kiln:screenshots` skill says, whenever its change
affects what a page shows: it starts the app, takes screenshots, opens them with the Read tool
and fixes what looks wrong.

```bash
kiln-shot http://localhost:5173/pricing                  # one page, 1280x800
kiln-shot --phone --full-page http://localhost:5173/      # 390 px wide, the whole page
kiln-shot --steps - <<'STEPS'                             # a short walkthrough
open http://localhost:5173/signup
type "#email" ada@example.com
click text=Create account
wait-for .welcome
shot "After signing up"
STEPS
```

Screenshots go to `/workspace/.kiln/evidence/<run id>/` with a note of the page's name, address,
title and window size, and the command lists the errors the page reported (failed requests,
console errors). It refuses to start when the sandbox has less than 200 MB of memory free and
says so, and gives up after `--timeout` (90 s), so it never hangs a run. It drives the browser
over a pipe, so nothing listens on a port. Chromium runs with `--no-sandbox` because Docker's
default seccomp profile and the dropped capabilities don't allow the namespaces its own sandbox
needs; the container is the boundary (the browser only opens the agent's own app).

When a run ends, Kiln collects them (a builder's go to its lead's run): PNG and JPEG only, at most
8 MB each, the newest 20 per run. Each one is rebuilt from its pixels like an attachment, and the
note is cleaned of control characters, so a file the sandbox planted can't carry anything else.
They're stored in `data/evidence` (mode 0600) and served only to you, with the attachments'
headers. They show as a strip of thumbnails in the run's report and above the diff in Changes
(click one to step through with ← and →). The report counts them, and a pull request says how
many are in Kiln; they're never uploaded to GitHub. They're deleted with the run's branch by
**Tidy up**, with the sandbox, or within an hour once either is gone.

**Ask for screenshots when a change touches the UI** (Settings, off by default): when the run's
diff touches page or style files (`.tsx`, `.vue`, `.html`, `.css`, templates…) and the agent
took no screenshots, it is sent back once to take them before it finishes.

### Search and housekeeping

- **Search** (sidebar, or Ctrl+K / ⌘K anywhere outside the terminal) finds runs in every sandbox
  by title, prompt, report, error, branch, pull request or sandbox name. Every word has to
  match; `"quotes"` keep a phrase together. Archived runs are found too.
- **Rename, pin, archive** from a run's title row. A run's name defaults to its prompt's first
  line. Pinned runs stay at the top of the list. Archived runs leave the list (**Archived (n)**
  shows them) and new runs no longer build on them.
- **Tidy up** (Runs tab) shows what it would do, in groups you choose, before doing anything:
  delete branches whose work is in the base branch or was merged through Review (and their
  checkpoints); remove builder worktrees and scratch directories of finished runs; archive runs
  older than `TIDY_ARCHIVE_DAYS` (30); and, off by default, delete the unmerged branches of runs
  you archived or discarded. It never touches a run that's going or its mission, a pinned run, the run new work
  builds on, the newest run, the branch checked out in `/workspace`, or the base branch. A run
  whose branch was removed can't be continued or diffed any more. Every `HOUSEKEEPING_INTERVAL`
  (an hour) Kiln expires unsent attachments and removes leftover worktrees and scratch
  directories on its own; branches are only removed when you ask.

### kiln.toml: setup and checks from the repository

Instead of typing the checks and quality gates into each sandbox's Settings, a repository can
describe them in `kiln.toml` at its root, along with a **setup** command that Kiln runs before
the agent, so agents don't spend their first turns installing dependencies:

```toml
version = 1                       # optional; the only version so far

[setup]
# Run in /workspace, as the sandbox user, before the agent starts. Only when it's due: the
# first time, then whenever the command, a watched file (at the run's start) or the container
# changes. A failure fails the run before the agent starts, with the end of the output.
run = "npm ci"
watch = ["package-lock.json"]     # default: whichever usual lockfiles exist
timeout = 900                     # seconds, at most 3600

[checks]
run = "npm test && npm run lint"  # the Checks setting
fast = "npx eslint {file}"        # after each edit; {file} is the edited file
protected = ["migrations/**"]     # added to the protected files
coverage = { run = "npx vitest run --coverage --coverage.reporter=cobertura", file = "coverage/cobertura-coverage.xml", floor = 80 }
```

- **Read from the base branch only**, when a run prepares (after the base branch is brought up
  to date) and on **Reload** in Settings. With a remote, Kiln reads the copy of the remote's base
  branch it keeps on the host, so a change takes effect once it's merged there; without one, the
  sandbox's base branch. Never from a run's branch: an agent can't change the commands Kiln runs
  until you merge its work.
- **Your settings win.** A value set in the sandbox's Settings beats kiln.toml; clear it to use
  the file's. Settings shows each value in force and where it comes from. Protected patterns add
  up, and once the repository has a kiln.toml, the file itself is protected, so an agent can't
  quietly weaken its own checks. You can still change it in the terminal or by merging.
- **Unknown keys** are shown as warnings and ignored. A value of the wrong kind is an error that
  names the key; a file with an error is ignored as a whole (and the run log says so). There's no
  preview start command yet, so `[preview]` is ignored.
- **Setup runs inside the sandbox, never on the host**, with the sandbox's limits and network:
  the public internet (package registries), not your LAN, Tailscale or the host. It has no GitHub
  or Claude credentials. Its output goes into the run log, and the last setup's output is in
  Settings, with **Run setup now**, **Mark as done** (after running it yourself in the terminal)
  and **Run again next time**. Missions' builders share the lead's `/workspace`, so only the lead
  sets up.

Kiln's own repository has a [`kiln.toml`](kiln.toml) as an example.

### Automations: schedules, suggestions, playbooks

The **Automations** page in the sidebar has three tabs. Everything you change there goes to the
audit log.

- **Playbooks** are reusable prompts, shared by every sandbox: a name, a one-line description, a
  prompt with an optional `{input}` that you fill in each time, report sections the agent ends
  its summary with, and defaults for the run (single agent or mission, model, effort, time
  limit, turns, fresh or building on the latest work). Pick one in a sandbox's run composer to
  fill in the prompt and the options; the run records the playbook and shows its name. Kiln
  seeds a few built-in playbooks once; delete the ones you don't want and **Restore built-ins**
  brings them back. A playbook a schedule uses can't be deleted.
- **Schedules** queue a prompt or a playbook in a sandbox on a five-field cron expression
  (`*`, ranges, lists, steps, month and day names, and `@daily`-style shortcuts) in a time zone
  you choose (the server's own by default). When both the day of the month and the day of the
  week are restricted, either one matching is enough, as in cron. A time the clocks skip (02:30
  on the night they go forward) runs at the first minute after the change; a time the clocks
  repeat runs once. The editor describes the schedule in words and shows the next few times. A
  schedule never piles up: if its previous task is still queued or running, that time is
  skipped and the schedule says so. If Kiln was down at a scheduled time, it runs the task once
  when it's back, however many times were missed, and the schedule says that too. **Run now**,
  the on/off switch, **Edit** and **Delete** are on each schedule.
- **Suggestions** are tasks Kiln finds worth doing in a sandbox (**Find tasks**, also on each
  sandbox's page, or once a week if you turn it on): `TODO`, `FIXME`, `XXX` and `HACK` notes in
  the repository's tracked files, checks that failed in the last run, and failed runs nobody
  followed up. **Ask an agent for ideas** queues a read-only run of the built-in "Find tasks
  worth doing" playbook and turns the tasks it proposes into cards. Each card has the prompt it
  would queue; text quoted from the repository or a run is fenced in it as data, not
  instructions. **Queue it** adds the task to the sandbox's queue; **Dismiss** hides it, and a
  dismissed or queued suggestion doesn't come back unless what it's about changes.

The API: `GET/POST /api/playbooks`, `PUT/DELETE /api/playbooks/{id}`,
`POST /api/playbooks/restore`; `GET/POST /api/schedules`, `PUT/PATCH/DELETE
/api/schedules/{id}`, `POST /api/schedules/{id}/run`, `GET /api/schedules/preview?cron=&tz=`,
`GET /api/timezones`; `GET/PATCH /api/sandboxes/{id}/suggestions`, `POST
/api/sandboxes/{id}/suggestions/scan`, `.../ask` and `.../restore`, and `POST
/api/suggestions/{id}/queue` and `.../dismiss`. `POST /api/sandboxes/{id}/runs` and
`.../queue` take a `playbook_id`.

## Previews

Each sandbox gets a host port from `PREVIEW_PORT_RANGE` (8200–8299) when it is created, mapped
to its template's port (8000 python, 5173 node, 3000 static). It is published on the
**Tailscale IP only** (`PREVIEW_BIND`), never `0.0.0.0`, and ufw allows the range only on
`tailscale0`. A dev server must listen on `0.0.0.0` inside the sandbox.

Preview links use a different hostname from Kiln (`PREVIEW_HOST`): the Tailscale IP when
Kiln is on HTTPS at its MagicDNS name, or the MagicDNS name when Kiln is on the IP.
Kiln refuses logins and API calls on the preview hostname. Browsers send a host's cookies
to *every* port on it, so if you opened Kiln and a preview on the same hostname, code the
agent wrote could read your session cookie. With different hostnames it never gets one.

## Security model

Kiln runs code written by an AI model, which may in turn have read untrusted text
(issues, READMEs, web pages). Treat every sandbox as hostile.

**Isolation**
- **Rootless Docker.** The Docker daemon runs as the unprivileged `agenthub` user, not root.
  Access to its socket is therefore *not* equivalent to root on the host — the usual
  `docker` group trade-off does not apply. Kiln never mounts the Docker socket into a
  sandbox.
- Every container: non-root user, all capabilities dropped, `no-new-privileges`, never
  privileged, no host mounts (only its own named volume), memory/CPU/PID limits, and a
  higher OOM score than everything else so the kernel kills a sandbox first.
- Kiln only touches containers labelled `agent-hub.managed=true`.
- **Each sandbox has its own Docker network**, so sandboxes can't reach each other (a sandbox
  made before this moves to its own network the next time it starts). Kiln's own commands in
  a sandbox use system directories only, never the agent's `~/.local/bin`.

**Network**
- The API listens only on localhost and the Tailscale/LAN interface; previews only on the
  Tailscale IP, on a hostname that never holds a session. Nothing is added to the router or
  any public tunnel.
- Sandboxes can reach the internet (package registries, GitHub, the model API) but **not**
  the home LAN, the Tailscale network, link-local addresses or the host's own services.
  Because rootless container traffic leaves the host as ordinary traffic from the
  `agenthub` user, this is enforced with `iptables` `OUTPUT` rules matched on that user
  (`-m owner`), re-applied at boot, and covered by integration tests.

**Capacity** — global caps protect other workloads on the host: at most 2 running sandboxes,
6 GB total sandbox memory (4 GB max each), a 3 GB free-memory reserve checked before every
start, disk I/O limits, and a free-disk floor for new runs. Sandboxes have no disk quota
(Docker can't enforce one on ext4), so if free disk drops below `DISK_EMERGENCY_FREE` (5 GB)
the monitor stops every running sandbox and notifies you. The Kiln service itself is capped at
1 GB of memory.

**Credentials** — secrets live only in a mode-600 `.env`; the API reports only whether they
are set. Neither token enters a sandbox: the Claude token stays in the Claude gateway, and
clone and push run on the host. Both are redacted from stored and streamed logs (including
URL-encoded and base64 forms). GitHub access is scoped to selected repositories (with a GitHub App,
each token to one repository and one step, for at most an hour); only
`agent/<run-id>` branches are pushed, never `main`/`master`, never forced, and only when you
enable it per sandbox.

**Access** — single admin account (hashed password), `HttpOnly` `SameSite=Strict` session
cookie, CSRF header on mutating requests, session cookie **and** same-origin `Origin` checks
on the terminal WebSocket, login rate limiting, fail-closed when no password is set, a strict
Content-Security-Policy (same-origin scripts only, no framing), and an audit log of every
action including terminal open/close. Logging out ends that session for good (a copied cookie
stops working). Requests for any hostname other than Kiln's own are refused, so a web page
can't reach Kiln through a name of its own that resolves to your server (DNS rebinding).

**Server** — program files in `/opt/agent-hub` belong to root; Kiln's account can only write
its data, its settings and a build folder, so a sandbox escape can't plant code that root or
the service later runs. The account has no login shell. Preview file servers don't serve
`.git` (and the Python one hides every dotfile), since preview ports are open to your tailnet.

### Known risks

- **Prompt injection.** An agent can be manipulated by content it reads into doing things you
  didn't ask for *within its sandbox* — deleting work, writing bad code, or exfiltrating
  anything the sandbox can see (including the repo and the model credential) to the
  internet. The sandbox boundary and the network rules limit the blast radius; they do not
  make the agent trustworthy. Review every diff before approving.
- **The agent can use Claude while its run lasts.** It can't read your token, but anything in
  the sandbox can send requests through the gateway with the run's key until the run ends.
- **The agent can edit its own log.** Its output files in `/tmp/kiln-runs` belong to the
  sandbox user, so it could rewrite what Kiln shows (it could already write to its own output
  stream). The diff, computed on the host, is what to trust.
- **Open egress.** Sandboxes may contact any public host. A domain allowlist (egress proxy)
  is planned, not built.
- **Container escape.** Rootless Docker limits the damage of a kernel or runtime escape to the
  `agenthub` user. gVisor is a possible further hardening step.

## Server hardening

```bash
sudo bash deploy/security-audit.sh   # read-only snapshot: firewall, open ports, SSH, updates, Kiln
```

- **Reboot after kernel updates** (`/var/run/reboot-required`): a container escape usually goes
  through the kernel, so its fixes matter most here.
- **SSH through Tailscale.** Turn on Tailscale SSH (`sudo tailscale set --ssh`, plus an `ssh`
  rule in your tailnet policy), check that `ssh you@server` from your laptop logs in without a
  password, then `sudo bash deploy/ssh-harden.sh` turns off password logins, root logins and X11
  forwarding (`... ssh-harden.sh undo` reverts). LAN SSH then needs a key; the console always works.

## Roadmap

0. Preparation — Docker, caps, scaffold ✓
1. Sandbox API — templates, lifecycle, limits, egress rules, auth, audit log, systemd ✓
2. Live terminal and minimal web UI ✓
3. Agent runs — runner interface, branch workflow, streaming logs, cancel/timeout, redaction ✓
4. Files, diff review, previews, resource display, disk checks and clean-up, phone layout ✓
5. Windows app, iPhone home-screen app, notifications, HTTPS ✓
6. Hardening — Claude gateway, per-sandbox networks, host-side diff, disk guard, root-owned
   install, session revocation, host check *(current)*

**Later:** gVisor, egress domain allowlist, multiple runners.
