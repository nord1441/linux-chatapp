# Notion 会話バックアップ・追いつき同期の Linux 版 実装計画

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** android-chatapp の Notion 会話バックアップ・手動復元・追いつき同期（`e3f0278` まで）を、Android 版と同じバックアップDBを共有して相互に同期できる形で linux-chatapp に入れる。

**Architecture:** 状態ベースの同期。セッションごとに「どこまで書いたか」(`writtenSeq`) を `backup_state` に持ち、確定したメッセージを `seq` の順にページへ追記する。pull（追いつき）が先、書き込みが後で、同じロックで直列化する。書き込み・読み出しは生の MCP ホストの固定ツールだけで、アプリ側が「設定されたバックアップDBのページだけ」を強制する。書式・定数・判定は Android 版の Kotlin を Python に写す（正本はそのコード）。

**Tech Stack:** Python 3.14, sqlite3, PyGObject（GTK 4 / libadwaita）, unittest。新しい外部依存は足さない。

**Spec:** `docs/superpowers/specs/2026-11-22-notion-chat-sync-port-design.md`（正本は `../android-chatapp` の `docs/superpowers/specs/2026-11-21-notion-chat-backup-design.md` と `2026-11-21-notion-chat-sync-design.md`）

## Global Constraints

- **Android 版と書式がバイト単位で同じ**: 書き起こしの版（`VERSION = 1`）、行の JSON、`seq`、鎖のハッシュ、フェンスと分割、`fitText`（`MAX_LINE_CHARS = 1500`, `MAX_EMOTION_CHARS = 64`, `MAX_LLM_CHARS = 256`, 印 `…（長すぎるため省略）`）、列名（`日時` `キャラ` `LLM` `セッションID` `メッセージ数` `最終更新`）。参照: `../android-chatapp/app/src/main/kotlin/uk/nordtek/characterchat/memory/backup/BackupTranscript.kt`。Android の `BackupTranscriptTest` の期待値を Python のテストにそのまま写す。
- 使う Notion ツールは固定の許可リスト `notion-create-pages` `notion-update-page` `notion-fetch` `notion-query-data-sources`（`view` モード）`notion-update-data-source`（列追加のみ）。`notion-search` は使わない。引数は定数とアプリが作った値だけ。AI のツール定義（`container.llm_tool_host`）にバックアップDBを出さない。
- バックアップする文章は `memory/text.py`（要約用の変換）を**通さない**。本文は言語名つきのフェンス付きコードブロックに入れる（実測済み。Android の spike 参照）。
- 取り込みの安全基準（復元・自動取り込みとも）: `Limits(max_messages=20_000, max_message_chars=200_000, max_total_chars=8_000_000)`、役割は `user` / `assistant` のみ、感情タグは `emotion.from_tag`、写真は付けない、1会話は1トランザクション、失敗は全部または何も取り込まない。取り込みは `writtenSeq` を進めるだけで Notion へ書き戻さない（エコー禁止）。
- バックアップDBは記憶DBと別のID集合でなければならない（どちらの設定からでも拒否）。
- 定数: 前面の間隔 20 秒、バックオフは倍々で最長 5 分、非アクティブ（起動中）は 15 分、1サイクルの pull 呼び出し上限 20 回（一覧 1 ページ = 1 回、`read_page` = 2 回）、一覧の最大 5 ページ、1サイクルに読むページ上限 5、自動インポートは最終更新が直近 30 日以内、1サイクルの自動インポート上限 5 件。
- 画面の文言は日本語の固定文。例外メッセージと Notion の返答は画面にもログにも出さない（ログに Notion の内容を出さない）。
- スレッド: UI スレッドで通信・DB の重い処理をしない（`run_async`）。同期の書き込みと pull は1つの `threading.Lock` で直列化。
- DB のアップグレードは冪等で、既存データを壊さない。「履歴は追記だけ」の例外は `ChatRepository.diverge_to_branch` の1か所だけ。
- テスト: `python3 -m unittest discover -s tests -t .`（着手時点で 115 件が通る）。GTK の画面は表示環境が無いので、`gtk4-broadwayd :5` を起動し `GDK_BACKEND=broadway BROADWAY_DISPLAY=:5` で構築のスモークテストをする。
- コミットメッセージは `feat(...)` / `fix(...)` / `docs(...)`、末尾に会話の帰属行を付ける。

## Review Focus

仕様の沈黙のうち、使う人に最も当たりそうなもの。各行のテストは持ち主のタスクに入れてある。

1. 端末で消した会話が、一覧に行がある限り確認のたびに復活しない。→ Task 7
2. Notion で書き換えられたページ（巨大、不正な役割、`seq` の欠け、壊れた JSON）→ 何も取り込まず、同じ版は読み直さず、その会話は書き込まない。ページが再び書き換わったら再び読む。→ Task 3, 7
3. レート制限（`TRANSIENT`）で一覧が失敗 → そのサイクルは何も書かず `RETRY`、間隔が倍になり最長 5 分、成功で 20 秒に戻る。→ Task 7, 8
4. 20万文字を超える長文を持つ会話が、`fit_text` の差で毎回「食い違い」にならない。→ Task 5
5. 同名キャラが 0 体・2 体、30 日より古い、行の syncId が空/重複 → 自動では取り込まず件数に数える。重複 syncId の行は何も壊さない。→ Task 7
6. Android 版が書いたページを Linux 版が読め、Linux 版が書いたページを Android の `BackupTranscript.decode` が読める（見本と期待値の共有）。→ Task 1, 3

