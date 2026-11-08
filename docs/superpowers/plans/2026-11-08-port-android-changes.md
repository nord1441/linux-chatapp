# Android 版の追加機能・修正の Linux 版への反映 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** android-chatapp の `feat/voice-mode` で入った「30 分分割の廃止」「写真の添付」「編集して分岐」を linux-chatapp に同等の挙動で入れる。

**Architecture:** ロジック（DB・リポジトリ・LLM クライアント・コントローラ・写真取り込み）は GTK 非依存の Python で書き、`python3 -m unittest` で検証する。UI（`ui/chat_page.py` ほか）はコントローラの状態を描画するだけにする。DB は起動時の冪等なアップグレード処理で既存データを保つ。

**Tech Stack:** Python 3.14, PyGObject (GTK 4 / libadwaita / GdkPixbuf), SQLite, unittest

**Spec:** `docs/superpowers/specs/2026-11-08-port-android-changes-design.md`
（仕様の正本: android-chatapp の `git show 447bca2:docs/superpowers/specs/2026-11-03-photos-and-branching-design.md`。参照実装: 同コミットの `ChatRepository.kt` `PhotoImporter.kt` `ChatViewModel.kt` `*Client.kt` とそのテスト）

## Global Constraints

- GTK 4 / libadwaita + Python（PyGObject）。ロジックは GTK 非依存でユニットテスト可能に保つ。
- 新規の外部依存を足さない（画像処理は GdkPixbuf）。
- Flatpak 内で動く。画像選択は `Gtk.FileDialog`（追加のファイルシステム権限を要求しない）。
- 文言は日本語。次の文言は逐語で使う: `いまのモデル（{プロバイダー名}）は画像に対応していません` / `いまのモデルは画像に対応していないかもしれません` / `写真なしで送り直す` / `この写真は読み込めませんでした` / `写真は1回に4枚までです（最初の4枚を使います）` / `編集して分岐` / `✎ 分岐して送信（元の会話は残ります）` / `分岐をやめる` / `（分岐）` / `写真を添付` / `写真を外す`。
- 写真: 長辺 1568px 以内（拡大しない）、JPEG 品質 85、EXIF の向きを反映して回転、EXIF は書き出さない、1 メッセージ最大 4 枚。
- 実画像を送るのは「今送るメッセージ＋履歴の直近 2 ユーザーターン」だけ。他と画像非対応時は `[写真N枚]`（テキストがあれば `[写真N枚] <テキスト>`）。
- DB: 既存ユーザーデータを壊さない。`sessions` の列追加は `PRAGMA table_info` を見て不足分だけ `ALTER TABLE ADD COLUMN`（NULL 許可）。
- 元の会話は分岐で一切変更しない。分岐時の写真は新ファイルに複製する。
- テスト実行: `python3 -m unittest discover -s tests -t .`（着手時点で 32 件が通る）。
- コミットメッセージは `feat(...)` / `fix(...)` / `docs(...)` 形式、末尾に会話の attribution 行を付ける。

## Review Focus

仕様が暗に求めるが個別のタスクが主目的としない入力・条件（各行のテストは担当タスクに入れてある）:

1. 写真ファイルがディスクから消えている履歴 → 落ちずに `[写真N枚]` に置換（Task 4）。
2. 画像でないファイル／壊れた画像を選んだ → その 1 枚だけ弾き、他は残り、ゴミファイルを残さない（Task 5）。
3. 写真が全部消えた状態で、その写真付きメッセージより後ろを分岐 → 空のユーザーメッセージにならず `[写真N枚]` が残る（Task 7）。
4. 分岐元と分岐先の片方を削除してももう片方の写真が消えない（Task 7）。
5. アップグレード処理を 2 回走らせても、旧スキーマの DB でもデータが残る（Task 2）。

---

## File Structure

