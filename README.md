# Character Chat for Linux（MMDキャラクターとおしゃべり・Flatpak版）

`../android-chatapp` と同じ機能を持つ Linux デスクトップ版です（音声モードを除く）。GTK 4 / libadwaita + Python（PyGObject）で
UI とロジックを書き直し、MMD 描画は Android 版と同じ C++ レンダラー（Saba / Bullet / glm / stb）を `libmmdchat.so` として
GtkGLArea（OpenGL ES 3.0）上で動かしています。

## 主な機能（Android 版と同等）

- キャラクター管理: PMXフォルダ取り込み、待機VMD（複数をマージ）、性格・口調、感情ごとのモーフ/アクションVMD、表示位置、
  モデルのモーフ名からの自動当てはめ
- チャット: ストリーミング表示、`[emotion:xxx]` タグによる表情・動作（0.3秒クロスフェード、5秒後に通常へ）、
  上ほど透明になる履歴（上へスクロールで読書モード）、会話履歴の一覧・再開・削除、返事のコピー/報告（メール作成）
- LLM: OpenAI互換 / Anthropic / Gemini / Sakana。会話中に切り替え可能。ツール呼び出しループ（最大8ラウンド）
- 背景: 画像・動画（ミュート・ループ・cover）・標準グラデーション
- 記憶（任意）: Notion MCP（OAuth + PKCE + 動的クライアント登録）で専用DBに1セッション1ページの要約を追記。送信キュー
  （SQLite）と指数バックオフ再送。AI の Notion 操作は専用DB内の検索・閲覧・作成・更新だけに制限（Android 版と同じ審査ロジック）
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
- システムプロンプトに現在の日時を入れ、モデルが今日の日付を推測しないようにしています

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
Notion へのログイン完了と記録・読み返し（Android 版の README と同じく Notion の応答形式は実機未検証）。

## プライバシー

開発者のサーバーはありません。会話は選んだ LLM プロバイダーへ、要約は（接続した場合のみ）指定した Notion DB へ送られます。
APIキーとトークンはキーリングに保存し、ログには出しません。分析・広告・クラッシュ送信はありません。
