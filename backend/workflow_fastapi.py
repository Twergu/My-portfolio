"""Thin FastAPI adapter for Knowbase; behaviour lives in workflow_api.py.

Mount inside create_app, after the existing auth middleware (which sets
request.state.principal and already returns 401 for unauthenticated /api/
paths):  app.include_router(workflow_router(api))

Note: Knowbase demo mode currently blocks non-inference writes, so workflow
POSTs stay read-only in the portfolio demo unless that allowlist is extended
deliberately. Sync endpoints run in FastAPI's threadpool, like the
existing chat/document handlers.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .workflow_api import ApiError, WorkflowApi


def workflow_router(api: WorkflowApi) -> APIRouter:
    router = APIRouter(prefix="/api/workflow")

    def run(fn, *args):
        try:
            return fn(*args)
        except ApiError as exc:
            return JSONResponse({"detail": exc.code, "code": exc.code}, status_code=exc.status)

    @router.post("/drafts", status_code=201)
    def create(request: Request, payload: dict):
        return run(api.create_draft, request.state.principal, payload)

    @router.get("/drafts/{draft_id}")
    def get(request: Request, draft_id: str):
        return run(api.get_draft, request.state.principal, draft_id)

    @router.put("/drafts/{draft_id}")
    def edit(request: Request, draft_id: str, payload: dict):
        return run(api.edit_draft, request.state.principal, draft_id, payload)

    @router.post("/drafts/{draft_id}/confirm")
    def confirm(request: Request, draft_id: str, payload: dict):
        return run(api.confirm, request.state.principal, draft_id, payload)

    @router.post("/drafts/{draft_id}/cancel")
    def cancel(request: Request, draft_id: str):
        return run(api.cancel, request.state.principal, draft_id)

    @router.get("/drafts/{draft_id}/status")
    def status(request: Request, draft_id: str):
        return run(api.status, request.state.principal, draft_id)

    return router
