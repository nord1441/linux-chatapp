"""Chat screen (layout B): character full-window behind a translucent chat. Every bubble shares one adjustable
transparency (settings); scrolling up enters a reading mode (dark scrim, wider bubbles) that lasts until "back to latest" or a send."""

import os
import urllib.parse

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from ..chat.controller import NO_LLM, llm_choice_label  # noqa: E402
from ..util import on_main  # noqa: E402
from ..llm.registry import provider_label  # noqa: E402
from ..llm.types import INVALID_KEY  # noqa: E402
from .photo_viewer import PhotoViewer  # noqa: E402

SCRIM_ALPHA = 0.55
READING_ENTER_PX = 24
THUMB_SIZE = 64
BUBBLE_CHARS = 48
# Reading mode: the thread may use the whole width (over the character), so bubbles may be wider too.
READING_BUBBLE_CHARS = 110
BRANCH_BANNER = "✎ 分岐して送信（元の会話は残ります）"


class ChatPage(Adw.NavigationPage):
    def __init__(self, window, controller, avatar):
        super().__init__(title="Character Chat", tag="chat")
        self.win = window
        self.ctl = controller
        self.reading = False
        self._last_count = -1
        self._rendered_key = None
        self._rendered_stream = ""
        self._stream_bubble = None
        self._stream_label = None
        self._thumb_key = None
        self._labels = []
        self._bubble_css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self._bubble_css,
                                                   Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self._apply_transparency()
        self.ctl.c.settings.changed.connect(lambda k: on_main(self._on_setting, k))

        overlay = Gtk.Overlay()
        overlay.set_child(avatar)
        self.scrim = Gtk.Box(hexpand=True, vexpand=True, can_target=False, css_classes=["scrim"], opacity=0.0)
        overlay.add_overlay(self.scrim)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        overlay.add_overlay(root)
        root.append(self._build_topbar())

        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.END,
                                margin_start=12, margin_end=12, margin_top=8, margin_bottom=8)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.scroller.set_child(self.list_box)
        self.scroller.get_vadjustment().connect("value-changed", self._on_scrolled)
        self.scroller.get_vadjustment().connect("changed", self._on_adjustment_changed)
        history = Gtk.Overlay(vexpand=True)
        history.set_child(self.scroller)
        self.back_to_latest = Gtk.Button(label="最新へ戻る", halign=Gtk.Align.CENTER, valign=Gtk.Align.END, margin_bottom=8,
                                         css_classes=["pill", "suggested-action"], visible=False)
        self.back_to_latest.connect("clicked", lambda *_: self._scroll_to_bottom())
        history.add_overlay(self.back_to_latest)
        root.append(history)

        self.status = Gtk.Label(css_classes=["status-chip"], halign=Gtk.Align.START, margin_start=12, visible=False)
        root.append(self.status)
        self.error_box = Gtk.Box(spacing=6, css_classes=["error-banner"], margin_start=12, margin_end=12, visible=False)
        self.error_label = Gtk.Label(wrap=True, hexpand=True, xalign=0)
        self.retry_btn = Gtk.Button(label="再試行")
        self.retry_btn.connect("clicked", lambda *_: self.ctl.retry())
        self.nophoto_btn = Gtk.Button(label="写真なしで送り直す")
        self.nophoto_btn.connect("clicked", lambda *_: self.ctl.retry_without_photos())
        self.settings_btn = Gtk.Button(label="設定を開く")
        self.settings_btn.connect("clicked", lambda *_: self.win.open_settings())
        close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="エラーを閉じる", css_classes=["flat"])
        close.connect("clicked", lambda *_: self.ctl.dismiss_error())
        for w in (self.error_label, self.retry_btn, self.nophoto_btn, self.settings_btn, close):
            self.error_box.append(w)
        root.append(self.error_box)

        self.branch_banner = Gtk.Box(spacing=6, css_classes=["branch-banner"], margin_start=12, margin_end=12, visible=False)
        self.branch_banner.append(Gtk.Label(label=BRANCH_BANNER, hexpand=True, xalign=0, wrap=True))
        cancel_branch = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="分岐をやめる", css_classes=["flat"])
        cancel_branch.connect("clicked", lambda *_: self._cancel_branch())
        self.branch_banner.append(cancel_branch)
        root.append(self.branch_banner)
        self.thumbs = Gtk.Box(spacing=6, css_classes=["thumb-row"], visible=False)
        root.append(self.thumbs)

        input_row = Gtk.Box(spacing=6, css_classes=["input-row"])
        self.attach_btn = Gtk.Button(icon_name="mail-attachment-symbolic", tooltip_text="写真を添付", css_classes=["flat", "circular"])
        self.attach_btn.connect("clicked", lambda *_: self._attach())
        input_row.append(self.attach_btn)
        self.entry = Gtk.Entry(placeholder_text="メッセージ", hexpand=True)
        self.entry.connect("activate", lambda *_: self._send())
        self.send_btn = Gtk.Button(icon_name="mail-send-symbolic", tooltip_text="送信", css_classes=["suggested-action", "circular"])
        self.send_btn.connect("clicked", lambda *_: self._send())
        input_row.append(self.entry)
        input_row.append(self.send_btn)
        root.append(input_row)

        self.set_child(overlay)
        self.ctl.changed.connect(lambda s: self.render())
        self.render()

    # ---- top bar ----------------------------------------------------------------------------------------------

    def _build_topbar(self):
        bar = Gtk.Box(spacing=4, css_classes=["topbar"])
        sessions = Gtk.Button(icon_name="open-menu-symbolic", tooltip_text="会話履歴を開く", css_classes=["flat"])
        sessions.connect("clicked", lambda *_: self.win.open_sessions())
        bar.append(sessions)
        self.char_btn = Gtk.MenuButton(tooltip_text="キャラクターを切り替える", css_classes=["flat"])
        self.char_label = Gtk.Label(ellipsize=3, max_width_chars=10)
        self.char_btn.set_child(self.char_label)
        self.char_pop = Gtk.Popover()
        self.char_btn.set_popover(self.char_pop)
        self.char_btn.connect("notify::active", lambda b, _: b.get_active() and self._fill_characters())
        bar.append(self.char_btn)
        self.presence = Gtk.Label(label="●", css_classes=["presence"], visible=False)
        bar.append(self.presence)
        spacer = Gtk.Box(hexpand=True)
        bar.append(spacer)
        self.llm_btn = Gtk.MenuButton(tooltip_text="LLMを切り替える", css_classes=["flat"])
        self.llm_label = Gtk.Label(ellipsize=3, max_width_chars=16)
        self.llm_btn.set_child(self.llm_label)
        self.llm_pop = Gtk.Popover()
        self.llm_btn.set_popover(self.llm_pop)
        self.llm_btn.connect("notify::active", lambda b, _: b.get_active() and self._fill_llms())
        bar.append(self.llm_btn)
        new = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="新しい会話", css_classes=["flat"])
        new.connect("clicked", lambda *_: self.ctl.new_conversation())
        bar.append(new)
        settings = Gtk.Button(icon_name="emblem-system-symbolic", tooltip_text="設定", css_classes=["flat"])
        settings.connect("clicked", lambda *_: self.win.open_settings())
        bar.append(settings)
        # The chat has no header bar: the top bar doubles as the title bar (drag to move, double-click to
        # maximize) and carries the window buttons.
        bar.append(Gtk.WindowControls(side=Gtk.PackType.END))
        handle = Gtk.WindowHandle()
        handle.set_child(bar)
        return handle

    def _menu_list(self, pop, items):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for label, active, cb in items:
            b = Gtk.Button(css_classes=["flat"])
            lbl = Gtk.Label(label=("✓ " if active else "　") + label, xalign=0)
            b.set_child(lbl)

            def clicked(_b, cb=cb):
                pop.popdown()
                cb()

            b.connect("clicked", clicked)
            box.append(b)
        pop.set_child(box)

    def _fill_characters(self):
        s = self.ctl.state
        items = [(c.display_name, s.character is not None and c.id == s.character.id,
                  lambda cid=c.id: self.ctl.switch_character(cid)) for c in s.characters]
        if not items:
            items = [("キャラクターを追加してください", False, self.win.open_characters)]
        self._menu_list(self.char_pop, items)

    def _fill_llms(self):
        s = self.ctl.state
        choices = self.ctl.c.llm_settings.choices()
        items = [(llm_choice_label(sel), sel == s.llm, lambda sel=sel: self.ctl.switch_llm(sel)) for sel in choices]
        items.append(("設定で変更", False, self.win.open_llm_settings))
        self._menu_list(self.llm_pop, items)

    def _apply_transparency(self):
        a = 1.0 - self.ctl.c.settings.history_transparency()
        self._bubble_css.load_from_string(
            f".bubble-user {{ background-color: alpha(@accent_bg_color, {a:.2f}); }}\n"
            f".bubble-assistant {{ background-color: alpha(@window_bg_color, {a:.2f}); }}\n")

    def _on_setting(self, key):
        if key == "history.transparency":
            self._apply_transparency()
        elif key == "reply.delayed":
            self.render()

    # ---- rendering --------------------------------------------------------------------------------------------

    def render(self):
        s = self.ctl.state
        self.char_label.set_label((s.character.display_name if s.character else "キャラクター") + " ▾")
        self.llm_label.set_label((llm_choice_label(s.llm) if s.llm else "LLM") + " ▾")
        self.llm_btn.set_tooltip_text(llm_choice_label(s.llm) if s.llm else "LLMを切り替える")
        self._render_composer(s)
        ids = tuple(m.id for m in s.messages)
        if ids != self._rendered_key:
            self._rendered_key = ids
            self._rendered_stream = s.streaming_text
            self._rebuild_history(s)
        elif s.streaming_text != self._rendered_stream:
            self._rendered_stream = s.streaming_text
            self._update_streaming(s)  # only the growing reply changes: photo bubbles are not rebuilt per delta
        chip = s.tool_status if (s.tool_status and s.tool_status.strip()) else ("入力中…" if s.typing else "")
        self.status.set_visible(bool(chip))
        self.status.set_label(chip)
        delayed = self.ctl.c.settings.delayed_reply_enabled()
        self.presence.set_visible(delayed and s.character is not None)
        self.presence.set_tooltip_text("オンライン" if s.online else "オフライン")
        for cls, on in (("online", s.online), ("offline", not s.online)):
            (self.presence.add_css_class if on else self.presence.remove_css_class)(cls)
        if s.error is not None:
            self.error_label.set_label(s.error.message)
            self.retry_btn.set_visible(s.error.can_retry)
            self.nophoto_btn.set_visible(s.error.photo_hint)
            self.settings_btn.set_visible(s.error.kind == INVALID_KEY or s.llm is None or s.character is None)
        self.error_box.set_visible(s.error is not None)
        self.send_btn.set_sensitive(self._can_send(s))

    def _render_composer(self, s):
        supported = self.ctl.photos_supported()
        if supported:
            self.attach_btn.remove_css_class("dim-label")
        else:
            self.attach_btn.add_css_class("dim-label")
        self.branch_banner.set_visible(s.branch_message_id is not None)
        key = tuple(a.path for a in s.draft_photos)
        if key == self._thumb_key:
            return
        self._thumb_key = key
        child = self.thumbs.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.thumbs.remove(child)
            child = nxt
        for i, a in enumerate(s.draft_photos):
            pic = self._picture(a.path, THUMB_SIZE, THUMB_SIZE)
            ov = Gtk.Overlay()
            ov.set_child(pic)
            rm = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="写真を外す", halign=Gtk.Align.END,
                            valign=Gtk.Align.START, css_classes=["circular", "osd"])
            rm.connect("clicked", lambda *_a, i=i: self.ctl.remove_photo(i))
            ov.add_overlay(rm)
            self.thumbs.append(ov)
        self.thumbs.set_visible(bool(s.draft_photos))

    def _picture(self, name, w, h):
        """A cropped, rounded thumbnail of an attachment file; a placeholder icon when the file is gone."""
        path = self.ctl.c.attachments.full_path(name)
        if not os.path.isfile(path):
            return Gtk.Image(icon_name="image-missing-symbolic", pixel_size=min(w, h) // 2, width_request=w, height_request=h,
                             css_classes=["photo"])
        pic = Gtk.Picture.new_for_filename(path)
        pic.set_content_fit(Gtk.ContentFit.COVER)
        pic.set_can_shrink(True)
        pic.set_size_request(w, h)
        pic.set_overflow(Gtk.Overflow.HIDDEN)
        pic.add_css_class("photo")
        return pic

    def _attach(self):
        s = self.ctl.state
        if s.llm is None:
            return self.win.toast(NO_LLM)
        if not self.ctl.photos_supported():
            return self.win.toast(f"いまのモデル（{provider_label(s.llm[0])}）は画像に対応していません")
        flt = Gtk.FileFilter()
        flt.set_name("画像")
        flt.add_mime_type("image/*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dialog = Gtk.FileDialog(title="写真を選ぶ", filters=filters, default_filter=flt)
        dialog.open_multiple(self.win, None, self._files_chosen)

    def _files_chosen(self, dialog, result):
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # cancelled
        paths = [f.get_path() for f in (files.get_item(i) for i in range(files.get_n_items())) if f is not None and f.get_path()]

        def done(added, unreadable, over_limit):
            if unreadable:
                self.win.toast("この写真は読み込めませんでした")
            if over_limit:
                self.win.toast("写真は1回に4枚までです（最初の4枚を使います）")

        self.ctl.add_photos(paths, done)

    def _cancel_branch(self):
        self.ctl.cancel_branch_edit()
        self.entry.set_text("")

    def _rebuild_history(self, s):
        child = self.list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.list_box.remove(child)
            child = nxt
        self._labels = []
        for m in s.messages:
            self.list_box.append(self._bubble(m.text, m.role == "user", m))
        self._stream_bubble = self._stream_label = None
        self._update_streaming(s)

    def _update_streaming(self, s):
        if not s.streaming_text:
            if self._stream_bubble is not None:
                self.list_box.remove(self._stream_bubble)
                self._stream_bubble = self._stream_label = None
        elif self._stream_bubble is None:
            self._stream_bubble = self._bubble(s.streaming_text, False, None)
            self._stream_label = self._stream_bubble.get_last_child()
            self.list_box.append(self._stream_bubble)
        else:
            self._stream_label.set_label(s.streaming_text)
        if not self.reading:
            GLib.idle_add(self._scroll_to_bottom)

    def _bubble(self, text, is_user, message):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      css_classes=["bubble", "bubble-user" if is_user else "bubble-assistant"],
                      halign=Gtk.Align.END if is_user else Gtk.Align.START)
        atts = message.attachments if message is not None else ()
        if atts:
            box.append(self._photo_grid(atts))
        if text or not atts:
            lbl = Gtk.Label(label=text, wrap=True, wrap_mode=2, xalign=0,
                            max_width_chars=READING_BUBBLE_CHARS if self.reading else BUBBLE_CHARS)
            self._labels.append(lbl)
            box.append(lbl)
        if message is not None:
            for gesture in (Gtk.GestureClick(button=3), Gtk.GestureLongPress()):
                gesture.connect("pressed", lambda *_a, w=box, m=message: self._message_menu(w, m))
                box.add_controller(gesture)
        return box

    def _photo_grid(self, atts):
        grid = Gtk.Grid(row_spacing=4, column_spacing=4)
        single = len(atts) == 1
        for i, a in enumerate(atts):
            pic = self._picture(a.path, 220 if single else 130, 165 if single else 98)
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, name=a.path: self._open_photo(name))
            pic.add_controller(click)
            grid.attach(pic, i % 2, i // 2, 1, 1)
        return grid

    def _open_photo(self, name):
        path = self.ctl.c.attachments.full_path(name)
        if os.path.isfile(path):
            PhotoViewer(self.win, path).present()

    def _message_menu(self, widget, message):
        pop = Gtk.Popover()
        pop.set_parent(widget)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        copy = Gtk.Button(label="コピー", css_classes=["flat"])

        def do_copy(*_):
            pop.popdown()
            widget.get_clipboard().set(message.text)
            self.win.toast("コピーしました")

        copy.connect("clicked", do_copy)
        box.append(copy)
        if message.role == "assistant":
            report = Gtk.Button(label="報告", css_classes=["flat"])

            def do_report(*_):
                pop.popdown()
                draft = self.ctl.report(message.id)
                if draft is None:
                    self.win.toast("この返事は報告できません")
                    return
                to, subject, body = draft
                uri = f"mailto:{urllib.parse.quote(to)}?subject={urllib.parse.quote(subject)}&body={urllib.parse.quote(body)}"
                Gtk.UriLauncher.new(uri).launch(self.win, None, lambda l, r: self._launched(l, r))

            report.connect("clicked", do_report)
            box.append(report)
        else:
            branch = Gtk.Button(label="編集して分岐", css_classes=["flat"], sensitive=not self.ctl.state.busy)

            def do_branch(*_):
                pop.popdown()
                text = self.ctl.begin_branch_edit(message.id)
                if text is None:
                    self.win.toast("いまは分岐できません")
                    return
                self.entry.set_text(text)
                self.entry.grab_focus()
                self.entry.set_position(-1)

            branch.connect("clicked", do_branch)
            box.append(branch)
        pop.set_child(box)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    def _launched(self, launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error:
            self.win.toast("メールアプリが見つかりません")

    # ---- scrolling / reading mode -----------------------------------------------------------------------------

    def _distance_from_bottom(self):
        adj = self.scroller.get_vadjustment()
        return adj.get_upper() - adj.get_page_size() - adj.get_value()

    def _on_scrolled(self, adj):
        d = self._distance_from_bottom()
        if not self.reading and d > READING_ENTER_PX:
            self._set_reading(True)
        # Reading mode is sticky: reaching the bottom does not leave it (only "back to latest" or a send does).

    def _on_adjustment_changed(self, adj):
        if not self.reading:
            adj.set_value(adj.get_upper() - adj.get_page_size())

    def _set_reading(self, on):
        self.reading = on
        for lbl in self._labels:
            lbl.set_max_width_chars(READING_BUBBLE_CHARS if on else BUBBLE_CHARS)
        self.scrim.set_opacity(SCRIM_ALPHA if on else 0.0)
        self.back_to_latest.set_visible(on)

    def _scroll_to_bottom(self):
        adj = self.scroller.get_vadjustment()
        adj.set_value(adj.get_upper() - adj.get_page_size())
        if self.reading:
            self._set_reading(False)
        return False

    @staticmethod
    def _can_send(s):
        return not s.busy or (s.waiting and s.branch_message_id is None)  # while the character is away more can be sent

    def _send(self):
        text = self.entry.get_text()
        s = self.ctl.state
        if (not text.strip() and not s.draft_photos) or not self._can_send(s):
            return
        if s.draft_photos and s.llm is not None and not self.ctl.photos_supported():
            return self.win.toast(f"いまのモデル（{provider_label(s.llm[0])}）は画像に対応していません")
        if self.ctl.send(text):
            self.entry.set_text("")
