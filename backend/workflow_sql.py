"""SQL draft repositories for Knowbase's two stores.

Knowbase's SQLite ``Store`` and PostgreSQL ``PostgresStore`` both expose a
``connect()`` context manager that commits on success, and both return
dict-like rows (``sqlite3.Row`` / psycopg ``dict_row``). So a repository here
takes that bound ``connect`` callable; the only dialect difference left is
the placeholder (``?`` vs ``%s``). Labels/citations are JSON text and
timestamps ISO text, matching how the existing stores keep settings and
``created_at``.

"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .workflow import DraftStatus, IssueDraft, WorkflowError

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS workflow_drafts (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN
            ('draft','confirmed','submitting','submitted','failed','cancelled')),
        title TEXT NOT NULL, body TEXT NOT NULL,
        labels TEXT NOT NULL DEFAULT '[]', citations TEXT NOT NULL DEFAULT '[]',
        version INTEGER NOT NULL DEFAULT 1,
        github_repo TEXT, github_issue_number INTEGER, github_url TEXT,
        webhook_status TEXT NOT NULL DEFAULT 'not_configured',
        error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS workflow_drafts_owner ON workflow_drafts(owner_id, updated_at)",
    # One GitHub issue can never be claimed by two drafts.
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_drafts_issue
       ON workflow_drafts(github_repo, github_issue_number)
       WHERE github_issue_number IS NOT NULL""",
)

_COLUMNS = (
    "id",
    "owner_id",
    "status",
    "title",
    "body",
    "labels",
    "citations",
    "version",
    "github_repo",
    "github_issue_number",
    "github_url",
    "webhook_status",
    "error_code",
    "created_at",
    "updated_at",
)


def _values(draft: IssueDraft) -> tuple:
    return (
        draft.id,
        draft.owner_id,
        draft.status.value,
        draft.title,
        draft.body,
        json.dumps(list(draft.labels)),
        json.dumps(list(draft.citations)),
        draft.version,
        draft.github_repo,
        draft.github_issue_number,
        draft.github_url,
        draft.webhook_status,
        draft.error_code,
        draft.created_at.isoformat(),
        draft.updated_at.isoformat(),
    )


def _draft(row) -> IssueDraft:
    return IssueDraft(
        id=row["id"],
        owner_id=row["owner_id"],
        status=DraftStatus(row["status"]),
        title=row["title"],
        body=row["body"],
        labels=tuple(json.loads(row["labels"])),
        citations=tuple(json.loads(row["citations"])),
        version=row["version"],
        github_repo=row["github_repo"],
        github_issue_number=row["github_issue_number"],
        github_url=row["github_url"],
        webhook_status=row["webhook_status"],
        error_code=row["error_code"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


class _SqlDraftRepository:
    placeholder = "?"

    def __init__(self, connect):
        """``connect`` is a store's bound connect() context-manager factory."""
        self._connect = connect
        with self._connect() as db:
            for statement in SCHEMA:
                db.execute(statement)

    def _sql(self, text: str) -> str:
        return text.replace("?", self.placeholder)

    def add(self, draft: IssueDraft) -> IssueDraft:
        marks = ",".join("?" * len(_COLUMNS))
        try:
            with self._connect() as db:
                db.execute(
                    self._sql(f"INSERT INTO workflow_drafts ({','.join(_COLUMNS)}) VALUES ({marks})"), _values(draft)
                )
        except Exception as exc:  # sqlite3/psycopg integrity errors differ
            if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
                raise WorkflowError("draft already exists") from None
            raise
        return draft

    def get_for_owner(self, draft_id: str, owner_id: str) -> IssueDraft:
        with self._connect() as db:
            row = db.execute(
                self._sql("SELECT * FROM workflow_drafts WHERE id=? AND owner_id=?"), (draft_id, owner_id)
            ).fetchone()
        if row is None:
            raise KeyError(draft_id)  # do not reveal another user's draft
        return _draft(row)

    def save_if(self, draft: IssueDraft, *, statuses: set[DraftStatus], version: int | None = None) -> bool:
        mutable = _COLUMNS[2:]  # never rewrite id/owner
        assignments = ",".join(f"{name}=?" for name in mutable)
        status_marks = ",".join("?" * len(statuses))
        text = f"UPDATE workflow_drafts SET {assignments} WHERE id=? AND owner_id=? AND status IN ({status_marks})"
        params = [*_values(draft)[2:], draft.id, draft.owner_id, *sorted(s.value for s in statuses)]
        if version is not None:
            text += " AND version=?"
            params.append(version)
        with self._connect() as db:
            return db.execute(self._sql(text), params).rowcount == 1

    def claim_submission(self, draft_id: str, owner_id: str) -> IssueDraft | None:
        """The atomic step: one conditional UPDATE, then read in the same
        transaction. Zero rows means another request already owns it."""
        with self._connect() as db:
            claimed = db.execute(
                self._sql(
                    "UPDATE workflow_drafts SET status='submitting', updated_at=? "
                    "WHERE id=? AND owner_id=? AND status='confirmed'"
                ),
                (datetime.now(timezone.utc).isoformat(), draft_id, owner_id),
            ).rowcount
            if claimed != 1:
                return None
            row = db.execute(
                self._sql("SELECT * FROM workflow_drafts WHERE id=? AND owner_id=?"), (draft_id, owner_id)
            ).fetchone()
        return _draft(row)


class SqliteDraftRepository(_SqlDraftRepository):
    placeholder = "?"

    @classmethod
    def from_path(cls, path):
        """Standalone use/tests. In Knowbase pass ``Store.connect`` instead,
        so drafts live in the same knowledge.db and WAL settings apply."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        @contextmanager
        def connect():
            db = sqlite3.connect(path, timeout=20)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

        return cls(connect)


class PostgresDraftRepository(_SqlDraftRepository):
    """Pass ``PostgresStore.connect``; its pool sets search_path and dict_row,
    and the pool context commits/rolls back."""

    placeholder = "%s"
