"""Server-side boundary: confirmation first, external write second.

Submission ownership is decided by the repository's atomic claim, not by
checking a status in Python: two requests can both read "confirmed", but
only one conditional UPDATE to "submitting" can succeed.
"""

from __future__ import annotations

from .github_issues import GitHubError, GitHubIssuesClient
from .workflow import DraftRepository, DraftStatus, InvalidTransition, IssueDraft, VersionConflict


class WorkflowService:
    def __init__(self, repository: DraftRepository, github: GitHubIssuesClient, webhook=None):
        self.repository, self.github, self.webhook = repository, github, webhook

    def create_draft(self, **fields) -> IssueDraft:
        return self.repository.add(IssueDraft(**fields))

    def get_draft(self, *, draft_id: str, owner_id: str) -> IssueDraft:
        return self.repository.get_for_owner(draft_id, owner_id)

    def edit_draft(self, *, draft_id: str, owner_id: str, title: str, body: str, expected_version: int) -> IssueDraft:
        draft = self.get_draft(draft_id=draft_id, owner_id=owner_id)
        if draft.version != expected_version:
            raise VersionConflict("draft changed; review the latest version")
        draft.edit(title=title, body=body)
        if not self.repository.save_if(draft, statuses={DraftStatus.DRAFT}, version=expected_version):
            raise VersionConflict("draft changed; review the latest version")
        return draft

    def cancel(self, *, draft_id: str, owner_id: str) -> IssueDraft:
        draft = self.get_draft(draft_id=draft_id, owner_id=owner_id)
        if draft.status is DraftStatus.CANCELLED:
            return draft
        before = draft.status
        draft.cancel()  # raises for submitting/submitted
        if not self.repository.save_if(draft, statuses={before}):
            return self.get_draft(draft_id=draft_id, owner_id=owner_id)
        return draft

    def confirm_and_submit(self, *, draft_id: str, owner_id: str, expected_version: int) -> IssueDraft:
        draft = self.get_draft(draft_id=draft_id, owner_id=owner_id)
        if draft.status in (DraftStatus.SUBMITTED, DraftStatus.SUBMITTING):
            return draft  # duplicate click, or another request owns it
        if draft.status is DraftStatus.FAILED and draft.error_code == "timeout_unknown":
            draft = self.reconcile(draft)
            if draft.status is DraftStatus.SUBMITTED:
                return draft
            # Search found nothing. GitHub search can lag, so reaching here
            # requires this fresh human confirmation, never an auto-retry.
        if draft.status is not DraftStatus.CONFIRMED:
            before, version = draft.status, draft.version
            draft.confirm(expected_version=expected_version)
            if not self.repository.save_if(draft, statuses={before}, version=version):
                draft = self.get_draft(draft_id=draft_id, owner_id=owner_id)
                if draft.status is not DraftStatus.CONFIRMED:
                    return draft  # someone else moved it; report the truth
        return self._claim_and_submit(draft_id, owner_id)

    def submit(self, *, draft_id: str, owner_id: str) -> IssueDraft:
        draft = self.get_draft(draft_id=draft_id, owner_id=owner_id)
        if draft.status in (DraftStatus.SUBMITTED, DraftStatus.SUBMITTING):
            return draft
        if draft.status is not DraftStatus.CONFIRMED:
            raise InvalidTransition("human confirmation is required before submission")
        return self._claim_and_submit(draft_id, owner_id)

    def _claim_and_submit(self, draft_id: str, owner_id: str) -> IssueDraft:
        draft = self.repository.claim_submission(draft_id, owner_id)
        if draft is None:  # lost the race; never post a second issue
            return self.get_draft(draft_id=draft_id, owner_id=owner_id)
        try:
            issue = self.github.create_issue(
                title=draft.title,
                body=f"{draft.body}\n\n{draft.marker}",
                labels=draft.labels,
            )
        except GitHubError as exc:
            draft.mark_failed(exc.code)
            self.repository.save_if(draft, statuses={DraftStatus.SUBMITTING})
            return draft
        draft.mark_submitted(repo=self.github.repo, number=int(issue["number"]), url=str(issue["html_url"]))
        self.repository.save_if(draft, statuses={DraftStatus.SUBMITTING})
        return self._notify(draft)

    def _notify(self, draft: IssueDraft) -> IssueDraft:
        """Optional webhook, tracked separately: a notification failure
        never rolls back or hides a created issue."""
        if self.webhook is None or draft.status is not DraftStatus.SUBMITTED:
            return draft
        try:
            self.webhook(draft)
            draft.webhook_status = "sent"
        except Exception:
            draft.webhook_status = "failed"
        self.repository.save_if(draft, statuses={DraftStatus.SUBMITTED})
        return draft

    def reconcile_draft(self, *, draft_id: str, owner_id: str) -> IssueDraft:
        """Recover a submitting/unknown draft by marker search; never re-post."""
        return self.reconcile(self.get_draft(draft_id=draft_id, owner_id=owner_id))

    def reconcile(self, draft: IssueDraft) -> IssueDraft:
        if draft.status not in (DraftStatus.SUBMITTING, DraftStatus.FAILED):
            return draft
        issue = self.github.find_by_marker(draft.marker)
        if issue:
            before = draft.status
            draft.mark_submitted(repo=self.github.repo, number=int(issue["number"]), url=str(issue["html_url"]))
            self.repository.save_if(draft, statuses={before})
        return draft
