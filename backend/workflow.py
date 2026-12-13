"""Issue-draft model, state machine, and sensitive-text guard.

The model may propose a draft. Only a person can confirm it, and only the
server-side service may turn a confirmed draft into an external write.
"""

from __future__ import annotations

import copy
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol


class WorkflowError(Exception):
    """Base error with a stable, user-safe code."""

    code = "workflow_error"


class InvalidTransition(WorkflowError):
    code = "invalid_transition"


class SensitiveTextError(WorkflowError):
    code = "sensitive_text"


class VersionConflict(InvalidTransition):
    code = "version_conflict"


class DraftStatus(str, Enum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Deliberately conservative: block obvious credentials instead of trying to
# silently rewrite a support request. The user can remove the secret and retry.
_SENSITIVE = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.I),
    re.compile(r"(?i)\b(password|passwd|api[_ -]?key|access[_ -]?token|secret)\s*[:=]\s*\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def ensure_no_sensitive_text(*parts: str) -> None:
    text = "\n".join(parts)
    if any(pattern.search(text) for pattern in _SENSITIVE):
        raise SensitiveTextError("Remove passwords, tokens, or private keys before submitting.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class IssueDraft:
    owner_id: str
    title: str
    body: str
    labels: tuple[str, ...] = ()
    citations: tuple[str, ...] = ()
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    status: DraftStatus = DraftStatus.DRAFT
    version: int = 1
    github_repo: str | None = None
    github_issue_number: int | None = None
    github_url: str | None = None
    webhook_status: str = "not_configured"
    error_code: str | None = None
    created_at: datetime = field(default_factory=_now)
    updated_at: datetime = field(default_factory=_now)

    def __post_init__(self) -> None:
        if not self.owner_id:
            raise ValueError("owner_id is required")
        self.title, self.body = self._checked(self.title, self.body)
        self.labels = tuple(self.labels)
        self.citations = tuple(self.citations)
        if len(self.labels) > 10 or any(not x or len(x) > 50 for x in self.labels):
            raise ValueError("invalid labels")

    @staticmethod
    def _checked(title: str, body: str) -> tuple[str, str]:
        title, body = title.strip(), body.strip()
        if not title or not body:
            raise ValueError("title and body are required")
        if len(title) > 200 or len(body) > 20000:
            raise ValueError("draft is too long")
        ensure_no_sensitive_text(title, body)
        return title, body

    @property
    def marker(self) -> str:
        return f"<!-- knowbase-draft:{self.id} -->"

    def _move(self, allowed: set[DraftStatus], target: DraftStatus) -> None:
        if self.status not in allowed:
            raise InvalidTransition(f"cannot move {self.status.value} -> {target.value}")
        self.status = target
        self.updated_at = _now()

    def edit(self, *, title: str, body: str) -> None:
        if self.status is not DraftStatus.DRAFT:
            raise InvalidTransition("only an unconfirmed draft can be edited")
        self.title, self.body = self._checked(title, body)
        self.version += 1
        self.updated_at = _now()

    def confirm(self, *, expected_version: int) -> None:
        if self.status in (DraftStatus.CONFIRMED, DraftStatus.SUBMITTING, DraftStatus.SUBMITTED):
            return  # duplicate click is harmless
        if expected_version != self.version:
            raise VersionConflict("draft changed; review the latest version")
        ensure_no_sensitive_text(self.title, self.body)
        self._move({DraftStatus.DRAFT, DraftStatus.FAILED}, DraftStatus.CONFIRMED)
        self.error_code = None

    def cancel(self) -> None:
        self._move({DraftStatus.DRAFT, DraftStatus.CONFIRMED, DraftStatus.FAILED}, DraftStatus.CANCELLED)

    def begin_submission(self) -> None:
        self._move({DraftStatus.CONFIRMED}, DraftStatus.SUBMITTING)

    def mark_submitted(self, *, repo: str, number: int, url: str) -> None:
        self._move({DraftStatus.SUBMITTING, DraftStatus.FAILED}, DraftStatus.SUBMITTED)
        self.github_repo, self.github_issue_number, self.github_url = repo, number, url
        self.error_code = None

    def mark_failed(self, code: str) -> None:
        self._move({DraftStatus.SUBMITTING}, DraftStatus.FAILED)
        self.error_code = code


class DraftRepository(Protocol):
    """Persistence boundary. Every method is owner-scoped.

    ``claim_submission`` is the one transition that must be atomic in SQL:
    a conditional UPDATE from confirmed to submitting. ``save_if`` is a
    compare-and-swap on status (and optionally version) for the rest, so a
    stale in-process copy cannot overwrite another request's transition.
    """

    def add(self, draft: IssueDraft) -> IssueDraft: ...
    def get_for_owner(self, draft_id: str, owner_id: str) -> IssueDraft: ...
    def save_if(self, draft: IssueDraft, *, statuses: set[DraftStatus], version: int | None = None) -> bool: ...
    def claim_submission(self, draft_id: str, owner_id: str) -> IssueDraft | None: ...


class InMemoryDraftRepository:
    """Test repository with the same semantics as SQL: copies in and out,
    one lock around compare-and-swap and claim."""

    def __init__(self) -> None:
        self._drafts: dict[str, IssueDraft] = {}
        self._lock = threading.Lock()

    def add(self, draft: IssueDraft) -> IssueDraft:
        with self._lock:
            if draft.id in self._drafts:
                raise WorkflowError("draft already exists")
            self._drafts[draft.id] = copy.deepcopy(draft)
        return copy.deepcopy(draft)

    def get_for_owner(self, draft_id: str, owner_id: str) -> IssueDraft:
        with self._lock:
            draft = self._drafts.get(draft_id)
            if draft is None or draft.owner_id != owner_id:
                raise KeyError(draft_id)  # do not reveal another user's draft
            return copy.deepcopy(draft)

    def save_if(self, draft: IssueDraft, *, statuses: set[DraftStatus], version: int | None = None) -> bool:
        with self._lock:
            current = self._drafts.get(draft.id)
            if (
                current is None
                or current.owner_id != draft.owner_id
                or current.status not in statuses
                or (version is not None and current.version != version)
            ):
                return False
            self._drafts[draft.id] = copy.deepcopy(draft)
            return True

    def claim_submission(self, draft_id: str, owner_id: str) -> IssueDraft | None:
        with self._lock:
            draft = self._drafts.get(draft_id)
            if draft is None or draft.owner_id != owner_id or draft.status is not DraftStatus.CONFIRMED:
                return None
            draft.begin_submission()
            return copy.deepcopy(draft)
