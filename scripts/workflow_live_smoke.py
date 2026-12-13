"""Create ONE real IT-support issue through the application path.

Requires KNOWBASE_GITHUB_TOKEN (fine-grained, Issues write on the demo
repository only) and KNOWBASE_GITHUB_REPO in the environment. The token is
never printed. This deliberately goes through draft -> human confirmation
(this script invocation) -> atomic claim -> GitHub, not a direct API call.
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.store import Store  # noqa: E402
from backend.workflow_runtime import build_workflow_service  # noqa: E402


def main():
    if not os.getenv("KNOWBASE_GITHUB_TOKEN") or not os.getenv("KNOWBASE_GITHUB_REPO"):
        raise SystemExit("Set KNOWBASE_GITHUB_TOKEN and KNOWBASE_GITHUB_REPO first (see docs/workflow.md).")
    with tempfile.TemporaryDirectory() as folder:
        store = Store(Path(folder))
        try:
            service = build_workflow_service(store)
            draft = service.create_draft(
                owner_id="local",
                title="[Knowbase smoke] VPNに接続できない",
                body="Windows 11。再起動済み。社内ナレッジでは解決できなかったため担当者確認が必要です。",
                labels=("it-support",),
            )
            done = service.confirm_and_submit(draft_id=draft.id, owner_id="local", expected_version=1)
            print(done.status.value, done.github_url or done.error_code)
            return 0 if done.github_url else 1
        finally:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
