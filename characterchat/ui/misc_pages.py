"""Background, licenses and the first-run guide."""

import os
import time

from gi.repository import Adw, Gio, GLib, Gtk

from .. import APP_NAME, VERSION, paths
from ..character import AssetImportError, TOO_LARGE, UNSUPPORTED
from ..util import run_async
from .common import button, clear, label, page, vbox


class BackgroundPage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        self.page = page("背景", "background", self.box)
        self.busy = False
        self.refresh()

    def refresh(self):
        clear(self.box)
        g = Adw.PreferencesGroup(title="現在の背景")
        bg = self.c.settings.background()
        if bg is None:
            g.add(Adw.ActionRow(title="標準のグラデーション"))
        else:
            g.add(Adw.ActionRow(title=("動画" if bg[1] == "VIDEO" else "画像"), subtitle=os.path.basename(bg[0])))
        self.box.append(g)
        row = Gtk.Box(spacing=8)
        row.append(button("読み込み中…" if self.busy else "画像または動画を選ぶ", self._pick, "suggested-action", sensitive=not self.busy))
        row.append(button("標準の背景に戻す", self._reset, sensitive=not self.busy and bg is not None))
        self.box.append(row)
        self.box.append(label("選んだ画像・動画はアプリ内にコピーされます。", "dim-label"))

    def _pick(self):
        f = Gtk.FileFilter(name="画像・動画")
        f.add_mime_type("image/*")
        f.add_mime_type("video/*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        d = Gtk.FileDialog(title="画像または動画を選ぶ", filters=filters)

        def chosen(dlg, res):
            try:
                file = dlg.open_finish(res)
            except GLib.Error:
                return
            path = file.get_path() if file else None
            if not path:
                return
            self.busy = True
            self.refresh()

            def fail(e):
                self.busy = False
                err = getattr(e, "error", None)
                self.win.toast({UNSUPPORTED: "対応していないファイルです",
                                TOO_LARGE: "ファイルが大きすぎます（画像30MB・動画200MBまで）"}.get(err, "読み込みに失敗しました"))
                self.refresh()

            def done(_):
                self.busy = False
                self.refresh()

            run_async(lambda: self.c.background_manager.set_from_file(path), done, fail)

        d.open(self.win, None, chosen)

    def _reset(self):
        run_async(self.c.background_manager.reset, lambda _: self.refresh())


def licenses_page():
    box = vbox(12)
    box.append(label(f"{APP_NAME} バージョン {VERSION}", "title-3"))
    box.append(label("このアプリが使用するオープンソース", "heading"))
    box.append(label("GTK 4 / libadwaita / PyGObject（LGPL-2.1-or-later）\nPython（PSF License）\nlibepoxy（MIT）\n"
                     "Saba・Bullet Physics・glm・spdlog・stb_image（下記）"))
    box.append(label("ネイティブライブラリ等", "heading"))
    try:
        with open(paths.resource_path("THIRD_PARTY_LICENSES.txt"), encoding="utf-8") as f:
            text = f.read(500_000)
    except OSError:
        text = "ライセンス文書を読み込めませんでした"
    view = Gtk.Label(label=text, wrap=True, xalign=0, selectable=True, css_classes=["monospace", "caption"])
    box.append(view)
    return page("ライセンス", "licenses", box)


class OnboardingPage:
    """Consent notice, then a checklist: character -> LLM key -> Notion (optional)."""

    NOTICE = ("会話の内容は、選んだAIサービス（OpenAI / Sakana / Anthropic / Google / FastMetal）のサーバーに送信されます。"
              "Notionを使う場合は、要約がNotionに保存されます。APIキーはこのPCのキーリングに暗号化して保存され、開発者には送られません。"
              "モデルやモーションなどのデータはアプリに含まれていません。ご自身が利用できるものを取り込んでください。")

    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        self.page = page("はじめに", "onboarding", self.box)
        self.status = (False, False, False)
        self.page.connect("showing", lambda *_: self.reload())
        self.reload()

    def reload(self):
        run_async(self.c.onboarding_status, self._apply)
        self.refresh()

    def _apply(self, st):
        self.status = st
        self.refresh()

    def refresh(self):
        clear(self.box)
        consented = self.c.settings.consent_accepted_at() is not None
        g = Adw.PreferencesGroup(title="データの扱いについて")
        g.add(Adw.ActionRow(subtitle=self.NOTICE))
        self.box.append(g)
        if consented:
            self.box.append(label("同意済みです", "success"))
        else:
            self.box.append(button("同意して始める", self._consent, "suggested-action", halign=Gtk.Align.START))
        g = Adw.PreferencesGroup(title="準備のチェックリスト",
                                 description=None if consented else "上の内容に同意すると、各項目を設定できます。")
        steps = [("キャラクターを取り込む", "モデルやモーションを取り込んで、キャラクターを作ります。", self.status[0], self.win.open_characters),
                 ("LLMのAPIキーを設定する", "会話に使うAIサービスのAPIキーとモデルを選びます。", self.status[1], self.win.open_llm_settings),
                 ("Notionに接続する（任意）", "会話の要約をNotionに記録します。つながなくてもチャットはできます。", self.status[2],
                  self.win.open_notion_settings)]
        for title, desc, done, cb in steps:
            row = Adw.ActionRow(title=title, subtitle=desc, activatable=consented, sensitive=consented)
            row.add_suffix(label("✓ 完了" if done else "未完了", "success" if done else "dim-label", wrap=False))
            row.connect("activated", lambda *_a, cb=cb: cb())
            g.add(row)
        self.box.append(g)
        r = Gtk.Box(spacing=8)
        r.append(button("はじめる", self._done, "suggested-action", sensitive=consented))
        r.append(button("あとで設定する", self._done, sensitive=consented))
        self.box.append(r)

    def _consent(self):
        self.c.settings.set_consent_accepted_at(int(time.time() * 1000))
        self.refresh()

    def _done(self):
        self.c.settings.set_onboarding_done(True)
        self.win.pop_to_chat()
