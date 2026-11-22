"""Chat backup settings (Notion): the switch, the backup database, the state and the other devices' conversations.

Blocking work (the database check, retry) runs through run_async; nothing here takes the sync lock. Only fixed
Japanese texts are shown (see backup_logic): Notion / exception messages never reach the screen or the log.
"""

import time

from gi.repository import Adw, Gtk

from ..memory import ids
from ..memory.backup.writer import BackupError
from ..memory.tool_call import TRANSIENT
from ..util import on_main, run_async
from . import backup_logic as bl
from .common import button, clear, page, vbox

SWITCH_OFF_HINT = "先に下でバックアップ用データベースを保存して確認してください"
PULL_INFO = ("他の端末で進んだ会話を取り込みます。ウィンドウがアクティブな間は約20秒おき、アクティブでない間は約15分おき、"
             "アプリを閉じている間は確認しません。")
PULL_OFF_HINT = "バックアップをオンにすると使えます"


class BackupPage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        self.page = page("会話のバックアップ", "backup", self.box)
        self.status = "NONE"  # NONE | CHECKING | READY | TRANSIENT | PERMANENT | SAME_AS_MEMORY
        self.ready_for = None  # the id whose check last succeeded
        self.input_error = None
        self._token = 0  # newest check wins
        self._syncing = False  # a switch change made by refresh itself
        self._listeners = [
            container.settings.changed.connect(lambda k: on_main(self.refresh) if (k.startswith("backup.") and k != "backup.lastCheckedAt") or k == "notion.databaseId" else None),
            container.db.changed.connect(lambda t: on_main(self.refresh) if t in ("sessions", "backup_state") else None),
        ]
        self.page.connect("hidden", lambda *_: self._dispose())
        self.page.connect("showing", lambda *_: self.refresh())
        self.refresh()

    def _dispose(self):
        self.c.settings.changed.disconnect(self._listeners[0])
        self.c.db.changed.disconnect(self._listeners[1])

    def _db_id(self):
        return ids.normalize(self.c.settings.backup_database_id() or "")

    # ---- rendering ----------------------------------------------------------------------------------------------

    def refresh(self):
        clear(self.box)
        s = self.c.settings
        enabled = s.backup_enabled()
        db = self._db_id()

        g = Adw.PreferencesGroup()
        self.switch = Adw.SwitchRow(title="会話をNotionにバックアップする", active=enabled,
                                    subtitle="" if (enabled or db) else SWITCH_OFF_HINT)
        self.switch.connect("notify::active", self._on_switch)
        g.add(self.switch)
        self.box.append(g)

        g = Adw.PreferencesGroup(title="バックアップ用データベース")
        g.add(Adw.ActionRow(subtitle="記憶用とは別のNotionデータベースを指定してください。AIはこのデータベースを読めません。"))
        g.add(Adw.ActionRow(title=f"現在のデータベース: {ids.dashed(db)}" if db else "データベースが未設定です"))
        self.db_entry = Adw.EntryRow(title="データベースのURLまたはID")
        self.db_entry.add_suffix(button("保存して確認", self._submit, "suggested-action", valign=Gtk.Align.CENTER,
                                        sensitive=self.status != "CHECKING"))
        self.db_entry.connect("entry-activated", lambda *_: self._submit())
        g.add(self.db_entry)
        text = self.input_error or bl.db_status_text(self._shown_status(db))
        if text:
            g.add(Adw.ActionRow(title=text))
        if db:
            r = Adw.ActionRow()
            r.add_suffix(button("もう一度確認", self._recheck, valign=Gtk.Align.CENTER, sensitive=self.status != "CHECKING"))
            g.add(r)
        self.box.append(g)

        g = Adw.PreferencesGroup(title="バックアップの状態")
        g.add(Adw.ActionRow(title=bl.pending_text(self.c.backup_sync.pending_count())))
        fr = Adw.ActionRow(title=bl.failed_text(self.c.backup_sync.failed_count()))
        fr.add_suffix(button("再試行", self._retry, valign=Gtk.Align.CENTER))
        g.add(fr)
        self.box.append(g)

        g = Adw.PreferencesGroup(title="他の端末の会話")
        pull = Adw.SwitchRow(title="他の端末の会話を自動で取り込む", subtitle=PULL_INFO if enabled else PULL_OFF_HINT,
                             active=s.backup_pull_enabled(), sensitive=enabled)
        pull.connect("notify::active", lambda r, _p: self._on_pull(r.get_active()))
        g.add(pull)
        if enabled:
            st = self.c.backup_catchup.status()
            checked = st.last_checked_at_ms if st.last_checked_at_ms is not None else s.backup_last_checked_at()
            g.add(Adw.ActionRow(title=bl.last_checked_text(checked)))
            if st.failed:
                g.add(Adw.ActionRow(title=bl.PULL_FAILED))
            g.add(Adw.ActionRow(title=bl.importable_text(st.importable_count)))
        restore = Adw.ActionRow(title="バックアップから復元", activatable=True)
        restore.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        restore.connect("activated", lambda *_: self.win.open_restore())
        g.add(restore)
        self.box.append(g)

    def _shown_status(self, db):
        """READY counts only for the database it was checked for (a changed id makes it stale)."""
        return self.status if (self.status != "READY" or self.ready_for == db) else "NONE"

    # ---- the database -------------------------------------------------------------------------------------------

    def _memory_ids(self):
        return [self.c.memory_database_id(), self.c.settings.notion_database_id()]

    def _set_status(self, status):
        self.status = status
        self.refresh()

    def _submit(self):
        if self.status == "CHECKING":  # also the entry-activated path: one check at a time
            return
        raw = self.db_entry.get_text()
        ok, msg = bl.validate_backup_database(raw, self._memory_ids())
        if not ok:
            self.input_error = msg
            self.refresh()
            return
        self.input_error = None
        self._start_check(ids.normalize(raw), save=True)

    def _recheck(self):
        db = self._db_id()
        if db and self.status != "CHECKING":
            self._start_check(db, save=False)

    def _start_check(self, db, save, then=None):
        """Saves (optionally) and checks db in a worker; READY only counts while db is still the saved id."""
        self._token += 1
        token = self._token
        self.ready_for = None
        self._set_status("CHECKING")

        def work():
            try:
                w = self.c.current_backup_writer()
                if w is None:
                    raise BackupError(TRANSIENT, "")
                if save:
                    # BEFORE anything is saved: never a database that is / shares ids with the memory database
                    # (fail closed: an unreadable candidate or memory database saves nothing)
                    if w.shares_data_with_memory(db):
                        return "SAME_AS_MEMORY"
                    if token != self._token:
                        return "NONE"  # a newer check owns the setting now
                    self.c.settings.set_backup_database_id(db)
                    w = self.c.current_backup_writer()  # rebuilt for the new id
                    if w is None:
                        raise BackupError(TRANSIENT, "")
                w.ensure_database_properties(db)
            except Exception as e:  # noqa: BLE001 - only the category is kept
                return bl.status_of_error(e)
            return "READY"

        def done(status):
            if token != self._token:
                return
            if status == "READY" and self._db_id() == db:
                self.ready_for = db
            elif status == "READY":
                status = "NONE"
            self._set_status(status)
            if status == "READY" and then is not None:
                then()

        def fail(_e):
            if token == self._token:
                self._set_status("TRANSIENT")

        run_async(work, done, fail)

    # ---- the switch ---------------------------------------------------------------------------------------------

    def _revert_switch(self, on):
        self._syncing = True
        try:
            self.switch.set_active(on)
        finally:
            self._syncing = False

    def _on_switch(self, row, _p):
        if self._syncing:
            return
        if not row.get_active():
            self.c.settings.set_backup_enabled(False)  # only stops further writes; Notion is left alone
            return
        self._revert_switch(False)  # it turns on only after the check and the confirmation
        db = self._db_id()
        if db is None:
            self.win.toast(SWITCH_OFF_HINT)
            return
        if self.status == "CHECKING":
            return
        if bl.can_show_enable_confirm(db, self.status, self.ready_for):
            self._confirm_enable()
        else:
            self._start_check(db, save=False, then=self._confirm_enable)

    def _confirm_enable(self):
        d = Adw.AlertDialog(heading=bl.ENABLE_TITLE, body=bl.enable_body_text())
        past = Gtk.CheckButton(label=bl.import_prompt_text())
        d.set_extra_child(past)
        d.add_response("cancel", "キャンセル")
        d.add_response("ok", bl.ENABLE_CONFIRM)
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("cancel")
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: self._enable(past.get_active()) if r == "ok" else None)
        d.present(self.win)

    def _enable(self, include_past):
        db = self._db_id()
        if not bl.can_show_enable_confirm(db, self.status, self.ready_for):
            return  # the database changed while the dialog was open
        s = self.c.settings
        s.set_backup_not_before(bl.not_before_for(include_past, time.time() * 1000))
        s.set_backup_enabled(True)
        self.c.backup_sync.request_sync()

    def _on_pull(self, on):
        if not self._syncing:
            self.c.settings.set_backup_pull_enabled(on)

    # ---- retry --------------------------------------------------------------------------------------------------

    def _retry(self):
        def work():
            n = self.c.backup_sync.retry_failed()
            self.c.backup_sync.request_sync()
            return n

        run_async(work, lambda n: (self.win.toast(bl.retry_done_text(n)), self.refresh()))