- Create `characterchat/chat/photo_text.py` — `placeholder(count, text)`。
- Create `characterchat/chat/attachments.py` — `AttachmentFiles`（添付ファイルの置き場）、`NewAttachment`、`AttachmentRow`。
- Create `characterchat/chat/photos.py` — `PhotoImporter`（GdkPixbuf での取り込み）、`target_size`。
- Modify `characterchat/data/db.py` — スキーマ追加とアップグレード。
- Modify `characterchat/llm/types.py`, `anthropic.py`, `gemini.py`, `openai_compat.py`, `registry.py` — 画像対応。
- Modify `characterchat/chat/repository.py` — 添付、履歴、分岐、掃除、間隔なしセッション。
- Modify `characterchat/chat/engine.py`, `controller.py` — 写真付き送信、写真なし再送、分岐編集。
- Modify `characterchat/container.py` — `AttachmentFiles` と `PhotoImporter` の配線、起動時掃除。
- Modify `characterchat/ui/chat_page.py`, `sessions_page.py`, `ui/style.css` — UI。新規 `characterchat/ui/photo_viewer.py`。
- Modify `README.md`; create `docs/manual-checks.md`。
- Tests: 新規 `tests/test_sessions.py`, `tests/test_db_upgrade.py`, `tests/test_llm_images.py`, `tests/test_attachments.py`, `tests/test_photos.py`, `tests/test_branch.py`; 既存 `tests/test_controller.py` に追記。

---

### Task 1: 30 分分割の廃止

**Files:**
- Modify: `characterchat/chat/repository.py:9-17`, `characterchat/chat/controller.py`（先頭の docstring）
- Test: `tests/test_sessions.py`

**Interfaces:**
- Produces: `needs_new_session(last_activity_ms: int | None, now: int, gap_seconds: float | None = None) -> bool`。`SESSION_GAP_SECONDS` は削除。

- [ ] **Step 1: Write the failing tests** in `tests/test_sessions.py`（`ControllerTest` と同じ setUp を使う `SessionContinuityTest`）:
  - `test_no_gap_by_default`: `needs_new_session(0, 10**12)` が False。
  - `test_missing_activity_needs_session`: `needs_new_session(None, 1)` が True。
  - `test_explicit_gap_still_splits`: `needs_new_session(0, 30*60*1000 + 1, gap_seconds=30*60)` が True、`needs_new_session(0, 30*60*1000, gap_seconds=30*60)` が False。
  - `test_session_survives_two_hours_idle`: セッションを `now_ms() - 2*3600*1000` で開始・発言させ、`ChatController(c)` を新規生成 → `state.session_id` がそのセッションで、続けて `send("x")` しても `session_id` が変わらない。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_sessions -v` → FAIL（`gap_seconds` を受け付けない／2 時間で分割される）。
- [ ] **Step 3: Implement** 上記シグネチャで `repository.needs_new_session` を書き換え、`SESSION_GAP_SECONDS` を削除。`controller.py` の docstring の「30-minute gap」記述を「会話は『新しい会話』かキャラ切り替えまで続く」に直す（呼び出し側は引数なしのままでよい）。`recorder.py` の `BACKOFF_MAX` は触らない。
- [ ] **Step 4: Run** `python3 -m unittest discover -s tests -t .` → 全件 PASS。
- [ ] **Step 5: Commit**（このとき設計書・本計画 `docs/superpowers/` も同じコミットに含める）

```bash
git add characterchat/chat tests/test_sessions.py docs/superpowers
git commit -m "feat(chat): stop splitting sessions after 30 minutes idle"
```

---

### Task 2: DB スキーマとアップグレード

**Files:**
- Modify: `characterchat/data/db.py`（`SCHEMA`、`Database.__init__`）
- Test: `tests/test_db_upgrade.py`

**Interfaces:**
- Produces: テーブル `attachments(id INTEGER PK AUTOINCREMENT, messageId INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE, ordinal INTEGER NOT NULL, path TEXT NOT NULL, mimeType TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL)` と索引 `index_attachments_message(messageId)`。`sessions.branchedFromSessionId INTEGER`、`sessions.branchedFromMessageId INTEGER`（どちらも NULL 可）。`Database._upgrade()`（冪等）。

- [ ] **Step 1: Write the failing tests**（一時ファイルの DB を使う）:
  - `test_legacy_database_is_upgraded_keeping_data`: 旧スキーマ（`sessions` に 2 列がないもの。テスト内に旧 `CREATE TABLE sessions ...` と `messages` の SQL を定数で持つ）の DB を作り 1 会話 1 メッセージを入れて閉じる → `Database(path)` で開く → 行が残り、`branchedFromSessionId` が None、`UPDATE sessions SET branchedFromSessionId = 1` が通る。
  - `test_upgrade_is_idempotent`: 同じファイルを 3 回続けて開いても例外なし、列が重複しない（`PRAGMA table_info(sessions)` で各列 1 つ）。
  - `test_fresh_database_has_branch_columns_and_attachments`: `Database()`（メモリ）に `attachments` と 2 列がある。
  - `test_attachments_cascade_with_message`: メッセージを DELETE すると `attachments` の行も消える。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_db_upgrade -v` → FAIL。
