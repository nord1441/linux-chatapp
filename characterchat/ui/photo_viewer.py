"""Full-size view of an attached photo; click, Esc or the close button dismisses it."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402


class PhotoViewer(Gtk.Window):
    def __init__(self, parent, image_path):
        super().__init__(title="写真", transient_for=parent, modal=True, default_width=900, default_height=680)
        picture = Gtk.Picture.new_for_filename(image_path)
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        picture.set_can_shrink(True)
        overlay = Gtk.Overlay()
        overlay.set_child(picture)
        close = Gtk.Button(label="閉じる", halign=Gtk.Align.END, valign=Gtk.Align.START, margin_top=8, margin_end=8,
                           css_classes=["pill"])
        close.connect("clicked", lambda *_: self.close())
        overlay.add_overlay(close)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.close())
        picture.add_controller(click)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.set_child(overlay)

    def _on_key(self, _ctl, keyval, _code, _state):
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False
