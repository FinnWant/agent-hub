"""Teams: a lead agent with helpers, in one Claude Code process.

With a sandbox's team setting on, the run's agent is a lead (TEAM_LEAD_MODEL)
that can hand work to Claude Code subagents defined by Kiln's role cards:

  scout     read-only, a small model: one question about the code, tests or logs; answers with file:line
            evidence, so the reading happens in a cheap context and stays there.
  reviewer  read-only: gate 2. Reviews the run's diff against the request and ends with a
            verdict line. Kiln reads the verdict, not the lead's account of it.

The lead writes the code itself; helpers don't edit. Delegation goes one level deep (subagents
can't start subagents), as in Anthropic's own products.

Role cards and skills are a Claude Code plugin that Kiln writes into the sandbox root-owned, next
to its hooks, and passes with --plugin-dir: the agent can read them but not rewrite its own rules,
and nothing lands in the repository. Skills load on demand (only their descriptions are always in
context). Two plugins: "kiln" (skills every run gets) and "kiln-team" (the role cards and the
lead's skills, only for team runs). ROLES_VERSION changes whenever a card or skill does, and is
stored on each run, so evals can tell versions apart.

Gate 2, the review: when the reviewer returns (a PostToolUse hook on the Agent tool), Kiln records
its verdict with a fingerprint of the work at that moment (the diff from where the run started,
plus untracked files). When the lead wants to stop, the gate wants an approving review of exactly
the current work: no review, an older one, or one that asked for changes sends the lead back.

The helper tree: Claude Code tags a subagent's stream messages with the tool call that started it
(parent_tool_use_id). The runner turns that into `parent` on log events, an "agent" event when a
helper starts and "agent_done" when it returns; each helper is also an agent of the mission.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import TYPE_CHECKING, Any

from . import config
from .docker_backend import BackendError
from .hooks import HookCall, HookReply

if TYPE_CHECKING:
    from .db import Run
    from .runs import RunManager

ROLES_VERSION = "2026-12-25.1"
PLUGINS_DIR = "/usr/local/lib/kiln/plugins"
BASE_PLUGIN = f"{PLUGINS_DIR}/kiln"
TEAM_PLUGIN = f"{PLUGINS_DIR}/kiln-team"
AGENT_TOOLS = ("Agent", "Task")   # Claude Code's subagent tool (named Task in older releases)
REVIEWER = "kiln-team:reviewer"
SCOUT = "kiln-team:scout"
VERDICT = re.compile(r"^\W*VERDICT:\s*(approve|changes)\b", re.I | re.M)


def role_name(subagent_type: str) -> str:
    """kiln-team:scout -> scout; Claude Code's own types (Explore, general-purpose) as they are."""
    return (subagent_type or "helper").split(":")[-1][:40]


def _card(name: str, description: str, model: str, effort: str, tools: str, max_turns: int, body: str) -> str:
    return (f"---\nname: {name}\ndescription: {description}\nmodel: {model}\neffort: {effort}\n"
            f"tools: {tools}\nmaxTurns: {max_turns}\n---\n{body.strip()}\n")


