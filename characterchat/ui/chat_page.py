"""Chat screen (layout B): character full-window behind a translucent chat. The history fades out toward the top
so the face stays visible; scrolling up enters a reading mode (no fade, dark scrim) until back at the bottom."""

import urllib.parse

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, GLib, Graphene, Gsk, Gtk  # noqa: E402

from ..chat.controller import llm_choice_label  # noqa: E402
from ..llm.types import INVALID_KEY  # noqa: E402

# Position (0 = top of the history area, 1 = bottom) -> opacity; the upper part (the face) stays clear.
FADE_STOPS = [(0.0, 0.0), (0.30, 0.0), (0.42, 0.35), (0.55, 1.0), (1.0, 1.0)]
SCRIM_ALPHA = 0.55
READING_ENTER_PX = 24
READING_EXIT_PX = 6


def _rgba(alpha):
    c = Gdk.RGBA()
    c.red = c.green = c.blue = 0.0
    c.alpha = alpha
    return c


class FadeBin(Gtk.Widget):
    """Draws its child through a vertical alpha mask; opaque=1 disables the fade (reading mode)."""

    def __init__(self, child):
        super().__init__(hexpand=True, vexpand=True)
        self.child = child
        child.set_parent(self)
        self.opaque = 0.0

    def set_opaque(self, v):
        if v != self.opaque:
            self.opaque = v
            self.queue_draw()

    def do_measure(self, orientation, for_size):
        return self.child.measure(orientation, for_size)[:2] + (-1, -1)

    def do_size_allocate(self, width, height, baseline):
        self.child.allocate(width, height, baseline, None)

    def do_snapshot(self, snapshot):
        w, h = self.get_width(), self.get_height()
        if self.opaque >= 1.0 or h <= 0:
            self.snapshot_child(self.child, snapshot)
            return
        rect = Graphene.Rect().init(0, 0, w, h)
        snapshot.push_mask(Gsk.MaskMode.ALPHA)
        stops = []
        for pos, a in FADE_STOPS:
            s = Gsk.ColorStop()
            s.offset = pos
            s.color = _rgba(a + (1.0 - a) * self.opaque)
            stops.append(s)
        snapshot.append_linear_gradient(rect, Graphene.Point().init(0, 0), Graphene.Point().init(0, h), stops)
        snapshot.pop()
        self.snapshot_child(self.child, snapshot)
        snapshot.pop()

    def do_dispose(self):
        if self.child is not None:
            self.child.unparent()
            self.child = None


class ChatPage(Adw.NavigationPage):
    def __init__(self, window, controller, avatar):
        super().__init__(title="Character Chat", tag="chat")
        self.win = window
        self.ctl = controller
        self.reading = False
        self._last_count = -1
        self._rendered_key = None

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
        self.fade = FadeBin(self.scroller)
        history = Gtk.Overlay(vexpand=True)
        history.set_child(self.fade)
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
        self.settings_btn = Gtk.Button(label="設定を開く")
        self.settings_btn.connect("clicked", lambda *_: self.win.open_settings())
        close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="エラーを閉じる", css_classes=["flat"])
        close.connect("clicked", lambda *_: self.ctl.dismiss_error())
        for w in (self.error_label, self.retry_btn, self.settings_btn, close):
            self.error_box.append(w)
        root.append(self.error_box)

        input_row = Gtk.Box(spacing=6, css_classes=["input-row"])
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

    # ---- rendering --------------------------------------------------------------------------------------------

    def render(self):
        s = self.ctl.state
        self.char_label.set_label((s.character.display_name if s.character else "キャラクター") + " ▾")
        self.llm_label.set_label((llm_choice_label(s.llm) if s.llm else "LLM") + " ▾")
        self.llm_btn.set_tooltip_text(llm_choice_label(s.llm) if s.llm else "LLMを切り替える")
        key = (tuple(m.id for m in s.messages), s.streaming_text)
        if key != self._rendered_key:
            self._rendered_key = key
            self._rebuild_history(s)
        self.status.set_visible(bool(s.tool_status and s.tool_status.strip()))
        self.status.set_label(s.tool_status or "")
        if s.error is not None:
            self.error_label.set_label(s.error.message)
            self.retry_btn.set_visible(s.error.can_retry)
            self.settings_btn.set_visible(s.error.kind == INVALID_KEY or s.llm is None or s.character is None)
        self.error_box.set_visible(s.error is not None)
        self.send_btn.set_sensitive(not s.busy)

    def _rebuild_history(self, s):
        child = self.list_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.list_box.remove(child)
            child = nxt
        for m in s.messages:
            self.list_box.append(self._bubble(m.text, m.role == "user", m.id if m.role == "assistant" else None))
        if s.streaming_text:
            self.list_box.append(self._bubble(s.streaming_text, False, None))
        if not self.reading:
            GLib.idle_add(self._scroll_to_bottom)

    def _bubble(self, text, is_user, message_id):
        label = Gtk.Label(label=text, wrap=True, wrap_mode=2, xalign=0, max_width_chars=48,
                          css_classes=["bubble", "bubble-user" if is_user else "bubble-assistant"],
                          halign=Gtk.Align.END if is_user else Gtk.Align.START)
        if message_id is not None:
            for gesture in (Gtk.GestureClick(button=3), Gtk.GestureLongPress()):
                sig = "pressed"
                gesture.connect(sig, lambda *_a, w=label, mid=message_id, t=text: self._message_menu(w, mid, t))
                label.add_controller(gesture)
        return label

    def _message_menu(self, widget, message_id, text):
        pop = Gtk.Popover()
        pop.set_parent(widget)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        copy = Gtk.Button(label="コピー", css_classes=["flat"])
        report = Gtk.Button(label="報告", css_classes=["flat"])

        def do_copy(*_):
            pop.popdown()
            widget.get_clipboard().set(text)
            self.win.toast("コピーしました")

        def do_report(*_):
            pop.popdown()
            draft = self.ctl.report(message_id)
            if draft is None:
                self.win.toast("この返事は報告できません")
                return
            to, subject, body = draft
            uri = f"mailto:{urllib.parse.quote(to)}?subject={urllib.parse.quote(subject)}&body={urllib.parse.quote(body)}"
            Gtk.UriLauncher.new(uri).launch(self.win, None, lambda l, r: self._launched(l, r))

        copy.connect("clicked", do_copy)
        report.connect("clicked", do_report)
        box.append(copy)
        box.append(report)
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
        elif self.reading and d <= READING_EXIT_PX:
            self._set_reading(False)

    def _on_adjustment_changed(self, adj):
        if not self.reading:
            adj.set_value(adj.get_upper() - adj.get_page_size())

    def _set_reading(self, on):
        self.reading = on
        self.fade.set_opaque(1.0 if on else 0.0)
        self.scrim.set_opacity(SCRIM_ALPHA if on else 0.0)
        self.back_to_latest.set_visible(on)

    def _scroll_to_bottom(self):
        adj = self.scroller.get_vadjustment()
        adj.set_value(adj.get_upper() - adj.get_page_size())
        if self.reading:
            self._set_reading(False)
        return False

    def _send(self):
        text = self.entry.get_text()
        if not text.strip() or self.ctl.state.busy:
            return
        self.entry.set_text("")
        self.ctl.send(text)
