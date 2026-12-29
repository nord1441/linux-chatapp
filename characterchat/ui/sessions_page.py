"""Past conversations, in two levels: characters, then one character's sessions to resume or delete (local only;
Notion pages stay)."""

from datetime import datetime

from gi.repository import Adw, Gtk

from ..chat.session_groups import group_sessions
from ..util import on_main
from .common import button, clear, plain_row, confirm, label, page, vbox


def _fmt(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y/%m/%d %H:%M")


DELETED_NAME = "（削除されたキャラクター）"


class _ListPage:
    """A page that is rebuilt when sessions change, for as long as it is on screen."""

    def __init__(self, win, controller, title, tag):
        self.win = win
        self.ctl = controller
        self.box = vbox()
        self.page = page(title, tag, self.box)
        self._listener = None
        self.page.connect("showing", lambda *_: self._watch())
        self.page.connect("hidden", lambda *_: self._unwatch())
        self.refresh()

    def _watch(self):
        if self._listener is None:
            self._listener = self.ctl.c.db.changed.connect(lambda t: on_main(self.refresh) if t == "sessions" else None)
        self.refresh()  # changes made while another page was on top

    def _unwatch(self):
        if self._listener is not None:
            self.ctl.c.db.changed.disconnect(self._listener)
            self._listener = None

    def _groups(self):
        names = {c.id: c.display_name for c in self.ctl.c.characters.all()}
        return group_sessions(self.ctl.c.chats.sessions(), names)

    def _new_button(self, character_id):
        def new():
            self.ctl.start_conversation_with(character_id)
            self.win.pop_to_chat()

        return button("新しい会話", new, "suggested-action", halign=Gtk.Align.START)


class SessionsPage(_ListPage):
    def __init__(self, win, controller):
        super().__init__(win, controller, "会話履歴", "sessions")

    def refresh(self):
        clear(self.box)
        self.box.append(self._new_button(None))
        groups = self._groups()
        if not groups:
            self.box.append(label("まだ会話がありません", "dim-label"))
            return
        group = Adw.PreferencesGroup(title="キャラクター")
        for cid, name, sessions in groups:
            row = plain_row(Adw.ActionRow, name or DELETED_NAME,
                            f"{len(sessions)}件\n最終 {_fmt(sessions[0].last_activity_at)}", activatable=True)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda *_a, cid=cid, name=name: self.win.push(
                CharacterSessionsPage(self.win, self.ctl, cid, name).page))
            group.add(row)
        self.box.append(group)


class CharacterSessionsPage(_ListPage):
    """The sessions of one character; [character_id] None = those of deleted characters."""

    def __init__(self, win, controller, character_id, name):
        self.character_id = character_id
        self.name = name
        super().__init__(win, controller, name or DELETED_NAME, "session-group")

    def refresh(self):
        sessions = next((rows for cid, _, rows in self._groups() if cid == self.character_id), [])
        if not sessions:  # all deleted: back to the character list
            if self.page.get_root() is not None:
                self.win.pop_page(self.page)
            return
        clear(self.box)
        self.box.append(self._new_button(self.character_id))
        group = Adw.PreferencesGroup(title="会話の履歴")
        for s in sessions:
            row = plain_row(Adw.ActionRow, (s.title or "（無題）") + ("（分岐）" if s.branched_from_session_id else ""),
                            f"開始 {_fmt(s.started_at)} ・ 最終 {_fmt(s.last_activity_at)}", activatable=True)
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
            row.connect("activated", lambda *_a, sid=s.id: self._resume(sid, self.name is not None))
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
