"""Workflow wiring: real stores (SQLite and, in CI, PostgreSQL + pgvector),
the FastAPI router behind Knowbase auth, Agent handoff, MCP and webhook.
GitHub itself is a fake transport here; no test posts to the real API.
"""

import json

from fastapi.testclient import TestClient

from backend.github_issues import HttpResponse
from backend.main import create_app
from backend.mcp_server import TOOLS, McpServer
from backend.workflow import DraftStatus
from backend.workflow_runtime import agent_handoff_draft, build_workflow_service

OK = HttpResponse(201, {"number": 7, "html_url": "https://github.com/x/y/issues/7"})
ENV = {"KNOWBASE_GITHUB_REPO": "Twergu/knowbase-it-support-demo", "KNOWBASE_GITHUB_TOKEN": "test-only"}


class FakeTransport:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url, payload))
        return self.responses.pop(0)


def test_workflow_on_real_store(store):
    """Runs on SQLite locally and real PostgreSQL in CI via the store fixture."""
    transport = FakeTransport([OK])
    sent = []
    service = build_workflow_service(store, transport=transport, webhook=sent.append, environ=ENV)
    draft = service.create_draft(owner_id="u1", title="VPNに接続できない", body="Windows 11。再起動済み。")
    done = service.confirm_and_submit(draft_id=draft.id, owner_id="u1", expected_version=1)
    assert done.status is DraftStatus.SUBMITTED and done.github_issue_number == 7
    assert done.webhook_status == "sent" and len(sent) == 1 and len(transport.calls) == 1
    again = build_workflow_service(store, transport=transport, environ=ENV)
    assert again.get_draft(draft_id=draft.id, owner_id="u1").status is DraftStatus.SUBMITTED
    assert again.confirm_and_submit(draft_id=draft.id, owner_id="u1", expected_version=1).github_issue_number == 7
    assert len(transport.calls) == 1  # duplicate confirm never posts twice


def test_webhook_failure_keeps_issue(store):
    def broken(_draft):
        raise RuntimeError("webhook down")

    service = build_workflow_service(store, transport=FakeTransport([OK]), webhook=broken, environ=ENV)
    draft = service.create_draft(owner_id="u1", title="VPN", body="接続できない")
    done = service.confirm_and_submit(draft_id=draft.id, owner_id="u1", expected_version=1)
    assert done.status is DraftStatus.SUBMITTED and done.webhook_status == "failed" and done.github_url


def test_unconfigured_github_fails_closed(store):
    service = build_workflow_service(store, environ={})
    draft = service.create_draft(owner_id="u1", title="VPN", body="接続できない")
    done = service.confirm_and_submit(draft_id=draft.id, owner_id="u1", expected_version=1)
    assert done.status is DraftStatus.FAILED and done.error_code == "github_not_configured" and done.body


def test_fastapi_router_auth_owner_and_payload(store, monkeypatch):
    monkeypatch.setenv("RAG_AUTH_MODE", "required")
    monkeypatch.setenv("KNOWBASE_GITHUB_TOKEN", "test-only")
    monkeypatch.setattr("backend.main.create_store", lambda *a, **kw: store)
    transport = FakeTransport([OK])
    app = create_app(store.folder, database_url="", workflow_transport=transport)
    with TestClient(app) as client:
        _, token_a = store.provision_user("alice", ["reader"])
        _, token_b = store.provision_user("bob", ["reader"])
        a = {"Authorization": f"Bearer {token_a}"}
        b = {"Authorization": f"Bearer {token_b}"}
        assert client.post("/api/workflow/drafts", json={"title": "x", "body": "y"}).status_code == 401
        bad = client.post("/api/workflow/drafts", json={"title": "x", "body": "y", "owner_id": "bob"}, headers=a)
        assert bad.status_code == 422  # owner only from the authenticated principal
        created = client.post("/api/workflow/drafts", json={"title": "VPN", "body": "接続できない"}, headers=a)
        assert created.status_code == 201
        draft = created.json()
        assert "owner_id" not in draft and transport.calls == []
        assert client.get(f"/api/workflow/drafts/{draft['id']}", headers=b).status_code == 404
        assert client.get("/api/metrics", headers=a).status_code == 403
        edited = client.put(
            f"/api/workflow/drafts/{draft['id']}",
            json={"title": "VPN障害", "body": "再起動済み", "expected_version": 1},
            headers=a,
        ).json()
        assert edited["version"] == 2
        stale = client.post(f"/api/workflow/drafts/{draft['id']}/confirm", json={"expected_version": 1}, headers=a)
        assert stale.status_code == 409 and transport.calls == []
        done = client.post(f"/api/workflow/drafts/{draft['id']}/confirm", json={"expected_version": 2}, headers=a)
        assert done.json()["status"] == "submitted" and done.json()["github_issue_number"] == 7
        status = client.get(f"/api/workflow/drafts/{draft['id']}/status", headers=a).json()
        assert status["status"] == "submitted" and len(transport.calls) == 1


