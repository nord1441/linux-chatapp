"""State-based chat backup, the write side (Android's BackupSync).

Not a queue: every pass looks at each session whose messages are ahead of its backup_state.writtenSeq or whose page is
in another database (BackupStateDao.dirty_session_ids), creates the Notion page if it has none, and appends the
missing messages in seq order, at most CHUNK per call, each line carrying the hash chain. writtenSeq advances only
after a chunk was accepted, so a crash in between resends lines; transcript.decode drops the duplicates by seq. A
transient failure keeps the session PENDING (other sessions continue, result RETRY); a permanent one or MAX_ATTEMPTS
makes it FAILED until retry_failed(). With pull on, the catch-up runs first under the same lock and a session with a
page is only written when its page was confirmed this pass.

This is its own lane: it never touches the memory recorder's queue or GTK. Notion text and foreign exception text are
never logged nor stored (only BackupError's fixed messages or an exception's type name).
"""

import dataclasses
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Set

from ...data.db import BackupState
from ...util import log
from .. import ids, text as notion_text
from ..recorder import DONE, RETRY
from ..tool_call import NotionWriteError, PERMANENT
from . import transcript
from .writer import BackupError

TITLE_MAX = 100
NAME_MAX = 100
ERROR_MAX = 160
UNKNOWN_CHARACTER = "不明"


class BackupConfig:
    """What the sync may do right now; read on every pass (settings and the Notion connection can change any time)."""

    def __init__(self, enabled, database_id, not_before, pull_enabled=lambda: False):
        self._enabled = enabled
        self._database_id = database_id
        self._not_before = not_before
        self._pull_enabled = pull_enabled

    def enabled(self):
        return bool(self._enabled())

    def databaseId(self):
        return self._database_id()

    def notBefore(self):
        """Only sessions started at/after this epoch millis are backed up (0 = everything)."""
        return int(self._not_before())

    def pullEnabled(self):
        """Catch up with the other devices' pages (and write only what was confirmed) before writing."""
        return bool(self._pull_enabled())


def backup_config(settings):
    return BackupConfig(settings.backup_enabled, settings.backup_database_id, settings.backup_not_before,
                        settings.backup_pull_enabled)


@dataclass(frozen=True)
class CatchUpOutcome:
    """confirmed: the sessions with a page whose page was checked this pass (only those may be written to); None =
    nothing to gate on (pull is off, or the listing is permanently unusable), so everything is written and the hash
    chain protects the pages; this holds only with transient_failure=False. With transient_failure=True a None
    confirmed is treated as the empty set (fail closed: no page that could not be checked is written). Sessions
    without a page are always writable. transient_failure makes the pass a RETRY."""
    confirmed: Optional[Set[int]]
    transient_failure: bool


def _cut(s, n):
    """Plain truncation to n code points (property labels, not transcript content)."""
    return s[:n]


def _error_text(e):
    """Short, inert error text. Messages of foreign exceptions are never stored (they may carry secrets)."""
    if isinstance(e, NotionWriteError):
        return notion_text.title(f"{e.kind}: {e.message or ''}")[:ERROR_MAX]
    return (type(e).__name__ or "Exception")[:ERROR_MAX]


