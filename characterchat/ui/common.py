"""Shared bits of the settings screens."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402


def page(title, tag, content, scroll=True):
    """An Adw.NavigationPage with a header bar around content."""
    tv = Adw.ToolbarView()
    tv.add_top_bar(Adw.HeaderBar())
    if scroll:
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=720, margin_top=12, margin_bottom=24, margin_start=12, margin_end=12)
        clamp.set_child(content)
        sw.set_child(clamp)
        tv.set_content(sw)
    else:
        tv.set_content(content)
    p = Adw.NavigationPage(title=title, tag=tag)
    p.set_child(tv)
    return p


def plain_row(cls, title, subtitle="", **kw):
    """An Adw row whose title / subtitle are shown literally (Notion / LLM / imported text must not be parsed as markup).
    use_markup is switched off BEFORE the text is set."""
    row = cls(use_markup=False, **kw)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def vbox(spacing=12, **kw):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing, **kw)


def label(text, *classes, wrap=True, xalign=0.0, **kw):
    return Gtk.Label(label=text, wrap=wrap, xalign=xalign, css_classes=list(classes), **kw)


def clear(box):
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def confirm(parent, heading, body, action_label, on_ok, destructive=True):
    d = Adw.AlertDialog(heading=heading, body=body)
    d.add_response("cancel", "キャンセル")
    d.add_response("ok", action_label)
    if destructive:
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
    d.set_default_response("cancel")
    d.set_close_response("cancel")
    d.connect("response", lambda _d, r: on_ok() if r == "ok" else None)
    d.present(parent)
    return d


def message(parent, heading, body):
    d = Adw.AlertDialog(heading=heading, body=body)
    d.add_response("ok", "OK")
    d.present(parent)


def button(text, cb, *classes, **kw):
    b = Gtk.Button(label=text, css_classes=list(classes), **kw)
    b.connect("clicked", lambda *_: cb())
    return b


def open_uri(window, uri, on_error=None):
    def done(launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error:
            if on_error:
                on_error()

    Gtk.UriLauncher.new(uri).launch(window, None, done)


def form_dialog(parent, title, widgets, action_label, on_action, width=420):
    """A dialog with a header bar, the given widgets and one action button; it stays open until closed."""
    d = Adw.Dialog(title=title, content_width=width)
    tv = Adw.ToolbarView()
    header = Adw.HeaderBar()
    tv.add_top_bar(header)
    box = vbox(10, margin_top=12, margin_bottom=18, margin_start=18, margin_end=18)
    for w in widgets:
        box.append(w)
    act = Gtk.Button(label=action_label, css_classes=["suggested-action", "pill"], halign=Gtk.Align.CENTER)
    act.connect("clicked", lambda *_: on_action())
    box.append(act)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, max_content_height=640)
    sw.set_child(box)
    tv.set_content(sw)
    d.set_child(tv)
    d.present(parent)
    return d
