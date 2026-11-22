"""Structure of the dedicated database, discovered with `notion-fetch` on the RAW hub (never LLM-steered),
cached in memory for 6 h and persisted in the settings; a transient refresh failure serves the last known info."""

import json
import threading
import time
from dataclasses import dataclass

from . import ids, parsers, tool_call
from .tool_call import NotionWriteError, PERMANENT, TRANSIENT

DEFAULT_TTL = 6 * 3600
STALE_RETRY = 60
MAX_DATA_SOURCES = 8
MAX_ENTRIES = 4
UNREADABLE_F, PERMANENT_F, TRANSIENT_F = "UNREADABLE", "PERMANENT", "TRANSIENT"


@dataclass(frozen=True)
class DatabaseInfo:
    database_id: str
    data_source_ids: tuple
    title_property: str
    properties: dict

    @property
    def denied_for_llm(self):
        return {k for k, v in self.properties.items() if v in parsers.DENIED_FOR_LLM}

    def to_json(self):
        return json.dumps({"databaseId": self.database_id, "dataSourceIds": list(self.data_source_ids),
                           "titleProperty": self.title_property, "properties": self.properties}, ensure_ascii=False)


class SettingsDatabaseInfoStore:
    def __init__(self, settings):
        self.settings = settings

    def load(self, database_id):
        db = ids.normalize(database_id)
        raw = self.settings.notion_database_info_json()
        if db is None or raw is None:
            return None
        try:
            d = json.loads(raw)
            info = DatabaseInfo(d["databaseId"], tuple(d["dataSourceIds"]), d["titleProperty"], dict(d["properties"]))
        except Exception:
            return None
        valid = info.database_id == db and all(ids.HEX32.fullmatch(x) for x in info.data_source_ids) and \
            info.properties.get(info.title_property) == parsers.TITLE
        return info if valid else None

    def save(self, info):
        self.settings.set_notion_database_info_json(info.to_json())

    def clear(self):
        self.settings.set_notion_database_info_json(None)


class NotionDatabaseInfoProvider:
    def __init__(self, raw_host, server_id, store, current_database_id=None, ttl=DEFAULT_TTL, clock=time.time, quiet=False):
        self._raw = raw_host
        self._quiet = quiet
        self._fetch_tool = f"{server_id}__notion-fetch"
        self._store = store
        self._current = current_database_id
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._entries_lock = threading.Lock()
        self._entries = {}
        self._generation = 0
        self._failures = {}

    def last_failure(self, database_id):
        db = ids.normalize(database_id)
        return self._failures.get(db) if db else None

    def cached(self, database_id):
        db = ids.normalize(database_id)
        if db is None:
            return None
        e = self._entries.get(db)
        if e:
            return e[0]
        try:
            return self._store.load(db)
        except Exception:
            return None

    def _record(self, db, e):
        if e.kind == PERMANENT and e.message == parsers.UNREADABLE:
            self._failures[db] = UNREADABLE_F
        elif e.kind == PERMANENT:
            self._failures[db] = PERMANENT_F
        else:
            self._failures[db] = TRANSIENT_F

    def _remember(self, db, gen, info, valid_until):
        with self._entries_lock:
            if gen == self._generation:
                self._entries[db] = (info, valid_until)
                while len(self._entries) > MAX_ENTRIES:
                    self._entries.pop(next(iter(self._entries)))

    def _is_current(self, db):
        if self._current is None:
            return True
        cur = self._current()
        return (ids.normalize(cur) if cur else None) == db

    def _fresh(self, db):
        e = self._entries.get(db)
        return e[0] if e and self._clock() < e[1] else None

    def get(self, database_id, force_refresh=False):
        db = ids.normalize(database_id) if database_id else None
        if db is None:
            raise NotionWriteError(PERMANENT, "データベースIDが正しくありません")
        if not force_refresh:
            f = self._fresh(db)
            if f:
                return f
        with self._lock:
            if not force_refresh:
                f = self._fresh(db)
                if f:
                    return f
            gen = self._generation
            try:
                info = self._discover(db)
                self._failures.pop(db, None)
                self._remember(db, gen, info, self._clock() + self._ttl)
                if self._is_current(db):
                    try:
                        self._store.save(info)
                    except Exception:
                        pass
                return info
            except NotionWriteError as e:
                if force_refresh or e.kind != TRANSIENT:
                    self._record(db, e)
                    raise
                stale = self.cached(db)
                if stale is None:
                    self._record(db, e)
                    raise
                self._remember(db, gen, stale, self._clock() + STALE_RETRY)
                return stale

    def invalidate(self):
        with self._entries_lock:
            self._generation += 1
            self._entries.clear()
            self._failures.clear()

    def _discover(self, db):
        out = self._fetch(ids.dashed(db))
        sources = parsers.data_source_ids(out)
        if len(sources) > MAX_DATA_SOURCES:
            raise NotionWriteError(PERMANENT, parsers.UNREADABLE)
        try:
            if not sources:
                title, props = parsers.schema(out)
                return DatabaseInfo(db, (), title, props)
            title = None
            merged = {}
            for ds in sources:
                t, props = parsers.schema(self._fetch("collection://" + ids.dashed(ds)))
                title = title or t
                for name, typ in props.items():
                    prev = merged.get(name)
                    merged[name] = typ if prev is None or prev == typ else (prev if prev in parsers.DENIED_FOR_LLM else typ)
            return DatabaseInfo(db, tuple(sources), title, merged)
        except parsers.SchemaUnreadable:
            raise NotionWriteError(PERMANENT, parsers.UNREADABLE) from None

    def _fetch(self, the_id):
        return tool_call.call(self._raw, self._fetch_tool, json.dumps({"id": the_id}), quiet=self._quiet)
