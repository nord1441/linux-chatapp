"""Wires the Notion policy, parent resolver, schema provider and writer for one Notion MCP server."""

import json
import threading
from collections import OrderedDict

from . import ids, parsers
from .db_info import NotionDatabaseInfoProvider
from .policy_host import PolicyToolHost
from .scope_policy import NotionScopePolicy
from .writer import McpNotionWriter


class FetchParentResolver:
    """A page's direct parent via `notion-fetch` on the RAW hub (app lookup, never LLM). Bounded LRU cache."""

    def __init__(self, raw_host, prefix, max_entries=256):
        self._raw = raw_host
        self._tool = prefix + "notion-fetch"
        self._max = max_entries
        self._cache = OrderedDict()
        self._gen = 0
        self._lock = threading.Lock()

    def parent_of(self, page_id):
        pid = ids.normalize(page_id)
        if pid is None:
            return None
        with self._lock:
            if pid in self._cache:
                self._cache.move_to_end(pid)
                return self._cache[pid]
            gen = self._gen
        try:
            r = self._raw.call(self._tool, json.dumps({"id": ids.dashed(pid)}))
            parent = None if r.is_error else parsers.direct_parent_id(r.content)
        except Exception:
            parent = None
        if parent is None:
            return None
        with self._lock:
            if gen == self._gen:
                self._cache[pid] = parent
                while len(self._cache) > self._max:
                    self._cache.popitem(last=False)
        return parent

    def clear(self):
        with self._lock:
            self._gen += 1
            self._cache.clear()


class NotionAccess:
    def __init__(self, raw_hub, server_id, database_id, chats, info_store):
        self._db = database_id
        self.raw_hub = raw_hub
        self.parent_resolver = FetchParentResolver(raw_hub, f"{server_id}__")
        self.info_provider = NotionDatabaseInfoProvider(raw_hub, server_id, info_store, current_database_id=database_id)
        self.policy = NotionScopePolicy(
            database_id=lambda: self._db(),
            parent_of=self.parent_resolver.parent_of,
            data_source_ids=lambda: set(self.info_provider.get(self._current_db()).data_source_ids),
            is_known_in_scope=lambda pid: self._known_in_scope(chats, pid),
            denied_property_names=lambda: self.info_provider.get(self._current_db()).denied_for_llm,
        )
        self.llm_tool_host = PolicyToolHost(raw_hub, self.policy, server_id)
        self.writer = McpNotionWriter(self.llm_tool_host, raw_hub, server_id, self.info_provider,
                                      current_database_id=database_id, page_database_of=chats.notion_database_of)

    def _known_in_scope(self, chats, pid):
        raw = self._db()
        db = ids.normalize(raw) if raw else None
        if db is None or not chats.has_notion_page_in(pid, db):
            return False
        parent = self.parent_resolver.parent_of(pid)
        if parent is None or parent == db:
            return True
        return parent in self.info_provider.get(db).data_source_ids

    def invalidate_caches(self):
        self.parent_resolver.clear()
        self.info_provider.invalidate()

    def _current_db(self):
        v = self._db()
        if not v or not v.strip():
            raise RuntimeError("database not configured")
        return v
