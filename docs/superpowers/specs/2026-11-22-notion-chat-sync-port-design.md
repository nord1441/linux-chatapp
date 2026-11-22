# Notion 会話バックアップ・追いつき同期の Linux 版への反映 設計

## 目的

android-chatapp の `feat/notion-chat-sync`（コミット `e3f0278` まで）で入った「会話の全文の Notion バックアップ」「手動の復元」「他の端末の会話の自動の取り込み（追いつき同期）」を、linux-chatapp に同等の挙動で入れる。

## 正本

挙動の正本は Android 版の次の2つ。**この設計はその差分だけを書く。**書いていないことは Android 版と同じにする（形式、定数、安全基準、食い違いの扱い、鎖、上限、文言の意味）。

- `../android-chatapp/docs/superpowers/specs/2026-11-21-notion-chat-backup-design.md`（復元の節は追記どおり「同じ会話への合流」）
- `../android-chatapp/docs/superpowers/specs/2026-11-21-notion-chat-sync-design.md`
- 実機（実際の Notion）で検証済みの応答形式: `../android-chatapp/docs/superpowers/spikes/2026-11-21-backup-notion-spike.md` と見本 `app/src/test/resources/notion-backup/`。Linux 版は同じ Notion MCP を使うので、再検証はせず見本を流用する。
- 参照実装とそのテスト: `../android-chatapp/app/src/main/kotlin/uk/nordtek/characterchat/memory/backup/*.kt` と `app/src/test/kotlin/.../memory/backup/*Test.kt`

## 互換性（最重要）

Android 版と Linux 版は**同じバックアップDBを共有して相互に同期できる**こと。書き起こしの書式（版、`seq`、行の JSON、鎖のハッシュ、フェンス、分割、`fitText`、固定の列名）は、Android 版とバイト単位で同じにする。Android の `BackupTranscriptTest` の期待値（往復・拒否・鎖）を、そのまま Python のテストの期待値にする。

## Linux 版での置き換え（Android と違う点）

| Android | Linux |
|---|---|
| Room（version 3、`Migration(2,3)`） | SQLite。`Database._upgrade` で `PRAGMA table_info` を見て不足分だけ `ALTER TABLE ADD COLUMN`、新しい表は `CREATE TABLE IF NOT EXISTS`。冪等。 |
| コルーチンと `Mutex` | スレッドと `threading.Lock`。書き込みと pull は同じロックで直列化。UI スレッドで通信しない。 |
| WorkManager（閉じている間 約15分おき） | **閉じている間の取得は行わない**（Flatpak に常駐の仕組みを足さない）。ウィンドウが前面（アクティブ）の間は約20秒おき、アクティブでないが起動している間は約15分おき、終了後は何もしない。README の既知の制限に書く。 |
| `ProcessLifecycleOwner` | `Gtk.Window` の `is-active` の変化 |
| `DataStore` | `settings.json`（既存の `SettingsStore`）。キー `backup.enabled` `backup.databaseId` `backup.notBefore` `backup.pullEnabled`（初期 true）`backup.lastCheckedAt` |
| Compose の設定・復元画面 | libadwaita（`ui/backup_page.py`, `ui/restore_page.py`）。入口は既存の Notion 設定画面。 |
| `NotionText` を通さない | 同じ。`memory/text.py`（要約用の変換）は使わない。 |

## 変えない・やらないこと

- 新しい Notion ツールは足さない。固定の許可リスト（`notion-create-pages` `notion-update-page` `notion-fetch` `notion-query-data-sources` `notion-update-data-source`）だけ。AI のツール定義（`llm_tool_host`）にバックアップDBは出さない。
- 写真はバックアップに含めない（入力した文章だけ）。Android 版の実装と同じ。性格設定は入れない（キャラ名だけ）。
- 閉じている間の取得、通知、プッシュは作らない。
- Linux 版には音声モードがないので、音声関連の配線はない。

## ビルダーに任せること

- Python の構造（モジュールの分け方は計画の File Structure に従う）、スレッドの扱い、UI の見た目。
- Notion の応答を読む細部は、見本ファイルに合わせる。

## 私の判断（利用者に確認してほしい点）

- 閉じている間の15分おきの取得は Linux 版では行わない（アクティブでないが起動中は15分おき）。
- 設定の置き場所は Notion 設定画面の中の「会話のバックアップ」。
- 実機（実際の Notion のアカウントとアプリ自身の OAuth 接続）での確認は、Android 版と同じく出荷前の手動確認に回す（`docs/manual-checks.md`）。