---

## File Structure

| ファイル | 役割 |
|---|---|
| `tests/fixtures/notion-backup/*`（新規） | Android の見本応答のコピー |
| `characterchat/data/db.py`（変更） | 列・表の追加とアップグレード、`BackupStateDao` |
| `characterchat/chat/repository.py`（変更） | `sync_id` / `seq`、取り込み・追記・分岐の操作 |
| `characterchat/memory/backup/__init__.py`（新規） | パッケージ |
| `characterchat/memory/backup/transcript.py`（新規） | 書き起こしの符号化・復号・鎖（純粋） |
| `characterchat/memory/backup/writer.py`（新規） | `BackupWriter`（MCP）。作成・追記・一覧・読み出し・列追加 |
| `characterchat/memory/backup/planner.py`（新規） | 端末とページの比較（純粋） |
| `characterchat/memory/backup/sync.py`（新規） | 書き込み側（`BackupSync`）と設定の読み取り口 |
| `characterchat/memory/backup/catchup.py`（新規） | 1サイクルの pull |
| `characterchat/memory/backup/poller.py`（新規） | 間隔制御とバックオフ（純粋＋`Timer`） |
| `characterchat/memory/backup/restorer.py`（新規） | 手動の復元（同じ会話への合流） |
| `characterchat/chat/controller.py`（変更） | 返事の生成中の会話の公開、ターン完了で同期を要求 |
| `characterchat/data/settings.py`（変更） | バックアップ関連の設定値 |
| `characterchat/ui/backup_page.py` `restore_page.py`（新規） `notion_page.py` `window.py`（変更） | 設定と復元の画面 |
| `characterchat/container.py`（変更） | 配線 |
| `README.md` `docs/manual-checks.md`（変更） | ドキュメント |

---

### Task 1: 見本の取り込みと、Android 版との書式の突き合わせ基盤

**Files:**
- Create: `tests/fixtures/notion-backup/`（`../android-chatapp/app/src/test/resources/notion-backup/` の全ファイルをコピー）、`tests/fixtures/backup_transcript_cases.json`
- Test: `tests/test_backup_fixtures.py`

**Interfaces:**
- Produces: `tests/fixtures/backup_transcript_cases.json` ＝ Android の `BackupTranscriptTest` が使う往復・拒否・鎖の入力と期待値を JSON にしたもの（`[{"name","lines":[...],"encoded":"...","decode":{"ok":true,"lines":[...]} | {"reject":"CORRUPT"}}]`）。Task 3 が読む。

- [ ] **Step 1:** Android の `BackupTranscriptTest.kt` と `BackupTranscript.kt` を読み、テストが検証している各ケース（往復・長文分割・フェンス長・重複 seq・不正な行・上限・鎖）の入力と期待する `encode` の出力文字列を、Kotlin のテストを実行して取り出す（`JAVA_HOME=$HOME/.jdks/jbr-21.0.11 ./gradlew :app:testDebugUnitTest --tests '*BackupTranscriptTest'` の中で出力させる一時コードは**コミットしない**）。`backup_transcript_cases.json` に書き出す。
- [ ] **Step 2:** `tests/test_backup_fixtures.py` に、見本ファイルが全て存在し JSON として読めること（`.txt` を除く）と、`backup_transcript_cases.json` が1件以上あることのテストを書く。
- [ ] **Step 3:** 実行して通ることを確認: `python3 -m unittest tests.test_backup_fixtures -v` / Expected: PASS。
- [ ] **Step 4: コミット** `test(backup): Notion fixtures and shared transcript cases from the Android app`

---

### Task 2: データ層（`syncId`・`seq`・`backup_state`・取り込み系の操作）

参照: Android `data/Entities.kt` `Daos.kt` `AppDatabase.kt`（v3）、`chat/ChatRepository.kt`（`importSynced` `appendPulled` `divergeToBranch` `hasSyncId` など）、`ChatRepositoryTest` と `ChatDaoTest`。

**Files:**
- Modify: `characterchat/data/db.py`（スキーマ、`_upgrade`、`BackupStateDao`）、`characterchat/chat/repository.py`
- Test: `tests/test_backup_data.py`

