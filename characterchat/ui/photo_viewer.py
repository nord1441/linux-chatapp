"""Full-size view of an attached photo; click, Esc or the close button dismisses it. "保存" copies the photo to a
place the user picks, so it can be used elsewhere."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
import os
import shutil

from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402


class PhotoViewer(Gtk.Window):
    def __init__(self, parent, image_path):
        self._path = image_path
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
        save = Gtk.Button(label="保存", halign=Gtk.Align.END, valign=Gtk.Align.END, margin_bottom=8, margin_end=8,
                          css_classes=["pill"], tooltip_text="写真を保存")
        save.connect("clicked", lambda *_: self._save())
        overlay.add_overlay(save)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.close())
        picture.add_controller(click)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.set_child(overlay)

    def _save(self):
        pictures = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
        dialog = Gtk.FileDialog(title="写真を保存", initial_name=os.path.basename(self._path))
        if pictures and os.path.isdir(pictures):
            dialog.set_initial_folder(Gio.File.new_for_path(pictures))
        dialog.save(self, None, self._saved)

    def _saved(self, dialog, result):
        try:
            target = dialog.save_finish(result).get_path()
        except GLib.Error:
            return  # cancelled
        try:
            shutil.copyfile(self._path, target)
            self._toast("保存しました")
        except OSError:
            self._toast("保存できませんでした")

    def _toast(self, text):
        parent = self.get_transient_for()
        if parent is not None and hasattr(parent, "toast"):
            parent.toast(text)

    def _on_key(self, _ctl, keyval, _code, _state):
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False
