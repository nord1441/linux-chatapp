# Character Chat for Linux（MMDキャラクターとおしゃべり・Flatpak版）

`../android-chatapp` と同じ機能を持つ Linux デスクトップ版です（音声モードを除く）。GTK 4 / libadwaita + Python（PyGObject）で
UI とロジックを書き直し、MMD 描画は Android 版と同じ C++ レンダラー（Saba / Bullet / glm / stb）を `libmmdchat.so` として
GtkGLArea（OpenGL ES 3.0）上で動かしています。

## 主な機能（Android 版と同等）

- キャラクター管理: PMXフォルダ取り込み、待機VMD（複数をマージ）、性格・口調、感情ごとのモーフ/アクションVMD、表示位置、
  モデルのモーフ名からの自動当てはめ
- チャット: ストリーミング表示、`[emotion:xxx]` タグによる表情・動作（0.3秒クロスフェード、5秒後に通常へ）、
  上ほど透明になる履歴（上へスクロールで読書モード。「最新へ戻る」か送信するまで下端でも解除されません）、会話履歴（キャラクターを選んでから、その会話を一覧・再開・削除。「新しい会話」は選んだキャラクターで開始）、返事のコピー/報告（メール作成）
- LLM: OpenAI互換 / Anthropic / Gemini / Sakana / FastMetal。会話中に切り替え可能。ツール呼び出しループ（最大8ラウンド）
- 背景: 画像・動画（ミュート・ループ・cover）・標準グラデーション
- 記憶（任意）: Notion MCP（OAuth + PKCE + 動的クライアント登録）で専用DBに1セッション1ページの要約を追記。送信キュー
  （SQLite）と指数バックオフ再送。会話中の AI の Notion 操作は専用DB内の検索・閲覧だけに制限（記録の書き込みはアプリが行います。Android 版と同じ審査ロジック）
- 会話のバックアップと自動の取り込み（任意・初期オフ）: 設定 → Notion → 「会話のバックアップ」。会話の全文を、記憶とは別の
  Notion のバックアップ用データベースに1セッション1ページで保存します。他の端末は同じデータベースを設定すれば、他の端末で進んだ会話を
  **同じ会話（同じ同期ID・同じ Notion ページ）として自動で取り込み**ます。2台が別々に続けた場合は、先に Notion へ書いた方が優先され、
  もう一方の続きは別の分岐の会話として残ります。取り込めない会話は「バックアップから復元」で手動で取り込めます。
  Android 版と同じ形式なので、同じバックアップ用データベースを Android 版と共有できます。確認の間隔は、ウィンドウがアクティブな間は約20秒おき
  （エラー・レート制限では最大5分まで延びます）、アプリは動いているがウィンドウが非アクティブな間は15分おき、アプリを閉じている間は確認しません
- MCP: Notion 以外の HTTP MCP サーバーも追加可能（なし / Bearer / OAuth、ツールごとのオン/オフ）
- オンボーディング: 同意 → キャラ取り込み → LLMキー → Notion（任意）

- 写真の添付: 入力欄の 📎 から画像ファイルを選んで送信（複数可・最大4枚）。長辺1568pxに縮小したJPEG（EXIFなし）で保存し、
  直近の会話の写真だけをLLMへ画像として送ります。画像に対応しないモデルでは 📎 が薄く表示されます
- 編集して分岐: 自分のメッセージのメニューから「編集して分岐」。元の会話は残したまま、直した内容を別の会話として続けます
  （会話履歴には「（分岐）」と表示）
- 会話は「新しい会話」を押すかキャラクターを切り替えるまで続きます（時間経過では分割しません）

- 返事を遅らせる（設定のチャット欄・初期オフ）: 0〜2分ほど待ってから返事します。待っている間に送った発言はまとめて答え、
  会話を離れても待ちは続き、再起動しても（表示中の会話だけ）残り時間を引き継ぎます。名前の横の点がオンライン（緑）/オフライン（赤）、
  生成中は「入力中…」と出ます
- 履歴の透明度: 吹き出しは年齢でフェードせず、設定のスライダーで決めた同じ透明度で表示します。上へスクロールすると
  読み取りモード（暗い幕）になり、吹き出しの幅も広がります
- 写真ビューアの「保存」: 写真を好きな場所に保存して他でも使えます（「名前を付けて保存」）
- キャラクターカード: キャラクターの設定とモデル・モーションを1枚のPNGに埋め込んで書き出し（編集・追加画面）、PNGを選ぶだけで
  新しいキャラクターとして取り込み（キャラクター一覧）。Android 版と同じ形式で、相互に取り込めます。APIキー・会話履歴・背景は入りません。
  カードの絵は名前入りの無地で、キャラクターの描画は入りません（Linux 版にはオフスクリーン描画がないため）。
  SNS などで画像が再圧縮されるとデータが失われるので、ファイルのまま渡してください。モデル・モーションの利用規約の確認は書き出す人の責任です