**Interfaces:**
- Produces（`db.py`）: `sessions.syncId TEXT`（UNIQUE の部分インデックス: `syncId IS NOT NULL`）、`sessions.restoredFromSyncId TEXT`、`messages.seq INTEGER`、表 `backup_state(sessionId INTEGER PRIMARY KEY, pageId TEXT, databaseId TEXT, writtenSeq INTEGER NOT NULL DEFAULT -1, attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'PENDING', lastError TEXT, knownCount INTEGER, knownUpdated TEXT, rejectedUpdated TEXT, ...)`。**列は Android の `BackupStateEntity`（v3）と同名・同意味**。`class BackupStateDao(db)`: `get(session_id) -> BackupState|None`、`upsert(state: BackupState)`、`all() -> list`、`delete(session_id)`、`BackupState` は `dataclass`（Android のエンティティと同じフィールド、スネークケース）。
- Produces（`repository.py`）: `start_session` が新しい `sync_id`（`uuid4`）を持つ行を作る、`append` が `seq`（そのセッションの最大 seq + 1、無ければ 0）を振る、`SessionRow.sync_id` / `restored_from_sync_id`、`MessageRow.seq`。`branch` は新しい `sync_id` を持つ。`has_sync_id(sync_id) -> bool`（`restoredFromSyncId` と削除済みの行も数える）、`import_synced(sync_id, character_id, title, started_at, lines, page_id, database_id) -> SessionRow`（1トランザクション。`lines` は `transcript.Line` のリスト。`writtenSeq` = 最後の seq。写真なし）、`append_pulled(session_id, lines) -> None`（seq が連続でなければ `ValueError`、`writtenSeq` を進める、エコーしない）、`diverge_to_branch(session_id, k, page_tail) -> SessionRow`（Android の `divergeToBranch` と同じ。写真は複製、元のセッションの k 以降を消してページの行を入れ、`writtenSeq` を更新、コミット後に消えた写真ファイルを削除）。`Line` は Task 3 の型なので、この Task では `dataclass SyncLine(seq, role, text, emotion, created_at, llm_label)` を `characterchat/memory/backup/transcript.py` に**先に最小定義**してよい（Task 3 が拡張する）。
- アップグレード: 既存の `sessions` 行に `syncId` を `uuid4` で振り、既存の `messages` に `(createdAt, id)` 順で `seq` を 0 から振る（冪等: 既に値がある行は触らない）。

- [ ] **Step 1: 失敗するテストを書く**（Android の `ChatDaoTest` / `ChatRepositoryTest` の該当ケースを写す）
  - 旧スキーマ（`syncId` `seq` なし、メッセージあり）の DB ファイルを作って `Database` を開く → 全セッションに一意の `syncId`、各セッションのメッセージに 0 からの連番 `seq`。2回開いても値が変わらない。
  - `append` を3回 → `seq` が 0,1,2。別セッションは独立して 0 から。ローカル削除済みセッションへの `append` は無視（既存の挙動）。
  - `has_sync_id`: 自分の `sync_id`、`restoredFromSyncId` に入れた値、削除済みセッションの値で True、未知で False。
  - `import_synced`: 行が user/assistant 以外・seq が 0 始まりの連続でない → `ValueError` で何も残らない（セッションもメッセージも `backup_state` も）。成功時は `backup_state.writtenSeq` が最後の seq、`pageId`/`databaseId` が入る。
  - `append_pulled`: 連続でない seq → `ValueError` で何も追加されない。成功で `writtenSeq` が進み、`attachments` は変わらない。
  - `diverge_to_branch`: k より前の共有部分と端末の k 以降を持つ新セッション（新しい `sync_id`、`branchedFromSessionId` = 元）。元のセッションは k より前＋ページの行。元に付いていた写真ファイルが、コミット後に消える（分岐側の複製は残る）。途中で例外 → 何も変わらず、複製した写真ファイルも残らない。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_data -v` / Expected: FAIL（未実装）。
- [ ] **Step 3: 実装** 署名は上のとおり。アップグレードは `Database._upgrade` に追加（`PRAGMA table_info` で不足列だけ `ALTER TABLE ADD COLUMN`、表は `CREATE TABLE IF NOT EXISTS`、部分 UNIQUE インデックスは `CREATE UNIQUE INDEX IF NOT EXISTS ... WHERE syncId IS NOT NULL`）。操作は `Database.transaction` を使う。
- [ ] **Step 4: 成功を確認** 同じコマンド＋ `python3 -m unittest discover -s tests -t .` / Expected: 全て PASS。
- [ ] **Step 5: コミット** `feat(data): sync ids, message seq, backup_state and synced import/append/diverge operations`

---

### Task 3: 書き起こしの書式（可逆な符号化・復号・鎖）

参照: Android `memory/backup/BackupTranscript.kt` と `BackupTranscriptTest.kt`。

**Files:**
- Create: `characterchat/memory/backup/__init__.py`, `characterchat/memory/backup/transcript.py`
- Modify: （Task 2 の最小 `SyncLine` を本実装の `Line` に置き換える。`repository.py` の型名を合わせる）
- Test: `tests/test_backup_transcript.py`

**Interfaces:**
- Produces（`transcript.py`、Android と同名をスネークケースで）: `VERSION = 1`, `MAX_LINE_CHARS`, `MAX_EMOTION_CHARS`, `MAX_LLM_CHARS`, `TRUNCATION_MARKER`; `fit_text(text) -> str`; `fit_labels(emotion, llm) -> tuple`; `@dataclass(frozen=True) Line(seq, role, text, emotion, created_at, llm_label, prev_hash="")`; `chain_hash(line) -> str`; `@dataclass(frozen=True) Limits(max_messages=20_000, max_message_chars=200_000, max_total_chars=8_000_000)`; 結果型 `Ok(sync_id, lines)` / `Rejected(reason)`（`reason` は `UNKNOWN_VERSION` `CORRUPT` `TOO_LARGE`）; `header(sync_id) -> str`; `encode(lines) -> str`; `decode(page_content, limits=Limits()) -> Ok | Rejected`。
- Consumes: Task 1 の `tests/fixtures/backup_transcript_cases.json`。

- [ ] **Step 1: 失敗するテストを書く**
  - `backup_transcript_cases.json` の全ケースを回す: `encode(lines) == encoded`（バイト単位で一致）、`decode(encoded)` が期待どおり（`Ok` の行・`Rejected` の理由）。
  - 往復: 本文に ``` ` ```、`</`、`"`、`\`、絵文字、2000 文字超、改行だけの行、CRLF、` `、サロゲート対の絵文字を含む発言が一字一句戻る（Review Focus 6 の土台）。
  - 同じ `seq` の行が2回 → 最初の行を採る。内容が違う重複でも最初。
  - 鎖: 直前の行のハッシュと合わない行は、以後その書き手の行ごと採らない。ハッシュの無い古い行は検査なしで受け入れる。
  - 拒否: 役割が user/assistant 以外、`seq` が負・巨大、行数超過、1メッセージの文字数超過、合計超過、未知の版、壊れた JSON → `Rejected` の理由が Android と同じ。
  - `fit_text`: 200,000 文字を超える文章を切って印を付ける。切った後でもう一度 `fit_text` しても変わらない（Review Focus 4 の土台）。`fit_labels` は切る。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_transcript -v` / Expected: FAIL。
