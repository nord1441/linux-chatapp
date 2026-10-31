"""Adw.Application: single instance; also receives the OAuth redirect (uk.nordtek.characterchat://oauth?…)."""

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from .. import APP_ID, util  # noqa: E402
from ..container import AppContainer  # noqa: E402
from ..data.secrets import LibSecretStore, MemorySecretStore  # noqa: E402
from ..mcp.oauth import REDIRECT_SCHEME  # noqa: E402
from .window import MainWindow  # noqa: E402


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.container = None
        self.window = None
        self._pending_uris = []

    def do_startup(self):
        Adw.Application.do_startup(self)
        util.set_main_dispatcher(GLib.idle_add)
        css = Gtk.CssProvider()
        css.load_from_path(os.path.join(os.path.dirname(__file__), "style.css"))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        try:
            secrets = LibSecretStore()
        except Exception as e:
            util.log("app", f"keyring unavailable ({type(e).__name__}); secrets are kept in memory only")
            secrets = MemorySecretStore()
        self.container = AppContainer(secrets)
        self.container.start()
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def do_activate(self):
        if self.window is None:
            self.window = MainWindow(self, self.container)
        self.window.present()
        snap = os.environ.get("CHARACTERCHAT_DEBUG_SNAPSHOT")
        if snap:
            GLib.timeout_add(int(os.environ.get("CHARACTERCHAT_DEBUG_SNAPSHOT_MS", "4000")), self._debug_snapshot, snap)
        uris, self._pending_uris = self._pending_uris, []
        for u in uris:
            self._complete_oauth(u)

    def do_open(self, files, n_files, hint):
        for f in files:
            uri = f.get_uri()
            if uri.startswith(REDIRECT_SCHEME + ":"):
                util.log("app", "OAuth redirect received")
                self._pending_uris.append(uri)
        self.activate()

    def _debug_snapshot(self, path):
        """Development aid: renders the window to a PNG (CHARACTERCHAT_DEBUG_SNAPSHOT=path)."""
        win = self.window
        paintable = Gtk.WidgetPaintable.new(win)
        snapshot = Gtk.Snapshot()
        paintable.snapshot(snapshot, win.get_width(), win.get_height())
        node = snapshot.to_node()
        if node is not None:
            win.get_renderer().render_texture(node, None).save_to_png(path)
        return False

    def _complete_oauth(self, uri):
        def done(text):
            util.log("app", f"OAuth result: {text}")
            self.window.on_oauth_result(text)

        util.run_async(lambda: self.container.complete_oauth(uri), done)


def main(argv=None):
    return Application().run(argv if argv is not None else sys.argv)
