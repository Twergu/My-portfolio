"""Confirmation API handlers, framework-agnostic on purpose.

Behaviour lives here and is tested directly as well as through the router;
``workflow_fastapi.py`` is the thin adapter mounted in Knowbase. The owner always comes from the authenticated principal (Knowbase
middleware sets ``request.state.principal`` with an ``id``), never from JSON:
unknown fields, including ``owner_id``, are rejected.
"""

from __future__ import annotations

from .workflow import InvalidTransition, IssueDraft, SensitiveTextError
from .workflow_service import WorkflowService


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


def draft_view(draft: IssueDraft) -> dict:
    return {
        "id": draft.id,
        "status": draft.status.value,
        "title": draft.title,
        "body": draft.body,
        "labels": list(draft.labels),
        "citations": list(draft.citations),
        "version": draft.version,
        "github_repo": draft.github_repo,
        "github_issue_number": draft.github_issue_number,
        "github_url": draft.github_url,
        "webhook_status": draft.webhook_status,
        "error_code": draft.error_code,
        "created_at": draft.created_at.isoformat(),
        "updated_at": draft.updated_at.isoformat(),
    }  # no owner_id, no credentials


class WorkflowApi:
    def __init__(self, service: WorkflowService):
        self.service = service

    @staticmethod
    def _owner(principal) -> str:
        owner = getattr(principal, "id", None)
        if not owner:
            raise ApiError(401, "authentication_required")
        return str(owner)

    @staticmethod
    def _payload(payload, allowed: set[str], required: set[str]) -> dict:
        if not isinstance(payload, dict) or set(payload) - allowed or not required <= set(payload):
            raise ApiError(422, "invalid_payload")
        return payload

    def _call(self, fn, **kwargs) -> dict:
        try:
            return draft_view(fn(**kwargs))
        except KeyError:
            raise ApiError(404, "draft_not_found") from None
        except SensitiveTextError as exc:
            raise ApiError(422, exc.code) from None
        except InvalidTransition as exc:
            raise ApiError(409, exc.code) from None
        except (ValueError, TypeError, AttributeError):
            raise ApiError(422, "invalid_payload") from None

    def create_draft(self, principal, payload) -> dict:
        data = self._payload(payload, {"title", "body", "labels", "citations"}, {"title", "body"})
        for name in ("labels", "citations"):
            if name in data and (not isinstance(data[name], list) or not all(isinstance(x, str) for x in data[name])):
                raise ApiError(422, "invalid_payload")
        return self._call(
            self.service.create_draft,
            owner_id=self._owner(principal),
            title=data["title"],
            body=data["body"],
            labels=tuple(data.get("labels", ())),
            citations=tuple(data.get("citations", ())),
        )

    def get_draft(self, principal, draft_id: str) -> dict:
        return self._call(self.service.get_draft, draft_id=draft_id, owner_id=self._owner(principal))

    def edit_draft(self, principal, draft_id: str, payload) -> dict:
        data = self._payload(payload, {"title", "body", "expected_version"}, {"title", "body", "expected_version"})
        return self._call(self.service.edit_draft, draft_id=draft_id, owner_id=self._owner(principal), **data)

    def confirm(self, principal, draft_id: str, payload) -> dict:
        """Human confirmation and submission in one authenticated step."""
        data = self._payload(payload, {"expected_version"}, {"expected_version"})
        if not isinstance(data["expected_version"], int):
            raise ApiError(422, "invalid_payload")
        return self._call(self.service.confirm_and_submit, draft_id=draft_id, owner_id=self._owner(principal), **data)

    def cancel(self, principal, draft_id: str) -> dict:
        return self._call(self.service.cancel, draft_id=draft_id, owner_id=self._owner(principal))

    def status(self, principal, draft_id: str) -> dict:
        view = self.get_draft(principal, draft_id)
        return {
            name: view[name]
            for name in ("id", "status", "version", "github_issue_number", "github_url", "webhook_status", "error_code")
        }
