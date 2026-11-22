"""Character list and editor (model folder, idle motions, persona, emotion mapping, placement)."""

import os
from dataclasses import replace

from gi.repository import Adw, GLib, Gio, Gtk

from .. import character as ch
from ..avatar import emotion as emo
from ..avatar.pmx_morph_names import read_cached
from ..avatar.suggester import suggest
from ..util import on_main, run_async
from . import card_ui
from .common import button, clear, plain_row, confirm, label, vbox

IMPORT_ERRORS = {ch.NO_PMX: "PMXファイルが見つかりません", ch.INVALID_PATH: "フォルダの構造が不正です",
                 ch.TOO_LARGE: "ファイルが大きすぎます", ch.IO: "読み込みに失敗しました"}


def _import_error(e):
    return IMPORT_ERRORS.get(getattr(e, "error", None), "読み込みに失敗しました")


class CharacterListPage:
    def __init__(self, win, container):
        self.win = win
        self.c = container
        self.box = vbox(18)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=720, margin_top=12, margin_bottom=24, margin_start=12, margin_end=12)
        clamp.set_child(self.box)
        sw.set_child(clamp)
        tv.set_content(sw)
        self.page = Adw.NavigationPage(title="キャラクター", tag="characters", child=tv)
        self._l = container.db.changed.connect(lambda t: on_main(self.refresh) if t == "characters" else None)
        self.page.connect("hidden", lambda *_: container.db.changed.disconnect(self._l))
        self.page.connect("showing", lambda *_: self.refresh())
        self.refresh()

    def refresh(self):
        clear(self.box)
        top = Gtk.Box(spacing=8)
        top.append(button("新しいキャラクター", lambda: self.win.push(CharacterEditor(self.win, self.c, None).page),
                          "suggested-action", halign=Gtk.Align.START))
        top.append(button("カードを取り込む", lambda: card_ui.import_flow(self.win, self.c, self.refresh), halign=Gtk.Align.START,
                          tooltip_text="書き出したキャラクターカード（PNG）から新しいキャラクターを追加します"))
        self.box.append(top)
        chars = self.c.characters.all()
        if not chars:
            self.box.append(label("キャラクターがいません。「新しいキャラクター」から作成できます。", "dim-label"))
            return
        selected = self.win.controller.state.character
        g = Adw.PreferencesGroup()
        for c in chars:
            persona = c.persona.strip().splitlines()[0][:60] if c.persona.strip() else "（性格・口調なし）"
            badges = ["読み込み済み" if c.model_pmx else "モデル未設定"]
            if selected is not None and selected.id == c.id:
                badges.insert(0, "使用中")
            row = plain_row(Adw.ActionRow, c.display_name, f"{' ・ '.join(badges)}\n{persona}")
            row.add_suffix(button("選択", lambda cid=c.id: self._select(cid), valign=Gtk.Align.CENTER))
            row.add_suffix(button("編集", lambda cid=c.id: self.win.push(CharacterEditor(self.win, self.c, cid).page),
                                  valign=Gtk.Align.CENTER))
            row.add_suffix(button("削除", lambda c=c: confirm(
                self.win, f"「{c.display_name}」を削除しますか？", "読み込んだモデルとモーションのファイルも削除されます。会話履歴は残ります。",
                "削除", lambda: run_async(lambda: self.c.character_assets.delete_character(c.id), None,
                                         lambda e: self.win.toast("操作に失敗しました"))),
                "destructive-action", valign=Gtk.Align.CENTER))
            g.add(row)
        self.box.append(g)

    def _select(self, cid):
        self.win.controller.switch_character(cid)
        self.refresh()


