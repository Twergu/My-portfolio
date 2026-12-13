"""Wire the IT-support workflow to Knowbase stores and the real GitHub API.

Credentials come only from the server environment:
``KNOWBASE_GITHUB_REPO``, ``KNOWBASE_GITHUB_TOKEN`` (fine-grained, Issues
write on that one repository) and the optional
``KNOWBASE_WORKFLOW_WEBHOOK_URL``. Without a token drafts still work and a
confirmed submission fails closed with ``github_not_configured``; nothing is
posted anywhere.
"""

from __future__ import annotations

import os

import httpx

from .github_issues import GitHubError, GitHubIssuesClient, HttpResponse, TransportTimeout
from .workflow import SensitiveTextError
from .workflow_api import draft_view
from .workflow_service import WorkflowService
from .workflow_sql import PostgresDraftRepository, SqliteDraftRepository

DEFAULT_REPO = "Twergu/knowbase-it-support-demo"


def httpx_transport(method, url, headers, payload):
    """Real transport for GitHubIssuesClient. Timeouts stay distinguishable
    from HTTP errors because a timed-out write has an unknown outcome."""
    try:
        response = httpx.request(method, url, headers=headers, json=payload, timeout=15, follow_redirects=False)
    except httpx.TimeoutException:
        raise TransportTimeout() from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    return HttpResponse(response.status_code, data if isinstance(data, dict) else {}, dict(response.headers))


class UnconfiguredGitHub:
    """Fail-closed stand-in when no token is configured: never posts."""

    def __init__(self, repo):
        self.repo = repo

    def create_issue(self, **_fields):
        raise GitHubError("github_not_configured")

    def find_by_marker(self, _marker):
        raise GitHubError("github_not_configured")


def _webhook_sender(url):
    def send(draft):
        response = httpx.post(
            url,
            json={
                "event": "knowbase.it_support_issue_created",
                "draft_id": draft.id,
                "github_repo": draft.github_repo,
                "github_issue_number": draft.github_issue_number,
                "github_url": draft.github_url,
                "title": draft.title,
            },
            timeout=10,
        )
        response.raise_for_status()

    return send


def build_workflow_service(store, *, transport=None, webhook=None, environ=None):
    environ = os.environ if environ is None else environ
    repository = (
        PostgresDraftRepository(store.connect) if store.backend == "pgvector" else SqliteDraftRepository(store.connect)
    )
    repo = environ.get("KNOWBASE_GITHUB_REPO", DEFAULT_REPO)
    token = environ.get("KNOWBASE_GITHUB_TOKEN", "")
    github = (
        GitHubIssuesClient(repo=repo, token=token, transport=transport or httpx_transport)
        if token
        else UnconfiguredGitHub(repo)
    )
    if webhook is None and environ.get("KNOWBASE_WORKFLOW_WEBHOOK_URL"):
        webhook = _webhook_sender(environ["KNOWBASE_WORKFLOW_WEBHOOK_URL"])
    return WorkflowService(repository, github, webhook=webhook)


def agent_handoff_draft(service, *, owner_id, inquiry, reason, sources=()):
    """Create (never submit) an IT-support draft from an unresolved Agent run.

    Citations carry document name and page only, not document text, so an
    issue cannot leak content beyond what the owner could already see.
    Sensitive text blocks the draft instead of being silently rewritten.
    """
    citations = tuple(
        dict.fromkeys(
            f"{source['name']} p.{source['page']}"
            for source in sources
            if source.get("kind", "document") == "document" and source.get("name") and source.get("page")
        )
    )
    title = " ".join(inquiry.split())[:80] or "ITサポート問い合わせ"
    body = "\n".join(
        [
            "## 問い合わせ内容",
            inquiry.strip(),
            "",
            "## Agent の判定",
            f"社内ナレッジでは解決できなかったため、担当者確認が必要です（{reason}）。",
            "",
            "## 参照した資料",
            *(f"- {citation}" for citation in citations),
            *([] if citations else ["- 該当する資料は見つかりませんでした。"]),
        ]
    )
    try:
        draft = service.create_draft(
            owner_id=owner_id, title=title, body=body, labels=("it-support",), citations=citations
        )
    except (SensitiveTextError, ValueError):
        return None
    return draft_view(draft)
