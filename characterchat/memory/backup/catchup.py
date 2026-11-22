"""One catch-up (pull) cycle against the backup database (Android's BackupCatchUp).

Runs inside BackupSync.sync_all's lock (`sync.lock`), never concurrently with a write, and only on worker threads (it
makes blocking Notion calls and never touches GTK). The listing says which pages changed; only those are read.
Everything read is untrusted: it is decoded with the default limits, and a page that is refused changes nothing, is
not read again at the same version (rejected_updated / an in-memory map for pages not owned here), and its
conversation is not written to this cycle. Imports and appends only move writtenSeq forward; nothing is ever written
back to Notion from here. No Notion text (page body, titles, error text) is logged.
"""

import dataclasses
import threading
import time
from dataclasses import dataclass
from typing import Optional

from ...avatar import emotion as emotion_tags
from ...util import log
from .. import ids
from ..tool_call import NotionWriteError, TRANSIENT
from . import planner, transcript
from .sync import CatchUpOutcome

READ_COST = 2  # reading a page costs 2 calls (the page and its parent check); a listing page costs 1
MAX_TITLE = 100
_DAY_S = 86_400


@dataclass(frozen=True)
class PullConfig:
    """Per-cycle limits."""
    max_calls: int = 20
    max_list_pages: int = 5
    max_reads: int = 5
    import_window_days: int = 30  # conversations last updated before this are not imported automatically
    max_imports: int = 5


@dataclass(frozen=True)
class PullStatus:
    """What the settings screen shows: the last successful check (epoch millis, None = never) and how many
    conversations need the manual restore."""
    last_checked_at_ms: Optional[int]
    importable_count: int
    failed: bool = False


class _Budget:
    def __init__(self, config):
        self.config = config
        self.calls = 0
        self.reads = 0

    def can_read(self):
        return self.reads < self.config.max_reads and self.calls + READ_COST <= self.config.max_calls

    def spend_read(self):
        self.reads += 1
        self.calls += READ_COST


# results of reading a page
_FAILED = object()  # permanent: not read again at this version
_FAILED_TRANSIENT = object()  # try again next cycle

# results of pulling one owned conversation
_CONFIRMED, _SKIPPED, _TRANSIENT = "CONFIRMED", "SKIPPED", "TRANSIENT"