class CharacterEditor:
    def __init__(self, win, container, cid):
        self.win = win
        self.c = container
        orig = container.characters.get(cid) if cid else None
        self.original = orig
        self.draft = orig or ch.Character(0, "")
        self.imported = set()
        self.dirty = False
        self.busy = False
        self.morph_names = []
        self.box = vbox(18)
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar(show_back_button=False)
        back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="戻る")
        back.connect("clicked", lambda *_: self._back())
        header.pack_start(back)
        save = Gtk.Button(label="保存", css_classes=["suggested-action"])
        save.connect("clicked", lambda *_: self._save())
        header.pack_end(save)
        tv.add_top_bar(header)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=760, margin_top=12, margin_bottom=24, margin_start=12, margin_end=12)
        clamp.set_child(self.box)
        sw.set_child(clamp)
        tv.set_content(sw)
        self.page = Adw.NavigationPage(title="キャラクターを編集" if orig else "キャラクターを作成", tag="editor", child=tv,
                                       can_pop=False)
        self._load_morph_names()
        self.refresh()

    # ---- state helpers ----------------------------------------------------------------------------------------

    def _edit(self, rebuild=False, **kw):
        self.draft = replace(self.draft, **kw)
        self.dirty = True
        if rebuild:
            self.refresh()

    def _load_morph_names(self):
        pmx = self.draft.model_pmx
        if not pmx or not self.c.character_assets.is_inside_models(pmx):
            self.morph_names = []
            return

        def done(names):
            self.morph_names = names

        run_async(lambda: read_cached(pmx), done)

    # ---- layout -----------------------------------------------------------------------------------------------

    def refresh(self):
        clear(self.box)
        d = self.draft
        g = Adw.PreferencesGroup()
        name = Adw.EntryRow(title="表示名", text=d.display_name)
        name.connect("changed", lambda w: self._edit(display_name=ch.sanitize_line(w.get_text(), ch.NAME_MAX)))
        g.add(name)
        self.box.append(g)

        g = Adw.PreferencesGroup(title="性格・口調", description="キャラクターの口調や性格を書いてください")
        tvw = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, height_request=140, css_classes=["card", "persona"],
                           top_margin=8, bottom_margin=8, left_margin=8, right_margin=8)
        tvw.get_buffer().set_text(d.persona)
        counter = label(f"{len(d.persona)} / {ch.PERSONA_MAX}", "dim-label", xalign=1.0)

        def persona_changed(buf):
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            clean = ch.sanitize_persona(text)
            if clean != text:
                GLib.idle_add(lambda: (buf.set_text(clean), False)[1])
            counter.set_label(f"{len(clean)} / {ch.PERSONA_MAX}")
            self._edit(persona=clean)

        tvw.get_buffer().connect("changed", persona_changed)
        g.add(tvw)
        g.add(counter)
        self.box.append(g)

        # model
        g = Adw.PreferencesGroup(title="モデル")
        g.add(Adw.ActionRow(title=os.path.basename(d.model_pmx) if d.model_pmx else "モデル未設定"))
        mrow = Adw.ActionRow()
        if self.busy:
            mrow.add_suffix(label("読み込み中…", "dim-label", wrap=False))
        else:
            if d.model_pmx:
                mrow.add_suffix(button("モデルを外す", lambda: self._set_model(None), valign=Gtk.Align.CENTER))
            mrow.add_suffix(button("PMXフォルダを選び直す" if d.model_pmx else "PMXフォルダを選ぶ", self._pick_model, valign=Gtk.Align.CENTER))
        g.add(mrow)
        self.box.append(g)

        # idle motions
        g = Adw.PreferencesGroup(title="待機モーション")
        if not d.idle_vmds:
            g.add(Adw.ActionRow(title="待機モーションはありません"))
        for p in d.idle_vmds:
            btn = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                             tooltip_text=f"{os.path.basename(p)}を削除")
            btn.connect("clicked", lambda *_a, p=p: self._edit(True, idle_vmds=tuple(x for x in self.draft.idle_vmds if x != p)))
            rm = Adw.ActionRow(title=os.path.basename(p))
            rm.add_suffix(btn)
            g.add(rm)
        add = Adw.ActionRow()
        add.add_suffix(button("VMDを追加", self._pick_idle, valign=Gtk.Align.CENTER,
                              sensitive=len(d.idle_vmds) < ch.MAX_IDLE_MOTIONS))
        g.add(add)
        self.box.append(g)

        # emotion mapping
        g = Adw.PreferencesGroup(title="感情マッピング")
        if self.morph_names:
            auto = Adw.ActionRow(title="モーフ名から自動で当てはめる",
                                 subtitle="モデルのモーフ名から感情ごとの候補を入れます。すでに入力した感情はそのままです。")
            auto.add_suffix(button("自動で当てはめる", self._autofill, valign=Gtk.Align.CENTER))
            g.add(auto)
        for e in emo.EMOTIONS:
            g.add(self._emotion_row(e))
        self.box.append(g)

        # transform
        g = Adw.PreferencesGroup(title="表示位置", description="保存後にチャット画面で確認してください。")
        for title, attr, rng, digits in (("横位置", "x", ch.X_RANGE, 2), ("縦位置", "y", ch.Y_RANGE, 2),
                                         ("拡大", "scale", ch.SCALE_RANGE, 2), ("回転（度）", "rot_y_deg", ch.ROT_RANGE, 0)):
            row = Adw.ActionRow(title=title)
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, rng[0], rng[1], 0.01 if digits else 1)
            scale.set_value(getattr(d, attr))
            scale.set_digits(digits)
            scale.set_draw_value(True)
            scale.set_hexpand(True)
            scale.set_size_request(180, -1)
            scale.connect("value-changed", lambda w, a=attr, r=rng: self._edit(**{a: ch.clamp(w.get_value(), r)}))
            row.add_suffix(scale)
            g.add(row)
        reset = Adw.ActionRow()
        reset.add_suffix(button("初期値に戻す", lambda: self._edit(True, x=0.0, y=0.0, scale=1.0, rot_y_deg=0.0), valign=Gtk.Align.CENTER))
        g.add(reset)
        self.box.append(g)

        # card export (what is in the form now, saved or not)
        g = Adw.PreferencesGroup(title="キャラクターカード",
                                 description="このキャラクターを1枚のPNGに書き出します。モデル・モーションも入ります（APIキー・会話・背景は入りません）。")
        row = Adw.ActionRow()
        row.add_suffix(button("カードを書き出す", self._export_card, valign=Gtk.Align.CENTER, sensitive=not self.busy))
        g.add(row)
        self.box.append(g)

    def _export_card(self):
        d = self.draft
        name = ch.sanitize_line(d.display_name, ch.NAME_MAX).strip()
        card_ui.export_flow(self.win, self.c, replace(d, display_name=name or "キャラクター",
                                                      persona=ch.sanitize_persona(d.persona)))

    def _emotion_row(self, e):
        action = self.draft.emotion_map.get(e) or emo.EmotionAction(())
        exp = Adw.ExpanderRow(title=emo.LABELS[e],
                              subtitle=f"モーフ{len(action.morphs)}件・アクション{'あり' if action.action_vmd else 'なし'}")
        for i, m in enumerate(action.morphs):
            exp.add_row(self._morph_row(e, i, m))
        add = Adw.ActionRow()
        add.add_suffix(button("モーフを追加", lambda: self._add_morph(e), valign=Gtk.Align.CENTER,
                              sensitive=len(action.morphs) < ch.MAX_MORPH_ROWS))
        exp.add_row(add)
        act = Adw.ActionRow(title=f"アクション: {os.path.basename(action.action_vmd)}" if action.action_vmd else "アクションなし")
        act.add_suffix(button("アクションVMDを選ぶ", lambda: self._pick_action(e), valign=Gtk.Align.CENTER))
        if action.action_vmd:
            act.add_suffix(button("アクションを外す", lambda: self._set_action(e, None), valign=Gtk.Align.CENTER))
        exp.add_row(act)
        return exp

    def _morph_row(self, e, i, m):
        row = Adw.ActionRow()
        entry = Gtk.Entry(text=m.name, placeholder_text="モーフ名", hexpand=True, valign=Gtk.Align.CENTER, width_chars=8)
        entry.connect("changed", lambda w: self._update_morph(e, i, name=ch.sanitize_line(w.get_text(), ch.MORPH_NAME_MAX)))
        row.add_prefix(entry)
        if self.morph_names:
            mb = Gtk.MenuButton(icon_name="view-list-symbolic", valign=Gtk.Align.CENTER, tooltip_text="モデルのモーフ名の候補を表示")
            pop = Gtk.Popover()
            lst = vbox(2)
            for n in self.morph_names[:300]:
                lst.append(button(n, lambda n=n: (entry.set_text(n), pop.popdown()), "flat"))
            sw = Gtk.ScrolledWindow(max_content_height=320, propagate_natural_height=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
            sw.set_child(lst)
            pop.set_child(sw)
            mb.set_popover(pop)
            row.add_suffix(mb)
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 0.05)
        scale.set_value(m.weight)
        scale.set_digits(2)
        scale.set_draw_value(True)
        scale.set_size_request(110, -1)
        scale.set_tooltip_text("強さ")
        scale.connect("value-changed", lambda w: self._update_morph(e, i, weight=ch.clamp(w.get_value(), (0.0, 1.0))))
        row.add_suffix(scale)
        rm = Gtk.Button(icon_name="list-remove-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"], tooltip_text="モーフ行を削除")
        rm.connect("clicked", lambda *_: self._remove_morph(e, i))
        row.add_suffix(rm)
        return row

    # ---- emotion edits ----------------------------------------------------------------------------------------

    def _action(self, e):
        return self.draft.emotion_map.get(e) or emo.EmotionAction(())

    def _put(self, e, action, rebuild=True):
        m = dict(self.draft.emotion_map)
        if not action.morphs and not action.action_vmd:
            m.pop(e, None)
        else:
            m[e] = action
        self._edit(rebuild, emotion_map=m)

    def _add_morph(self, e):
        a = self._action(e)
        if len(a.morphs) >= ch.MAX_MORPH_ROWS:
            self.win.toast("1つの感情に設定できるモーフは8個までです")
            return
        self._put(e, emo.EmotionAction(a.morphs + (emo.MorphSpec("", 1.0),), a.action_vmd))

    def _update_morph(self, e, i, **kw):
        a = self._action(e)
        morphs = list(a.morphs)
        if i < len(morphs):
            morphs[i] = replace(morphs[i], **kw)
            self._put(e, emo.EmotionAction(tuple(morphs), a.action_vmd), rebuild=False)

    def _remove_morph(self, e, i):
        a = self._action(e)
        self._put(e, emo.EmotionAction(tuple(m for j, m in enumerate(a.morphs) if j != i), a.action_vmd))

    def _set_action(self, e, path):
        a = self._action(e)
        self._put(e, emo.EmotionAction(a.morphs, path))

    def _autofill(self):
        sug = suggest(self.morph_names)
        m = dict(self.draft.emotion_map)
        for e, specs in sug.items():
            cur = m.get(e)
            if cur is None or not cur.morphs:
                m[e] = emo.EmotionAction(tuple(specs[:ch.MAX_MORPH_ROWS]), cur.action_vmd if cur else None)
        self._edit(True, emotion_map=m)

    # ---- files ------------------------------------------------------------------------------------------------

    def _vmd_dialog(self, title, multiple, on_paths):
        f = Gtk.FileFilter(name="VMD")
        f.add_pattern("*.vmd")
        f.add_pattern("*.VMD")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        d = Gtk.FileDialog(title=title, filters=filters)

        def done(dlg, res):
            try:
                if multiple:
                    files = dlg.open_multiple_finish(res)
                    paths = [files.get_item(i).get_path() for i in range(files.get_n_items())]
                else:
                    paths = [dlg.open_finish(res).get_path()]
            except GLib.Error:
                return
            paths = [p for p in paths if p]
            bad = [p for p in paths if not p.lower().endswith(".vmd")]
            if bad:
                self.win.toast("VMDファイル（.vmd）のみ追加できます")
            on_paths([p for p in paths if p.lower().endswith(".vmd")])

        (d.open_multiple if multiple else d.open)(self.win, None, done)

    def _import_motions(self, paths, on_done):
        def work():
            return [self.c.character_assets.import_motion(p) for p in paths]

        def done(out):
            self.imported.update(out)
            on_done(out)

        run_async(work, done, lambda e: self.win.toast(_import_error(e)))

    def _pick_idle(self):
        def got(paths):
            room = ch.MAX_IDLE_MOTIONS - len(self.draft.idle_vmds)
            self._import_motions(paths[:room], lambda out: self._edit(True, idle_vmds=self.draft.idle_vmds + tuple(out)))

        self._vmd_dialog("VMDを追加", True, got)

    def _pick_action(self, e):
        self._vmd_dialog("アクションVMDを選ぶ", False,
                         lambda paths: paths and self._import_motions(paths[:1], lambda out: self._set_action(e, out[0])))

    def _pick_model(self):
        d = Gtk.FileDialog(title="PMXフォルダを選ぶ")

        def done(dlg, res):
            try:
                folder = dlg.select_folder_finish(res).get_path()
            except (GLib.Error, AttributeError):
                return
            if not folder:
                return
            self.busy = True
            self.refresh()

            def ok(pmx):
                self.busy = False
                self.imported.add(pmx)
                self._set_model(pmx)

            def fail(e):
                self.busy = False
                self.win.toast(_import_error(e))
                self.refresh()

            run_async(lambda: self.c.character_assets.import_model(folder), ok, fail)

        d.select_folder(self.win, None, done)

    def _set_model(self, pmx):
        self._edit(True, model_pmx=pmx)
        self._load_morph_names()
        GLib.timeout_add(600, lambda: (self.refresh() if self.morph_names else None, False)[1])

    # ---- save / discard ---------------------------------------------------------------------------------------

    def _save(self):
        d = self.draft
        name = d.display_name.strip()
        if not name or len(name) > ch.NAME_MAX:
            self.win.toast("表示名を1〜40文字で入力してください")
            return
        m = {}
        for e, a in d.emotion_map.items():
            morphs = tuple(x for x in a.morphs if x.name.strip())
            if morphs or a.action_vmd:
                m[e] = emo.EmotionAction(morphs, a.action_vmd)
        final = replace(d, display_name=name, persona=ch.sanitize_persona(d.persona), emotion_map=m)
        old_paths = set(self.original.asset_paths()) if self.original else set()
        stale = (old_paths | self.imported) - set(final.asset_paths())

        def work():
            cid = self.c.characters.save(final)
            self.c.character_assets.release_assets(stale)
            if self.c.settings.selected_character_id() is None:
                self.c.settings.set_selected_character_id(cid)
            return cid

        def done(_):
            self.dirty = False
            self.imported.clear()
            self.win.toast("保存しました")
            self._pop()

        run_async(work, done, lambda e: self.win.toast("保存に失敗しました"))

    def _back(self):
        if not self.dirty and not self.imported:
            self._pop()
            return

        def discard():
            paths = set(self.imported)
            run_async(lambda: self.c.character_assets.release_assets(paths))
            self._pop()

        confirm(self.win, "変更を破棄しますか？", "保存していない変更と、読み込んだファイルが失われます。", "破棄", discard)

    def _pop(self):
        self.page.set_can_pop(True)
        self.win.nav.pop()