- [ ] **Step 3: 実装** Kotlin の `cutUnits`（UTF-16 の単位で切る）に注意: Python の `str` はコードポイント単位なので、長さの数え方は UTF-16 コードユニットに合わせる（Android と同じ位置で切れること）。JSON のエスケープは Android の `quote` と同じ出力（非 ASCII をそのまま、制御文字は `\uXXXX`、`/` はそのまま）にする。
- [ ] **Step 4: 成功を確認** 同じコマンド / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): lossless transcript format with hash chain, shared with the Android app`

---

### Task 4: バックアップ用の Notion 書き込み・読み出し（`BackupWriter`）

参照: Android `BackupWriter.kt` `McpBackupWriter.kt` と `McpBackupWriterTest.kt`、spike と見本。Linux の既存: `memory/access.py`（`NotionAccess`、生の hub）、`memory/tool_call.py`（`call`, `NotionWriteError`）、`memory/parsers.py`、`memory/db_info.py`。

**Files:**
- Create: `characterchat/memory/backup/writer.py`
- Modify: `characterchat/memory/access.py`（`NotionAccess.raw_hub` を公開）、`characterchat/container.py`（`current_backup_writer()` はこの Task では作らない。Task 10 で配線）
- Test: `tests/test_backup_writer.py`

**Interfaces:**
- Produces: `@dataclass BackupSessionSummary(page_id, sync_id, title, character_name, message_count, updated_at_ms, started_at_ms)`、`@dataclass BackupListPage(items, next_cursor)`、`class McpBackupWriter(raw_host, server_id, info_provider, page_database_of)` with `create_session_page(database_id, title, character_name, llm_label, started_at_ms, header) -> str`、`append_transcript(database_id, page_id, markdown, message_count, at_ms) -> None`、`list_sessions(database_id, cursor) -> BackupListPage`、`read_page(database_id, page_id) -> str`（本文のフェンスを外した文字列。親がバックアップDBか確認する）、`ensure_database_properties(database_id) -> None`、`is_safe_statement(s) -> bool`、`shares_ids(a, b) -> bool`、定数 `PROP_DATE` `PROP_CHARACTER` `PROP_LLM` `PROP_SESSION` `PROP_COUNT` `PROP_UPDATED`、`class BackupError(Exception)` に `kind`（`TRANSIENT`/`PERMANENT`、`memory.tool_call` と同じ）。
- Consumes: `NotionAccess.raw_hub`（`call(tool_name, args_json) -> ToolResult`）。ツール名は `f"{server_id}__{tool}"`。
- 範囲チェック: `read_page` / `append_transcript` は、対象ページの親が設定されたバックアップDB（のデータソース）でなければ拒否（`FetchParentResolver` と同じ解析 `parsers.direct_parent_id`）。親が分からなければ拒否（安全側）。

- [ ] **Step 1: 失敗するテストを書く**（偽の hub に見本の応答を返させる。Android の `McpBackupWriterTest` を写す）
  - `create_session_page`: 呼ぶ引数が spike どおり（`notion-create-pages`、`parent.data_source_id`、列の値、本文はフェンス付きコードブロック）。返りの ID を正規化して返す。
  - `append_transcript`: `notion-update-page` の `insert_content`（`position: end`）と、`update_properties` で `メッセージ数` と `最終更新`（`is_datetime: 1`）。
  - `list_sessions`: `query-view-page1.json` → 2件（セッションID・メッセージ数・最終更新が UTC から ms に戻る、タイトルの `\[` `\]` が戻る）、`next_cursor` が `next_cursor`。最終ページで `None`。
  - `read_page`: `fetch-page-codeblock.json` から本文の往復（連続するコードブロックを結合、ブロック間の空行は本文でない、戻りの言語名は読み捨て）。親がバックアップDB以外 → `BackupError(PERMANENT)`。親が不明 → 拒否。
  - `ensure_database_properties`: 不足列だけを `ADD COLUMN` する固定文（`is_safe_statement` が True の文だけ送る）。`is_safe_statement("ADD COLUMN \"x\" DATE; DROP ...")` は False。
  - 許可リスト外のツールを呼ばない（偽 hub が呼ばれた名前を記録し、すべて許可リストの中）。
  - `shares_ids`: データソース ID 集合が重なれば True（記憶DBとの隔離に使う）。
  - Notion のエラー文字列（トークン風の文字列を含む）がログと例外メッセージに出ない。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_writer -v` / Expected: FAIL。
