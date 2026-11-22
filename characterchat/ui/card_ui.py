"""Character card screens' helpers: the card picture, the export flow (editor) and the import flow (list)."""

import io
import os

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from .. import card  # noqa: E402
from ..util import run_async  # noqa: E402
from .common import confirm  # noqa: E402

EXPORT_WARNING = "モデルやモーションの利用規約を確認し、渡してよい素材だけを書き出してください。"


def card_picture(name):
    """The card's picture: a gradient with the name. (The Linux app has no offscreen render of the character, so the
    picture is a name card; the character itself is in the payload.) Falls back to a plain gradient."""
    try:
        import cairo
        w, h = 512, 768
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surface)
        grad = cairo.LinearGradient(0, 0, 0, h)
        grad.add_color_stop_rgb(0, 0x1B / 255, 0x2A / 255, 0x49 / 255)
        grad.add_color_stop_rgb(1, 0x6A / 255, 0x4C / 255, 0x93 / 255)
        cr.set_source(grad)
        cr.paint()
        import gi
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Sans Bold 44"))
        layout.set_width(int((w - 64) * Pango.SCALE))
        layout.set_alignment(Pango.Alignment.CENTER)
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        layout.set_text(name or "", -1)
        _tw, th = layout.get_pixel_size()
        cr.set_source_rgb(1, 1, 1)
        cr.move_to(32, (h - th) / 2)
        PangoCairo.show_layout(cr, layout)
        buf = io.BytesIO()
        surface.write_to_png(buf)
        return buf.getvalue()
    except Exception:
        return card.solid_png()


def png_filter():
    f = Gtk.FileFilter(name="画像（PNG）")
    f.add_mime_type("image/png")
    f.add_pattern("*.png")
    filters = Gio.ListStore.new(Gtk.FileFilter)
    filters.append(f)
    return f, filters


def export_flow(win, container, character):
    """Warns once, asks where to save, then writes the card on a worker thread. [character] may be unsaved."""
    def start():
        f, filters = png_filter()
        base = "".join(c for c in character.display_name if c not in '/\\:*?"<>|').strip() or "character"
        dialog = Gtk.FileDialog(title="カードを書き出す", initial_name=f"{base}.png", filters=filters, default_filter=f)
        dialog.save(win, None, lambda d, r: chosen(d, r))

    def chosen(dialog, result):
        try:
            path = dialog.save_finish(result).get_path()
        except GLib.Error:
            return  # cancelled
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        root = container.character_assets.root
        png = card_picture(character.display_name)

        def work():
            tmp = path + ".part"
            try:
                with open(tmp, "wb") as out:
                    card.export_card(character, root, png, out)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

        def failed(e):
            win.toast(card.PROBLEM_TEXT.get(getattr(e, "error", None), card.PROBLEM_TEXT[card.IO]))

        win.toast("書き出しています…")
        run_async(work, lambda _r: win.toast("カードを書き出しました"), failed)

    confirm(win, "カードを書き出します", EXPORT_WARNING, "書き出す", start, destructive=False)


def import_flow(win, container, on_done):
    f, filters = png_filter()
    dialog = Gtk.FileDialog(title="カードを取り込む", filters=filters, default_filter=f)

    def chosen(dlg, result):
        try:
            path = dlg.open_finish(result).get_path()
        except GLib.Error:
            return
        if not path:
            return
        assets = container.character_assets

        def work():
            with assets.gate:  # the start-up sweep must not remove what is being extracted
                pass
            character = card.import_card(path, assets.root)
            try:
                return container.characters.save(character)
            except BaseException:
                assets.release_assets(character.asset_paths())
                raise

        def failed(e):
            win.toast(card.PROBLEM_TEXT.get(getattr(e, "error", None), card.PROBLEM_TEXT[card.IO]))

        def done(_cid):
            win.toast("カードを取り込みました")
            on_done()

        win.toast("取り込んでいます…")
        run_async(work, done, failed)

    dialog.open(win, None, chosen)
