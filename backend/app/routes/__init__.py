"""API routes by feature, each module an APIRouter included by main.py."""

from __future__ import annotations

from fastapi import APIRouter

from . import attempts, board, evidence, github_follow, playbooks, repo_config, review, schedules

ROUTERS: list[APIRouter] = [m.router for m in (review, evidence, github_follow, schedules, playbooks, attempts,
                                                board, repo_config)]