- [ ] **Step 3: 実装** 本文のフェンス: 長さ = 本文中の最長のバッククォート連続 + 1（最小3）、言語名は固定（Android と同じ）。一覧は `notion-fetch` でDBを取って得たビューURLを使う（`view_url` はキャッシュ、DB の切り替えで無効化）。通信は `tool_call.call`（タイムアウト・分類を再利用）。
- [ ] **Step 4: 成功を確認** 同じコマンド / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): Notion writer/reader for the backup database`

---

### Task 5: 判定（`CatchUpPlanner`）

参照: Android `CatchUpPlanner.kt` と `CatchUpPlannerTest.kt`。

**Files:**
- Create: `characterchat/memory/backup/planner.py`
- Test: `tests/test_backup_planner.py`

**Interfaces:**
- Produces: `@dataclass Nothing()` / `Append(lines)` / `Diverge(at, page_tail)`（Android の `CatchUpPlan` と同じ3種）、`plan(local: list[MessageRow], page: list[Line]) -> Nothing | Append | Diverge`。
- Consumes: Task 3 の `Line` と `fit_text`、`chat.repository.MessageRow`（`role` `text` `created_at` `seq`）。

- [ ] **Step 1: 失敗するテストを書く**（Android の `CatchUpPlannerTest` を写す）: 一致 → `Nothing`、ページが長い → `Append`（端末の最大 seq より後だけ）、役割・文章・時刻のどれかが違う → `Diverge(at=最初に違う seq, page_tail=ページのその seq 以降)`、感情タグと LLM ラベルの違いは食い違いにしない、ページに欠けがある（seq が連続でない）→ 取り込めない扱い（Android と同じ戻り）、端末にだけ長い文章（20万文字超）がある → `fit_text` を通して比べるので一致（Review Focus 4）、端末が空 → `Append` 全部。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_planner -v` / Expected: FAIL。
- [ ] **Step 3: 実装** 純粋関数。
- [ ] **Step 4: 成功を確認** 同じコマンド / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): catch-up planner`

---

### Task 6: 書き込み側（`BackupSync`）と設定値

参照: Android `BackupSync.kt` `BackupWriter` 周り、`BackupSyncTest.kt`、`SettingsStore` のバックアップ項目。

**Files:**
- Create: `characterchat/memory/backup/sync.py`
- Modify: `characterchat/data/settings.py`（`backup_enabled` `backup_database_id` `backup_not_before` `backup_pull_enabled` `backup_last_checked_at` とセッター）
- Test: `tests/test_backup_sync.py`

**Interfaces:**
- Produces: `class BackupConfig`（`enabled() databaseId() notBefore() pullEnabled()` を持つ小さな読み取り口。`SettingsStore` から作る関数 `backup_config(settings)`）。`CatchUpOutcome(confirmed: set|None, transient_failure: bool)`。`class BackupSync(writer, chats, state_dao, config, catch_up=None, clock_ms=...)` with `sync_all() -> "DONE"|"RETRY"`（`threading.Lock` で直列化）、`request_sync()`（バックグラウンドスレッドで `sync_all` を1回。重なったら1回にまとめる）、`retry_failed() -> int`、`pending_count() -> int`、`failed_count() -> int`、`MAX_ATTEMPTS = 8`、`CHUNK = 50`。
- 動き（Android の `BackupSync.syncAll` と同じ）: 対象は「ローカル削除・失敗でなく、（開始が `notBefore` 以降、またはページがある）かつ（書き込み済みより新しい発言がある、または発言があってページが現在のバックアップDB以外にある）」。pull がオン（`pullEnabled`）なら、会話ごとに先に `catch_up.run(db)` で確認し、確認できなかった会話はそのサイクルでは書かない。書くときは鎖（`prev_hash`）を付け、書いたあと `knownCount` `knownUpdated` を記録する。バックアップDBが記憶DBと同じ ID 集合なら何もしない。ページが消えた・共有が外れた（`PERMANENT`）→ その会話だけ「失敗」。

- [ ] **Step 1: 失敗するテストを書く**（偽の `BackupWriter` で。Android の `BackupSyncTest` を写す）
  - 3ターン → ページが1つ作られ、本文に seq 順で追記、`writtenSeq` が進む。2回目の `sync_all` は何も書かない。
  - 通信失敗（`TRANSIENT`）→ `RETRY`、`attempts` が増え、他の会話の書き込みは止まらない。`MAX_ATTEMPTS` 到達で「失敗」、`retry_failed()` で戻る。
  - ローカル削除されたセッションは書かない。書き込み中にローカル削除されても落ちない（Review の持ち主）。
  - `notBefore` より前に始まりページの無い会話は書かない。ページがある会話は続きも書く。
  - バックアップDBの切り替え → 既存のバックアップ済み会話が新しいDBに新しいページとして全文で書き直される。
  - 追いつきが先: `catch_up` が `confirmed={A}` を返すと A だけ書き、B は書かない。`transient_failure` → 何も書かず `RETRY`（Review Focus 3）。
  - 取り込みで進めた `writtenSeq` の分は書き戻さない（エコー禁止）。
  - 20万文字超の発言は切って書かれ、切った印が付く。
  - 記憶DBと同じ ID のとき書かない。
  - 例外・Notion の返答がログに出ない（テスト内でログを捕捉）。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_sync -v` / Expected: FAIL。