- 現在の日時を最後の発言の先頭に付けて送り、モデルが今日の日付を推測しないようにしています（システムプロンプトは毎回同じにして、プロンプトキャッシュが効くようにしています）

未対応: 音声会話モード（Linux には標準の音声認識がないため）、写真の「カメラで撮る」（標準のカメラ撮影の仕組みがないため）。

## Linux 版での置き換え

| Android | Linux |
|---|---|
| Jetpack Compose | GTK 4 + libadwaita（`characterchat/ui/`） |
| Room / DataStore | SQLite（`characterchat.db`） / JSON（`settings.json`） |
| Android Keystore | libsecret（Flatpak内では Secret portal、なければ Secret Service: GNOME Keyring / KWallet） |
| WorkManager | バックグラウンドスレッド（30秒〜30分の指数バックオフ） |
| Custom Tabs + intent-filter | 既定のブラウザ + `x-scheme-handler/uk.nordtek.characterchat`（デスクトップファイルで登録） |
| SurfaceView + EGL + MediaPlayer | 透明な GtkGLArea を背景ウィジェット（画像 / GtkMediaFile 動画 / CSSグラデーション）の上に重ねる |
| 描画スレッドでのモデル読み込み | PMX解析・物理初期化・VMDマージ・テクスチャ展開をワーカースレッド（GLなし）で行い、GLへのアップロードだけUIスレッド |

データの場所（Flatpak）: `~/.var/app/uk.nordtek.CharacterChat/`（`data/characterchat/` に DB と取り込んだモデル・モーション・背景、
`config/characterchat/settings.json`）。

## ビルドとインストール

必要なもの: `flatpak`、`org.flatpak.Builder`（または `flatpak-builder`）、GNOME 51 SDK。

```sh
flatpak install --user flathub org.gnome.Sdk//51 org.gnome.Platform//51 org.flatpak.Builder
flatpak run org.flatpak.Builder --user --force-clean --install-deps-from=flathub --repo=repo build-dir uk.nordtek.CharacterChat.yml
flatpak --user remote-add --no-gpg-verify --if-not-exists characterchat-local repo
flatpak --user install characterchat-local uk.nordtek.CharacterChat
flatpak run uk.nordtek.CharacterChat
```

配布用の単一ファイル: `flatpak build-bundle repo CharacterChat.flatpak uk.nordtek.CharacterChat`

### 公開（GitHub Pages の独自リポジトリ）

配布物は公開リポジトリ `nord1441/flatpak`（Pages: <https://nord1441.github.io/flatpak/>）に置きます。利用者の入れ方:

```sh
flatpak install --user https://nord1441.github.io/flatpak/CharacterChat.flatpakref
```

公開手順（署名用の GPG 鍵が必要）:

```sh
GPG_KEY=<鍵のフィンガープリント> tools/publish-flatpak.sh
```

`release/site/` に公開内容ができるので、表示されるコマンドで push します。`release/repo/` は次回の差分更新に使うので残してください。
公開側の git 履歴は肥大化を避けるため毎回1コミットに置き換えます（force push）。
署名の秘密鍵を失うと利用者は入れ直しが必要になるので、バックアップしてください。

サードパーティのソース（Saba, Bullet3, glm, spdlog v0.16.3, stb_image）は `native/third_party/` に同梱しているので、
ビルドはオフラインで完結します。

## 開発・テスト

```sh
python3 -m unittest discover -s tests -t .        # ロジックのユニットテスト（GTK不要）
# ネイティブ: Blend.h のテスト（SDK内で）
flatpak run --filesystem=$PWD --command=bash org.gnome.Sdk//51 -c "g++ -std=c++17 -Inative native/test/BlendTest.cpp -o /tmp/bt && /tmp/bt"
# Flatpak を使わずに起動（ネイティブライブラリを別途ビルドした場合）
CHARACTERCHAT_NATIVE_LIB=/path/to/libmmdchat.so python3 -m characterchat
# 動作確認用の最小PMX（箱 + モーフ「笑い」）
python3 tests/tools/make_test_pmx.py /tmp/testmodel
```

開発用の環境変数: `CHARACTERCHAT_DATA_DIR` / `CHARACTERCHAT_CONFIG_DIR`（保存先の変更）、`CHARACTERCHAT_NATIVE_LIB`、
`CHARACTERCHAT_DEBUG_SNAPSHOT=out.png`（起動数秒後にウィンドウをPNGに保存）。

## 確認済み / 未確認