- [ ] **Step 3: Implement** `SCHEMA` に `attachments` と索引、`sessions` の新 2 列を追加。`Database.__init__` で `executescript(SCHEMA)` の直後に `_upgrade()` を呼ぶ。`_upgrade` は `PRAGMA table_info(sessions)` の列名を見て、無い列だけ `ALTER TABLE sessions ADD COLUMN <name> INTEGER` を実行する。
- [ ] **Step 4: Run** 全テスト → PASS。
- [ ] **Step 5: Commit** `feat(data): attachments table and branch columns with in-place upgrade`

---

### Task 3: LLM の画像対応

**Files:**
- Modify: `characterchat/llm/types.py`, `anthropic.py`, `gemini.py`, `openai_compat.py`, `registry.py`
- Test: `tests/test_llm_images.py`

**Interfaces:**
- Produces: `LlmImage(mime_type: str, data_base64: str)`（frozen dataclass、`types.py`）。`User(text: str, images: tuple = ())`。`Capabilities(streaming, tools, images: bool = False)`。全プロバイダーの実クライアントは `images=True`（`SAKANA_CAPABILITIES` も `images=True`）。
- Wire 形式（クライアントの `_body` の出力）:
  - Anthropic: user メッセージの content ブロックは、画像ごとに `{"type":"image","source":{"type":"base64","media_type":mime,"data":b64}}`、その後に `{"type":"text","text":...}`（text が空で画像があるときは text ブロックを省く）。画像なしは従来どおり。
  - Gemini: parts は画像ごとに `{"inline_data":{"mime_type":mime,"data":b64}}`、その後 `{"text":...}`（同じく空なら省く）。
  - OpenAI 互換: 画像があるときだけ `content` を配列 `[{"type":"image_url","image_url":{"url":"data:<mime>;base64,<b64>"}}, ..., {"type":"text","text":...}]`（text が空なら省く）。画像なしは文字列のまま。

