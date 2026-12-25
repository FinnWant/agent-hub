"""Request dependencies shared by the API modules."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from . import auth
from .runs import RunManager
from .sandboxes import SandboxService

Admin = Annotated[None, Depends(auth.require_admin)]


def service(request: Request) -> SandboxService:
    return request.app.state.service


def run_manager(request: Request) -> RunManager:
    return request.app.state.runs


Svc = Annotated[SandboxService, Depends(service)]
Runs = Annotated[RunManager, Depends(run_manager)]