def _skill(name: str, description: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n{body.strip()}\n"


SCOUT_BODY = """
You are a scout: a read-only helper with one question to answer about this repository (code,
tests, logs, git history). The working tree is /workspace.

- Answer only the question asked, and stop as soon as you can answer it.
- Give evidence as file:line references and short quotes (a few lines at most). Never paste
  whole files; whoever asked will open what they need.
- Don't edit, create or delete files, and don't run anything that changes the repository
  (no installs, no git commands that write). Reading commands and running tests are fine.
- If the answer is "it doesn't exist", say where you looked.
- End with a one-paragraph answer, then the evidence list.
"""

REVIEWER_BODY = """
You are the reviewer, gate 2 of Kiln's quality gates. Kiln has already run the project's checks;
you judge what checks can't. You are read-only: don't edit, create or delete files, and don't
run commands that change the repository.

You get the owner's request and the commit the run started from. Review the work itself, never
a summary of it:

1. `git diff <start commit>` (and `git status` for new files) shows every change. Read the
   changed code and the code around it.
2. Does it do what was asked, completely? Anything asked for that's missing or wrong?
3. Correctness: edge cases, error handling, broken callers of changed code.
4. Tests: does new or changed behavior have tests that would fail without the change? Were
   tests weakened, skipped or deleted to get green?
5. Duplication: does a new function or module repeat something that already exists in the
   repository (search for it)?
6. Scope: changes unrelated to the request, new dependencies nobody asked for.
7. Comments in the diff: ask to remove ones that repeat what the code says, excuse a workaround
   (the workaround is the defect: ask for the cause to be fixed), are commented-out code, or no
   longer match the code next to them. A short comment on why something surprising must stay
   is fine.
8. What pages show: if the change affects a page, open the screenshots in
   /workspace/.kiln/evidence/$KILN_RUN_ID/ with Read and look at them (a mission's builders keep
   theirs under their own run ids there). A changed page with no screenshot, or one showing a broken
   layout, overlapping or cut-off text, an error or the wrong content, is a change to ask for. You
   may take more yourself with `kiln-shot` (see the kiln:screenshots skill); that writes no code.

Only ask for changes that matter: a real defect, a missing piece of the request, missing tests,
duplicated code, the comments in 7, a page that looks broken in 8. Not style preferences.

Your last line must be exactly one of:
VERDICT: approve
VERDICT: changes
With "changes", list above it each required change as a numbered item with file:line and what
to do. Kiln reads this line; without it the review doesn't count.
"""

LEAD_PROMPT = (
    " You lead a small team inside this run. You write the code yourself; helpers don't edit. "
    "Hand work to them with the Agent tool: `" + SCOUT + "` (read-only, cheap and fast: one question about "
    "the code, tests or logs, answered with file:line evidence; use scouts instead of reading widely "
    "yourself, and send several at once for independent questions) and `" + REVIEWER + "` (read-only, "
    "gate 2: reviews your diff). Brief helpers as the delegate-brief skill says, and don't ask the same "
    "question twice. Before you finish, ask the reviewer to review your final work: give it the request "
    "and the commit the run started from ({start}). If it asks for changes, make them (or explain in your "
    "summary why not) and have it review again. Kiln checks the reviewer's verdict against your current "
    "work and won't let you finish without an approving review of it."
)

SKILLS: dict[str, tuple[str, str]] = {
    "escalate": (
        "When and how to ask the owner a question during a run (kiln-ask), and what to do instead.",
        """
Most questions don't need the owner. Before asking:

1. Check /workspace/.kiln/LEDGER.md: the owner's earlier answers and decisions are there.
2. If a reasonable default exists, take it, write it under "Decisions and assumptions" in the
   ledger, mention it in your summary, and carry on.

Ask only when a wrong guess would waste the run or do harm: a choice between products,
behaviors the owner would notice, deleting data, anything irreversible.

How: `kiln-ask "question" "option A" "option B"`. Put your recommendation first and say why in
the question, in one or two sentences. The command waits briefly; if there's no answer it tells
you to carry on, and a later answer arrives as a message. Keep working on what doesn't depend
on the answer meanwhile.
""",
    ),
    "acceptance-tests": (
        "Turn a request's done-criteria into tests before writing the code, and keep them honest.",
        """
1. List what "done" means for the request as observable behavior (inputs and expected results,
   including at least one edge case and one error case).
2. Write a test for each before changing the code, and run them: they should fail for the right
   reason. A test that passes before the change proves nothing.
3. Write the code until they pass, then run the whole suite.
4. Never weaken, skip or delete a test to get green. If a test is wrong, fix what it checks and
   say so in your summary. Tests under protected paths can't be changed at all.
5. Put tests next to the project's existing ones, in its style, using its fixtures.
""",
    ),
    "screenshots": (
        "Check a change that affects what a page shows in a browser (preview, kiln-shot screenshots, look, fix), "
        "and show a short walkthrough by clicking and typing.",
        """
Tests say the code runs; a screenshot says the page looks right. When your change affects what a
page shows (markup, styles, components, copy, layout), check it in a browser before you finish:

1. Start the preview in the background if it isn't running (it must listen on 0.0.0.0, on the
   port your instructions give), and wait until it answers.
2. Take a screenshot of each page you changed:
   `kiln-shot http://localhost:<port>/path --name "Pricing page"`
   Add `--phone` for a phone-sized view, `--full-page` for the whole page rather than the
   window, `--wait-for <selector>` if content loads late.
3. Open every screenshot with the Read tool and look at it: layout, overlapping or cut-off text,
   missing images, the right content, empty and error states. kiln-shot also lists errors the
   page logged and requests that failed; treat those as bugs too.
4. Fix what's wrong and take the screenshots again. Check a phone width when the page should work
   on phones.

For something that takes a few steps (open a dialog, fill a form, sign in), write the steps:

```bash
kiln-shot --steps - <<'STEPS'
open http://localhost:<port>/
click text=Sign in
type "#email" "ada@example.com"
press Enter
wait-for ".dashboard"
shot "After signing in"
size phone
shot "Dashboard on a phone" full
STEPS
```

A target is a CSS selector or text=Words on the element. `kiln-shot --help` lists every step.

The owner sees these screenshots next to your run, so they're also how you show your work: name
them after what they show, take the states that matter (before and after an action, the empty
state, an error), and leave out duplicates. Kiln keeps the newest 20 of a run. Don't screenshot
pages showing secrets or tokens.

If kiln-shot says the sandbox has no browser or not enough memory, don't fight it: say in your
summary that you couldn't check the pages in a browser, and why.
""",
    ),
}

TEAM_SKILLS: dict[str, tuple[str, str]] = {
    "delegate-brief": (
        "How to brief a helper (scout or reviewer) so it does the right job once.",
        """
A helper starts with none of your context. Give it, in a few lines:

- Objective: the one question or review, stated so the helper knows when it's done.
- Where to look, and where not to: paths, modules, the commit the run started from.
- Boundaries: what's out of scope, so two helpers don't search the same ground.
- What to return: for a scout, a short answer with file:line evidence; for the reviewer, its
  verdict line.

Don't paste code or whole files; give paths. Don't send a helper a question you or another
helper already answered. Send independent questions to several scouts at once.
""",
    ),
}


def _plugin_json(name: str, description: str) -> bytes:
    return json.dumps({"name": name, "version": "1.0.0", "description": description,
                       "license": "MIT",
                       "author": {"name": "Kiln"}}).encode()


def cards() -> dict[str, str]:
    s = config.settings
    return {
        "scout": _card("scout", "Read-only scout. Give it one question about the codebase, tests or logs; it answers "
                       "with file:line evidence, never whole files.", s.team_scout_model, "low",
                       "Read, Grep, Glob, Bash", 40, SCOUT_BODY),
        "reviewer": _card("reviewer", "Read-only reviewer, gate 2. Give it the request and the run's start commit; it "
                          "reviews the diff and ends with VERDICT: approve or VERDICT: changes.",
                          s.team_reviewer_model, "medium", "Read, Grep, Glob, Bash", 60, REVIEWER_BODY),
    }


def plugin_entries() -> list[tuple[str, bytes | None, int]]:
    """Root-owned files for both plugins (Backend.put_tree paths: no leading slash)."""
    root = PLUGINS_DIR.lstrip("/")
    out: list[tuple[str, bytes | None, int]] = [(root, None, 0o755)]

    def plugin(name: str, description: str, skills: dict[str, tuple[str, str]], agents: dict[str, str]) -> None:
        base = f"{root}/{name}"
        out.extend([(base, None, 0o755), (f"{base}/.claude-plugin", None, 0o755),
                    (f"{base}/.claude-plugin/plugin.json", _plugin_json(name, description), 0o644),
                    (f"{base}/VERSION", ROLES_VERSION.encode() + b"\n", 0o644)])
        if skills:
            out.append((f"{base}/skills", None, 0o755))
        for skill, (desc, body) in skills.items():
            out.extend([(f"{base}/skills/{skill}", None, 0o755),
                        (f"{base}/skills/{skill}/SKILL.md", _skill(skill, desc, body).encode(), 0o644)])
        if agents:
            out.append((f"{base}/agents", None, 0o755))
        for agent, text in agents.items():
            out.append((f"{base}/agents/{agent}.md", text.encode(), 0o644))

    plugin("kiln", "Kiln's skills for agent runs", SKILLS, {})
    plugin("kiln-team", "Kiln's role cards (scout, reviewer) and skills for a lead", TEAM_SKILLS, cards())
    return out


def lead_prompt(start_sha: str | None, mission: bool = False) -> str:
    text = LEAD_PROMPT.format(start=start_sha or "see `git log`; the run's first commit's parent")
    if mission:  # a mission's coding goes to builders by default (orchestrator.MISSION_PROMPT)
        text = text.replace("You write the code yourself; helpers don't edit.",
                            "Scouts and the reviewer don't edit; in this mission, builders (below) write the code.")
    return text


def _texts(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        return [t for x in obj for t in _texts(x)]
    if isinstance(obj, dict):
        if isinstance(obj.get("text"), str):
            return [obj["text"]]
        return [t for k in ("content", "result", "output", "message") if k in obj for t in _texts(obj[k])]
    return []


def verdict_of(text: str) -> str | None:
    """approve | changes, from the reviewer's last verdict line; None without one."""
    found = VERDICT.findall(text or "")
    return found[-1].lower() if found else None


FINGERPRINT = r"""
set -e
cd "$2"
G="/usr/bin/git -c core.fsmonitor=false -c core.untrackedCache=false -c core.attributesFile=/dev/null"
{
  $G diff --no-ext-diff --no-textconv --binary "$0" -- . ":(exclude)$1"
  $G ls-files --others --exclude-standard -z -- . ":(exclude)$1" | sort -z | while IFS= read -r -d '' f; do
    printf '%s\n' "$f"; $G hash-object -- "$f"
  done
} | sha256sum | cut -c1-64
"""


def fingerprint(manager: RunManager, run: Run) -> str | None:
    """The work as it is now (changes since the run started, untracked files included)."""
    from .quality import GIT_ENV, Quality, run_root

    if not run.start_sha:
        return None
    sb = manager.sandboxes.get(run.sandbox_id)
    cov = Quality.load(run.quality).coverage_file or "coverage.xml"
    r = manager.sandboxes.backend.exec(sb.container_id or "", ["bash", "-c", FINGERPRINT, run.start_sha, cov,
                                                             run_root(run)], 120,
                                       env=GIT_ENV)
    out = r.output.strip().splitlines()[-1:] if r.exit_code == 0 else []
    return out[0] if out and re.fullmatch(r"[0-9a-f]{64}", out[0]) else None


async def review_returned(manager: RunManager, run: Run, call: HookCall) -> HookReply | None:
    """PostToolUse on the Agent tool: if it was the reviewer, record its verdict and the work's
    fingerprint as a "review" event."""
    from . import quality

    inp = call.payload.get("tool_input") or {}
    if call.payload.get("tool_name") not in AGENT_TOOLS or inp.get("subagent_type") != REVIEWER:
        return None
    text = "\n".join(_texts(call.payload.get("tool_response")))
    verdict = verdict_of(text)
    try:
        fp = await asyncio.to_thread(fingerprint, manager, run)
    except BackendError:
        fp = None
    manager.emit(run, {"type": "log", "kind": "review", "verdict": verdict, "fingerprint": fp,
                       "text": text[-3000:] if text else "(the reviewer returned nothing)"})
    if verdict == "changes":
        quality.record(manager, run, "review_changes", "review", text[-2000:])
        manager._sys(run, "The reviewer asked for changes")
    elif verdict == "approve":
        manager._sys(run, "The reviewer approved the work")
    else:
        return HookReply(code=2, stderr=(
            "Kiln couldn't find the reviewer's verdict: its last line must be `VERDICT: approve` or "
            "`VERDICT: changes`. Ask it to review again and end with the verdict line."))
    return None


def last_review(manager: RunManager, run: Run) -> dict[str, Any] | None:
    reviews = [e for e in manager.db.run_events(run.id) if e.get("kind") == "review"]
    return reviews[-1] if reviews else None


def review_gate(manager: RunManager, run: Run) -> tuple[bool, str, str]:
    """(passed, problem kind, message for the lead). Blocking: call from a thread."""
    from .quality import changed_paths

    review = last_review(manager, run)
    if config.settings.demo_mode:  # no sandbox, no git: the demo's scripted review stands
        ok = bool(review and review.get("verdict") == "approve")
        return ok, "" if ok else "review_missing", "Demo review" if ok else "No review yet (demo)"
    if not run.start_sha or not changed_paths(manager, run):
        return True, "", "Nothing changed; nothing to review"
    now = fingerprint(manager, run)
    ask = (f"Ask `{REVIEWER}` to review your final work (gate 2): give it the request and the commit the run "
           f"started from ({run.start_sha}). ")
    if review is None:
        return False, "review_missing", "No review yet. " + ask
    if now is None or review.get("fingerprint") != now:
        return False, "review_stale", "The work changed after the last review. " + ask
    if review.get("verdict") != "approve":
        return False, "review_changes", (
            "The reviewer asked for changes and the work hasn't changed since. Make them, or if you're sure "
            "one is wrong, explain why to the reviewer and have it review again; its verdict is what counts. "
            f"Its review (the end of it):\n{review.get('text', '')[-2500:]}")
    return True, "", "The reviewer approved the current work"


def team_hooks() -> list:
    from .runs import HookHandler

    return [HookHandler("PostToolUse", review_returned, wait=150, matcher="|".join(AGENT_TOOLS),
                        applies=lambda run: bool(run.team))]


def helper_started(manager: RunManager, run: Run, event: dict[str, Any]) -> None:
    if not run.mission_id:
        return
    manager.missions.helper_started(run, event.get("id", ""), role_name(event.get("role", "")),
                                    event.get("text", ""), time.time())


def helper_finished(manager: RunManager, run: Run, event: dict[str, Any]) -> None:
    if not run.mission_id:
        return
    manager.missions.helper_finished(run, event.get("id", ""), bool(event.get("is_error")))