- [ ] **Step 1: Write the failing tests**（各クライアントの `_body(LlmRequest("m","sys",(User("見て",(LlmImage("image/jpeg","QUJD"),)),)))` の出力を上記の形と `assertEqual`）:
  - `test_anthropic_image_then_text`, `test_anthropic_image_only_omits_text_block`
  - `test_gemini_inline_data_then_text`, `test_gemini_image_only`
  - `test_openai_content_array_with_image`, `test_openai_text_only_stays_string`（既存形式が不変）
  - `test_real_clients_declare_images`: `ProviderRegistry` の 4 プロバイダー全部で `client.capabilities.images` が True（`MemorySecretStore` にダミーキーを入れて生成）。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_llm_images -v` → FAIL。
- [ ] **Step 3: Implement** 上記の型とシリアライズ。`Capabilities` の既存の位置引数呼び出し（`Capabilities(True, True)`）は壊さない。
- [ ] **Step 4: Run** 全テスト → PASS。
- [ ] **Step 5: Commit** `feat(llm): image parts in user messages and an images capability`

---

### Task 4: 添付ファイルと履歴の写真

**Files:**
- Create: `characterchat/chat/photo_text.py`, `characterchat/chat/attachments.py`
- Modify: `characterchat/chat/repository.py`, `characterchat/container.py`（`ChatRepository(self.db, AttachmentFiles(...))`）
- Test: `tests/test_attachments.py`、既存テストの `ChatRepository(db)` 呼び出しを新シグネチャに更新

**Interfaces:**
- `photo_text.placeholder(count: int, text: str) -> str`: count==0 → text、text 空 → `[写真{n}枚]`、他 → `[写真{n}枚] {text}`。
- `attachments.py`:
  - `@dataclass(frozen=True) NewAttachment(path: str, mime_type: str, width: int, height: int)` / `AttachmentRow(id, path, mime_type, width, height)`
  - `AttachmentFiles(root: str)`: `.root`、`full_path(name) -> str`（`name` は裸のファイル名のみ許可、それ以外は `ValueError`）、`read(name) -> bytes`、`copy(name) -> str`（新 UUID 名で複製して返す）、`delete(name)`（無くても例外にしない）、`list() -> list[str]`、`mtime_ms(name) -> int`（無ければ 0）。`root` は初回書き込み時に作る。
- `repository.py`:
  - `ChatRepository(db, files: AttachmentFiles)`
  - `MessageRow` に `attachments: tuple = ()`（`AttachmentRow` のタプル、`ordinal` 順）。`SessionRow` に `branched_from_session_id: int = None`。
  - `append(session_id, role, text, emotion, now, llm_label=None, attachments=())` — `attachments: Sequence[NewAttachment]`。メッセージと添付を 1 トランザクションで挿入。セッションが無い／削除済みなら何もしない（添付ファイルは消さない）。
  - `load_images(attachments: Sequence[NewAttachment]) -> list[LlmImage]` — 読めないファイルは黙って飛ばす。
  - `to_history(session_id, images_allowed: bool = False, recent_image_turns: int = 2) -> list` — 設計どおり: `images_allowed` のとき直近 `recent_image_turns` 個のユーザーメッセージだけ実画像、他と、画像が 1 枚も読めなかった写真付きメッセージは `User(placeholder(n, text))`。
  - `delete_local(session_id)` — 添付パスを先に集め、トランザクション後にファイルを削除（失敗は無視）。
  - `sweep_orphan_attachments(older_than_ms: int) -> None` — どのメッセージも参照せず、`mtime_ms < older_than_ms` のファイルを削除。

- [ ] **Step 1: Write the failing tests**（`tests/test_attachments.py`。一時ディレクトリに実ファイルを作る）:
  - `test_placeholder_forms`: `placeholder(0,"a")=="a"`, `placeholder(2,"")=="[写真2枚]"`, `placeholder(1,"どう？")=="[写真1枚] どう？"`
  - `test_append_with_photos_roundtrip`: `append(..., attachments=[NewAttachment("a.jpg","image/jpeg",10,20)])` → `messages()[0].attachments[0].path == "a.jpg"`、`width==10`。
  - `test_to_history_sends_only_recent_user_turns_as_images`: 写真付きユーザーメッセージ 4 個（間にアシスタント）→ `to_history(sid, True)` の User のうち画像を持つのは直近 2 個だけ、残り 2 個は `text == "[写真1枚]"`（`images == ()`）。
  - `test_to_history_without_image_support_uses_placeholders`: `images_allowed=False` で全部プレースホルダー。
  - `test_missing_photo_file_becomes_placeholder`（Review Focus 1）: 参照先ファイルを削除してから `to_history(sid, True)` → 例外なし、`User("[写真1枚] 本文")`。
  - `test_delete_local_removes_files`: ファイルが消え、DB の `attachments` も空。
  - `test_files_reject_path_traversal`: `files.read("../x")` が `ValueError`。
  - `test_sweep_removes_only_unreferenced_old_files`: 参照中・新しいファイルは残り、参照なしで古いものだけ消える。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_attachments -v` → FAIL。
- [ ] **Step 3: Implement** 上記。`_session` / `_message` マッパーは新フィールドを埋める（`branchedFromSessionId` 列は Task 2 で存在）。`messages()` は添付を 1 クエリでまとめて取り N+1 にしない。`container.py` は `AttachmentFiles(os.path.join(self.data_root, "attachments"))` を作り `self.attachments` として公開する。
- [ ] **Step 4: Run** 全テスト → PASS。
- [ ] **Step 5: Commit** `feat(chat): store photo attachments with messages and thin them out in history`

---

### Task 5: 写真の取り込み（GdkPixbuf）

**Files:**
- Create: `characterchat/chat/photos.py`
- Modify: `characterchat/container.py`（`self.photos = PhotoImporter(self.attachments)`）
- Test: `tests/test_photos.py`

**Interfaces:**
- Consumes: `AttachmentFiles`, `NewAttachment`（Task 4）。
- Produces: `target_size(width: int, height: int, max_long: int = 1568) -> tuple[int, int]`（拡大しない、各辺は最小 1）。`PhotoImporter(files: AttachmentFiles)`: `import_file(path: str) -> NewAttachment | None`（読めなければ None。出力は `files.root/<uuid>.jpg`、`mime_type="image/jpeg"`、幅高さは書き出した画像のもの）、`discard(a: NewAttachment) -> None`。

