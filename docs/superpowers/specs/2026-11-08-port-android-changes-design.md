# Android 版の追加機能・修正を Linux 版へ反映する設計

日付: 2026-11-08

## 意図

linux-chatapp は android-chatapp のクローンとして作られた（10/31 時点の android `main` = `682351f` がコピー元と推定）。
その後 Android 版には `feat/voice-mode` ブランチ（`origin/feat/voice-mode`、`447bca2`。`main` には未マージ）で次の変更が入った。
Linux 版でも同等の機能・挙動にしたい。

1. 30 分アイドルでのセッション分割をやめた（`0f07c01`）
2. 写真の添付（カメラ／ギャラリー、縮小、LLM へ画像送信、吹き出し表示）
3. 「編集して分岐」（送信済みメッセージを直して別会話として続ける）
4. 上記に付随する修正（分岐時の写真コピー、読み込めない写真の扱い、下書き保持 など。Android 固有のものは対象外）

**仕様の正本は Android 側の設計書**:
`android-chatapp` の `feat/voice-mode` ブランチ上の
`docs/superpowers/specs/2026-11-03-photos-and-branching-design.md`
（`git show 447bca2:docs/superpowers/specs/2026-11-03-photos-and-branching-design.md`）。
ここに書いた Linux 固有の置き換え以外は、その設計書のゴール／非ゴール／アンチゴール／LLM 送信仕様／分岐仕様に従う。
実装の参照は同ブランチの `ChatRepository.kt`, `PhotoImporter.kt`, `ChatViewModel.kt`, `*Client.kt` とそのテスト。

## ゴール

- Linux 版で Android 版と同等の挙動になる（下記の置き換えを除く）。
- 既存ユーザーデータ（`~/.var/app/uk.nordtek.CharacterChat/data/characterchat/characterchat.db`）を壊さずにアップグレードできる。
- 既存のユニットテスト（`python3 -m unittest discover -s tests -t .`、GTK 不要）が通り、新機能のロジックにもテストが付く。

## 非ゴール

- 「カメラで撮る」（Linux デスクトップに標準のカメラ撮影の仕組みがないため。音声モードと同様に未対応とし、README の「未対応」に追記）。
- 音声モード（従来どおり対象外）。
- ドラッグ＆ドロップ／クリップボード貼り付けでの写真追加（要望が出たら別途）。
- Android 版の `main` 側にある変更の再確認（コピー元以前の変更は反映済みとみなす）。

## アンチゴール（動いても失敗とみなすもの）

Android 設計書のものに加えて:

- アップグレードで既存の会話・メッセージが消える／DB が開けなくなる。
- 分岐操作で元の会話が変わる。
- 画像非対応プロバイダーに画像を送って API エラーになる。

## 1. 30 分分割の廃止

- `characterchat/chat/repository.py` の `SESSION_GAP_SECONDS = 30 * 60` と `needs_new_session` を、間隔を省略可能（既定は分割しない）にする。
- 会話が切れるのは「新しい会話」とキャラ切り替えのときだけ。間隔を明示的に渡せば従来どおり分割できる（Android 版 `SessionPolicy(gap=None)` と同じ）。
- `controller.py` の起動時の「直近セッションを続ける」判定と送信時の再判定は、間隔なしなら常に継続になる。
- 注意: `memory/recorder.py` の `BACKOFF_MAX = 30 * 60` は再送バックオフで無関係。触らない。
- テスト（`tests/test_controller.py` ほか）を新しい挙動に更新する。

## 2. 写真の添付

Android 設計書の「設計 — 写真」に従い、Linux 固有の点だけ以下のとおり置き換える。

