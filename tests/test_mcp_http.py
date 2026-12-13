"""Remote MCP: per-request Bearer auth, ACL/owner isolation, guards.

The app under test is the real FastAPI app on the real store fixture
(SQLite locally, PostgreSQL + pgvector in CI). No real HTTP leaves the
process; TestClient drives it in memory.
"""

import json

from fastapi.testclient import TestClient

from backend.config import Settings
from backend.main import create_app
from backend.mcp_http import RateLimiter
from backend.rag import local_vector

ACCEPT = {"Accept": "application/json, text/event-stream"}


def rpc(client, method, params=None, headers=None, request_id=1):
    body = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=ACCEPT | (headers or {}))


def call(client, name, arguments, headers):
    response = rpc(client, "tools/call", {"name": name, "arguments": arguments}, headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_remote_mcp_auth_acl_and_guards(store, monkeypatch):
    monkeypatch.setenv("RAG_AUTH_MODE", "required")
    monkeypatch.setattr("backend.main.create_store", lambda *a, **kw: store)
    app = create_app(store.folder, database_url="")
    app.state.knowledge.settings.min_score = 0
    with TestClient(app) as client:
        _, token_a = store.provision_user("mcp-alice", ["reader"])
        _, token_b = store.provision_user("mcp-bob", ["reader"])
        alice, bob = store.authenticate(token_a), store.authenticate(token_b)
        a = {"Authorization": f"Bearer {token_a}"}
        b = {"Authorization": f"Bearer {token_b}"}
        settings = Settings(mode="local", min_score=0)
        texts = {
            "visible": "VPNに接続できない場合は再起動してから再試行してください。",
            "secret": "VPN 管理者専用の秘密手順です。",
        }
        for doc_id, text in texts.items():
            store.register_document(
                {
                    "id": doc_id,
                    "name": doc_id + ".pdf",
                    "sha256": doc_id,
                    "size": 1,
                    "status": "queued",
                    "created_at": "2026-01-01",
                }
            )
            store.commit_chunks(
                doc_id, [{"page": 1, "ordinal": 0, "text": text}], [local_vector(text)], settings.profile
            )
        store.grant_document("visible", "reader", "read")
        draft = app.state.workflow.create_draft(owner_id=alice.id, title="VPN", body="接続できない")
        assert bob.id != alice.id

        # Fail closed: no token, fake token, cookie-only.
        for headers in ({}, {"Authorization": "Bearer not-a-real-token"}):
            response = rpc(client, "tools/list", headers=headers)
            assert response.status_code == 401 and "Bearer" in response.headers["www-authenticate"]
        client.cookies.set("knowbase_session", token_a)
        assert rpc(client, "tools/list").status_code == 401
        client.cookies.clear()

        initialized = rpc(client, "initialize", {"protocolVersion": "2025-03-26"}, a).json()
        assert initialized["result"]["serverInfo"]["name"] == "knowbase"
        assert rpc(client, "notifications/initialized", headers=a, request_id=None).status_code == 202
        listed = rpc(client, "tools/list", headers=a).json()["result"]["tools"]
        assert {tool["name"] for tool in listed} == {"search_knowledge", "get_workflow_status"}

        found = json.loads(call(client, "search_knowledge", {"query": "VPNに接続できない"}, a)["content"][0]["text"])
        assert [s["document_id"] for s in found["sources"]] == ["visible"]
        assert "秘密" not in json.dumps(found, ensure_ascii=False)
        widened = call(client, "search_knowledge", {"query": "x", "document_ids": ["secret"]}, a)
        assert widened["isError"]  # caller parameters cannot widen scope

        own = json.loads(call(client, "get_workflow_status", {"draft_id": draft.id}, a)["content"][0]["text"])
        assert own["status"] == "draft"
        other = call(client, "get_workflow_status", {"draft_id": draft.id}, b)
        assert other["isError"]  # per-request principal: bob cannot see alice's draft
        assert call(client, "submit_issue", {}, a)["isError"]  # no write tool exists
        assert call(client, "no_such_tool", {}, a)["isError"]

        assert rpc(client, "tools/list", headers=a | {"Origin": "https://evil.example"}).status_code == 403
        assert rpc(client, "tools/list", headers=a | {"Origin": "http://testserver"}).status_code == 200
        oversized = client.post(
            "/mcp",
            content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 70000}}),
            headers=a | ACCEPT | {"Content-Type": "application/json"},
        )
        assert oversized.status_code == 413
        assert client.get("/mcp", headers=a).status_code == 405  # no SSE stream
        batch = client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}], headers=a | ACCEPT)
        assert batch.status_code == 400
        broken = client.post("/mcp", content=b"{nope", headers=a | ACCEPT | {"Content-Type": "application/json"})
        assert broken.status_code == 400 and broken.json()["error"]["code"] == -32700


def test_remote_mcp_never_uses_local_principal(tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_AUTH_MODE", "local")
    with TestClient(create_app(tmp_path, database_url="")) as client:
        assert rpc(client, "tools/list").status_code == 401
        assert rpc(client, "tools/list", headers={"Authorization": "Bearer anything"}).status_code == 401


def test_mcp_rate_limiter_window():
    now = [0.0]
    limiter = RateLimiter(limit=2, window=60, clock=lambda: now[0])
    assert limiter.allow("u1") and limiter.allow("u1") and not limiter.allow("u1")
    assert limiter.allow("u2")  # keyed per principal
    now[0] = 61.0
    assert limiter.allow("u1")
