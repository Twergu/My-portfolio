"""Read-only MCP server over stdio (JSON-RPC), no extra dependency.

Tools: ``search_knowledge`` (ACL-narrowed retrieval; the caller cannot pass
document IDs or widen scope) and ``get_workflow_status`` (the caller's own
draft only). There is deliberately no write tool: creating a GitHub issue
requires a person confirming through the workflow API.

Run: ``python -m backend.mcp_server``. In required-auth deployments set
``KNOWBASE_MCP_TOKEN`` to an existing Knowbase access token; local
single-user mode uses the local principal.
"""

from __future__ import annotations

import json
import os
import sys

from .workflow_api import ApiError

TOOLS = [
    {
        "name": "search_knowledge",
        "description": "Search enterprise knowledge the caller is authorized to read. Returns cited sources.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 2000}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_workflow_status",
        "description": "Status of one of the caller's own IT-support workflow drafts.",
        "inputSchema": {
            "type": "object",
            "properties": {"draft_id": {"type": "string", "minLength": 1}},
            "required": ["draft_id"],
            "additionalProperties": False,
        },
    },
]


class McpServer:
    def __init__(self, search, workflow_status):
        self._handlers = {"search_knowledge": search, "get_workflow_status": workflow_status}

    def handle(self, message):
        method, params = message.get("method"), message.get("params") or {}
        if "id" not in message:  # notification, e.g. notifications/initialized
            return None
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "knowbase", "version": "0.2.0"},
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                handler = self._handlers.get(params.get("name"))
                if handler is None:
                    raise ValueError("unknown tool")
                arguments = params.get("arguments") or {}
                allowed = {"query"} if params["name"] == "search_knowledge" else {"draft_id"}
                if set(arguments) != allowed or not all(isinstance(v, str) and v for v in arguments.values()):
                    raise ValueError("invalid arguments")
                data = handler(**arguments)
                result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
            elif method == "ping":
                result = {}
            else:
                return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "method not found"}}
        except (KeyError, ApiError):
            # Another caller's draft is indistinguishable from a missing one.
            result = {"content": [{"type": "text", "text": "not found"}], "isError": True}
        except ValueError as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def serve(self, stdin=None, stdout=None):
        stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
        for line in stdin:
            if not line.strip():
                continue
            response = self.handle(json.loads(line))
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()


def build_server(knowledge=None, principal=None, workflow_api=None):
    from .config import DATA_DIR, environment_database_url
    from .governance import LOCAL_ADMIN
    from .main import KnowledgeService
    from .rag import retrieve
    from .workflow_api import WorkflowApi
    from .workflow_runtime import build_workflow_service

    knowledge = knowledge or KnowledgeService(DATA_DIR, database_url=environment_database_url())
    if principal is not None:
        pass
    elif os.getenv("RAG_AUTH_MODE", "local") == "required":
        principal = knowledge.store.authenticate(os.getenv("KNOWBASE_MCP_TOKEN", ""))
        if principal is None:
            raise SystemExit("KNOWBASE_MCP_TOKEN must be a valid Knowbase access token")
    else:
        principal = LOCAL_ADMIN
    api = workflow_api or WorkflowApi(build_workflow_service(knowledge.store))

    def search(query):
        config, key = knowledge.snapshot()
        allowed = knowledge.store.allowed_document_ids(principal, None)
        return {"sources": retrieve(knowledge.store, query, config, key, allowed, knowledge.provider)}

    return McpServer(search, lambda draft_id: api.status(principal, draft_id))


if __name__ == "__main__":
    build_server().serve()
