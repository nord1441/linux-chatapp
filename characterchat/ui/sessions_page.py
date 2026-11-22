"""Past conversations: resume or delete (local only; Notion pages stay)."""

from datetime import datetime

from gi.repository import Adw, Gtk

from ..util import on_main
from .common import button, clear, plain_row, confirm, label, page, vbox


def _fmt(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y/%m/%d %H:%M")


class SessionsPage:
    def __init__(self, win, controller):
        self.win = win
        self.ctl = controller
        self.box = vbox()
        self.page = page("会話履歴", "sessions", self.box)
        self._listener = controller.c.db.changed.connect(lambda t: on_main(self.refresh) if t == "sessions" else None)
        self.page.connect("hidden", lambda *_: controller.c.db.changed.disconnect(self._listener))
        self.refresh()

    def refresh(self):
        clear(self.box)

        def new():
            self.ctl.new_conversation()
            self.win.pop_to_chat()

        self.box.append(button("新しい会話", new, "suggested-action", halign=Gtk.Align.START))
        sessions = self.ctl.c.chats.sessions()
        if not sessions:
            self.box.append(label("まだ会話がありません", "dim-label"))
            return
        chars = {c.id: c.display_name for c in self.ctl.c.characters.all()}
        group = Adw.PreferencesGroup(title="会話の履歴")
        for s in sessions:
            name = chars.get(s.character_id)
            row = plain_row(Adw.ActionRow, (s.title or "（無題）") + ("（分岐）" if s.branched_from_session_id else ""),
                            f"{name or '（削除されたキャラクター）'}\n開始 {_fmt(s.started_at)} ・ 最終 {_fmt(s.last_activity_at)}",
                            activatable=True)
            if s.id == self.ctl.state.session_id:
                row.add_suffix(label("表示中の会話", "accent", wrap=False))
            if s.notion_page_id:
                row.add_suffix(label("Notion記録あり", "dim-label", wrap=False))
            delete = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                                tooltip_text="削除")
            delete.connect("clicked", lambda *_a, sid=s.id: confirm(
                self.win, "削除", "この端末の会話履歴を削除します。Notionに記録したページは削除されません。", "削除",
                lambda: self.ctl.delete_session(sid)))
            row.add_suffix(delete)
            row.connect("activated", lambda *_a, sid=s.id, has_char=name is not None: self._resume(sid, has_char))
            group.add(row)
        self.box.append(group)

    def _resume(self, sid, has_char):
        if not has_char:
            self.win.toast("キャラクターが削除されているため、この会話は再開できません。")
            return
        if self.ctl.resume_session(sid):
            self.win.pop_to_chat()
        else:
            self.win.toast("この会話を再開できませんでした")