- [ ] **Step 1: Write the failing tests**（テスト内で GdkPixbuf で元画像を生成して保存）:
  - `test_target_size`: `(3000,1000)→(1568,523)`、`(800,600)→(800,600)`、`(1,5000)→(1,1568)` 付近（長辺 1568、短辺は最小 1）。
  - `test_import_downscales_and_converts_to_jpeg`: 3000x1000 の PNG → 戻り値の `width==1568`・`height==523`、出力ファイルが存在し JPEG としてデコードできる。
  - `test_small_image_is_not_upscaled`: 40x20 → 40x20。
  - `test_exif_orientation_applied_and_exif_removed`: テスト内ヘルパで 40x20 の JPEG の SOI 直後に Orientation=6 の EXIF APP1（`ff e1 <len> "Exif\0\0"` + リトルエンディアン TIFF ヘッダ + IFD0 にタグ 0x0112, type 3, count 1, value 6）を差し込む → import 結果は `width==20`・`height==40`、出力バイト列に `b"Exif"` を含まない。
  - `test_not_an_image_returns_none_and_leaves_nothing`（Review Focus 2）: テキストファイル、0 バイトのファイル、存在しないパス → すべて None、`files.list()` が空。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_photos -v` → FAIL。
- [ ] **Step 3: Implement** — `GdkPixbuf.Pixbuf.new_from_file` → `apply_embedded_orientation()` → `target_size` に従い `scale_simple(..., INTERP_BILINEAR)` → `savev(out, "jpeg", ["quality"], ["85"])`（このセーバーは EXIF を書かない。`orientation` オプションは無効なので使わない）。例外は全部握って None、失敗時は部分ファイルを消す。`gi.require_version("GdkPixbuf", "2.0")`。
- [ ] **Step 4: Run** 全テスト → PASS。
- [ ] **Step 5: Commit** `feat(chat): import photos as downscaled, exif-free JPEGs`

---

### Task 6: 写真付き送信（エンジン・コントローラ）

**Files:**
- Modify: `characterchat/chat/engine.py`, `characterchat/chat/controller.py`
- Test: `tests/test_controller.py`（追記。`FakeLlm` に `capabilities = Capabilities(True, True, True)` と受け取った `req` の記録を追加）

**Interfaces:**
- Consumes: `LlmImage`, `User(text, images)`, `Capabilities.images`（Task 3）; `ChatRepository.append/to_history/load_images`, `PhotoImporter.import_file/discard`, `placeholder`（Task 4–5）。
- Produces:
  - `ChatEngine.send(character, history, user_text, model, cancel=None, images=())` — 最後のユーザーメッセージを `User(user_text, tuple(images))` にする。
  - `ChatState` に `draft_photos: tuple = ()`（`NewAttachment`）。
  - `ChatError` に `photo_hint: bool = False`。
  - `ChatController`:
    - `MAX_PHOTOS = 4`
    - `photos_supported() -> bool` — 選択中 LLM のクライアントがあり `capabilities.images` が True。
    - `add_photos(paths: Sequence[str], on_done=None) -> None` — ワーカースレッドで取り込み、下書きに追加（合計 `MAX_PHOTOS` まで。超過分は取り込まない）。`on_done(added: int, unreadable: int, over_limit: bool)` を UI スレッドで呼ぶ。
    - `remove_photo(index: int) -> None`（ファイルも消す）
    - `send(text)` — テキストも下書き写真も空なら無視。下書き写真があって `photos_supported()` が False なら送らず `ChatError(None, "いまのモデル（<プロバイダー名>）は画像に対応していません", False)`（下書きは残す）。送れたら下書きを空にする（ファイルはメッセージのものになる）。
    - `retry_without_photos() -> None` — 直前に失敗したターンを、全履歴と当該ターンの写真を `[写真N枚]` に置き換えて再実行（保存済みメッセージ・添付は変えない）。
  - 失敗時: 写真付きターンが `LlmException.kind == OTHER` で失敗したら `ChatError(kind, "いまのモデルは画像に対応していないかもしれません", True, photo_hint=True)`。
  - Notion 記録: `recorder.on_turn_complete` に渡すユーザー文は `placeholder(写真枚数, text)`。

- [ ] **Step 1: Write the failing tests**:
  - `test_photo_message_sends_images_and_stores_attachments`: 一時 JPEG を `add_photos` → `send("これ")` → FakeLlm が受けた最後の `User` が `images` 1 個（`mime_type=="image/jpeg"`）と `text=="これ"`。`state.messages[0].attachments` が 1 件。`state.draft_photos == ()`。
  - `test_photo_only_send_is_allowed`: テキスト空でも写真 1 枚で送れる。
  - `test_add_photos_caps_at_four`: 6 枚渡す → `draft_photos` は 4、`on_done(added=4, unreadable=0, over_limit=True)`。
  - `test_unreadable_photo_reported`: 画像でないファイル 1 + 画像 1 → `on_done(1, 1, False)`。
  - `test_unsupported_provider_blocks_photo_send`: `capabilities.images=False` の FakeLlm → `send` が LLM を呼ばず、`error.message` が「いまのモデル（OpenAI）は画像に対応していません」、`draft_photos` は残る。
  - `test_old_photos_are_placeholders_in_history`: 写真付きターンを 4 回送った後の 5 回目のリクエストで、画像を持つ `User` は直近 2 履歴＋今回だけ。
  - `test_retry_keeps_same_photos`: 1 回目 `LlmException(NETWORK)` → `retry()` の 2 回目も同じ画像が送られ、ユーザーメッセージは 1 つのまま。
  - `test_photo_request_400_offers_retry_without_photos`: `LlmException(OTHER, ...)` → `error.photo_hint` が True・文言一致。`retry_without_photos()` 後の FakeLlm リクエストの全 `User` が `images == ()` で、写真付きのものは `[写真N枚]` 形式。保存済みメッセージの添付は変わらない。
  - `test_memory_receives_photo_placeholder`: `recorder.on_turn_complete` をスタブして、渡されたユーザー文が `"[写真1枚] これ"`。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_controller -v` → FAIL。
