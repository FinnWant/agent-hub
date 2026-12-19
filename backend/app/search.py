"""Search across runs: titles, prompts, reports, errors, branches, pull requests and sandbox names.

Every word must appear somewhere in the run (any field), case-insensitively. `"exact phrase"`
keeps words together. Plain SQL LIKE over a single-user database: a few thousand runs take
milliseconds, and nothing has to be kept in sync with a separate index.
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_TERMS = 8
SNIPPET = 160

FIELDS = ("r.title", "r.prompt", "r.report", "r.error", "r.branch", "r.id", "r.pr_url", "s.name")


def terms(q: str) -> list[str]:
    out = [m.group(1) or m.group(2) for m in re.finditer(r'"([^"]+)"|(\S+)', q or "")]
    return [t.strip() for t in out if t.strip()][:MAX_TERMS]


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _report_text(report: str | None) -> str:
    if not report:
        return ""
    try:
        data = json.loads(report)
    except ValueError:
        return report
    parts: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(data)
    return " · ".join(p for p in parts if p.strip())


def snippet(text: str, words: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """A piece of `text` around the first match, and where each word matches in it."""
    flat = " ".join(text.split())
    low = flat.lower()
    hits = [low.find(w.lower()) for w in words]
    first = min((h for h in hits if h >= 0), default=-1)
    if first < 0:
        return "", []
    start = max(0, first - SNIPPET // 3)
    if start:
        space = flat.rfind(" ", 0, start)
        start = space + 1 if space > start - 20 else start
    piece = flat[start:start + SNIPPET]
    prefix = "…" if start else ""
    suffix = "…" if start + SNIPPET < len(flat) else ""
    out = prefix + piece + suffix
    marks = []
    lo = out.lower()
    for w in words:
        i = lo.find(w.lower())
        while i >= 0 and w:
            marks.append((i, i + len(w)))
            i = lo.find(w.lower(), i + len(w))
    marks.sort()
    merged: list[tuple[int, int]] = []
    for a, b in marks:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return out, merged


def search_runs(db, q: str, limit: int = 30, sandbox_id: str | None = None) -> list[dict[str, Any]]:
    words = terms(q)
    if not words:
        return []
    sql = ("SELECT r.*, s.name AS sandbox_name FROM runs r LEFT JOIN sandboxes s ON s.id = r.sandbox_id "
           "WHERE 1=1")
    args: list[Any] = []
    for w in words:
        sql += " AND (" + " OR ".join(f"{f} LIKE ? ESCAPE '\\'" for f in FIELDS) + ")"
        args.extend([_like(w)] * len(FIELDS))
    if sandbox_id:
        sql += " AND r.sandbox_id = ?"
        args.append(sandbox_id)
    sql += " ORDER BY r.pinned DESC, r.created_at DESC LIMIT ?"
    args.append(limit)
    rows = db.query(sql, args)
    out = []
    for row in rows:
        first_line = next((ln.strip() for ln in (row["prompt"] or "").splitlines() if ln.strip()), "")
        fields = [("title", row["title"] or first_line), ("prompt", row["prompt"] or ""),
                  ("report", _report_text(row["report"])), ("error", row["error"] or ""),
                  ("branch", row["branch"] or ""), ("pull request", row["pr_url"] or ""),
                  ("sandbox", row["sandbox_name"] or "")]
        where, text, marks = "", "", []
        for name, value in fields:
            text, marks = snippet(value, words)
            if marks:
                where = name
                break
        out.append({
            "id": row["id"], "sandbox_id": row["sandbox_id"], "sandbox_name": row["sandbox_name"],
            "title": row["title"] or first_line[:120], "state": row["state"], "role": row["role"],
            "lead_run_id": row["lead_run_id"], "created_at": row["created_at"], "finished_at": row["finished_at"],
            "pinned": bool(row["pinned"]), "archived": bool(row["archived"]), "pr_url": row["pr_url"],
            "match": {"field": where, "text": text, "marks": marks} if where else None,
        })
    return out
