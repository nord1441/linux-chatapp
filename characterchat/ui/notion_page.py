"""Notion settings: connect (OAuth via the browser), the dedicated database, and the record queue."""

from gi.repository import Adw, Gtk

from ..mcp.servers import OAUTH, McpServer
from ..memory import ids, parsers, routing
from ..memory.tool_call import NotionWriteError, PERMANENT
from ..util import on_main, run_async
from . import backup_logic
from .common import button, clear, confirm, label, open_uri, page, vbox

SERVER_ID, SERVER_NAME, SERVER_URL = "notion", "Notion", "https://mcp.notion.com/mcp"
STATUS_TEXT = {"CHECKING": "確認中…", "READY": "データベースを確認しました",
               "UNREADABLE": "データベースの構造を読み取れませんでした",
               "TRANSIENT": "確認できませんでした。Notionへの接続（ログイン）と通信状態を確認して、もう一度お試しください",
               "PERMANENT": "データベースに必要な列を追加できませんでした。データベースの共有設定と権限を確認してください"}


class NotionPage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        self.page = page("Notion設定", "notion", self.box)
        self.db_status = None
        self.connection = None
        self.connecting = False
        self._submitting = False
        self._listeners = [
            container.db.changed.connect(lambda t: on_main(self.refresh) if t in ("pending_ops", "mcp_servers") else None),
            container.settings.changed.connect(lambda k: on_main(self.refresh) if k == "notion.databaseId" else None),
        ]
        self.page.connect("hidden", lambda *_: self._dispose())
        self.page.connect("showing", lambda *_: self.reload_login())
        self.reload_login()

    def _dispose(self):
        self.c.db.changed.disconnect(self._listeners[0])
        self.c.settings.changed.disconnect(self._listeners[1])

    def _server(self):
        return routing.choose_notion_server(self.c.mcp_servers.all())

    def reload_login(self):
        """Re-reads the login state (also after an OAuth redirect) and the cached database status."""
        def work():
            s = self._server()
            conn = "NO_SERVER" if s is None else ("LOGGED_IN" if self.c.oauth.is_logged_in(s) else "LOGGED_OUT")
            db = self.c.settings.notion_database_id()
            status = self.c.cached_database_status(db) if db else None
            return conn, status

        def done(r):
            self.connection = r[0]
            if r[1] is not None and self.db_status != "CHECKING":
                self.db_status = r[1]
            self.refresh()

        run_async(work, done)

    def refresh(self):
        clear(self.box)
        # ---- connection
        g = Adw.PreferencesGroup(title="接続")
        conn = self.connection
        row = Adw.ActionRow(title="Notion", subtitle={"LOGGED_IN": "接続済み", None: "確認中…"}.get(conn, "未接続"))
        if conn == "LOGGED_IN":
            row.add_suffix(button("ログアウト", self._logout, valign=Gtk.Align.CENTER))
        else:
            row.add_suffix(button("Notionに接続", self._connect, "suggested-action", valign=Gtk.Align.CENTER,
                                  sensitive=not self.connecting))
        g.add(row)
        self.box.append(g)

        # ---- database
        g = Adw.PreferencesGroup(title="専用データベース")
        g.add(Adw.ActionRow(subtitle="キャラクターは専用データベースの中だけで、検索と閲覧ができます。"
                                     "ページの作成・更新・移動・削除・構造の変更・コメントはできません。会話の記録はアプリが書き込みます。\n"
                                     "データベースに「関連／担当者／ファイル／集計」型の列があっても、その列はAIから書き込めないよう保護されます。"))
        db = self.c.settings.notion_database_id()
        g.add(Adw.ActionRow(title=f"現在のデータベース: {ids.dashed(db)}" if db and ids.normalize(db) else "データベースが未設定です（記憶は無効です）"))
        self.db_entry = Adw.EntryRow(title="データベースのURLまたはID")
        self.db_entry.add_suffix(button("保存して確認", self._submit, "suggested-action", valign=Gtk.Align.CENTER))
        self.db_entry.connect("entry-activated", lambda *_: self._submit())
        g.add(self.db_entry)
        if self.db_status:
            st = Adw.ActionRow(title=STATUS_TEXT.get(self.db_status, ""))
            if self.db_status == "UNREADABLE":
                st.set_subtitle("データベースがNotionの接続に共有されているか、アプリのバージョンが最新かを確認してください。")
            g.add(st)
        if db:
            r = Adw.ActionRow()
            r.add_suffix(button("もう一度確認", self._recheck, valign=Gtk.Align.CENTER))
            r.add_suffix(button("設定を解除", self._clear_db, "destructive-action", valign=Gtk.Align.CENTER))
            g.add(r)
        self.box.append(g)

        # ---- records
        g = Adw.PreferencesGroup(title="記録の状態")
        g.add(Adw.ActionRow(title=f"送信待ち: {self.c.pending.count_pending()} 件"))
        failed = len(self.c.pending.failed())
        fr = Adw.ActionRow(title=f"失敗: {failed} 件")
        fr.add_suffix(button("失敗した記録を再試行", self._retry, valign=Gtk.Align.CENTER))
        g.add(fr)
        self.box.append(g)

        # ---- chat backup
        g = Adw.PreferencesGroup(title="会話のバックアップ")
        row = Adw.ActionRow(title="会話のバックアップ", subtitle="会話の全文を別のNotionデータベースに保存します", activatable=True)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.connect("activated", lambda *_: self.win.open_backup_settings())
        g.add(row)
        self.box.append(g)

    # ---- actions ----------------------------------------------------------------------------------------------

    def _connect(self):
        if self.connecting:
            return
        self.connecting = True
        self.refresh()

        def work():
            servers = self.c.mcp_servers.all()
            server = routing.choose_notion_server(servers)
            if server is None:
                existing = next((s for s in servers if routing.is_notion_mcp_url(s.url)), None)
                if existing is not None:
                    server = McpServer(existing.id, existing.name, existing.url, OAUTH, True, existing.disabled_tools)
                else:
                    taken = {s.id for s in servers}
                    sid = next((x for x in (SERVER_ID, f"{SERVER_ID}-mcp", f"{SERVER_ID}-app") if x not in taken),
                               f"{SERVER_ID}-{len(taken) + 1}")
                    server = McpServer(sid, SERVER_NAME, SERVER_URL, OAUTH, True)
                self.c.save_mcp_server(server, None)
            elif server.auth != OAUTH:
                server = McpServer(server.id, server.name, server.url, OAUTH, server.enabled, server.disabled_tools)
                self.c.save_mcp_server(server, None)
            if self.c.oauth.is_logged_in(server):
                return None
            return self.c.oauth.begin_authorization(server)

        def done(uri):
            self.connecting = False
            if uri is None:
                self.connection = "LOGGED_IN"
            else:
                open_uri(self.win, uri, lambda: self.win.toast("ログインを開始できませんでした"))
            self.refresh()

        def fail(_e):
            self.connecting = False
            self.win.toast("ログインを開始できませんでした")
            self.refresh()

        run_async(work, done, fail)

    def _logout(self):
        def ok():
            s = self._server()
            if s is not None:
                run_async(lambda: self.c.logout_mcp(s.id), lambda _: self.reload_login(), lambda _: self.reload_login())

        confirm(self.win, "Notionからログアウトしますか？", "ログアウトすると、会話の記録と記憶の検索ができなくなります。", "ログアウト", ok)

    def _submit(self):
        if self._submitting or self.db_status == "CHECKING":  # one check at a time (also the entry-activated path)
            return
        raw = self.db_entry.get_text()
        backup_db = self.c.settings.backup_database_id()
        ok, msg = backup_logic.validate_memory_database(raw, backup_db)
        if not ok:  # not a database id, or the chat backup database (the two must stay apart)
            self.win.toast(msg)
            return
        pid = ids.normalize(raw)
        if not (backup_db or "").strip():
            self.c.settings.set_notion_database_id(pid)
            self._run_ensure(pid)
            return
        # a backup database exists: it must share no database / data-source id with the candidate (BEFORE saving;
        # fail closed: if either cannot be read nothing is saved)
        self._submitting = True

        def work():
            w = self.c.current_backup_writer()
            if w is None:
                return "UNKNOWN"
            try:
                if w.shares_data_with_database(pid, backup_db):
                    return "OVERLAP"
            except Exception:  # noqa: BLE001 - only "could not check" is kept
                return "UNKNOWN"
            self.c.settings.set_notion_database_id(pid)
            return "SAVED"

        def done(r):
            self._submitting = False
            if r == "SAVED":
                self._run_ensure(pid)
            else:
                self.win.toast(backup_logic.DB_SAME_AS_BACKUP if r == "OVERLAP" else backup_logic.DB_CHECK_FAILED)

        def fail(_e):
            self._submitting = False
            self.win.toast(backup_logic.DB_CHECK_FAILED)

        run_async(work, done, fail)

    def _recheck(self):
        db = self.c.settings.notion_database_id()
        if db:
            self._run_ensure(db)

    def _run_ensure(self, db):
        self.db_status = "CHECKING"
        self.refresh()

        def work():
            try:
                self.c.recorder._writer.ensure_database_properties(db)
                return "READY"
            except NotionWriteError as e:
                if e.kind == PERMANENT and e.message == parsers.UNREADABLE:
                    return "UNREADABLE"
                return "PERMANENT" if e.kind == PERMANENT else "TRANSIENT"
            except Exception:
                return "TRANSIENT"

        def done(st):
            self.db_status = st
            self.refresh()

        run_async(work, done)

    def _clear_db(self):
        def ok():
            self.db_status = None
            self.c.settings.set_notion_database_id(None)

        confirm(self.win, "データベースの設定を解除しますか？", "解除すると、会話の記録と記憶の検索が止まります。", "設定を解除", ok)

    def _retry(self):
        run_async(self.c.retry_failed_notion_records, lambda n: self.win.toast(f"{n} 件を再試行に回しました"))
