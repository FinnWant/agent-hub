"""Sandbox templates. Each maps to an image built from images/<name>/Dockerfile."""

from __future__ import annotations

from dataclasses import dataclass, field

from . import config


@dataclass(frozen=True)
class Template:
    name: str
    description: str
    preview_port: int
    check_hint: str = ""  # a typical checks command, suggested (never set) in the UI
    # Suggested quality gates (quality.py), also never set: a fuller checks profile (lint, types,
    # duplicate code, the dependency rule, tests), a fast check per edit, a coverage command
    # and its report, and where acceptance tests usually live.
    quality_hints: dict[str, str] = field(default_factory=dict, hash=False, compare=False)

    @property
    def image(self) -> str:
        return f"agent-hub/{self.name}:{config.settings.image_version}"


TEMPLATES: dict[str, Template] = {
    t.name: t
    for t in (
        Template("python", "Python 3.13, pip, venv, git, build tools", 8000, "python -m pytest -q", {
            "profile": "ruff check . && mypy . && pylint --disable=all --enable=duplicate-code --recursive=y . "
                       "&& lint-imports && python -m pytest -q",
            "fast_cmd": "ruff check {file}",
            "coverage_cmd": "python -m pytest -q --cov=. --cov-report=xml",
            "coverage_file": "coverage.xml",
            "protected": "tests/acceptance/**",
        }),
        Template("node", "Node.js 24 LTS, npm, git", 5173, "npm test", {
            "profile": "npx eslint . && npx tsc --noEmit && npx jscpd --threshold 3 src && npx depcruise src && npm test",
            "fast_cmd": "npx eslint {file}",
            "coverage_cmd": "npx vitest run --coverage --coverage.reporter=cobertura",
            "coverage_file": "coverage/cobertura-coverage.xml",
            "protected": "tests/acceptance/**",
        }),
        Template("static", "Lightweight Debian with git and a static file server", 3000),
    )
}
