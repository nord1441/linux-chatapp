"""Main window: a navigation view whose root is the chat; settings screens are pushed on top."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from ..avatar.renderer import MODEL_MESSAGES  # noqa: E402
from ..chat.controller import ChatController  # noqa: E402
from ..util import on_main  # noqa: E402
from . import settings_home  # noqa: E402
from .avatar_view import AvatarView  # noqa: E402
from .backup_page import BackupPage  # noqa: E402
from .characters_page import CharacterListPage  # noqa: E402
from .chat_page import ChatPage  # noqa: E402
from .llm_page import LlmPage  # noqa: E402
from .mcp_page import McpPage  # noqa: E402
from .misc_pages import BackgroundPage, OnboardingPage, licenses_page  # noqa: E402
from .notion_page import NotionPage  # noqa: E402
from .restore_page import RestorePage  # noqa: E402
from .sessions_page import SessionsPage  # noqa: E402


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, container):
        super().__init__(application=app, title="Character Chat", default_width=520, default_height=860)
        self.c = container
        self.controller = ChatController(container)
        container.attach_chat_controller(self.controller)  # busy sessions for the pull, turn completion -> backup sync
        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)

        self.avatar = AvatarView(on_load_result=self._on_load_result)
        self.avatar.set_background(container.settings.background())
        container.settings.changed.connect(lambda k: on_main(self._on_setting, k))
        self.controller.attach_avatar(self.avatar, self.avatar)
        self.chat = ChatPage(self, self.controller, self.avatar)
        self.nav.add(self.chat)
        self.connect("notify::suspended", lambda *_: self.avatar.set_paused(self.get_property("suspended")))
        self.notion_page = None
        # the backup poller runs fast while the window is in the foreground, slowly otherwise
        self.connect("notify::is-active", lambda *_: container.backup_poller.set_active(self.is_active()))
        container.backup_poller.set_active(self.is_active())
        if not container.settings.onboarding_done():
            self.open_onboarding()

    def _on_setting(self, key):
        if key.startswith("background."):
            self.avatar.set_background(self.c.settings.background())

    def _on_load_result(self, model_rc, motion_rc):
        if model_rc == -100:
            self.toast("アバターを表示できませんでした")
        elif model_rc != 0:
            self.toast(f"モデルを読み込めませんでした（{MODEL_MESSAGES.get(model_rc, model_rc)}）")
        elif motion_rc < 0:
            self.toast("モーションを読み込めませんでした")

    # ---- navigation ---------------------------------------------------------------------------------------------

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, timeout=4))

    def push(self, page):
        self.nav.push(page)

    def pop_page(self, page):
        """Leaves [page] if it is the one on screen."""
        if self.nav.get_visible_page() is page:
            self.nav.pop()

    def pop_to_chat(self):
        self.nav.pop_to_tag("chat")

    def open_settings(self):
        self.push(settings_home.build(self))

    def open_sessions(self):
        self.push(SessionsPage(self, self.controller).page)

    def open_characters(self):
        self.push(CharacterListPage(self, self.c).page)

    def open_llm_settings(self):
        self.push(LlmPage(self, self.c).page)

    def open_notion_settings(self):
        self.notion_page = NotionPage(self, self.c)
        self.push(self.notion_page.page)

    def open_backup_settings(self):
        self.push(BackupPage(self, self.c).page)

    def open_restore(self):
        self.push(RestorePage(self, self.c).page)

    def open_mcp_settings(self):
        self.push(McpPage(self, self.c).page)

    def open_background_settings(self):
        self.push(BackgroundPage(self, self.c).page)

    def open_licenses(self):
        self.push(licenses_page())

    def open_onboarding(self):
        self.push(OnboardingPage(self, self.c).page)

    def on_oauth_result(self, text):
        self.toast(text)
        if self.notion_page is not None:
            self.notion_page.reload_login()