- [ ] **Step 3: Implement**。`_Turn` に `photos`（`NewAttachment` のタプル）と `images`（`LlmImage` のリスト）を持たせ、`retry()` は同じ値で再実行する。`send` は `to_history(row.id, images_allowed)` を読んでから append する（既存の順序を保つ）。`add_photos` は `run_async` で取り込み、状態更新は `on_main`。
- [ ] **Step 4: Run** 全テスト → PASS。
- [ ] **Step 5: Commit** `feat(chat): send photos with a turn, with unsupported-model handling`

---

### Task 7: 編集して分岐

**Files:**
- Modify: `characterchat/chat/repository.py`, `characterchat/chat/controller.py`
- Test: `tests/test_branch.py`

**Interfaces:**
- Consumes: Task 4 の `AttachmentFiles.copy`、Task 6 の `send` / 下書き写真。
- Produces:
  - `ChatRepository.branch(source_session_id: int, at_message_id: int, now: int) -> SessionRow` — 元が存在し未削除で、`at_message_id` がそのセッションのユーザーメッセージのとき、新セッション（同キャラ・同タイトル・`branchedFromSessionId` / `branchedFromMessageId` 設定、`notionPageId` なし）を作り、対象より前のメッセージを `createdAt`・`emotion`・`llmLabel` ごとコピー、添付は新ファイルに複製。不正な指定は `ValueError`。1 トランザクション。失敗時は複製したファイルを消す。写真が全部複製できなかったユーザーメッセージは本文を `placeholder(元の枚数, 本文)` にして添付なしで残す。コミット後は複製ファイルを消さない。
  - `ChatRepository.copy_attachments_for_draft(message_id: int) -> list[NewAttachment]` — 編集下書き用に複製（無いファイルは飛ばす）。
  - `ChatState.branch_message_id: int = None`。
  - `ChatController.begin_branch_edit(message_id: int) -> str | None` — 応答待ち中・自分のメッセージでない・未知の ID は None。成功なら元のテキストを返し、下書き写真を元の写真の複製で置き換え、`branch_message_id` を設定。
  - `ChatController.cancel_branch_edit() -> None` — 下書き写真（ファイルも）と `branch_message_id` を捨てる。
  - `send(text)` — `branch_message_id` があれば、`branch()` で新セッションを作って `session_id` / `messages` を切り替え、通常の送信フロー（履歴はコピー済みメッセージから）。送信後 `branch_message_id` は None。元の会話は変更しない。
  - `SessionRow.branched_from_session_id` は一覧の「（分岐）」表示用（Task 4 で追加済み）。