- [ ] **Step 3: 実装** `chats` と `state_dao` は Task 2 の API。通信はロックの外のスレッドで行い、UI に触らない。
- [ ] **Step 4: 成功を確認** 同じコマンド / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): state-based transcript sync with chain hashes and catch-up before write`

---

### Task 7: 1サイクルの pull（`BackupCatchUp`）

参照: Android `BackupCatchUp.kt` と `BackupCatchUpTest.kt`。

**Files:**
- Create: `characterchat/memory/backup/catchup.py`
- Test: `tests/test_backup_catchup.py`

**Interfaces:**
- Produces: `@dataclass PullConfig(max_calls=20, max_list_pages=5, max_reads=5, import_window_days=30, max_imports=5)`、`@dataclass PullStatus(last_checked_at_ms, importable_count, failed=False)`、`class BackupCatchUp(writer, chats, characters, state_dao, config, pull_config, busy_session_ids, clock_ms=...)` with `run(db) -> CatchUpOutcome`、`status() -> PullStatus`。`busy_session_ids()` は返事の生成中のセッション ID 集合（Task 9）。
- 動き: Android の `BackupCatchUp.run` と同じ（一覧 → 端末にある会話の確認（件数・最終更新）→ `planner.plan` → `append_pulled` / `diverge_to_branch` → 端末に無い会話の自動取り込み（30日・キャラが自動で決まる・上限）→ 状態の記録）。読んだページが拒否されたら `rejectedUpdated` を記録し、同じ版は読み直さない。生成中の会話は対象外。

- [ ] **Step 1: 失敗するテストを書く**（偽の writer。Android の `BackupCatchUpTest` を写す）
  - 端末に無い会話（直近30日、同名キャラ1体）が自動で取り込まれる。`backup_state` が元のページを指し `writtenSeq` が取り込んだ最後。Notion に書き戻さない。
  - 同名キャラ 0 体・2 体、30 日より古い → 取り込まず `importable_count` に数える。行の `sync_id` が空・重複 → 何も壊さない（Review Focus 5）。
  - 端末で削除した会話（行が残り `deletedLocally`）は、一覧に行があっても復活しない（Review Focus 1）。
  - 端末にある会話の不足分が `append_pulled` で追加される。食い違い → `diverge_to_branch` が呼ばれ、分岐に端末の分が残る。
  - 拒否されるページ（巨大・不正な役割・seq の欠け・壊れた JSON）→ 何も取り込まず、`rejectedUpdated` を記録し、同じ `updated` では再び読まない。ページが再び更新されたら再び読む（Review Focus 2）。
  - 生成中のセッションは取り込まれない。
  - 1サイクルの呼び出し数が `max_calls` を超えない（偽の writer が数える）。
  - `list_sessions` が `TRANSIENT` で失敗 → `CatchUpOutcome(confirmed=None, transient_failure=True)`。
  - 同じ `sync_id` のページが複数ある新規取り込み → メッセージ数の多い方（同数なら最終更新が新しい方）。既にある会話は `backup_state` のページだけ読む。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_catchup -v` / Expected: FAIL。
- [ ] **Step 3: 実装**
- [ ] **Step 4: 成功を確認** 同じコマンド＋全テスト / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): catch-up cycle with divergence branching and auto import`

---

### Task 8: 確認の間隔（アクティブ時のポーリング・バックオフ・非アクティブ時の間引き）

参照: Android `BackupPoller.kt` と `BackupPollerTest.kt`（Android の閉じている間の WorkManager は Linux では作らない）。

**Files:**
- Create: `characterchat/memory/backup/poller.py`
- Test: `tests/test_backup_poller.py`

**Interfaces:**
- Produces: `class BackupPoller(cycle, interval_active=20.0, interval_inactive=900.0, max_interval=300.0, timer_factory=Timer)` with `set_active(is_window_active: bool)`、`set_enabled(on: bool)`（バックアップがオン かつ pull がオン）、`stop()`。`cycle()` は `"DONE"|"RETRY"` を返す（`BackupSync.sync_all`）。`enabled` が true になった瞬間と、ウィンドウが再びアクティブになった瞬間に1回すぐ呼ぶ。アクティブ中は `interval_active`（`RETRY` のたびに倍、`max_interval` まで。`DONE` で戻す）、アクティブでなければ `interval_inactive`。例外は `RETRY` と同じ。`enabled` が false で止まる。同時に2つのサイクルを走らせない。
- `timer_factory` は `(seconds, fn) -> .cancel()` を持つもの（テストで偽の時計を渡す）。

- [ ] **Step 1: 失敗するテストを書く**（偽の timer で時間を進める）
  - `enabled` と `active` が true → 即1回、以後 20 秒ごと。`active` が false になると 15 分おき、true に戻ると即1回。`enabled` が false の間は呼ばれない。
  - `RETRY` が続くと 40, 80, 160, 300, 300 秒…、`DONE` で 20 秒に戻る。例外でも同じ。連続 `RETRY` の10分間の呼び出し回数 `<= 6`（Review Focus 3）。
  - `stop()` 後は呼ばれない。サイクルが走っている間に `set_active` が来ても二重に走らない。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_poller -v` / Expected: FAIL。