- **取り込み**: 入力欄横の 📎 → ファイル選択ダイアログ（`Gtk.FileDialog`、複数選択、画像フィルタ、最大 4 枚）。上限超過は先頭 4 枚を採用して通知。
- **縮小・再圧縮**: 長辺 1568px 以内、JPEG 品質 85、向きを反映して回転、EXIF は書き出さない。**GdkPixbuf を使う**（Pillow など新規依存は追加しない。判断: 私の案）。読めない写真は 1 枚だけ弾いて「この写真は読み込めませんでした」を表示。
- **保存先**: `data/characterchat/attachments/<uuid>.jpg`（Flatpak 内ではデータディレクトリ配下）。メッセージ／会話の削除時にファイルも消す。孤立ファイルは起動時に掃除する。
- **DB**: 新テーブル `attachments`（`id`, `messageId` FK CASCADE, `ordinal`, `path`（相対）, `mimeType`, `width`, `height`）。メッセージと添付は 1 トランザクションで挿入。
- **LLM**: `llm/types.py` の `User` に画像（`LlmImage(mime_type, base64)`）を持たせ、`Capabilities` に `images` を追加。Anthropic／Gemini／OpenAI 互換（Sakana 含む）のシリアライズ、画像なしのときは従来形式のままにする点、直近 3 ユーザーターンだけ実画像で他は `[写真N枚]` に置換、画像非対応プロバイダー時の事前停止、400 系での「写真なしで送り直す」はすべて Android 設計書どおり。
- **UI**（`ui/chat_page.py` ほか）: 入力欄上のサムネイル（✕ で外す）、写真だけの送信可、吹き出しにグリッド表示（1 枚は大きく、2〜4 枚は 2 列）、クリックで拡大表示、📎 が非対応時は薄く表示しクリックで「いまのモデル（<プロバイダー名>）は画像に対応していません」。「コピー」はテキストのみ。
- **Notion 記憶**: 写真は送らない。要約に渡すユーザー文は `[写真N枚] <テキスト>`。
- `retry` で同じ写真を再送できること。

## 3. 編集して分岐

Android 設計書の「設計 — 編集して分岐」に従う。Linux での操作面:

- 自分のメッセージの右クリック（または既存のメッセージメニュー）に「編集して分岐」を追加。応答待ち中は無効。
- 選ぶと入力欄に元の文と写真が入り、「分岐して送信（元の会話は残ります） ✕」を表示。✕ で解除。
- 送信で 1 トランザクション: 新セッション作成（同キャラ、`branchedFromSessionId` / `branchedFromMessageId`、タイトル引き継ぎ）、編集対象より前のメッセージをコピー（`createdAt`・`emotion`・`llmLabel` 保持、添付は新ファイルに複製）。画面を新セッションに切り替えて通常送信。元の会話は不変。分岐の分岐も可。
- 会話一覧に「（分岐）」表示。Notion は分岐後のターンだけを新ページに記録。

## 4. DB のアップグレード（Linux 固有・重要）

Android 版は未リリースを理由に「マイグレーションなしでスキーマ直接更新」としているが、**Linux 版には実データがある**（上記パスの DB が使用中）。そのため:

- `characterchat/data/db.py` は `CREATE TABLE IF NOT EXISTS` なので、`attachments` テーブルは `SCHEMA` に足すだけで既存 DB にも作られる。
- `sessions` への列追加（`branchedFromSessionId`, `branchedFromMessageId`）は、起動時に `PRAGMA table_info(sessions)` で不足を調べて `ALTER TABLE ... ADD COLUMN`（NULL 許可）する冪等な処理を `Database.__init__` に入れる。新規 DB も同じ経路で整合させる。（判断: 私の案）
- 既存 DB に対するアップグレードのテスト（旧スキーマの DB を作って開き、データが残り新列が使えること）を書く。

## 制約・前提

- GTK 4 / libadwaita + Python（PyGObject）。ロジックは GTK 非依存でユニットテスト可能に保つ（既存方針）。
- Flatpak 内で動くこと。画像の選択は `Gtk.FileDialog`（ポータル経由）で、追加のファイルシステム権限を要求しない。
- 新規の外部依存を足さない。
- 文言は日本語（既存 UI に合わせる）。

## 実装者に任せること

- ファイル構成（`chat/` 配下の新モジュール分割、サムネイル／拡大表示ウィジェットの作り）
- 文言の最終調整
- 孤立ファイル掃除のタイミング
- Android 側の付随修正（上記 4）のうち Linux でも必要なものの取捨

## 確認

- 自動: `python3 -m unittest discover -s tests -t .`（クライアントの画像シリアライズ、履歴の写真間引き、分岐コピー、DB アップグレード、30 分の挙動）。
- 手動（実機 Flatpak）: 写真選択・複数枚・拡大表示、4 プロバイダーで写真に反応（Sakana 含む）、分岐、既存データを持った状態でのアップグレード。
