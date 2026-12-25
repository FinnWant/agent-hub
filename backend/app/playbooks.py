"""Playbooks: reusable prompts with an optional `{input}`, the report sections the agent must end
with, and defaults for the run (mode, model, effort, limits, where it starts).

A few built-ins are added on Kiln's first start and never again, so deleting one sticks; "Restore"
adds back the ones that are missing.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any

from .db import Database
from .runners import RunError, check_choice
from .sandboxes import InvalidTransition, NotFound

PLACEHOLDER = "{input}"
MAX_SECTIONS = 8
ID_RE = re.compile(r"^[0-9a-f]{12}$")
IDEAS = "find-tasks"  # the built-in that "Ask an agent for ideas" runs

SCHEMA = """
CREATE TABLE IF NOT EXISTS playbooks (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    template        TEXT NOT NULL,
    input_label     TEXT,                     -- what {input} asks for
    sections        TEXT NOT NULL DEFAULT '[]',  -- JSON list of headings
    mode            TEXT NOT NULL DEFAULT 'single',
    model           TEXT,
    effort          TEXT,
    timeout_minutes INTEGER,
    max_turns       INTEGER,
    fresh           INTEGER NOT NULL DEFAULT 0,  -- start from the base branch, not the latest work
    builtin         TEXT,                     -- which built-in it started as
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS automation_flags (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

BUILTINS: list[dict[str, Any]] = [
    {
        "builtin": "bump-deps",
        "name": "Bump dependencies",
        "description": "Update dependencies to their latest compatible versions, one at a time, with the tests green.",
        "template": (
            "Update this project's dependencies.\n\n"
            "1. Find the package manifests and lock files (package.json, pyproject.toml, requirements files, "
            "Cargo.toml, go.mod and so on) and list the outdated packages with the project's own tools.\n"
            "2. Take patch and minor updates first, all together, and run the tests.\n"
            "3. Then take major updates one package at a time: read its changelog or release notes for breaking "
            "changes, update the code that uses it, and run the tests after each one.\n"
            "4. If a major update needs more than small code changes, or the tests fail and the fix isn't clear, "
            "leave that package where it was and say why.\n"
            "5. Let the package manager regenerate the lock files; don't edit them by hand. Don't add new "
            "dependencies and don't change the CI configuration."
        ),
        "sections": ["Updated", "Held back", "Breaking changes"],
        "fresh": True, "timeout_minutes": 45, "max_turns": 80,
    },
    {
        "builtin": "add-endpoint",
        "name": "Add an endpoint with tests",
        "description": "A new API endpoint that follows the project's patterns, with tests for the edge cases.",
        "template": (
            "Add an API endpoint: {input}\n\n"
            "- Read two or three existing endpoints first and follow the same patterns for routing, validation, "
            "errors and data access.\n"
            "- Validate input where it enters, and answer bad requests, missing records and permission problems "
            "with the project's usual errors.\n"
            "- Write tests as you go: the normal case, invalid input, not found, and any permission rule. Use the "
            "existing test helpers and fixtures.\n"
            "- If the project documents its API (a README table, an OpenAPI file), add the endpoint there.\n"
            "- Run the whole test suite and the linters before you finish."
        ),
        "input_label": "What the endpoint does",
        "sections": ["Endpoint", "Tests added", "Open questions"],
    },
    {
        "builtin": "fix-tests",
        "name": "Fix the failing tests",
        "description": "Find out why tests fail and fix the cause, without skipping or loosening them.",
        "template": (
            "Make the test suite pass.\n\n"
            "1. Run the full test suite and note every failure.\n"
            "2. For each one, find the cause before changing anything, and decide whether the code or the test is "
            "wrong. Fix the code when the test describes the intended behaviour; change a test only when it is "
            "clearly out of date, and say which and why.\n"
            "3. Don't skip, delete or loosen tests to make them pass, and don't hide flaky tests with retries or "
            "sleeps; find what makes them flaky.\n"
            "4. Run the full suite again at the end, and the linters and type checks if the project has them."
        ),
        "sections": ["Causes", "Fixes", "Tests changed"],
    },
    {
        "builtin": "write-docs",
        "name": "Write the docs for a module",
        "description": "A README and docstrings that describe what the code does today, checked against it.",
        "template": (
            "Write documentation for {input}.\n\n"
            "- Read the code and its tests first, and describe what it does today, not what it might do.\n"
            "- Add or update a README next to it: what it's for, its main entry points with a short example each, "
            "its configuration, and the errors callers should expect.\n"
            "- Add docstrings to public functions and classes that lack them: what they return and raise, and why "
            "when that isn't obvious. Don't restate the code and don't change its behaviour.\n"
            "- Check every example against the code, and run the tests to be sure nothing changed."
        ),
        "input_label": "Module or folder",
        "sections": ["Documented", "Gaps found"],
    },
    {
        "builtin": IDEAS,
        "name": "Find tasks worth doing",
        "description": "A read-only look through the repository that ends with a list of proposed tasks.",
        "template": (
            "Look through this repository and propose tasks worth doing next. This is a read-only look: don't "
            "change, create or delete any files, and don't commit.\n\n"
            "Look for failing or missing tests, TODO and FIXME notes, errors that are swallowed, outdated "
            "dependencies, missing documentation, duplicated code, and anything a new contributor would trip "
            "over. Check the ledger so you don't propose work that's already done or planned.\n\n"
            "Propose at most 8 tasks, the most valuable first. Each must be small enough for one agent run and "
            "concrete enough to start without questions.\n\n"
            "End your final summary with a section headed \"Proposed tasks\": a numbered list in exactly this "
            "form, one task per number:\n\n"
            "1. Title: <a short imperative title>\n"
            "   Why: <one sentence on what it fixes or improves>\n"
            "   Prompt: <the instructions an agent needs to do it, in one paragraph>"
        ),
        "timeout_minutes": 20, "max_turns": 40,
    },
]


def sections_instruction(sections: list[str]) -> str:
    if not sections:
        return ""
    names = ", ".join(f'"{s}"' for s in sections)
    return (f"After the usual headings, end your final summary with these sections, in this order, each under "
            f"its own heading: {names}. Write \"None\" under a heading that has nothing to report.")


def render(pb: dict[str, Any], given: str | None) -> str:
    """The prompt a playbook gives with this input; the report sections go at the end."""
    text = pb["template"]
    given = (given or "").strip()
    if PLACEHOLDER in text:
        if not given:
            raise InvalidTransition(f"The playbook \"{pb['name']}\" needs {pb.get('input_label') or 'an input'}")
        text = text.replace(PLACEHOLDER, given)
    suffix = sections_instruction(pb["sections"])
    return f"{text.rstrip()}\n\n{suffix}" if suffix else text


def _clean_sections(sections: list[str]) -> list[str]:
    out: list[str] = []
    for s in sections:
        s = " ".join(str(s).split()).strip(" #*:")
        if s and s.lower() not in (x.lower() for x in out):
            out.append(s[:60])
    if len(out) > MAX_SECTIONS:
        raise InvalidTransition(f"A playbook has at most {MAX_SECTIONS} report sections")
    return out


class Playbooks:
    def __init__(self, db: Database) -> None:
        self.db = db
        db.ensure(SCHEMA)
        self._seed()

    def _seed(self) -> None:
        if self.db.query_one("SELECT value FROM automation_flags WHERE key = 'playbooks_seeded'"):
            return
        for b in BUILTINS:
            self._insert({**b}, builtin=b["builtin"])
        self.db.execute("INSERT OR REPLACE INTO automation_flags (key, value) VALUES ('playbooks_seeded', '1')")

    @staticmethod
    def out(row: dict[str, Any]) -> dict[str, Any]:
        sections = json.loads(row["sections"] or "[]")
        return {**row, "sections": sections, "fresh": bool(row["fresh"]),
                "needs_input": PLACEHOLDER in row["template"], "suffix": sections_instruction(sections)}

    def list(self) -> list[dict[str, Any]]:
        return [self.out(r) for r in self.db.query("SELECT * FROM playbooks ORDER BY name COLLATE NOCASE")]

    def find(self, playbook_id: str | None) -> dict[str, Any] | None:
        if not playbook_id or not ID_RE.match(playbook_id):
            return None
        row = self.db.query_one("SELECT * FROM playbooks WHERE id = ?", (playbook_id,))
        return self.out(row) if row else None

    def get(self, playbook_id: str | None) -> dict[str, Any]:
        pb = self.find(playbook_id)
        if pb is None:
            raise NotFound("No such playbook")
        return pb

    def builtin(self, key: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM playbooks WHERE builtin = ? ORDER BY created_at LIMIT 1", (key,))
        return self.out(row) if row else None

    def ideas(self) -> dict[str, Any] | None:
        """The playbook "Ask an agent for ideas" runs (None once the owner deleted it)."""
        return self.builtin(IDEAS)

    def _check(self, fields: dict[str, Any], current: str | None = None) -> dict[str, Any]:
        name = " ".join(str(fields.get("name") or "").split())
        if not name:
            raise InvalidTransition("Give the playbook a name")
        clash = self.db.query_one("SELECT id FROM playbooks WHERE name = ? COLLATE NOCASE AND id != ?",
                                  (name, current or ""))
        if clash:
            raise InvalidTransition(f"There's already a playbook called \"{name}\"")
        template = str(fields.get("template") or "").strip()
        if not template:
            raise InvalidTransition("Write the playbook's prompt")
        if fields.get("mode", "single") not in ("single", "mission"):
            raise InvalidTransition("Unknown mode")
        try:
            model, effort = check_choice(fields.get("model"), fields.get("effort"))
        except RunError as e:
            raise InvalidTransition(str(e)) from e
        label = " ".join(str(fields.get("input_label") or "").split()) or None
        return {"name": name[:80], "description": " ".join(str(fields.get("description") or "").split())[:200],
                "template": template, "input_label": label[:80] if label and PLACEHOLDER in template else None,
                "sections": json.dumps(_clean_sections(fields.get("sections") or [])),
                "mode": fields.get("mode") or "single", "model": model, "effort": effort,
                "timeout_minutes": fields.get("timeout_minutes"), "max_turns": fields.get("max_turns"),
                "fresh": int(bool(fields.get("fresh")))}

    def _insert(self, fields: dict[str, Any], builtin: str | None = None) -> dict[str, Any]:
        row = {"id": secrets.token_hex(6), **self._check(fields), "builtin": builtin,
               "created_at": time.time(), "updated_at": time.time()}
        self.db.execute(f"INSERT INTO playbooks ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                        list(row.values()))
        return self.get(row["id"])

    def create(self, fields: dict[str, Any], ip: str) -> dict[str, Any]:
        pb = self._insert(fields)
        self.db.audit(ip, "playbook.create", None, detail={"playbook": pb["id"], "name": pb["name"]})
        return pb

    def update(self, playbook_id: str, fields: dict[str, Any], ip: str) -> dict[str, Any]:
        self.get(playbook_id)
        row = {**self._check(fields, current=playbook_id), "updated_at": time.time()}
        self.db.execute(f"UPDATE playbooks SET {', '.join(f'{k} = ?' for k in row)} WHERE id = ?",
                        [*row.values(), playbook_id])
        pb = self.get(playbook_id)
        self.db.audit(ip, "playbook.update", None, detail={"playbook": playbook_id, "name": pb["name"]})
        return pb

    def delete(self, playbook_id: str, ip: str, in_use: list[str]) -> None:
        pb = self.get(playbook_id)
        if in_use:
            raise InvalidTransition(f"Schedules use this playbook ({', '.join(in_use[:3])}); "
                                    "change or delete them first")
        self.db.execute("DELETE FROM playbooks WHERE id = ?", (playbook_id,))
        self.db.audit(ip, "playbook.delete", None, detail={"playbook": playbook_id, "name": pb["name"]})

    def missing_builtins(self) -> list[str]:
        have = {r["builtin"] for r in self.db.query("SELECT builtin FROM playbooks WHERE builtin IS NOT NULL")}
        return [b["name"] for b in BUILTINS if b["builtin"] not in have]

    def restore(self, ip: str) -> list[str]:
        """Add back the built-ins that were deleted (a renamed or edited one counts as present)."""
        have = {r["builtin"] for r in self.db.query("SELECT builtin FROM playbooks WHERE builtin IS NOT NULL")}
        added = []
        for b in BUILTINS:
            if b["builtin"] in have:
                continue
            fields = {**b}
            if self.db.query_one("SELECT id FROM playbooks WHERE name = ? COLLATE NOCASE", (b["name"],)):
                fields["name"] = f"{b['name']} (built-in)"
            added.append(self._insert(fields, builtin=b["builtin"])["name"])
        self.db.audit(ip, "playbook.restore", None, detail={"added": added})
        return added