- [ ] **Step 3: 実装** サイクルは `run_async` のワーカースレッドで実行し、終わったら次のタイマーを張る。
- [ ] **Step 4: 成功を確認** 同じコマンド / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): poller with backoff for the foreground, slow cadence when inactive`

---

### Task 9: 返事の生成中の会話の公開とターン完了の通知

参照: Android `chat/TurnRegistry.kt`、`ChatViewModel` の `sessionsWithReplyInFlight`、コミット `b1ba985`。

**Files:**
- Modify: `characterchat/chat/controller.py`
- Test: `tests/test_controller_backup_hooks.py`

**Interfaces:**
- Produces: `ChatController.busy_session_ids() -> set[int]`（返事の生成中、または遅延返信の待ち中のセッション ID。切り離された会話も含む）、`ChatController.turn_completed = Observable()`（`_complete_bg` で返事を保存した後に `session_id` を emit。バックアップの `request_sync` がこれに繋がる）。

- [ ] **Step 1: 失敗するテストを書く**: 返事の生成中は `busy_session_ids()` にそのセッション、終わると外れる。遅延返信の待ち中も入る。会話を離れて切り離されたターンも終わるまで入る。ターン完了で `turn_completed` が1回 emit される（失敗したターンでは emit されない）。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_controller_backup_hooks -v` / Expected: FAIL。
- [ ] **Step 3: 実装** `_Turn` と `_Waiting` の集合を数える。
- [ ] **Step 4: 成功を確認** 同じコマンド＋全テスト / Expected: PASS。
- [ ] **Step 5: コミット** `feat(chat): expose sessions with a reply in flight and turn completion`

---

### Task 10: 手動の復元（同じ会話への合流）と配線

参照: Android `BackupRestorer.kt`、`BackupRestorerTest.kt`、`AppContainer` の配線（コミット `9b6f638`）。

**Files:**
- Create: `characterchat/memory/backup/restorer.py`
- Modify: `characterchat/container.py`
- Test: `tests/test_backup_restorer.py`

**Interfaces:**
- Produces: `@dataclass RestoreCandidate(summary, already_imported, matching_character_ids)`、`Imported(session_id)` / `Rejected(reason)` / `AlreadyImported`、`class BackupRestorer(writer, chats, characters, config)` with `list(cursor) -> (list[RestoreCandidate], next_cursor)`、`restore(candidate, character_id) -> Imported | Rejected | AlreadyImported`（`character_id` が None で、同名がちょうど1体でなければ何もしない）。取り込みは `chats.import_synced`（元の `sync_id` と元のページのまま）。
- `AppContainer`（配線）: `backup_writer()`（現在の Notion アクセスの `raw_hub` から `McpBackupWriter`。未接続なら `None`）、`backup_sync`（`BackupSync`）、`backup_catchup`、`backup_poller`、`backup_restorer`。`controller.turn_completed` → `backup_sync.request_sync()`、設定 `backup.*` の変化 → `poller.set_enabled(...)`、`start()` で `request_sync` を1回。記憶（`recorder`）の経路は変えない。`current_notion_access()` の切り替えで writer を作り直す。

