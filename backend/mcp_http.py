"""Remote read-only MCP over HTTP (stateless JSON responses).

This is the Streamable HTTP shape reduced to what Knowbase needs: one
``POST /mcp`` endpoint taking a single JSON-RPC message and returning a
single JSON response (202 with no body for notifications). There is no
session, no server-initiated SSE stream (``GET``/``DELETE`` are 405), no
batching and no OAuth; a personal deployment authenticates every request
with an existing Knowbase access token as a Bearer credential. Serve it
only behind HTTPS.

Authentication is per request and fails closed in every auth mode: the
local single-user principal is never used here, cookies are not accepted,
and the principal resolved from the token is bound into a fresh MCP server
for that request only, so ACL narrowing and draft ownership cannot leak
between callers. Tools stay read-only; creating a GitHub issue still
requires a person confirming through the workflow API.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .mcp_server import build_server

MAX_MCP_BYTES = 65536  # matches the app-wide BodyLimitMiddleware bound
UNAUTHORIZED = {"WWW-Authenticate": 'Bearer realm="knowbase-mcp"'}


def _error(status, code, message, request_id=None, headers=None):
    body = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    return JSONResponse(body, status_code=status, headers=headers)


class RateLimiter:
    """Small in-process sliding window, keyed by authenticated principal."""

    def __init__(self, limit=60, window=60.0, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, key):
        now = self.clock()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True


def _origin_allowed(request):
    origin = request.headers.get("origin")
    if not origin:  # non-browser MCP clients send no Origin
        return True
    if origin == f"{request.url.scheme}://{request.headers.get('host', '')}":
        return True
    allowed = {value.strip() for value in os.getenv("KNOWBASE_MCP_ALLOWED_ORIGINS", "").split(",") if value.strip()}
    return origin in allowed


def mcp_router(service, workflow_api, limiter=None):
    router = APIRouter()
    limiter = limiter or RateLimiter(limit=max(1, int(os.getenv("KNOWBASE_MCP_RATE_LIMIT", "60"))))

    @router.post("/mcp")
    async def mcp(request: Request):
        if not _origin_allowed(request):
            return _error(403, -32000, "origin not allowed")
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _error(415, -32000, "Content-Type must be application/json")
        accept = request.headers.get("accept", "")
        if accept and "application/json" not in accept and "*/*" not in accept:
            return _error(406, -32000, "only application/json responses are available (no SSE stream)")
        header = request.headers.get("authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        principal = await anyio.to_thread.run_sync(service.store.authenticate, token) if token else None
        if principal is None:
            return _error(401, -32001, "authentication required", headers=UNAUTHORIZED)
        if not limiter.allow(principal.id):
            return _error(429, -32000, "rate limit exceeded", headers={"Retry-After": "60"})
        body = await request.body()
        if len(body) > MAX_MCP_BYTES:
            return _error(413, -32000, "request too large")
        try:
            message = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return _error(400, -32700, "parse error")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(400, -32600, "invalid request: one JSON-RPC 2.0 message, no batches")
        if "method" not in message:
            # A client response to a server request; stateless mode sends
            # none, so accept and drop it like a notification.
            if "id" in message and ("result" in message or "error" in message):
                return Response(status_code=202)
            return _error(400, -32600, "invalid request", request_id=message.get("id"))
        if not isinstance(message["method"], str) or not isinstance(message.get("params", {}), dict):
            return _error(400, -32600, "invalid request", request_id=message.get("id"))

        def handle():
            server = build_server(knowledge=service, principal=principal, workflow_api=workflow_api)
            return server.handle(message)

        response = await anyio.to_thread.run_sync(handle)
        if response is None:  # notification, e.g. notifications/initialized
            return Response(status_code=202)
        return JSONResponse(response)

    @router.api_route("/mcp", methods=["GET", "DELETE"])
    def mcp_no_stream():
        return _error(405, -32000, "stateless JSON mode: no SSE stream or session", headers={"Allow": "POST"})

    return router
