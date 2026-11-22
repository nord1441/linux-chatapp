"""Restore a conversation from the Notion backup. Listing and importing block, so they run through run_async.

Only fixed Japanese texts are shown. The restored conversation is opened from the conversation history screen.
"""

import dataclasses

from gi.repository import Adw, Gtk

from ..memory.backup.restorer import CharacterRequired
from ..memory.tool_call import PERMANENT, TRANSIENT
from ..util import run_async
from . import backup_logic as bl
from .common import button, clear, plain_row, label, page, vbox


class RestorePage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(12)
        self.page = page("バックアップから復元", "restore", self.box)
        self.items = []
        self.next_cursor = None
        self.loading = False
        self.error = None
        self.importing = False
        self.message = None
        self._gen = 0
        self.reload()

    def reload(self):
        self._gen += 1
        self.items, self.next_cursor = [], None
        self._load(None)

    def load_more(self):
        if self.next_cursor and not self.loading:
            self._load(self.next_cursor)

    def _load(self, cursor):
        gen = self._gen
        self.loading, self.error = True, None
        self.refresh()

        def done(r):
            if gen != self._gen:
                return
            items, nxt = r
            self.items = bl.merge_candidates(self.items, items)
            self.next_cursor, self.loading = nxt, False
            self.refresh()

        def fail(e):
            if gen != self._gen:
                return
            self.loading = False
            self.error = PERMANENT if getattr(e, "kind", TRANSIENT) == PERMANENT else TRANSIENT
            self.refresh()

        run_async(lambda: self.c.backup_restorer.list(cursor), done, fail)

    def refresh(self):
        clear(self.box)
        if self.message:
            self.box.append(label(self.message, "accent"))
        if self.items:
            group = Adw.PreferencesGroup()
            for cand in self.items:
                s = cand.summary
                row = plain_row(Adw.ActionRow, s.title or "（無題）", f"{s.character_name}\n{bl.entry_meta(s)}",
                                activatable=not cand.already_imported)
                if cand.already_imported:
                    row.add_suffix(label("取り込み済み", "dim-label", wrap=False))
                else:
                    row.connect("activated", lambda *_a, c=cand: self.select(c))
                group.add(row)
            self.box.append(group)
        elif not self.loading and self.error is None:
            self.box.append(label("復元できる会話がありません", "dim-label"))
        if self.loading:
            self.box.append(label("読み込み中…", "dim-label"))
        if self.error is not None:
            self.box.append(label(bl.list_error_text(self.error), "error"))
            self.box.append(button("もう一度読み込む", self.reload, halign=Gtk.Align.START))
        elif self.next_cursor and not self.loading:
            self.box.append(button("さらに読み込む", self.load_more, halign=Gtk.Align.START))

    # ---- import -------------------------------------------------------------------------------------------------

    def select(self, cand):
        if cand.already_imported or self.importing:
            return
        if bl.choose_character(cand) is not None:
            self._restore(cand, None)  # exactly one same-name character: the restorer picks it
        else:
            self._pick(cand)

    def _pick(self, cand):
        chars = self.c.characters.all()
        if not chars:
            self.win.toast("先にキャラクターを追加してください")
            return
        d = Adw.AlertDialog(heading="キャラクターを選択", body="この会話を紐づけるキャラクターを選んでください")
        drop = Gtk.DropDown.new_from_strings([c.display_name for c in chars])
        d.set_extra_child(drop)
        d.add_response("cancel", "キャンセル")
        d.add_response("ok", "選択")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("ok")
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: self._restore(cand, chars[drop.get_selected()].id) if r == "ok" else None)
        d.present(self.win)

    def _restore(self, cand, character_id):
        if self.importing:
            return
        self.importing, self.message = True, None
        self.refresh()

        def done(result):
            self.importing = False
            if isinstance(result, CharacterRequired):
                self.refresh()
                self._pick(cand)
                return
            self.message = bl.restore_message(result)
            if bl.marks_imported(result):
                self.items = [dataclasses.replace(x, already_imported=True) if x.summary.page_id == cand.summary.page_id else x
                              for x in self.items]
            self.refresh()

        def fail(_e):
            self.importing = False
            self.message = bl.restore_message(None)
            self.refresh()

        run_async(lambda: self.c.backup_restorer.restore(cand, character_id), done, fail)