- [ ] **Step 1: 失敗するテストを書く**（Android の `BackupRestorerTest` を写す）: 一覧に「取り込み済み」「同名キャラ候補」が付く。復元で元の `sync_id` の会話ができ、`backup_state` が元のページを指す。同じ会話をもう一度復元 → `AlreadyImported`（削除済みの会話も含む）。拒否されるページ → `Rejected` で端末に何も残らない。キャラ未選択（同名が 0/2 体）→ 何も取り込まない。配線: 設定をオンにすると `poller` が動き（偽の timer）、`turn_completed` で `request_sync` が1回呼ばれ、記憶の `recorder` に影響しない。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_restorer -v` / Expected: FAIL。
- [ ] **Step 3: 実装**
- [ ] **Step 4: 成功を確認** 同じコマンド＋全テスト / Expected: PASS。
- [ ] **Step 5: コミット** `feat(backup): manual restore joins the same conversation, wired into the container`

---

### Task 11: 設定と復元の画面

参照: Android `BackupSettingsContent.kt` `BackupSettingsViewModel.kt` `BackupRestoreContent.kt` `BackupRestoreViewModel.kt` と文言（`strings.xml` の backup 系）。既存の Linux 画面の流儀: `ui/notion_page.py` `ui/common.py`。

**Files:**
- Create: `characterchat/ui/backup_page.py`, `characterchat/ui/restore_page.py`
- Modify: `characterchat/ui/notion_page.py`（入口の行）、`characterchat/ui/window.py`（`open_backup_settings` `open_restore`、ウィンドウの `is-active` を `poller.set_active` に繋ぐ）
- Test: `tests/test_backup_page.py`（Broadway があるときだけ構築のスモーク。無ければ skip）、ロジック部分は `tests/test_backup_settings_logic.py`

**Interfaces:**
- Consumes: Task 6/7/10 の `backup_sync` `backup_catchup` `backup_restorer`、`settings.backup_*`、`memory_database_id()`。
- 画面の内容（Android と同じ意味・日本語の固定文）: バックアップのスイッチ（初期オフ。オンにするとき、会話の全文が Notion に平文で送られることを一度表示。「過去の会話もバックアップする」の選択）、バックアップDBの URL/ID 入力（記憶DBと同じ ID 集合は拒否。「確認しました」「構造が読めません」のバナー）、状態（送信待ち・失敗の件数と「再試行」、過去分の進捗）、「他の端末の会話を自動で取り込む」スイッチ（初期オン）、最後に確認した時刻、手動で取り込める会話の件数、「バックアップから復元」。復元画面: 一覧（タイトル・キャラ・最終更新・メッセージ数）、「取り込み済み」、キャラの選択（同名がちょうど1体なら自動）、結果表示。会話を開くのは会話履歴の画面から。

- [ ] **Step 1: 失敗するテストを書く**: ロジック（`validate_backup_database(input, memory_db_ids) -> (ok, message)`: 空、不正な文字列、別ドメインの URL、記憶DBと同じ ID → 拒否の文言）、オンにする前に確認文言が出る条件、`import_prompt_text()` の固定文。Broadway があれば、2つの画面を構築して `refresh()` が例外を出さないスモーク。
- [ ] **Step 2: 失敗を確認** `python3 -m unittest tests.test_backup_settings_logic tests.test_backup_page -v` / Expected: FAIL。
- [ ] **Step 3: 実装** libadwaita の既存の部品（`Adw.PreferencesGroup` `Adw.SwitchRow` `Adw.EntryRow`）。通信は `run_async`、結果は `on_main`。
- [ ] **Step 4: 成功を確認** 同じコマンド＋全テスト。Broadway で2画面の構築を確認 / Expected: PASS。
- [ ] **Step 5: コミット** `feat(ui): backup settings and restore screens`

---

### Task 12: ドキュメントと全体の検証

**Files:**
- Modify: `README.md`（主な機能、プライバシー、既知の制限）、`docs/manual-checks.md`
- Modify: （Android 側は変更しない）

- [ ] **Step 1:** README に、バックアップと自動の取り込み（先着優先・食い違いは分岐に残る・間隔・Android 版と同じDBで同期できる）、プライバシー（平文で Notion に置かれる、AI はバックアップDBを読めない、写真・キャラ素材は含まれない）、**既知の制限**（閉じている間は取り込まない、Linux ではウィンドウが非アクティブの間は15分おき、削除は同期しない、上限 20,000 件・200,000 文字・8,000,000 文字、Android と同じ制限の文）を書く。「未対応」の記述から該当を外す。
- [ ] **Step 2:** `docs/manual-checks.md` に実機確認の項目を足す（実際の Notion とアプリ自身の OAuth 接続での、バックアップ・復元・Android 版との相互同期・食い違いの分岐・レート制限の挙動）。
- [ ] **Step 3: 全体の検証** `python3 -m unittest discover -s tests -t .` が全て通ること。Broadway で `window.py` を起動して設定画面を開閉するスモーク。`git diff main --stat` で想定外のファイルが無いこと。
- [ ] **Step 4: コミット** `docs: notion chat backup and sync in README and manual checks`

---

## Self-review（仕様との対応）

- バックアップの書式・復号・上限・鎖 → Task 3。書き込み・読み出し・範囲チェック・許可リスト → Task 4。状態ベースの書き込み・DB 切り替え・pull が先 → Task 6。pull・自動取り込み・食い違い・削除の非復活 → Task 5, 7。ポーリングとバックオフ → Task 8。生成中の会話の除外 → Task 9。手動の復元の合流・配線 → Task 10。UI → Task 11。ドキュメント → Task 12。データ層（`syncId` `seq` `backup_state`、分岐） → Task 2。
- Android との相互運用は Task 1 の共有ケースと見本で担保。実機（実際の Notion）の確認は手動確認に回す。
- 型名の整合: `Line` / `Limits` / `Ok` / `Rejected`（Task 3）、`CatchUpOutcome`（Task 6）、`PullConfig` / `PullStatus`（Task 7）、`BackupStateDao` / `BackupState`（Task 2）を以降のタスクが同名で使う。Task 2 の最小 `SyncLine` は Task 3 で `Line` に置き換える。
