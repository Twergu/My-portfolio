import unittest

from backend.github_issues import GitHubIssuesClient, HttpResponse, TransportTimeout
from backend.workflow import DraftStatus, InMemoryDraftRepository, InvalidTransition, SensitiveTextError
from backend.workflow_service import WorkflowService


class FakeTransport:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url, payload))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def service(responses):
    transport = FakeTransport(responses)
    client = GitHubIssuesClient(
        repo="Twergu/knowbase-it-support-demo", token="test-credential", transport=transport, sleep=lambda _: None
    )
    svc = WorkflowService(InMemoryDraftRepository(), client)
    draft = svc.create_draft(
        owner_id="u1", title="VPNに接続できない", body="Windows 11。再起動済み。", labels=("it-support",)
    )
    return svc, draft, transport


OK = HttpResponse(201, {"number": 7, "html_url": "https://github.com/x/y/issues/7"})


class WorkflowTests(unittest.TestCase):
    def test_unconfirmed_cannot_submit(self):
        svc, d, t = service([])
        with self.assertRaises(InvalidTransition):
            svc.submit(draft_id=d.id, owner_id="u1")
        assert t.calls == []

    def test_duplicate_confirm_creates_one_issue(self):
        svc, d, t = service([OK])
        first = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        second = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert first.github_issue_number == second.github_issue_number == 7
        assert len(t.calls) == 1 and d.marker in t.calls[0][2]["body"]

    def test_failure_keeps_draft_and_auth_is_not_retried(self):
        svc, d, t = service([HttpResponse(403, {})])
        result = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert result.status is DraftStatus.FAILED and result.body
        assert result.error_code == "github_auth_or_permission" and len(t.calls) == 1

    def test_401_is_not_retried(self):
        svc, d, t = service([HttpResponse(401, {})])
        svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert len(t.calls) == 1

    def test_429_bounded_retry_then_success(self):
        svc, d, t = service([HttpResponse(429, {}), HttpResponse(429, {}), OK])
        assert svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1).status is DraftStatus.SUBMITTED
        assert len(t.calls) == 3

    def test_5xx_is_unknown_not_blind_retried(self):
        svc, d, t = service([HttpResponse(503, {})])
        result = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert result.error_code == "timeout_unknown" and len(t.calls) == 1

    def test_timeout_then_reconcile_finds_existing_issue(self):
        found = HttpResponse(200, {"items": [{"number": 9, "html_url": "https://github.com/x/y/issues/9"}]})
        svc, d, t = service([TransportTimeout(), found])
        assert svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1).error_code == "timeout_unknown"
        result = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert result.status is DraftStatus.SUBMITTED and result.github_issue_number == 9
        assert [c[0] for c in t.calls] == ["POST", "GET"]

    def test_cancelled_cannot_submit(self):
        svc, d, t = service([])
        svc.cancel(draft_id=d.id, owner_id="u1")  # repo returns copies now
        with self.assertRaises(InvalidTransition):
            svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert t.calls == []

    def test_sensitive_text_blocked(self):
        for body in [
            "token=ghp_123456789012345678901234",
            "password: hunter2",
            "Authorization Bearer abcdefghijklmnopqrstuvwxyz",
        ]:
            svc, _, _ = service([])
            with self.assertRaises(SensitiveTextError):
                svc.create_draft(owner_id="u1", title="x", body=body)

    def test_other_user_cannot_access_draft(self):
        svc, d, _ = service([])
        with self.assertRaises(KeyError):
            svc.submit(draft_id=d.id, owner_id="someone-else")


if __name__ == "__main__":
    unittest.main()
