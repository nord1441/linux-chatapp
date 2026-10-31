"""Settings home: one row per settings screen."""

from gi.repository import Adw, Gtk

from .common import page, vbox

ITEMS = [
    ("はじめに（ガイド）", "open_onboarding", "help-about-symbolic"),
    ("キャラクター", "open_characters", "avatar-default-symbolic"),
    ("LLM（APIキー・モデル）", "open_llm_settings", "dialog-password-symbolic"),
    ("Notion（長期記憶）", "open_notion_settings", "accessories-text-editor-symbolic"),
    ("MCPサーバー", "open_mcp_settings", "network-server-symbolic"),
    ("背景", "open_background_settings", "image-x-generic-symbolic"),
    ("ライセンス", "open_licenses", "text-x-generic-symbolic"),
]


def build(win):
    box = vbox()
    group = Adw.PreferencesGroup()
    for title, method, icon in ITEMS:
        row = Adw.ActionRow(title=title, activatable=True)
        row.add_prefix(Gtk.Image.new_from_icon_name(icon))
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.connect("activated", lambda *_a, m=method: getattr(win, m)())
        group.add(row)
    box.append(group)
    return page("設定", "settings", box)