def test_agent_unavailable_hands_off_draft_only(tmp_path, monkeypatch):
    monkeypatch.delenv("KNOWBASE_GITHUB_TOKEN", raising=False)
    transport = FakeTransport([])
    app = create_app(tmp_path, database_url="", workflow_transport=transport)
    with TestClient(app) as client:
        result = client.post("/api/agent", json={"question": "VPNに接続できません。Windows 11です。"}).json()
        assert result["status"] == "unavailable"
        draft = result["workflow_draft"]
        assert draft["status"] == "draft" and "VPN" in draft["body"] and transport.calls == []
        fetched = client.get(f"/api/workflow/drafts/{draft['id']}").json()
        assert fetched["id"] == draft["id"]


def test_handoff_blocks_sensitive_and_keeps_citations(store):
    service = build_workflow_service(store, environ={})
    assert agent_handoff_draft(service, owner_id="u1", inquiry="password: hunter2", reason="no_evidence") is None
    draft = agent_handoff_draft(
        service,
        owner_id="u1",
        inquiry="VPN障害",
        reason="no_evidence",
        sources=[{"kind": "document", "name": "manual.pdf", "page": 3, "text": "secret body"}],
    )
    assert draft["citations"] == ["manual.pdf p.3"] and "secret body" not in draft["body"]


def test_mcp_is_read_only(store):
    assert {tool["name"] for tool in TOOLS} == {"search_knowledge", "get_workflow_status"}
    service = build_workflow_service(store, environ={})
    draft = service.create_draft(owner_id="u1", title="VPN", body="接続できない")
    from types import SimpleNamespace

    from backend.workflow_api import WorkflowApi

    api = WorkflowApi(service)
    server = McpServer(lambda query: {"sources": []}, lambda draft_id: api.status(SimpleNamespace(id="u1"), draft_id))
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert len(listed["result"]["tools"]) == 2
    called = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_workflow_status", "arguments": {"draft_id": draft.id}},
        }
    )
    assert json.loads(called["result"]["content"][0]["text"])["status"] == "draft"
    widened = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_knowledge", "arguments": {"query": "x", "document_ids": ["secret"]}},
        }
    )
    assert widened["result"]["isError"]
    write = server.handle(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "submit_issue", "arguments": {}}}
    )
    assert write["result"]["isError"]


def test_mcp_search_uses_real_store_and_acl(store):
    """Seeded documents in the real store; secret doc must never surface."""
    from types import SimpleNamespace

    from backend.config import Settings
    from backend.mcp_server import build_server
    from backend.rag import local_vector

    settings = Settings(mode="local", min_score=0)
    _, token = store.provision_user("mcp-reader", ["reader"])
    principal = store.authenticate(token)
    texts = {
        "visible": "VPNに接続できない場合は再起動してから再試行してください。",
        "secret": "VPN 管理者専用の秘密手順です。",
    }
    for doc_id, text in texts.items():
        store.register_document(
            {"id": doc_id, "name": doc_id + ".pdf", "sha256": doc_id, "size": 1,
             "status": "queued", "created_at": "2026-01-01"}
        )
        store.commit_chunks(doc_id, [{"page": 1, "ordinal": 0, "text": text}],
                            [local_vector(text)], settings.profile)
    store.grant_document("visible", "reader", "read")
    service = build_workflow_service(store, environ={})
    draft = service.create_draft(owner_id=principal.id, title="VPN", body="接続できない")
    knowledge = SimpleNamespace(store=store, provider=None, snapshot=lambda: (settings, ""))
    server = build_server(knowledge=knowledge, principal=principal)

    def call(name, arguments):
        r = server.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}})
        return json.loads(r["result"]["content"][0]["text"])

    found = call("search_knowledge", {"query": "VPNに接続できない"})
    assert [s["document_id"] for s in found["sources"]] == ["visible"]
    assert "秘密" not in json.dumps(found, ensure_ascii=False)
    assert call("get_workflow_status", {"draft_id": draft.id})["status"] == "draft"
