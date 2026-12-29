"""Chat screen state machine (the Android ChatViewModel). All state is touched on the UI thread; turns, storage and
memory recording run on worker threads and report back through util.on_main.

Sessions: at start the selected character's latest session continues (there is no idle-time gap by default); every
send re-checks the policy (except the first send after an explicit resume). Switching character or "new conversation"
starts a new session; switching the LLM keeps it. A turn still running when the session changes finishes in the
background and is saved to its own session.
"""

import random
import threading
from dataclasses import dataclass, replace

from ..avatar.controller import AvatarController
from ..avatar.emotion import NEUTRAL
from ..llm.registry import provider_label
from ..llm.types import OTHER, User
from ..util import CancelToken, Cancelled, Observable, Timer, log, on_main, run_async
from .engine import ChatEngine
from .photo_text import placeholder
from .repository import needs_new_session, now_ms

HISTORY_TURNS = 20
MAX_PHOTOS = 4
EMOTION_REVERT_SECONDS = 5.0
MAX_REPLY_DELAY_SECONDS = 2 * 60.0
ONLINE_AFTER_REPLY_SECONDS = 30.0
TURN_TIMEOUT_SECONDS = 300
NO_CHARACTER = "キャラクターが未設定です"
NO_LLM = "LLMが選択されていません"
INTERRUPTED = "応答が途中で終了しました"
SAVE_FAILED = "メッセージを保存できませんでした"
PHOTOS_MAYBE_UNSUPPORTED = "いまのモデルは画像に対応していないかもしれません"
REPORT_SUBJECT = "[Character Chat] AIの返事の報告"
REPORT_RECIPIENT = ""  # developer address for reports; empty = the user picks one


def tool_label(name):
    s = "".join(c for c in name if c.isascii() and (c.isalnum() or c in "_.-"))[:40]
    return s or "ツール"


@dataclass(frozen=True)
class ChatError:
    kind: str
    message: str
    can_retry: bool
    photo_hint: bool = False


@dataclass(frozen=True)
class ChatState:
    messages: tuple = ()
    streaming_text: str = ""
    tool_status: str = None
    error: ChatError = None
    character: object = None
    characters: tuple = ()
    llm: tuple = None
    session_id: int = None
    busy: bool = False
    ready: bool = False
    draft_photos: tuple = ()
    branch_message_id: int = None
    # Delayed replies: the character is "away" until the random delay is over (busy stays set, sending is allowed).
    waiting: bool = False
    # The model is generating the reply right now (not while waiting out the delay).
    typing: bool = False
    # The character reads the message and answers, and stays online for ONLINE_AFTER_REPLY_SECONDS after the reply.
    online: bool = False


class _Turn:
    def __init__(self, session_id, character, history, text, photos=(), images=()):
        self.session_id = session_id
        self.character = character
        self.history = history
        self.text = text
        self.photos = tuple(photos)  # NewAttachment rows stored with the user message
        self.images = tuple(images)  # LlmImage list actually sent (empty = photos go as a text placeholder)
        self.cancel = CancelToken()


class _Waiting:
    """A delayed reply being waited out: the user messages sent meanwhile (oldest first) are answered together."""

    def __init__(self, base, texts, photos):
        self.base = base
        self.texts = list(texts)
        self.photos = list(photos)
        self.timer = None
        self.detached = False  # the conversation was left: the wait goes on, the reply is saved to its session