class BackupCatchUp:
    def __init__(self, writer, chats, characters, state_dao, config=None, pull_config=None, busy_session_ids=None,
                 clock_ms=lambda: int(time.time() * 1000), on_checked=None):
        """busy_session_ids: callable() -> set of session ids whose reply is being generated (left alone this cycle).
        config (BackupConfig) is accepted for symmetry with BackupSync; the database comes as run()'s argument."""
        self._writer = writer
        self._chats = chats
        self._characters = characters
        self._state = state_dao
        self._config = config
        self._pull = pull_config or PullConfig()
        self._busy = busy_session_ids or (lambda: set())
        self._clock = clock_ms
        self._on_checked = on_checked  # callable(epoch_ms) after a successful cycle (the caller persists it)
        self._status_lock = threading.Lock()
        self._status = PullStatus(None, 0)
        # pages not owned here whose import was refused, by the update time seen. In memory: one more read after a restart.
        self._refused_imports = {}

    def status(self):
        with self._status_lock:
            return self._status

    def _set_status(self, s):
        with self._status_lock:
            self._status = s

    # ---- the cycle ------------------------------------------------------------------------------------------------

    def run(self, db):
        """CatchUpOutcome(confirmed, transient_failure). A transiently failing listing gives (set(), True): nothing
        with a page is written; a permanently failing one (None, False): nothing to gate on (the chain protects pages)."""
        db_key = ids.normalize(db) or db
        budget = _Budget(self._pull)
        rows = []
        try:
            cursor = None
            pages = 0
            while pages < self._pull.max_list_pages and budget.calls < self._pull.max_calls:
                budget.calls += 1
                pages += 1
                page = self._writer.list_sessions(db, cursor)
                rows.extend(page.items)
                cursor = page.next_cursor
                if cursor is None:
                    break
        except Exception as e:
            self._set_status(dataclasses.replace(self.status(), failed=True))
            if isinstance(e, NotionWriteError) and e.kind != TRANSIENT:
                return CatchUpOutcome(None, False)
            if not isinstance(e, NotionWriteError):
                log("BackupCatchUp", f"listing failed: {type(e).__name__}")
            return CatchUpOutcome(set(), True)

        by_page = {}
        for r in rows:
            by_page.setdefault(r.page_id, r)

        confirmed = set()
        transient = False
        owners = self._state.page_owners()
        mine = [o for o in owners if not o.deleted and o.database_id is not None
                and (ids.normalize(o.database_id) or o.database_id) == db_key]
        # most recently active first: the read budget must reach the conversation in use before old ones
        for o in sorted(mine, key=lambda o: o.last_activity_at, reverse=True):
            row = by_page.get(o.page_id)
            if row is None:
                # not listed: gone from Notion or beyond the pages read this cycle: nothing to pull, writing is allowed
                confirmed.add(o.session_id)
                continue
            try:
                r = self._pull_one(o.session_id, db, row, budget)
            except Exception as e:  # the bookkeeping failed: this conversation is just not confirmed this cycle
                log("BackupCatchUp", f"pull failed: {type(e).__name__}")
                r = _SKIPPED
            if r == _CONFIRMED:
                confirmed.add(o.session_id)
            elif r == _TRANSIENT:
                transient = True

        try:
            importable = self._import_new(db, db_key, rows, {o.page_id for o in owners}, budget)
        except Exception as e:
            # Android lets this leave run() and BackupSync fails closed; do the same here, keeping the last good check time
            log("BackupCatchUp", f"import failed: {type(e).__name__}")
            self._set_status(dataclasses.replace(self.status(), failed=True))
            return CatchUpOutcome(set(), True)
        now = self._clock()
        self._set_status(PullStatus(now, importable, failed=False))
        if self._on_checked is not None:
            try:
                self._on_checked(now)
            except Exception as e:  # noqa: BLE001
                log("BackupCatchUp", f"last-checked callback failed: {type(e).__name__}")
        return CatchUpOutcome(confirmed, transient)

    def _pull_one(self, sid, db, row, budget):
        if sid in self._busy():
            return _SKIPPED
        session = self._chats.live_session(sid)
        if session is None:
            return _SKIPPED
        st = self._state.get(sid)
        if st is None:
            return _SKIPPED
        updated = row.updated_at_ms // 1000  # backup_state keeps the page's update time in epoch seconds
        # read when the page changed since this device last read or wrote it (update time or count); a count that merely
        # disagrees with the lines actually on the page is read once, not every cycle
        if updated == st.known_updated and row.message_count == st.known_count:
            return _CONFIRMED
        if updated == st.rejected_updated:
            return _SKIPPED
        if not budget.can_read():
            return _SKIPPED
        budget.spend_read()

        def refuse():
            self._state.upsert(dataclasses.replace(self._state.get(sid) or st, rejected_updated=updated))
            return _SKIPPED

        def known():
            cur = self._state.get(sid)
            if cur is not None:
                self._state.upsert(dataclasses.replace(cur, known_updated=updated, known_count=row.message_count))
            return _CONFIRMED

        decoded = self._read(db, row.page_id)
        if decoded is _FAILED_TRANSIENT:
            return _TRANSIENT
        if decoded is _FAILED or not isinstance(decoded, transcript.Ok) or decoded.sync_id != session.sync_id:
            return refuse()  # not read again until the page changes
        local = sorted((m for m in self._chats.messages(sid) if m.seq is not None), key=lambda m: m.seq)
        plan = planner.plan(local, decoded.lines)
        try:
            if isinstance(plan, planner.Gap):
                return refuse()
            if isinstance(plan, planner.Nothing):
                return known()
            if sid in self._busy():  # a reply started while the page was read
                return _SKIPPED
            if isinstance(plan, planner.Append):
                self._chats.append_pulled(sid, [self._restored(l) for l in plan.lines])
                return known()
            if isinstance(plan, planner.Diverge):
                self._chats.diverge_to_branch(sid, plan.at, [self._restored(l) for l in plan.page_tail])
                return known()
        except ValueError as e:
            # the repository refused because the session changed since planning (a message added/removed, deleted):
            # a race, not a bad page. Nothing was changed and nothing is recorded: the next cycle re-plans (as Android).
            log("BackupCatchUp", f"pull not applied: {type(e).__name__}")
            return _SKIPPED
        return _SKIPPED

    def _import_new(self, db, db_key, rows, owned_pages, budget):
        """Imports conversations this device does not have; returns how many cannot be imported automatically."""
        best = {}  # one candidate per sync id: the longer page, then the newer one
        for r in rows:
            if not r.sync_id or not r.sync_id.strip() or r.page_id in owned_pages:
                continue
            cur = best.get(r.sync_id)
            if cur is None or r.message_count > cur.message_count or \
                    (r.message_count == cur.message_count and r.updated_at_ms > cur.updated_at_ms):
                best[r.sync_id] = r
        local = self._characters.all()
        cutoff_ms = self._clock() - self._pull.import_window_days * _DAY_S * 1000
        manual = 0
        imported = 0
        for r in sorted(best.values(), key=lambda r: r.updated_at_ms, reverse=True):
            if self._chats.has_sync_id(r.sync_id):
                continue  # here already, deleted here, or restored from it: never brought back
            name = (r.character_name or "").strip()
            matching = [c for c in local if c.display_name.strip() == name]
            if len(matching) != 1 or r.updated_at_ms < cutoff_ms:
                manual += 1
                continue
            character = matching[0]
            updated = r.updated_at_ms // 1000
            if self._refused_imports.get(r.page_id) == updated:
                continue
            if imported >= self._pull.max_imports or not budget.can_read():
                continue  # the rest follows next cycle
            budget.spend_read()
            decoded = self._read(db, r.page_id)
            if decoded is _FAILED_TRANSIENT:
                continue
            if decoded is _FAILED or not isinstance(decoded, transcript.Ok) or decoded.sync_id != r.sync_id \
                    or isinstance(planner.plan([], decoded.lines), planner.Gap):
                self._refused_imports[r.page_id] = updated  # not again until it changes
                continue
            title = r.title.strip()
            title = f"{character.display_name}の会話" if not title else title[:MAX_TITLE]
            try:
                created = self._chats.import_synced(decoded.sync_id, character.id, title, self._clock(),
                                                    [self._restored(l) for l in decoded.lines], r.page_id, db_key)
            except ValueError:
                # unreachable after decode (roles) and the Gap check (seq): a malformed page, not a race (a racing
                # import of the same conversation returns None instead), so it is not read again at this version
                self._refused_imports[r.page_id] = updated
                continue
            if created is None:
                continue  # a manual restore got there first
            imported += 1
            st = self._state.get(created.id)
            if st is not None:
                self._state.upsert(dataclasses.replace(st, known_updated=updated, known_count=r.message_count))
        return manual

    def _read(self, db, page_id):
        try:
            content = self._writer.read_page(db, page_id)
        except NotionWriteError as e:
            return _FAILED_TRANSIENT if e.kind == TRANSIENT else _FAILED
        except Exception as e:
            log("BackupCatchUp", f"read failed: {type(e).__name__}")
            return _FAILED_TRANSIENT
        if not isinstance(content, str):
            return _FAILED
        return transcript.decode(content)

    @staticmethod
    def _restored(l):
        """Only what a backup line may carry: the emotion must be a known tag (else none), no photos."""
        tag = None if l.emotion is None else emotion_tags.from_tag(l.emotion)
        return transcript.Line(l.seq, l.role, l.text, tag, l.created_at, l.llm_label)
