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

## リモート MCP（HTTP、読み取り専用）

stdio と同じ2ツール（`search_knowledge` / `get_workflow_status`）を
`POST /mcp` でも提供します。Streamable HTTP の形を必要な範囲に絞った
**ステートレス JSON モード**です：JSON-RPC 1件を受けて JSON 1件を返し、
通知は 202（本文なし）。セッション、サーバー起点 SSE（`GET`/`DELETE` は
405）、バッチ、OAuth はありません。完全な仕様実装とは称しません。

- 認証はリクエストごとに `Authorization: Bearer <Knowbase アクセストークン>`。
  ローカル単独ユーザーの principal は使わず、Cookie も受け付けず、
  トークンなし・無効は常に 401 です。ACL と下書き所有者はトークンの
  ユーザーに固定され、クライアントの引数で広げられません。
- Origin なし（非ブラウザー クライアント）と同一オリジンを許可し、
  それ以外は `KNOWBASE_MCP_ALLOWED_ORIGINS`（カンマ区切り）にあるものだけ。
  本文 64KB 上限、ユーザー別レート制限（既定 60/分、
  `KNOWBASE_MCP_RATE_LIMIT`）。書き込みツールはなく、Issue 作成は
  引き続き画面で人が確認します。読み取り専用 demo ではマウントしません。
- 公開は HTTPS リバースプロキシの後ろでのみ。トークンは環境変数に置き、
  リポジトリや設定ファイルへ実値を書かないでください。

クライアント設定の例（Codex 形式。キー名はクライアントの現行ドキュメントで確認）：

```toml
[mcp_servers.knowbase]
url = "https://<your-host>/mcp"
bearer_token_env_var = "KNOWBASE_TOKEN"
```

制限：実ユーザー・本番運用での検証はなく、TestClient 上の実アプリ・
実ストアで認証、ACL、他人下書き不可視、Origin／サイズ／レート制限を
テストした範囲です。単一プロセス前提のレート制限で、複数 worker では
プロセスごとに数えます。
