"""Small GitHub Issues client with an injectable transport for tests."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote


@dataclass(frozen=True)
class HttpResponse:
    status: int
    data: dict
    headers: dict[str, str] | None = None


class TransportTimeout(Exception):
    pass


class GitHubError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class UnknownOutcome(GitHubError):
    """A write timed out: GitHub may or may not have created the issue."""

    def __init__(self):
        super().__init__("timeout_unknown")


Transport = Callable[[str, str, dict[str, str], dict | None], HttpResponse]


class GitHubIssuesClient:
    def __init__(
        self,
        *,
        repo: str,
        token: str,
        transport: Transport,
        max_attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if repo.count("/") != 1 or not token:
            raise ValueError("repo must be owner/name and token is required")
        self.repo, self._token, self._transport = repo, token, transport
        self.max_attempts, self._sleep = max_attempts, sleep

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def create_issue(self, *, title: str, body: str, labels: tuple[str, ...] = ()) -> dict:
        url = f"https://api.github.com/repos/{self.repo}/issues"
        payload = {"title": title, "body": body, "labels": list(labels)}
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self._transport("POST", url, self._headers(), payload)
            except TransportTimeout:
                raise UnknownOutcome() from None  # never blind-retry a write
            if response.status == 201:
                return response.data
            if response.status in (401, 403):
                raise GitHubError("github_auth_or_permission")
            if response.status >= 500:
                raise UnknownOutcome()  # the write may have landed before the error
            if response.status == 429:
                if attempt < self.max_attempts:
                    self._sleep(min(2 ** (attempt - 1), 4))
                    continue
                raise GitHubError("github_rate_limited")
            raise GitHubError(f"github_http_{response.status}")
        raise AssertionError("unreachable")

    def find_by_marker(self, marker: str) -> dict | None:
        query = quote(f"repo:{self.repo} is:issue in:body {marker}")
        response = self._transport("GET", f"https://api.github.com/search/issues?q={query}", self._headers(), None)
        if response.status != 200:
            raise GitHubError(f"github_http_{response.status}")
        items = response.data.get("items") or []
        return items[0] if items else None