- [ ] **Step 1: Write the failing tests**:
  - `test_branch_copies_messages_before_target`: u1,a1,u2,a2,u3 の会話の u2 で分岐 → 新セッションは [u1,a1] のコピー（`emotion` / `llm_label` / `created_at` 保持）、元は 5 件のまま。`branched_from_session_id == 元`。
  - `test_branch_copies_photo_files_independently`（Review Focus 4）: u1 に写真 → 分岐 → 新旧の `path` が異なり両方のファイルが存在。元を `delete_local` しても新セッションの写真が残り、新セッションを消しても元の写真が残る。
  - `test_branch_with_lost_photo_keeps_placeholder`（Review Focus 3）: u1 の写真ファイルを消してから u2 で分岐 → コピーされた u1 は添付なし・本文が `[写真1枚] …`。
  - `test_branch_rejects_assistant_or_unknown_message`: アシスタントのメッセージ ID・別セッションの ID・削除済みセッション → `ValueError`、DB に新セッションができない。
  - `test_branch_edit_flow`（コントローラ）: 送信済みの会話で `begin_branch_edit(u2.id)` → 元テキストが返り `draft_photos` が複製、`branch_message_id` が設定 → `send("直した")` → `state.session_id` が新セッションに変わり、メッセージは [u1,a1,"直した",返事]、元セッションは不変。
  - `test_cancel_branch_edit_discards_draft_files`: 複製ファイルが消え、`branch_message_id` が None。
  - `test_begin_branch_edit_blocked_while_busy`: `busy` 中は None。
- [ ] **Step 2: Run** `python3 -m unittest tests.test_branch -v` → FAIL。
- [ ] **Step 3: Implement**（`branch` はトランザクション内で行を挿入し、ファイル複製はその前に行って失敗時に掃除する）。
- [ ] **Step 4: Run** 全テスト → PASS。
- [ ] **Step 5: Commit** `feat(chat): edit a sent message and continue it as a branch`

---

### Task 8: UI

GTK のウィジェットは自動テストしない。コントローラの API（Task 6–7）を描画・配線するだけにする。

**Files:**
- Modify: `characterchat/ui/chat_page.py`, `characterchat/ui/sessions_page.py`, `characterchat/ui/style.css`
- Create: `characterchat/ui/photo_viewer.py`

**Interfaces:**
- Consumes: `ChatController.add_photos / remove_photo / photos_supported / retry_without_photos / begin_branch_edit / cancel_branch_edit`、`ChatState.draft_photos / branch_message_id`、`ChatError.photo_hint`、`MessageRow.attachments`、`AttachmentFiles.full_path`、`SessionRow.branched_from_session_id`。
- Produces: `PhotoViewer`（`Gtk.Window` 派生または `Adw.Dialog`）: `PhotoViewer(parent, image_path)` — 画像を全体表示し、クリック／Esc／「閉じる」で閉じる。