確認済み: ユニットテスト（Python 32件、ネイティブ BlendTest 55項目）、Flatpak のビルドとインストール、サンドボックス内での
キーリング保存（KWallet の Secret portal）、MMD 描画（合成した最小PMX）と背景への透過合成、全設定画面の表示、
OAuth リダイレクト（`uk.nordtek.characterchat://oauth`）が起動中のアプリに届くこと、Notion MCP の OAuth メタデータ取得。

未確認（実アカウント・実素材が必要）: 実際の MMD モデル/モーションでの見た目と物理、各 LLM プロバイダーとの実通信、
Notion へのログイン完了と記録・読み返し（Android 版の README と同じく Notion の応答形式は実機未検証）、
このアプリ自身の OAuth 接続での会話のバックアップ・復元・自動の取り込み（応答形式は Android 版が実際の Notion で確認済みだが、Linux 版の接続では未実施）。

## 既知の制限

- **会話のバックアップ・同期**（Android 版と同じ制限に、Linux 版固有の点を加えています）:
  - **アプリを閉じている間は取り込みません**。Android 版にある、アプリを閉じた後のバックグラウンド取得は Linux 版にはありません。
    アプリが動いていてウィンドウが非アクティブな間は15分おき、アクティブな間は約20秒おき（エラー・レート制限では最大5分）です。
  - Notion には平文で保存されます。Notion 側の共有設定・アクセス権の管理はあなたの責任です。
  - 他の端末の会話は、同じ会話ID・同じ Notion ページを共有して合流します。発言の時刻による混ぜ合わせはなく、食い違いは先着優先＋分岐で扱います。
  - 端末で消した会話は他の端末に伝わらず、確認のたびに復活することもありません（削除は同期しません）。過去のメッセージの編集も同期しません。
  - 取り込んだ発言から記憶（要約）は作りません。返事の生成中の会話には、そのターンが終わるまで他の端末の発言を入れません。
  - 写真はバックアップに含まれません（入力した文字だけが保存され、写真の中身は Notion に送られません。写真だけの発言は空の発言になります）。キャラクターのモデル・モーション・背景は含まれません（キャラクターカードを使ってください）。
  - 上限: 1会話あたり 20,000 件・1件あたり 200,000 文字・1会話の合計 8,000,000 文字。200,000 文字を超える発言は、その長さで切って
    末尾に「…（長すぎるため省略）」を付けて保存します（全文は端末内にだけ残ります）。上限を超えた会話の復元は、取り込まずに理由を表示します。
  - バックアップ用データベースの一覧が5ページ（約500件）を超えると、一覧に出てこない会話は他の端末の続きの取り込みが行われません
    （書き込みは続きます）。2台がそれぞれ別の新しいデータベースへ切り替えて会話ごとに別のページを作ってしまう場合は対象外です。
  - 他の端末の会話が大量にある場合、取り込みは少しずつ進みます（1回の確認で新しい会話は最大5件まで）。
  - バックアップ用データベースを変更すると、バックアップ済みのすべての会話が新しいデータベースに全文コピーされます（古いデータベースのページは残ります）。
  - 「過去の会話もバックアップする」を選ばずにオンにした場合、オンにする前に始まった会話はバックアップされません（すでにページがある会話を除く）。
  - 自動で取り込むのは、最終更新が30日以内で同じ名前のキャラクターがちょうど1体いる会話だけです。それ以外は「バックアップから復元」で取り込みます。
  - この Linux アプリ自身の Notion OAuth 接続でのバックアップは、実際の Notion では未確認です（`docs/manual-checks.md` 参照）。
    バックアップが使う Notion MCP の応答形式は Android 版のスパイクで実際の Notion に対して確認済みです。

## プライバシー

開発者のサーバーはありません。会話は選んだ LLM プロバイダーへ、要約は（接続した場合のみ）指定した Notion DB へ送られます。
APIキーとトークンはキーリングに保存し、ログには出しません。分析・広告・クラッシュ送信はありません。

**会話のバックアップ**（任意・初期オフ）をオンにした場合のみ、会話の**全文**（発言・時刻・役割、セッションのタイトル・日時・キャラ名・LLM名）が、
あなたが指定した別の Notion バックアップ用データベースに**平文**で保存されます（アプリ側での暗号化はありません）。
**AI（LLM）はこのデータベースを読めず**、バックアップの内容が LLM プロバイダーに渡ることもありません。
写真はバックアップに含まれず（入力した文字だけ。写真の中身は Notion に送られません）、キャラクターのモデル・モーション・背景も含まれません。

## ライセンス

MIT License（[LICENSE](LICENSE)）。同梱ライブラリのライセンスは [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt) を参照してください。
