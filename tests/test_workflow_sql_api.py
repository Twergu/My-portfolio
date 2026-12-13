import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from backend.github_issues import GitHubIssuesClient, HttpResponse
from backend.workflow import DraftStatus, VersionConflict
from backend.workflow_api import ApiError, WorkflowApi
from backend.workflow_service import WorkflowService
from backend.workflow_sql import SqliteDraftRepository

OK = HttpResponse(201, {"number": 7, "html_url": "https://github.com/x/y/issues/7"})
U1, U2 = SimpleNamespace(id="u1"), SimpleNamespace(id="u2")


class FakeTransport:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []
        self.lock = threading.Lock()

    def __call__(self, method, url, headers, payload):
        with self.lock:
            self.calls.append((method, url, payload))
            return self.responses.pop(0)


class SqlApiTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "knowledge.db"

    def tearDown(self):
        self.dir.cleanup()

    def service(self, responses=(), repo=None):
        transport = FakeTransport(responses)
        client = GitHubIssuesClient(
            repo="Twergu/knowbase-it-support-demo", token="test-credential", transport=transport, sleep=lambda _: None
        )
        svc = WorkflowService(repo or SqliteDraftRepository.from_path(self.path), client)
        return svc, transport

    def draft(self, svc):
        return svc.create_draft(
            owner_id="u1",
            title="VPNに接続できない",
            body="Windows 11。再起動済み。",
            labels=("it-support",),
            citations=("manual p.3",),
        )

    def test_persistence_across_instances(self):
        svc, _ = self.service()
        d = self.draft(svc)
        again = SqliteDraftRepository.from_path(self.path).get_for_owner(d.id, "u1")
        assert again.title == d.title and again.labels == ("it-support",)
        assert again.citations == ("manual p.3",) and again.version == 1

    def test_atomic_claim_two_contenders_one_wins(self):
        svc, _ = self.service()
        d = self.draft(svc)
        confirmed = svc.get_draft(draft_id=d.id, owner_id="u1")
        confirmed.confirm(expected_version=1)
        assert svc.repository.save_if(confirmed, statuses={DraftStatus.DRAFT}, version=1)
        repos = [SqliteDraftRepository.from_path(self.path) for _ in range(2)]
        results = []
        threads = [threading.Thread(target=lambda r=r: results.append(r.claim_submission(d.id, "u1"))) for r in repos]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sum(r is not None for r in results) == 1
        assert repos[0].get_for_owner(d.id, "u1").status is DraftStatus.SUBMITTING

    def test_owner_isolation_everywhere(self):
        svc, t = self.service([OK])
        d = self.draft(svc)
        for fn in (
            lambda: svc.get_draft(draft_id=d.id, owner_id="u2"),
            lambda: svc.cancel(draft_id=d.id, owner_id="u2"),
            lambda: svc.confirm_and_submit(draft_id=d.id, owner_id="u2", expected_version=1),
        ):
            with self.assertRaises(KeyError):
                fn()
        assert svc.repository.claim_submission(d.id, "u2") is None and t.calls == []

    def test_version_conflict_on_edit_and_confirm(self):
        svc, _ = self.service()
        d = self.draft(svc)
        svc.edit_draft(draft_id=d.id, owner_id="u1", title="VPN", body="更新", expected_version=1)
        with self.assertRaises(VersionConflict):
            svc.edit_draft(draft_id=d.id, owner_id="u1", title="x", body="y", expected_version=1)
        with self.assertRaises(VersionConflict):
            svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)

    def test_duplicate_confirm_one_issue_sql(self):
        svc, t = self.service([OK])
        d = self.draft(svc)
        first = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        second = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert first.github_issue_number == second.github_issue_number == 7
        assert len(t.calls) == 1
        stored = SqliteDraftRepository.from_path(self.path).get_for_owner(d.id, "u1")
        assert stored.status is DraftStatus.SUBMITTED and stored.github_url

    def test_failed_draft_retained_and_cancel(self):
        svc, _ = self.service([HttpResponse(403, {})])
        d = self.draft(svc)
        failed = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert failed.status is DraftStatus.FAILED and failed.body
        assert svc.cancel(draft_id=d.id, owner_id="u1").status is DraftStatus.CANCELLED

    def test_submitting_duplicate_confirm_does_not_post(self):
        svc, t = self.service([])
        d = self.draft(svc)
        confirmed = svc.get_draft(draft_id=d.id, owner_id="u1")
        confirmed.confirm(expected_version=1)
        svc.repository.save_if(confirmed, statuses={DraftStatus.DRAFT}, version=1)
        assert svc.repository.claim_submission(d.id, "u1") is not None
        result = svc.confirm_and_submit(draft_id=d.id, owner_id="u1", expected_version=1)
        assert result.status is DraftStatus.SUBMITTING and t.calls == []

    def test_api_auth_owner_and_payload(self):
        svc, _ = self.service([OK])
        api = WorkflowApi(svc)
        with self.assertRaises(ApiError) as caught:
            api.create_draft(None, {"title": "x", "body": "y"})
        assert caught.exception.status == 401
        with self.assertRaises(ApiError) as caught:  # owner never from JSON
            api.create_draft(U1, {"title": "x", "body": "y", "owner_id": "u2"})
        assert caught.exception.status == 422
        view = api.create_draft(U1, {"title": "VPN", "body": "接続できない"})
        assert "owner_id" not in view
        with self.assertRaises(ApiError) as caught:
            api.get_draft(U2, view["id"])
        assert caught.exception.status == 404
        done = api.confirm(U1, view["id"], {"expected_version": 1})
        assert done["status"] == "submitted" and done["github_issue_number"] == 7
        assert api.status(U1, view["id"])["status"] == "submitted"

    def test_api_conflict_and_sensitive(self):
        svc, _ = self.service()
        api = WorkflowApi(svc)
        view = api.create_draft(U1, {"title": "VPN", "body": "接続できない"})
        api.cancel(U1, view["id"])
        with self.assertRaises(ApiError) as caught:
            api.confirm(U1, view["id"], {"expected_version": 1})
        assert caught.exception.status == 409
        with self.assertRaises(ApiError) as caught:
            api.create_draft(U1, {"title": "x", "body": "password: hunter2"})
        assert caught.exception.status == 422


if __name__ == "__main__":
    unittest.main()
