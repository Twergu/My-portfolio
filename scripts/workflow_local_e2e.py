"""Local HTTP end-to-end check for the IT-support workflow.

Real Knowbase server (uvicorn), real SQLite store, real local webhook
receiver. GitHub is a deterministic local stub transport and the Agent runs
without an LLM key (``unavailable`` handoff path); the real GitHub write is
verified separately by ``scripts.workflow_live_smoke``. This script never
contacts GitHub or a model API.

Run: python -m scripts.workflow_local_e2e
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)
os.environ.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost", RAG_MODE="local", RAG_API_KEY="",
                  RAG_AUTH_MODE="local", RAG_DEMO_MODE="0",
                  KNOWBASE_GITHUB_REPO="Twergu/knowbase-it-support-demo",
                  KNOWBASE_GITHUB_TOKEN="local-stub-only")

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from backend.github_issues import HttpResponse  # noqa: E402
from backend.main import create_app  # noqa: E402

received, github_calls = [], []


class Webhook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        received.append(body)
        # First delivery succeeds; later ones fail, to prove isolation.
        self.send_response(200 if len(received) == 1 else 500)
        self.end_headers()

    def log_message(self, *args):
        pass


def stub_transport(method, url, headers, payload):
    github_calls.append({"method": method, "url": url, "title": (payload or {}).get("title")})
    n = len(github_calls)
    return HttpResponse(201, {"number": n, "html_url": f"http://127.0.0.1/stub/issues/{n}"})


def main():
    hook = ThreadingHTTPServer(("127.0.0.1", 0), Webhook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    os.environ["KNOWBASE_WORKFLOW_WEBHOOK_URL"] = f"http://127.0.0.1:{hook.server_port}/hook"
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Path(tmp), database_url="", workflow_transport=stub_transport)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            thread.join(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        c = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False)
        try:
            home = c.get("/")
            assert home.status_code == 200 and "workflow.js" in home.text, home.status_code
            assert c.get("/workflow.js").status_code == 200
            result = c.post("/api/agent", json={"question": "VPNに接続できません。Windows 11、再起動済みです。"}).json()
            draft = result["workflow_draft"]
            assert result["status"] == "unavailable" and draft["status"] == "draft" and not github_calls
            done = c.post(f"/api/workflow/drafts/{draft['id']}/confirm",
                          json={"expected_version": draft["version"]}).json()
            assert done["status"] == "submitted" and done["webhook_status"] == "sent", done
            assert len(github_calls) == 1 and received[0]["event"] == "knowbase.it_support_issue_created"
            again = c.post(f"/api/workflow/drafts/{draft['id']}/confirm",
                           json={"expected_version": draft["version"]}).json()
            assert again["github_issue_number"] == done["github_issue_number"] and len(github_calls) == 1
            second = c.post("/api/workflow/drafts", json={"title": "PCが起動しない", "body": "電源ランプ消灯"}).json()
            failed_hook = c.post(f"/api/workflow/drafts/{second['id']}/confirm",
                                 json={"expected_version": second["version"]}).json()
            assert failed_hook["status"] == "submitted" and failed_hook["webhook_status"] == "failed", failed_hook
            print(json.dumps({
                "server": "uvicorn+SQLite", "agent": "unavailable handoff (no LLM key)",
                "github": "deterministic local stub", "stub_calls": len(github_calls),
                "webhook_received": len(received), "duplicate_confirm_posts": 0,
                "webhook_failure_keeps_issue": True, "status": "passed",
            }, ensure_ascii=False, indent=2))
        finally:
            c.close()
            server.should_exit = True
            thread.join(5)
            hook.shutdown()


if __name__ == "__main__":
    main()
