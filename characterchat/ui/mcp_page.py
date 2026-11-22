"""MCP servers: add / edit / delete, enable, per-tool switches, OAuth login / logout, bearer tokens."""

from gi.repository import Adw, Gtk

from ..mcp import servers as sv
from ..memory import routing
from ..util import on_main, run_async
from .common import button, clear, confirm, form_dialog, label, message, open_uri, page, plain_row, vbox

AUTH_LABELS = [(sv.NONE, "なし"), (sv.BEARER, "Bearerトークン"), (sv.OAUTH, "OAuth")]


class McpPage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        self.page = page("MCPサーバー", "mcp", self.box)
        self.login_state = {}
        self._l = container.db.changed.connect(lambda t: on_main(self.refresh) if t == "mcp_servers" else None)
        self.page.connect("hidden", lambda *_: container.db.changed.disconnect(self._l))
        self.page.connect("showing", lambda *_: self.refresh())
        self.refresh()

    def refresh(self):
        clear(self.box)
        self.box.append(button("サーバーを追加", lambda: self._form(None), "suggested-action", halign=Gtk.Align.START))
        servers = self.c.mcp_servers.all()
        if not servers:
            self.box.append(label("MCPサーバーが登録されていません。「サーバーを追加」から登録できます。", "dim-label"))
            return
        group = Adw.PreferencesGroup()
        for s in servers:
            group.add(self._row(s))
        self.box.append(group)
        run_async(lambda: {s.id: self._login_text(s) for s in servers}, self._apply_login)

    def _login_text(self, s):
        if s.auth == sv.OAUTH:
            return "ログイン済み" if self.c.oauth.is_logged_in(s) else "未ログイン"
        if s.auth == sv.BEARER:
            return "トークン設定済み" if self.c.mcp_servers.has_bearer_token(s) else "トークン未設定"
        return ""

    def _apply_login(self, states):
        self.login_state = states
        for sid, row in getattr(self, "_rows", {}).items():
            base = row._base
            st = states.get(sid, "")
            row.set_subtitle(base + (f" ・ {st}" if st else ""))

    def _row(self, s):
        self._rows = getattr(self, "_rows", {})
        badges = []
        if routing.is_notion_mcp_url(s.url):
            badges.append("Notion")
        if routing.is_excluded_from_llm(s):
            badges.append("AIから使えない")
        row = plain_row(Adw.ActionRow, s.name + (f"  [{' / '.join(badges)}]" if badges else ""))
        row._base = f"{s.url} ・ {dict(AUTH_LABELS)[s.auth]}"
        row.set_subtitle(row._base)
        self._rows[s.id] = row
        sw = Gtk.Switch(active=s.enabled, valign=Gtk.Align.CENTER, tooltip_text=f"{s.name}を有効にする")
        sw.connect("notify::active", lambda w, _p, sid=s.id: run_async(lambda: self.c.mcp_servers.set_enabled(sid, w.get_active())))
        row.add_suffix(sw)
        menu = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                              tooltip_text=f"{s.name}の操作メニュー")
        pop = Gtk.Popover()
        box = vbox(2)
        items = [("編集", lambda: self._form(s)), ("ツールを見る", lambda: self._tools(s))]
        if s.auth == sv.OAUTH:
            items += [("ログイン", lambda: self._login(s)), ("ログアウト", lambda: self._logout(s))]
        items.append(("削除", lambda: confirm(self.win, f"「{s.name}」を削除しますか？", "保存済みの認証情報も一緒に削除されます。",
                                             "削除", lambda: run_async(lambda: self.c.delete_mcp_server(s.id)))))
        for text, cb in items:
            def clicked(cb=cb):
                pop.popdown()
                cb()

            box.append(button(text, clicked, "flat"))
        pop.set_child(box)
        menu.set_popover(pop)
        row.add_suffix(menu)
        return row

    def _login(self, s):
        run_async(lambda: self.c.oauth.begin_authorization(s), lambda uri: open_uri(self.win, uri),
                  lambda e: self.win.toast(getattr(e, "message", None) or "ログインを開始できませんでした"))

    def _logout(self, s):
        confirm(self.win, f"「{s.name}」からログアウトしますか？", "もう一度使うにはログインが必要です。", "ログアウト",
                lambda: run_async(lambda: self.c.logout_mcp(s.id), lambda _: self.refresh()))

    def _tools(self, s):
        box = vbox(6)
        box.append(label("ツールを読み込み中…", "dim-label"))
        d = Adw.Dialog(title=f"{s.name}のツール", content_width=460, content_height=520)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        inner = vbox(6, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        inner.append(box)
        sw.set_child(inner)
        tv.set_content(sw)
        d.set_child(tv)
        d.present(self.win)

        def done(r):
            clear(box)
            kind, v = r
            if kind == "fixed":
                box.append(label("Notionのツールは安全のため固定されています", "dim-label"))
                for n in v:
                    box.append(label("・" + n))
            elif kind == "failed":
                box.append(label({"UNAUTHORIZED": "ログインが必要です。ログインしてからもう一度お試しください。",
                                  "TIMEOUT": "サーバーから応答がありませんでした。"}.get(v, "サーバーからツールを取得できませんでした。")))
            elif not v:
                box.append(label("このサーバーにはツールがありません。"))
            else:
                g = Adw.PreferencesGroup()
                current = self.c.mcp_servers.get(s.id) or s
                for name, desc in v:
                    row = plain_row(Adw.SwitchRow, name, desc[:200], active=name not in current.disabled_tools)
                    row.connect("notify::active", lambda w, _p, n=name: run_async(
                        lambda: self.c.set_mcp_tool_enabled(s.id, n, w.get_active())))
                    g.add(row)
                box.append(g)

        run_async(lambda: self.c.list_mcp_tools(s), done)

    def _form(self, original):
        existing = self.c.mcp_servers.all()
        name = Adw.EntryRow(title="名前", text=original.name if original else "")
        url = Adw.EntryRow(title="URL", text=original.url if original else "")
        auth = Adw.ComboRow(title="認証方式", model=Gtk.StringList.new([l for _, l in AUTH_LABELS]))
        auth.set_selected([a for a, _ in AUTH_LABELS].index(original.auth) if original else 0)
        token = Adw.PasswordEntryRow(title="Bearerトークン")
        enabled = Adw.SwitchRow(title="有効にする", active=original.enabled if original else True)
        group = Adw.PreferencesGroup()
        for w in (name, url, auth, token, enabled):
            group.add(w)
        info = label("", "dim-label")
        err = label("", "error")
        has_stored = original is not None and self.c.mcp_servers.has_bearer_token(original)

        def update_info(*_):
            a = AUTH_LABELS[auth.get_selected()][0]
            token.set_visible(a == sv.BEARER)
            lines = []
            sid = original.id if original else sv.slug(name.get_text(), [s.id for s in existing])
            lines.append(f"サーバーID: {sid}（作成後は変更できません）")
            if a == sv.BEARER and not sv.token_required(original, has_stored, url.get_text(), a):
                lines.append("空欄のままにすると、保存済みのトークンをそのまま使います")
            if sv.url_looks_secret(url.get_text()):
                lines.append("URLに認証情報が含まれているようです。Bearerトークン欄を使う方が安全です")
            if url.get_text().strip() and routing.is_excluded_from_llm(sv.McpServer("x", "", url.get_text(), a)):
                lines.append("このサーバーはホスト名にnotionを含むため、AIからは使えません")
            info.set_label("\n".join(lines))

        for w in (name, url):
            w.connect("changed", update_info)
        auth.connect("notify::selected", update_info)
        update_info()

        def save():
            a = AUTH_LABELS[auth.get_selected()][0]
            sid = original.id if original else sv.slug(name.get_text(), [s.id for s in existing])
            problem = sv.validate_name(name.get_text()) or sv.validate_url(url.get_text(), original.id if original else None, existing)
            tok = sv.validate_token(token.get_text(), a, sv.token_required(original, has_stored, url.get_text(), a))
            if problem is None and tok[0] == "error":
                problem = tok[1]
            if problem:
                err.set_label(problem)
                return
            server = sv.McpServer(sid, name.get_text().strip(), url.get_text().strip(), a, enabled.get_active(),
                                  original.disabled_tools if original else frozenset())

            def done(cleared):
                d.close()
                if cleared:
                    message(self.win, "認証情報を削除しました",
                            "接続先またはログイン方式が変わったため、保存済みの認証情報を削除しました。もう一度ログインしてください。")

            run_async(lambda: self.c.save_mcp_server(server, tok[1] if tok[0] == "use" else None), done,
                      lambda e: err.set_label("保存できませんでした。もう一度お試しください。"))

        d = form_dialog(self.win, "サーバーを編集" if original else "サーバーを追加", [group, info, err], "保存", save, 480)