class BackupSync:
    MAX_ATTEMPTS = 8
    CHUNK = 50  # messages per append_transcript call

    def __init__(self, writer, chats, state_dao, config, catch_up=None, clock_ms=lambda: int(time.time() * 1000),
                 character_name=None, tz=None):
        """character_name: callable(character_id) -> display name or None. tz: zone of the default page title (None = local)."""
        self._writer = writer
        self._chats = chats
        self._state = state_dao
        self._config = config
        self._catch_up = catch_up
        self._clock = clock_ms
        self._character_name = character_name or (lambda _cid: None)
        self._tz = tz
        self.lock = threading.Lock()  # sync_all and the catch-up (pull) are serialized by this one lock
        self._req_lock = threading.Lock()
        self._running = False
        self._again = False
        self._idle = threading.Event()
        self._idle.set()

    # ---- public ---------------------------------------------------------------------------------------------------

    def sync_all(self):
        """DONE = nothing transient left (FAILED sessions do not count); RETRY = at least one session must be retried.
        Blocking network calls: never on the UI thread."""
        with self.lock:
            if not self._config.enabled():
                return DONE
            db = (self._config.databaseId() or "").strip()
            if not db:
                return DONE
            retry = False
            # catching up comes first (same lock): a session with a page is only written after its page was checked
            confirmed = None
            if self._config.pullEnabled() and self._catch_up is not None:
                try:
                    outcome = self._catch_up.run(db)
                    confirmed = outcome.confirmed
                    if outcome.transient_failure:
                        retry = True
                        if confirmed is None:
                            confirmed = set()  # fail closed: a transient failure never opens the gate
                except Exception:
                    confirmed, retry = set(), True
            for sid in self._state.dirty_session_ids(self._config.notBefore(), self._key(db)):
                if confirmed is not None and sid not in confirmed and self._has_page_in(sid, db):
                    continue
                if self._db_changed(db):
                    return RETRY
                if not self._sync_one(sid, db):
                    retry = True
            return RETRY if retry else DONE

    def request_sync(self):
        """Runs sync_all once on a background thread; requests made while a pass runs are coalesced into one more pass.
        Never raises."""
        try:
            with self._req_lock:
                if self._running:
                    self._again = True
                    return
                self._running = True
                self._idle.clear()
            threading.Thread(target=self._drain, name="backup-sync", daemon=True).start()
        except Exception as e:
            with self._req_lock:
                self._running = False
                self._idle.set()
            log("BackupSync", f"sync not started: {type(e).__name__}")

    def wait_idle(self, timeout=None):
        """True when no requested pass is running or queued (for tests and shutdown)."""
        return self._idle.wait(timeout)

    def retry_failed(self):
        """Puts every FAILED session back to PENDING; the caller requests a sync. Returns how many."""
        return self._state.retry_failed()

    def pending_count(self):
        db = (self._config.databaseId() or "").strip()
        return self._state.pending_count(self._config.notBefore(), self._key(db) if db else "")

    def failed_count(self):
        return self._state.failed_count()

    # ---- internals ------------------------------------------------------------------------------------------------

    def _drain(self):
        while True:
            try:
                self.sync_all()
            except Exception as e:
                log("BackupSync", f"pass failed: {type(e).__name__}")
            with self._req_lock:
                if not self._again:
                    self._running = False
                    self._idle.set()
                    return
                self._again = False

    @staticmethod
    def _key(db_id):
        return ids.normalize(db_id) or db_id

    def _db_changed(self, db):
        try:
            return self._key(self._config.databaseId() or "") != self._key(db)
        except Exception:
            return False

    def _has_page_in(self, sid, db):
        """True when the session's page is in db (a session whose page is elsewhere gets a fresh page there)."""
        st = self._state.get(sid)
        return st is not None and st.page_id is not None and st.database_id is not None \
            and self._key(st.database_id) == self._key(db)

    def _sync_one(self, sid, db):
        """False when the session must be retried later (transient failure)."""
        try:
            self._sync_session(sid, db)
            return True
        except Exception as e:
            if self._db_changed(db):
                # the configured database changed while this pass ran on the old one: not this session's fault; it is
                # copied to the new database by the next pass
                return False
            try:
                return self._failed(sid, e)
            except Exception:
                return False  # the bookkeeping itself failed: this session is just retried, the pass goes on

    def _sync_session(self, sid, db):
        session = self._chats.live_session(sid)
        if session is None:
            return
        db_key = self._key(db)
        st = self._state.get(sid) or BackupState(sid)
        if st.page_id is not None and (st.database_id is None or self._key(st.database_id) != db_key):
            # the user switched databases: start over there
            st = dataclasses.replace(st, page_id=None, database_id=None, written_seq=-1, known_updated=0,
                                     rejected_updated=-1, known_count=0)
        messages = sorted((m for m in self._chats.messages(sid) if m.seq is not None), key=lambda m: m.seq)
        todo = [m for m in messages if m.seq > st.written_seq]
        if not todo:
            return
        by_seq = {m.seq: m for m in messages}

        if st.page_id is None:
            name = self._character_name(session.character_id) or UNKNOWN_CHARACTER
            title = session.title if session.title.strip() else \
                f"{name} {datetime.fromtimestamp(session.started_at / 1000, self._tz).strftime('%Y-%m-%d %H:%M')}"
            llm = next((m.llm_label for m in reversed(messages) if m.role == "assistant"), None) or ""
            created = self._writer.create_session_page(db, _cut(title, TITLE_MAX), _cut(name, NAME_MAX),
                                                       _cut(llm, transcript.MAX_LLM_CHARS), session.started_at,
                                                       transcript.header(session.sync_id))
            page_id = ids.normalize(created) if isinstance(created, str) else None
            if page_id is None:
                raise BackupError(PERMANENT, "invalid page id")
            st = dataclasses.replace(st, page_id=page_id, database_id=db_key, written_seq=-1, known_updated=0,
                                     rejected_updated=-1, known_count=0)
            self._state.upsert(st)

        for i in range(0, len(todo), self.CHUNK):
            chunk = todo[i:i + self.CHUNK]
            if self._chats.live_session(sid) is None:
                return  # deleted meanwhile: nothing more to do
            try:
                markdown = transcript.encode([self._line(m, by_seq.get(m.seq - 1)) for m in chunk])
            except ValueError:
                raise BackupError(PERMANENT, "transcript line cannot be encoded") from None
            last = chunk[-1].seq
            self._writer.append_transcript(db, st.page_id, markdown, last + 1, self._clock())
            # Another device may have written between our last check and this write: the page is left unverified,
            # so the next catch-up reads it once and finds out.
            st = dataclasses.replace(st, written_seq=last, attempts=0, status="PENDING", last_error=None, known_updated=0,
                                     known_count=0)
            self._state.upsert(st)

    @classmethod
    def _line(cls, m, prev=None):
        """Over-long text is cut with a marker and labels are fitted, so any stored message encodes. The chain: "" for
        the first message, else the hash of the previous one AS WRITTEN (fitted); None only when it is unknown."""
        emotion, llm = transcript.fit_labels(m.emotion, m.llm_label)
        if m.seq == 0:
            prev_hash = ""
        else:
            prev_hash = None if prev is None else transcript.chain_hash(cls._line(prev))
        return transcript.Line(m.seq, m.role, transcript.fit_text(m.text), emotion, m.created_at, llm, prev_hash)

    def _failed(self, sid, e):
        """Records a failed attempt; False when the session stays PENDING (transient), True when it is now FAILED."""
        cur = self._state.get(sid) or BackupState(sid)
        attempts = cur.attempts + 1
        permanent = (isinstance(e, NotionWriteError) and e.kind == PERMANENT) or attempts >= self.MAX_ATTEMPTS
        self._state.upsert(dataclasses.replace(cur, attempts=attempts, status="FAILED" if permanent else "PENDING",
                                               last_error=_error_text(e)))
        return permanent
