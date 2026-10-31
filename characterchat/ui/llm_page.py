"""LLM settings: API key per provider, connection test, model selection, and which LLM the chat uses."""

from gi.repository import Adw, Gtk

from ..llm.registry import EMPTY, ILLEGAL_CHARACTER, PROVIDERS, TOO_LONG, is_valid_model_name, provider_label
from ..llm.types import INVALID_KEY, NETWORK, RATE_LIMIT
from ..util import run_async
from .common import button, clear, confirm, form_dialog, label, page, vbox

KEY_ERRORS = {EMPTY: "キーを入力してください",
              ILLEGAL_CHARACTER: "キーに空白・改行・全角文字などは使えません（半角の英数字と記号のみ）",
              TOO_LONG: "キーが長すぎます（512文字まで）"}
FAIL = {INVALID_KEY: "失敗: キーが無効です", NETWORK: "失敗: 通信エラーです", RATE_LIMIT: "失敗: リクエストが多すぎます"}


class LlmPage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        self.page = page("LLM設定", "llm", self.box)
        self.status = {}
        self.models = {}
        self.refresh()

    def refresh(self):
        clear(self.box)
        statuses = self.c.llm_settings.key_statuses()
        sel = self.c.settings.llm_selection()
        remembered = self.c.settings.llm_models()
        for p in PROVIDERS:
            self.box.append(self._provider(p, statuses[p], sel, remembered.get(p, "")))

    def _provider(self, p, masked, sel, remembered):
        in_use = sel is not None and sel[0] == p
        group = Adw.PreferencesGroup(title=provider_label(p), description="使用中" if in_use else None)
        key_row = Adw.ActionRow(title="APIキー", subtitle=masked or "未設定")
        key_row.add_suffix(button("キーを変更" if masked else "キーを設定", lambda: self._key_dialog(p), valign=Gtk.Align.CENTER))
        if masked:
            key_row.add_suffix(button("削除", lambda: confirm(
                self.win, "キーを削除しますか？", f"{provider_label(p)} のAPIキーをこの端末から削除します。", "削除",
                lambda: run_async(lambda: self.c.llm_settings.clear_key(p), lambda _: self.refresh())),
                "destructive-action", valign=Gtk.Align.CENTER))
        group.add(key_row)

        test_row = Adw.ActionRow(title="接続テスト", subtitle=self.status.get(p, ""))
        test_row.add_suffix(button("接続テスト", lambda: self._test(p, test_row), valign=Gtk.Align.CENTER))
        group.add(test_row)

        model_row = Adw.EntryRow(title="モデル名", text=(sel[1] if in_use else remembered) or "")
        pick = Gtk.MenuButton(label="モデルを選択", valign=Gtk.Align.CENTER)
        pop = Gtk.Popover()
        pick.set_popover(pop)
        pick.connect("notify::active", lambda b, _: b.get_active() and self._fill_models(p, pop, model_row))
        model_row.add_suffix(pick)
        group.add(model_row)

        use_row = Adw.ActionRow(title="このLLMを使う")
        use_row.add_suffix(button("使用中" if in_use else "使用する", lambda: self._use(p, model_row.get_text()),
                                  "suggested-action", valign=Gtk.Align.CENTER, sensitive=bool(masked)))
        group.add(use_row)
        return group

    def _key_dialog(self, p):
        entry = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text="APIキーを貼り付け", hexpand=True)
        err = label("", "error")

        def save():
            raw = entry.get_text()

            def done(r):
                kind, v = r
                if kind == "saved":
                    d.close()
                    self.refresh()
                elif kind == "invalid":
                    err.set_label(KEY_ERRORS.get(v, "キーを保存できませんでした"))
                else:
                    err.set_label("キーを保存できませんでした")

            run_async(lambda: self.c.llm_settings.save_key(p, raw), done)

        d = form_dialog(self.win, f"{provider_label(p)} のAPIキー", [entry, err], "保存", save)
        entry.connect("activate", lambda *_: save())

    def _test(self, p, row):
        row.set_subtitle("確認中…")

        def done(r):
            kind, v = r
            if kind == "ok":
                self.models[p] = v
                text = f"成功: モデル {len(v)} 件"
            elif kind == "nokey":
                text = "キーが未設定です"
            else:
                text = FAIL.get(v, "失敗: サーバーエラーです")
            self.status[p] = text
            row.set_subtitle(text)

        run_async(lambda: self.c.llm_settings.fetch_models(p), done)

    def _fill_models(self, p, pop, entry_row):
        box = vbox(2)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=360, propagate_natural_height=True)
        sw.set_child(box)
        pop.set_child(sw)

        def show(models):
            clear(box)
            if not models:
                box.append(label("一覧を取得できませんでした。モデル名を直接入力してください", "dim-label", max_width_chars=40))
                return
            for m in models:
                def pick(m=m):
                    entry_row.set_text(m)
                    pop.popdown()

                box.append(button(m, pick, "flat"))

        if p in self.models:
            show(self.models[p])
            return
        box.append(label("取得中…", "dim-label"))

        def done(r):
            models = r[1] if r[0] == "ok" else []
            if r[0] == "ok":
                self.models[p] = models
            show(models)

        run_async(lambda: self.c.llm_settings.fetch_models(p), done)

    def _use(self, p, model):
        model = model.strip()
        if not model:
            self.win.toast("モデルを選んでから「使用する」を押してください")
            return
        if not is_valid_model_name(model):
            self.win.toast("モデル名に使えるのは半角英数字と . _ : / - のみ（128文字まで）です")
            return
        self.c.llm_settings.select(p, model)
        self.refresh()
