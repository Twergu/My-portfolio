# 社内 IT 問い合わせワークフロー（Agent → 人の確認 → GitHub Issues）

Agent が社内ナレッジで解決できない／根拠がない／人の権限が必要な場合、
Issue **下書き**だけを作成します。送信はモデルのツールではありません。
画面で人が内容を確認・編集し、「確認して Issue を作成」を押したときだけ、
サーバーが所有者・版・状態を検証して GitHub に書き込みます。

- 二重クリック／並行リクエスト：条件付き UPDATE（atomic claim）で Issue は1件だけ。
- タイムアウト・5xx：結果不明として扱い、下書き UUID マーカーで照合してからでないと再送しない。
- 401/403 はリトライしない。429 は上限付きバックオフ。失敗しても下書きは保持。
- パスワード／トークンらしき文字列はブロック。引用は資料名とページのみ。
- webhook 通知は任意で、失敗しても Issue は取り消さず状態を分けて記録。
- MCP（`python -m backend.mcp_server`）は読み取り専用：
  `search_knowledge`（ACL 内のみ）と `get_workflow_status`。書き込みツールはない。
- 読み取り専用のポートフォリオ demo では下書き作成も含め書き込みは行わない。

## 設定（サーバー環境変数のみ）

| 変数 | 内容 |
|---|---|
| `KNOWBASE_GITHUB_REPO` | Issue 先リポジトリ（例 `Twergu/knowbase-it-support-demo`） |
| `KNOWBASE_GITHUB_TOKEN` | そのリポジトリの Issues 書き込みだけに絞った fine-grained token |
| `KNOWBASE_WORKFLOW_WEBHOOK_URL` | 任意。Issue 作成後の通知先 |
| `KNOWBASE_MCP_TOKEN` | 認証必須モードで MCP を使う場合の Knowbase アクセストークン |

トークン未設定でも下書きまでは動作し、確認時は `github_not_configured` で
安全に失敗します。実 Issue の確認は `python -m scripts.workflow_live_smoke`。