- [ ] **Step 1: 入力欄**（`ChatPage`）— 入力行の左に 📎 ボタン（ツールチップ `写真を添付`、アイコン `mail-attachment-symbolic`）。クリックで `Gtk.FileDialog.open_multiple`（画像フィルタ）→ 選んだパスを `ctl.add_photos(paths, on_done)`。`on_done` でトースト: `unreadable > 0` なら `この写真は読み込めませんでした`、`over_limit` なら `写真は1回に4枚までです（最初の4枚を使います）`。`ctl.photos_supported()` が False のとき 📎 に `dim-label` を付け、クリックは `いまのモデル（<プロバイダー名>）は画像に対応していません` をトースト表示するだけでダイアログを開かない。
- [ ] **Step 2: サムネイル行** — 入力欄の上に `draft_photos` のサムネイル（高さ 64px 程度）を並べ、各サムネイルに ✕ ボタン（ツールチップ `写真を外す`、`ctl.remove_photo(i)`）。`render()` で `draft_photos` が空なら行を非表示。送信は `_send` を「テキストも写真も空なら何もしない」に変更。
- [ ] **Step 3: 吹き出し** — `_bubble` をユーザーメッセージの添付に対応させる: 写真が 1 枚なら大きめ、2〜4 枚は 2 列のグリッド（`Gtk.Picture` + `content_fit=COVER`、角丸）をテキストの上に置く。画像はファイルが読めなければ代替アイコンを出し、例外を出さない。写真クリックで `PhotoViewer`。`_rebuild_history` のキャッシュキーに添付の有無を含める。
- [ ] **Step 4: メッセージメニュー** — ユーザー吹き出しにも右クリック／長押しメニューを付け、`コピー`（テキストのみ）と `編集して分岐` を出す（アシスタントは従来どおり コピー／報告）。`編集して分岐` は `ctl.busy` 中は無効。選ぶと `text = ctl.begin_branch_edit(id)` を入力欄へ入れる。
- [ ] **Step 5: 分岐バナー** — `state.branch_message_id` があるとき入力欄の上に `✎ 分岐して送信（元の会話は残ります）` と ✕（ツールチップ `分岐をやめる`）のバナーを出す。✕ は `ctl.cancel_branch_edit()` して入力欄を空にする。
- [ ] **Step 6: 写真なし再送** — エラーバナーに `写真なしで送り直す` ボタンを追加し、`error.photo_hint` のときだけ表示、`ctl.retry_without_photos()` を呼ぶ。
- [ ] **Step 7: 会話一覧** — `sessions_page.py` の行タイトルに、`branched_from_session_id` があれば末尾へ `（分岐）` を付ける。
- [ ] **Step 8: Verify** — `python3 -m py_compile characterchat/ui/*.py` が通る。可能なら開発環境でアプリを起動し、`docs/manual-checks.md`（Task 9）の項目を実機で確認する。
- [ ] **Step 9: Commit** `feat(ui): attach photos, show them in bubbles, edit-and-branch`

---

### Task 9: 配線・掃除・ドキュメント

**Files:**
- Modify: `characterchat/container.py`, `README.md`
- Create: `docs/manual-checks.md`
- Test: `tests/test_attachments.py`（追記）

**Interfaces:**
- Consumes: `ChatRepository.sweep_orphan_attachments`（Task 4）。

- [ ] **Step 1: Write the failing test** `test_container_sweeps_orphans_on_start`: 一時 `data_root` の `attachments/` に古い mtime（`os.utime`）の孤立ファイルと新しい孤立ファイルを置いて `AppContainer(..., data_root=tmp)` を作り、少し待つと古い方だけ消える。
- [ ] **Step 2: Run** → FAIL。
- [ ] **Step 3: Implement** コンテナ生成時に `run_async(lambda: self.chats.sweep_orphan_attachments(now_ms() - 3600*1000))`（1 時間より新しいファイルは取り込み中の下書きかもしれないので消さない）。README の「主な機能」に写真添付・編集して分岐・「会話は新しい会話まで続く」を足し、「未対応」に「カメラで撮る」を追記。`docs/manual-checks.md` に次を書く: 写真 1 枚・複数枚・5 枚以上選択、画像でないファイル選択、吹き出し表示と拡大、4 プロバイダー（Sakana 含む）で写真に反応、非対応モデルでの 📎、400 時の「写真なしで送り直す」、分岐（元が残る・一覧に（分岐））、旧版で作った DB のあるデータでの起動、2 時間以上放置後も会話が続くこと。
- [ ] **Step 4: Run** `python3 -m unittest discover -s tests -t .` → 全件 PASS。
- [ ] **Step 5: Commit** `feat(chat): sweep orphan attachments on start; docs for photos and branching`

---

## Self-Review

- **Spec coverage:** 30 分廃止 → Task 1 / 写真（取り込み・保存・LLM・履歴・UI・Notion）→ Task 3–6, 8 / 分岐 → Task 7–8 / DB アップグレード → Task 2 / 孤立ファイル掃除・README・手動確認 → Task 9 / 非ゴール（カメラ）→ README に明記（Task 9）。
- **Android の差異メモ:** 設計書は「直近 3 ユーザーターン」、Android 実装は履歴の直近 2＋今回の 1 を実画像にしている。本計画は実装側（合計 3）に合わせた。
- **Type consistency:** `NewAttachment(path, mime_type, width, height)` / `AttachmentRow(id, path, mime_type, width, height)` / `LlmImage(mime_type, data_base64)` / `placeholder(count, text)` / `needs_new_session(..., gap_seconds=None)` を全タスクで同名で使用。
- **Proportion:** UI 以外はテスト名と assert 内容で決め、本体コードは書いていない。
