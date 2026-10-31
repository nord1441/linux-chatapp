"""Fullscreen character over the background: a GTK background widget (image / looping muted video / gradient)
under a transparent GtkGLArea driven by libmmdchat. Loads parse the PMX on a worker thread (GL-free) and upload
on the UI thread, so the window never freezes while a big model is decoded."""

import os
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from ..avatar import renderer  # noqa: E402
from ..util import log  # noqa: E402

PAUSE_GAP = 0.25  # a longer gap between frames counts as a pause (minimized / hidden window)


class AvatarView(Gtk.Overlay):
    def __init__(self, on_load_result=None):
        super().__init__()
        self.on_load_result = on_load_result  # (model_rc, motion_rc) on the UI thread; rc -100 = renderer unavailable
        self._bg_holder = Gtk.Box(hexpand=True, vexpand=True)
        self.set_child(self._bg_holder)
        self._bg_widget = None
        self._media = None
        self._lib = renderer.load()
        self._handle = None
        self._character = None
        self._loaded_key = None
        self._generation = 0
        self._model_ready = False
        self._clock_origin = time.monotonic()
        self._clock_offset = 0.0
        self._last_frame = None
        self._elapsed = 0.0
        self.gl = None
        if self._lib is not None:
            self.gl = Gtk.GLArea(hexpand=True, vexpand=True, can_target=False)
            self.gl.set_allowed_apis(Gdk.GLAPI.GLES)
            self.gl.set_has_depth_buffer(True)
            self.gl.connect("realize", self._on_realize)
            self.gl.connect("unrealize", self._on_unrealize)
            self.gl.connect("render", self._on_render)
            self.add_overlay(self.gl)
            self.gl.add_tick_callback(self._on_tick)
        else:
            log("AvatarView", "native renderer not available; showing the background only")
        self.set_background(None)

    # ---- background -------------------------------------------------------------------------------------------

    def set_background(self, bg):
        """bg = (path, 'IMAGE'|'VIDEO') or None for the default gradient."""
        if self._media is not None:
            self._media.pause()
            self._media = None
        if self._bg_widget is not None:
            self._bg_holder.remove(self._bg_widget)
        widget = None
        if bg is not None and os.path.isfile(bg[0]):
            pic = Gtk.Picture(hexpand=True, vexpand=True, content_fit=Gtk.ContentFit.COVER, can_shrink=True)
            if bg[1] == "VIDEO":
                media = Gtk.MediaFile.new_for_filename(bg[0])
                media.set_loop(True)
                media.set_muted(True)
                media.play()
                self._media = media
                pic.set_paintable(media)
            else:
                pic.set_filename(bg[0])
            widget = pic
        if widget is None:
            widget = Gtk.Box(hexpand=True, vexpand=True, css_classes=["default-background"])
        self._bg_widget = widget
        self._bg_holder.append(widget)

    def set_paused(self, paused):
        if self._media is not None:
            if paused:
                self._media.pause()
            else:
                self._media.play()

    # ---- avatar port ------------------------------------------------------------------------------------------

    def apply_character(self, c):
        self._character = c
        key = (c.model_pmx, tuple(c.idle_vmds))
        if self._handle is not None and key != self._loaded_key:
            self._load(c)
        self._apply_transform()

    def _apply_transform(self):
        c = self._character
        if self._handle is not None and c is not None:
            self._lib.mmd_set_transform(self._handle, c.x, c.y, c.scale, c.rot_y_deg)

    def set_morph(self, name, weight, fade):
        if self._handle is not None and self._model_ready:
            self._lib.mmd_set_morph(self._handle, name.encode(), weight, fade)

    def clear_morphs(self, fade):
        if self._handle is not None:
            self._lib.mmd_clear_morphs(self._handle, fade)

    def play_action(self, vmd, fade):
        if self._handle is not None and self._model_ready and os.path.isfile(vmd):
            rc = self._lib.mmd_play_action(self._handle, vmd.encode(), fade)
            if rc != 0:
                log("AvatarView", f"play_action -> {rc}")

    # ---- loading ----------------------------------------------------------------------------------------------

    def _load(self, c):
        self._generation += 1
        gen = self._generation
        self._loaded_key = (c.model_pmx, tuple(c.idle_vmds))
        if not c.model_pmx:
            self._unload()
            return
        pmx = c.model_pmx
        vmds = [v for v in c.idle_vmds if os.path.isfile(v)]
        missing_motions = bool(c.idle_vmds) and not vmds

        def work():
            if not os.path.isfile(pmx):
                GLib.idle_add(self._adopt, gen, None, -3, -2)
                return
            h, mrc, vrc = renderer.prepare(pmx, vmds)
            if missing_motions and mrc == 0:
                vrc = -1
            GLib.idle_add(self._adopt, gen, h, mrc, vrc)

        threading.Thread(target=work, daemon=True).start()

    def _adopt(self, gen, prepared, mrc, vrc):
        if gen != self._generation or self._handle is None:
            renderer.free_prepared(prepared)
            return False
        if prepared is None:
            self._unload()
        else:
            self.gl.make_current()
            rc = self._lib.mmd_adopt(self._handle, prepared)
            self._model_ready = rc == 0
            if rc != 0:
                mrc = rc
            self._lib.mmd_reset_clock(self._handle)
            self._apply_transform()
        if self.on_load_result:
            self.on_load_result(mrc, vrc)
        return False

    def _unload(self):
        if self._handle is not None and self.gl.get_realized():
            self.gl.make_current()
            self._lib.mmd_unload(self._handle)
        self._model_ready = False

    # ---- GL lifecycle -----------------------------------------------------------------------------------------

    def _on_realize(self, area):
        area.make_current()
        if area.get_error() is not None:
            log("AvatarView", "GL context unavailable")
            self._report_fatal()
            return
        h = self._lib.mmd_create()
        if not h or not self._lib.mmd_init_gl(h):
            if h:
                self._lib.mmd_destroy(h)
            self._report_fatal()
            return
        self._handle = h
        self._lib.mmd_set_sphere_enabled(h, 0)
        self._loaded_key = None
        if self._character is not None:
            self.apply_character(self._character)

    def _report_fatal(self):
        if self.on_load_result:
            GLib.idle_add(lambda: (self.on_load_result(-100, -100), False)[1])

    def _on_unrealize(self, area):
        self._generation += 1
        if self._handle is not None:
            area.make_current()
            self._lib.mmd_destroy(self._handle)
            self._handle = None
        self._model_ready = False
        self._loaded_key = None

    def _on_tick(self, widget, frame_clock):
        now = time.monotonic()
        if self._last_frame is not None and now - self._last_frame > PAUSE_GAP:
            # Paused (hidden window): continue the clock without counting the gap; physics restarts at dt=0.
            self._clock_offset = self._elapsed
            self._clock_origin = now
            if self._handle is not None:
                self._lib.mmd_reset_clock(self._handle)
        self._last_frame = now
        t = self._clock_offset + (now - self._clock_origin)
        if t > self._elapsed:
            self._elapsed = t
        if self._handle is not None:
            widget.queue_render()
        return GLib.SOURCE_CONTINUE

    def _on_render(self, area, context):
        if self._handle is None:
            return False
        scale = area.get_scale_factor()
        self._lib.mmd_resize(self._handle, area.get_width() * scale, area.get_height() * scale)
        self._lib.mmd_render(self._handle, self._elapsed)
        return True


