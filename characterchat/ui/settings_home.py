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


def _chat_group(win):
    settings = win.c.settings
    group = Adw.PreferencesGroup(title="チャット")
    delayed = Adw.SwitchRow(title="返事を遅らせる", subtitle="0〜2分ほど待ってから返事します。待っている間に送った発言はまとめて答えます",
                            active=settings.delayed_reply_enabled())
    delayed.connect("notify::active", lambda r, _p: settings.set_delayed_reply_enabled(r.get_active()))
    group.add(delayed)
    row = Adw.ActionRow(title="履歴の透明度", subtitle="吹き出しの透け具合（右ほど透明）")
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, settings.HISTORY_TRANSPARENCY_MAX, 0.05)
    scale.set_value(settings.history_transparency())
    scale.set_size_request(200, -1)
    scale.set_valign(Gtk.Align.CENTER)
    scale.connect("value-changed", lambda sc: settings.set_history_transparency(sc.get_value()))
    row.add_suffix(scale)
    group.add(row)
    return group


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
    box.append(_chat_group(win))
    return page("設定", "settings", box)