class ChatController:
    def __init__(self, container):
        self.c = container
        self.state = ChatState()
        self.changed = Observable()
        self._skip_gap_once = False
        self._active = None
        self._retry = None
        self._revert = None
        self._avatar = None  # AvatarController
        self._host = None  # has apply_character(c)
        self._waiting = None
        self._online_timer = None
        # Sessions with a turn between "send accepted" and "reply saved / turn over" (waiting, generating, detached
        # ones included), counted per session. Guarded by a lock: a worker thread (the backup pull) reads it.
        self._inflight = {}
        self._inflight_lock = threading.Lock()
        # Emits session_id after a turn's assistant reply is saved (never for failed or cancelled turns). Listeners run
        # on the emitting worker thread, so they must be thread-safe (BackupSync.request_sync is).
        self.turn_completed = Observable()
        self.reply_delay = lambda: random.uniform(0, MAX_REPLY_DELAY_SECONDS)
        container.db.changed.connect(lambda table: on_main(self._on_db_changed, table))
        container.settings.changed.connect(lambda key: on_main(self._on_setting, key))
        self._initialize()
        self._restore_wait()

    # ---- in-flight sessions ------------------------------------------------------------------------------------

    def busy_session_ids(self):
        """Ids of the sessions with a reply in flight (accepted send, delayed-reply wait, generation), including turns
        detached from the screen. Safe to call from any thread; returns a new set."""
        with self._inflight_lock:
            return set(self._inflight)

    def _mark_busy(self, sid):
        with self._inflight_lock:
            self._inflight[sid] = self._inflight.get(sid, 0) + 1

    def _unmark_busy(self, sid):
        with self._inflight_lock:
            n = self._inflight.get(sid, 0) - 1
            if n > 0:
                self._inflight[sid] = n
            else:
                self._inflight.pop(sid, None)

    # ---- state ------------------------------------------------------------------------------------------------

    def _set(self, **kw):
        self.state = replace(self.state, **kw)
        self.changed.emit(self.state)

    def _initialize(self):
        chars = tuple(self.c.characters.all())
        sel_id = self.c.settings.selected_character_id()
        ch = next((x for x in chars if x.id == sel_id), chars[0] if chars else None)
        continued = None
        if ch is not None:
            recent = next((s for s in self.c.chats.sessions() if s.character_id == ch.id), None)
            if recent is not None and not needs_new_session(recent.last_activity_at, now_ms()):
                continued = recent.id
        self.state = ChatState(characters=chars, character=ch, llm=self.c.settings.llm_selection(), session_id=continued,
                               ready=True, messages=tuple(self.c.chats.messages(continued)) if continued else ())

    def _reload_messages(self):
        sid = self.state.session_id
        self._set(messages=tuple(self.c.chats.messages(sid)) if sid else ())

    def _on_db_changed(self, table):
        if table == "messages":
            self._reload_messages()
        elif table == "characters":
            self._on_characters(tuple(self.c.characters.all()))

    def _on_setting(self, key):
        if key in ("llm.provider", "llm.model"):
            sel = self.c.settings.llm_selection()
            if sel is not None and sel != self.state.llm:
                self._set(llm=sel)

    def _on_characters(self, lst):
        cur = self.state.character
        updated = next((x for x in lst if cur and x.id == cur.id), None)
        self._set(characters=lst)
        if cur is not None and updated is None:
            self._reset_conversation()
            self._set_character(lst[0] if lst else None)
        elif cur is None and lst:
            self._set_character(lst[0])
        elif updated is not None and updated != cur:
            self._set_character(updated)

    def _set_character(self, ch):
        self._set(character=ch)
        if ch is not None and self._host is not None:
            self._host.apply_character(ch)

    # ---- avatar -----------------------------------------------------------------------------------------------

    def attach_avatar(self, port, host):
        self._avatar = AvatarController(port) if port else None
        self._host = host
        if self.state.character is not None and host is not None:
            host.apply_character(self.state.character)

    def _cancel_revert(self):
        if self._revert is not None:
            self._revert.cancel()
            self._revert = None

    def _schedule_revert(self, ch):
        self._cancel_revert()

        def revert():
            if self._avatar:
                self._avatar.apply(ch, NEUTRAL)

        self._revert = Timer(EMOTION_REVERT_SECONDS, revert)

    def _neutral_now(self):
        self._cancel_revert()
        if self._avatar and self.state.character:
            self._avatar.apply(self.state.character, NEUTRAL)

    # ---- sending ----------------------------------------------------------------------------------------------

    def send(self, text):
        """Starts a turn. True when it was accepted (the UI may clear its input); False when ignored or failed up front."""
        t = text.strip()
        photos = self.state.draft_photos
        s = self.state
        if (not t and not photos) or (s.busy and not (s.waiting and s.branch_message_id is None)):  # while the character is away more can be sent
            return False
        if s.waiting:
            return self._add_while_waiting(t, photos)
        ch, sel = self.state.character, self.state.llm
        self._set(busy=True, error=None, streaming_text="", tool_status=None)
        self._cancel_revert()
        self._retry = None
        if ch is None:
            self._fail(None, ChatError(None, NO_CHARACTER, False))
            return False
        if sel is None:
            self._fail(None, ChatError(None, NO_LLM, False))
            return False
        images_allowed = self.photos_supported()
        if photos and not images_allowed:
            self._fail(None, ChatError(None, f"いまのモデル（{provider_label(sel[0])}）は画像に対応していません", False))
            return False
        branch = None
        marked = False
        try:
            if self.state.branch_message_id is not None and self.state.session_id is not None:
                branch = self.c.chats.branch(self.state.session_id, self.state.branch_message_id, now_ms())
                row = branch
            else:
                row = self._ensure_session(ch)
            self._mark_busy(row.id)  # before the user message exists, so a pull cannot slip in between
            marked = True
            history = self.c.chats.to_history(row.id, images_allowed)  # read BEFORE the new user message
            self.c.chats.append(row.id, "user", t, None, now_ms(), attachments=photos)
        except Exception:
            if marked:
                self._unmark_busy(row.id)
            if branch is not None:  # nothing of a failed edit may stay behind: the draft and branch mode are kept
                try:
                    self.c.chats.delete_local(branch.id)
                except Exception:
                    pass
            self._fail(None, ChatError(None, SAVE_FAILED, False))
            return False
        self._set(draft_photos=())  # the files now belong to the stored message
        if branch is not None:
            self._skip_gap_once = True
            self._set(session_id=branch.id, messages=tuple(self.c.chats.messages(branch.id)), branch_message_id=None)
        if self.c.settings.delayed_reply_enabled():
            delay = min(max(self.reply_delay(), 0.0), MAX_REPLY_DELAY_SECONDS)
            self._wait_then_run(_Turn(row.id, ch, history, ""), [t], photos, sel, delay)
            return True
        try:
            images = self.c.chats.load_images(photos) if images_allowed else []
        except Exception:
            self._unmark_busy(row.id)
            raise
        self._run_turn(_Turn(row.id, ch, history, t, photos, images), sel)
        return True

    # ---- delayed replies --------------------------------------------------------------------------------------

    def _add_while_waiting(self, t, photos):
        """A message sent while the character is away: stored now, answered together with the earlier ones."""
        w = self._waiting
        if w is None:
            return False
        try:
            self.c.chats.append(w.base.session_id, "user", t, None, now_ms(), attachments=photos)
        except Exception:
            self._set(error=ChatError(None, SAVE_FAILED, False))
            return False
        w.texts.append(t)
        w.photos.extend(photos)
        self._set(draft_photos=())
        return True

    def _wait_then_run(self, base, texts, photos, sel, delay_s):
        """The character is away for delay_s, then reads all texts (and photos) and answers them in one turn, online."""
        w = _Waiting(base, texts, photos)
        self._waiting = w
        self._cancel_online()
        try:
            self.c.settings.put_pending_reply(base.session_id, now_ms() + int(delay_s * 1000))  # a restart keeps the remaining time
        except Exception:
            pass
        self._set(waiting=True, online=False)
        w.timer = Timer(delay_s, lambda: self._wait_done(w, sel))

    def _wait_done(self, w, sel):
        if self._waiting is w:
            self._waiting = None
        try:
            self.c.settings.remove_pending_reply(w.base.session_id)
        except Exception:
            pass
        if not w.detached:
            self._set(waiting=False, online=True)
        try:
            images = self.c.chats.load_images(w.photos) if (w.photos and self.photos_supported()) else []
        except Exception:
            self._unmark_busy(w.base.session_id)
            raise
        text = "\n".join(x for x in w.texts if x.strip())
        base = w.base
        self._run_turn(_Turn(base.session_id, base.character, base.history, text, w.photos, images), sel, detached=w.detached)

    def _restore_wait(self):
        """The app was closed during a delay: carry on with the time that is left (nothing left = answer now)."""
        try:
            pend = self.c.settings.pending_replies()
            if not pend:
                return
            s = self.state
            p = next((x for x in pend if x[0] == s.session_id), None)  # only the shown conversation is carried on
            self.c.settings.remove_pending_reply(None)
            if p is None or s.character is None or s.llm is None or s.session_id is None or s.busy:
                return
            pending = self.c.chats.history_and_pending(s.session_id, self.photos_supported())
            if not pending.texts:
                return
            self._set(busy=True, error=None, streaming_text="", tool_status=None)
            self._mark_busy(s.session_id)
            self._wait_then_run(_Turn(s.session_id, s.character, pending.history, ""), pending.texts, pending.photos, s.llm,
                                max(0.0, (p[1] - now_ms()) / 1000.0))
        except Exception as e:
            log("ChatController", f"restoring the wait failed: {type(e).__name__}")

    def _cancel_online(self):
        if self._online_timer is not None:
            self._online_timer.cancel()
            self._online_timer = None

    def _offline_soon(self):
        """The character stays online for a while after answering, then goes offline."""
        if not self.state.online:
            return
        self._cancel_online()
        self._online_timer = Timer(ONLINE_AFTER_REPLY_SECONDS, lambda: self._set(online=False))

    # ---- photos -----------------------------------------------------------------------------------------------

    def photos_supported(self):
        sel = self.state.llm
        if sel is None:
            return False
        client = self.c.registry.client(sel[0])
        return client is not None and bool(client.capabilities.images)

    def add_photos(self, paths, on_done=None):
        """Imports picked photos into the draft (at most MAX_PHOTOS in all). on_done(added, unreadable, over_limit) runs on
        the UI thread."""
        paths = list(paths)
        room = max(0, MAX_PHOTOS - len(self.state.draft_photos))
        over_limit = len(paths) > room
        chosen = paths[:room]

        def work():
            return [self.c.photos.import_file(p) for p in chosen]

        def done(results):
            ok = [a for a in results if a is not None]
            keep = ok[:max(0, MAX_PHOTOS - len(self.state.draft_photos))]  # another pick may have filled the draft meanwhile
            for a in ok[len(keep):]:
                self.c.photos.discard(a)
            self._set(draft_photos=self.state.draft_photos + tuple(keep))
            if on_done is not None:
                on_done(len(keep), len(results) - len(ok), over_limit or len(ok) > len(keep))

        run_async(work, done)

    def remove_photo(self, index):
        photos = list(self.state.draft_photos)
        if 0 <= index < len(photos):
            gone = photos.pop(index)
            self._set(draft_photos=tuple(photos))
            self.c.photos.discard(gone)

    def begin_branch_edit(self, message_id):
        """Enters edit-and-branch mode for one of this conversation's user messages; returns its text (None = refused).
        The draft photos become copies of the message's photos."""
        s = self.state
        m = next((x for x in s.messages if x.id == message_id and x.role == "user"), None)
        if m is None or s.busy or s.session_id is None:
            return None
        for a in s.draft_photos:
            self.c.photos.discard(a)
        self._set(draft_photos=tuple(self.c.chats.copy_attachments_for_draft(message_id)), branch_message_id=message_id)
        return m.text

    def cancel_branch_edit(self):
        if self.state.branch_message_id is None:
            return
        for a in self.state.draft_photos:
            self.c.photos.discard(a)
        self._set(draft_photos=(), branch_message_id=None)

    def retry_without_photos(self):
        """Re-runs the failed turn with every photo (history and this turn) replaced by a "[写真N枚]" text placeholder."""
        turn = self._retry
        if turn is None or self.state.busy or self.state.session_id != turn.session_id or self.state.llm is None:
            return
        self._retry = None
        self._set(busy=True, error=None, streaming_text="", tool_status=None)
        self._cancel_revert()
        history = [User(placeholder(len(m.images), m.text)) if isinstance(m, User) and m.images else m for m in turn.history]
        self._mark_busy(turn.session_id)
        self._run_turn(_Turn(turn.session_id, turn.character, history, turn.text, turn.photos, ()), self.state.llm)

    def retry(self):
        turn = self._retry
        if turn is None or self.state.busy or self.state.session_id != turn.session_id or self.state.llm is None:
            return
        self._retry = None
        self._set(busy=True, error=None, streaming_text="", tool_status=None)
        self._cancel_revert()
        self._mark_busy(turn.session_id)
        self._run_turn(_Turn(turn.session_id, turn.character, turn.history, turn.text, turn.photos, turn.images), self.state.llm)

    def _ensure_session(self, ch):
        now = now_ms()
        sid = self.state.session_id
        if sid is not None:
            row = self.c.chats.live_session(sid)
            if row is not None and row.character_id == ch.id and (self._skip_gap_once or not needs_new_session(row.last_activity_at, now)):
                self._skip_gap_once = False
                return row
        self._skip_gap_once = False
        row = self.c.chats.start_session(ch.id, now)
        self._set(session_id=row.id, messages=())
        return row

    def _run_turn(self, turn, sel, detached=False):
        """detached: the conversation was left during the wait, so the screen is not followed (the reply is still saved).
        The caller has marked turn.session_id busy; this turn's worker releases it when it is over."""
        provider, model = sel
        try:
            engine = ChatEngine(lambda: self.c.registry.client(provider), self.c.llm_tool_host, HISTORY_TURNS,
                                self.c.memory_database_id)
        except Exception:
            self._unmark_busy(turn.session_id)
            raise
        if not detached:
            self._active = turn
            self._cancel_online()  # she reads the message now: online until 30 s after the reply
            self._set(typing=True, online=True)
        timer = threading.Timer(TURN_TIMEOUT_SECONDS, turn.cancel.cancel)
        timer.daemon = True
        timer.start()

        def work():
            terminal = None
            saved = False
            try:
                try:
                    sent_text = turn.text if (turn.images or not turn.photos) else placeholder(len(turn.photos), turn.text)
                    for ev in engine.send(turn.character, turn.history, sent_text, model, turn.cancel, turn.images):
                        if ev[0] in ("complete", "failed"):
                            terminal = ev
                            break
                        on_main(self._on_event, turn, ev)
                except Cancelled:
                    pass
                except Exception as e:
                    log("ChatController", f"turn crashed: {type(e).__name__}")
                finally:
                    timer.cancel()
                if terminal is not None and terminal[0] == "complete":
                    saved = self._complete_bg(turn, sel, terminal)
                else:
                    on_main(self._on_failed, turn, terminal)
            finally:
                self._unmark_busy(turn.session_id)  # always, so a crash cannot leave the session stuck as busy
            if saved:
                self.turn_completed.emit(turn.session_id)

        threading.Thread(target=work, daemon=True).start()

    def _on_event(self, turn, ev):
        if self._active is not turn:
            return
        kind = ev[0]
        if kind == "emotion":
            if self._avatar:
                self._avatar.apply(turn.character, ev[1])
        elif kind == "text":
            self._set(streaming_text=self.state.streaming_text + ev[1])
        elif kind == "tool_running":
            self._set(tool_status=f"ツールを実行中: {tool_label(ev[1])}")
        elif kind == "tool_finished":
            self._set(tool_status=None)

    def _complete_bg(self, turn, sel, ev):
        """Worker thread: store the reply, record memory, then update the screen. True when a reply was saved."""
        _, reply, emotion = ev
        now = now_ms()
        label = f"{sel[0]}:{sel[1]}"
        row = None
        appended = False
        try:
            if reply.strip():
                self.c.chats.append(turn.session_id, "assistant", reply, emotion, now, label)
                appended = True
            row = self.c.chats.live_session(turn.session_id)
        except Exception:
            row = None
        if row is not None and reply.strip():
            name = turn.character.display_name
            threading.Thread(target=self.c.recorder.on_turn_complete,
                             args=(row, name, label, placeholder(len(turn.photos), turn.text), reply, now), daemon=True).start()
        on_main(self._on_complete, turn, row)
        return appended  # the caller releases the busy mark, then announces the completion

    def _on_complete(self, turn, row):
        if self._active is not turn:
            return
        self._active = None
        self._set(busy=False, typing=False, streaming_text="", tool_status=None, error=None)
        self._offline_soon()
        if row is None:
            if self.state.session_id == turn.session_id:
                self._set(session_id=None, messages=())
            if self._avatar:
                self._avatar.apply(turn.character, NEUTRAL)
            self._cancel_revert()
            return
        self._reload_messages()
        self._schedule_revert(turn.character)

    def _on_failed(self, turn, terminal):
        if self._active is not turn:
            return
        self._active = None
        if terminal is not None and terminal[0] == "failed":
            e = terminal[1]
            if e.kind == OTHER and (turn.images or any(isinstance(m, User) and m.images for m in turn.history)):
                self._fail(turn, ChatError(e.kind, PHOTOS_MAYBE_UNSUPPORTED, True, photo_hint=True))
            else:
                self._fail(turn, ChatError(e.kind, e.message or INTERRUPTED, True))
        else:
            self._fail(turn, ChatError(None, INTERRUPTED, True))

    def _fail(self, turn, error):
        self._retry = turn if error.can_retry else None
        self._set(busy=False, typing=False, streaming_text="", tool_status=None, error=error)
        self._offline_soon()
        if turn is not None:
            self._schedule_revert(turn.character)

    def dismiss_error(self):
        self._set(error=None)

    # ---- sessions / switching ---------------------------------------------------------------------------------

    def _reset_conversation(self):
        self.cancel_branch_edit()
        if self._waiting is not None:  # still away: the wait goes on and the reply is saved to its session
            self._waiting.detached = True
            self._waiting = None
        self._active = None  # a turn in flight finishes in the background and is saved to its session
        self._neutral_now()
        self._retry = None
        self._skip_gap_once = False
        self._set(session_id=None, messages=(), streaming_text="", tool_status=None, error=None, busy=False, waiting=False,
              typing=False, online=False)

    def new_conversation(self):
        self._reset_conversation()

    def start_conversation_with(self, cid):
        """A new conversation with character [cid]; None keeps the current one."""
        if cid is None or (self.state.character is not None and self.state.character.id == cid):
            self.new_conversation()
        else:
            self.switch_character(cid)  # already starts a fresh conversation

    def switch_character(self, cid):
        if self.state.character is not None and self.state.character.id == cid:
            return
        ch = next((x for x in self.state.characters if x.id == cid), None) or self.c.characters.get(cid)
        if ch is None:
            return
        self._reset_conversation()
        self._set_character(ch)
        run_async(lambda: self.c.settings.set_selected_character_id(ch.id))

    def switch_llm(self, sel):
        self._set(llm=sel)
        run_async(lambda: self.c.settings.set_llm_selection(*sel))

    def resume_session(self, session_id):
        """False when the session is gone or its character no longer exists."""
        live = self.c.chats.live_session(session_id)
        ch = self.c.characters.get(live.character_id) if live else None
        if live is None or ch is None:
            return False
        row = self.c.chats.resume(session_id, now_ms())
        if row is None:
            return False
        self._reset_conversation()
        if self.state.character != ch:
            self._set_character(ch)
            self.c.settings.set_selected_character_id(ch.id)
        self._skip_gap_once = True
        self._set(session_id=row.id)
        self._reload_messages()
        return True

    def delete_session(self, sid):
        if self.state.session_id == sid:
            self._reset_conversation()
        run_async(lambda: self.c.chats.delete_local(sid))

    # ---- report -----------------------------------------------------------------------------------------------

    def report(self, message_id):
        """(recipient, subject, body) for an assistant reply, or None."""
        s = self.state
        m = next((x for x in s.messages if x.id == message_id and x.role == "assistant"), None)
        if m is None:
            return None
        llm = m.llm_label or (f"{s.llm[0]}:{s.llm[1]}（報告時の選択）" if s.llm else "不明")
        from datetime import datetime

        body = "\n".join(["次のAIの返事を報告します。", "理由（任意）:", "", f"プロバイダー:モデル: {llm}",
                          f"キャラクター: {s.character.display_name if s.character else '不明'}",
                          f"日時: {datetime.fromtimestamp(m.created_at / 1000).astimezone().isoformat(timespec='seconds')}",
                          "", "---- 返事 ----", m.text, ""])
        return REPORT_RECIPIENT, REPORT_SUBJECT, body


def llm_choice_label(sel):
    return f"{provider_label(sel[0])}: {sel[1]}"


