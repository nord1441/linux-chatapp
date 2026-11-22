"""Manual restore of a backed-up conversation (Android's BackupRestorer).

The conversation is taken over under its OWN sync_id and page (the same conversation as on the other device, not a
copy), as the catch-up does for conversations it finds. backup_state records the page with everything on it already
written (written_seq = the last seq), so nothing is written back and later messages are appended to the same page.

The backup page is untrusted (anyone with access to the Notion database can edit it): it is decoded with the default
limits and a refused page stores nothing. Restoring never changes or deletes an existing session. A conversation whose
sync_id is already here (deleted ones and old restored copies included) is AlreadyImported.

Blocking (Notion calls, decoding a possibly huge page): callers run list()/restore() on a worker thread (run_async),
never on the GTK main thread. The import itself runs under the sync lock (BackupSync.lock), so a pull cannot interleave.
No Notion text is logged or put into a result.
"""

import dataclasses
import threading
import time
from dataclasses import dataclass, field
from typing import List

from ...avatar import emotion as emotion_tags
from ...data.db import BackupStateDao
from ...util import log
from .. import ids
from ..tool_call import NotionWriteError, PERMANENT
from . import planner, transcript
from .writer import BackupError, BackupSessionSummary

MAX_TITLE = 100


@dataclass(frozen=True)
class RestoreCandidate:
    summary: BackupSessionSummary
    already_imported: bool
    matching_character_ids: List[int] = field(default_factory=list)


@dataclass(frozen=True)
class Imported:
    session_id: int


@dataclass(frozen=True)
class AlreadyImported:
    pass


@dataclass(frozen=True)
class Rejected:
    reason: transcript.Reject


@dataclass(frozen=True)
class CharacterRequired:
    """No character was chosen and not exactly one local character has the page's character name: nothing was done."""


@dataclass(frozen=True)
class Failed:
    """Notion could not be read (or no backup database is configured); the details are deliberately not carried."""


class BackupRestorer:
    def __init__(self, writer, chats, characters, config, *, state_dao=None, lock=None, on_imported=None,
                 clock_ms=lambda: int(time.time() * 1000)):
        """config: BackupConfig (its databaseId() is the backup database). lock: the sync lock (BackupSync.lock).
        on_imported: called after a successful import (the container requests a sync)."""
        self._writer = writer
        self._chats = chats
        self._characters = characters
        self._config = config
        self._state = state_dao or BackupStateDao(chats.db)
        self._lock = lock or threading.Lock()
        self._on_imported = on_imported or (lambda: None)
        self._clock = clock_ms

    def list(self, cursor):
        """One page of the listing: ([RestoreCandidate], next_cursor). NotionWriteError propagates (PERMANENT when no
        backup database is configured)."""
        db = self._require_database()
        page = self._writer.list_sessions(db, cursor)
        local = self._characters.all()
        items = [RestoreCandidate(s, self._chats.has_sync_id(s.sync_id), self._same_name(local, s.character_name))
                 for s in page.items]
        return items, page.next_cursor

    def restore(self, candidate, character_id):
        summary = candidate.summary
        try:
            db = self._require_database()
        except NotionWriteError:
            return Failed()
        if self._chats.has_sync_id(summary.sync_id):
            return AlreadyImported()
        character = self._character(summary, character_id)
        if character is None:
            return CharacterRequired()
        decoded = self._read(db, summary.page_id)
        if decoded is None:
            return Failed()
        if isinstance(decoded, transcript.Rejected):
            return Rejected(decoded.reason)
        # the page header (not the listed column) is the source identity
        if self._chats.has_sync_id(decoded.sync_id):
            return AlreadyImported()
        # the catch-up's checks: the page must be the conversation that was listed, and have no holes (a page with holes
        # would be renumbered here and then refused by every later catch-up)
        if decoded.sync_id != summary.sync_id or isinstance(planner.plan([], decoded.lines), planner.Gap):
            return Rejected(transcript.Reject.CORRUPT)
        title = summary.title.strip()
        title = f"{character.display_name}の会話" if not title else title[:MAX_TITLE]
        db_key = ids.normalize(db) or db
        with self._lock:
            try:
                created = self._chats.import_synced(decoded.sync_id, character.id, title, self._clock(),
                                                    [self._restored(l) for l in decoded.lines], summary.page_id, db_key)
            except ValueError:
                return Rejected(transcript.Reject.CORRUPT)  # all or nothing: nothing was stored
            if created is None:
                return AlreadyImported()  # the catch-up got there first
            st = self._state.get(created.id)
            if st is not None:
                self._state.upsert(dataclasses.replace(st, known_updated=summary.updated_at_ms // 1000,
                                                       known_count=summary.message_count))
        try:
            self._on_imported()
        except Exception as e:
            log("BackupRestorer", f"after-import hook failed: {type(e).__name__}")
        return Imported(created.id)

    # ---- internals ------------------------------------------------------------------------------------------------

    def _require_database(self):
        v = (self._config.databaseId() or "").strip()
        if not v:
            raise BackupError(PERMANENT, "バックアップ先が設定されていません")
        return v

    @staticmethod
    def _same_name(local, name):
        n = (name or "").strip()
        return [c.id for c in local if c.display_name.strip() == n]

    def _character(self, summary, character_id):
        local = self._characters.all()
        if character_id is not None:
            return next((c for c in local if c.id == character_id), None)
        matching = [c for c in local if c.display_name.strip() == (summary.character_name or "").strip()]
        return matching[0] if len(matching) == 1 else None

    def _read(self, db, page_id):
        """The decoded page, or None when Notion could not be read."""
        try:
            content = self._writer.read_page(db, page_id)
        except NotionWriteError:
            return None
        except Exception as e:
            log("BackupRestorer", f"read failed: {type(e).__name__}")
            return None
        if not isinstance(content, str):
            return None
        return transcript.decode(content)

    @staticmethod
    def _restored(l):
        """Only what a backup line may carry: the emotion must be a known tag (else none), no photos."""
        tag = None if l.emotion is None else emotion_tags.from_tag(l.emotion)
        return transcript.Line(l.seq, l.role, l.text, tag, l.created_at, l.llm_label)
