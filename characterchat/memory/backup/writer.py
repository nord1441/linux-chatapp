"""Notion reads/writes for the chat backup database, on the RAW hub (never the LLM policy host), so this class
enforces the scope itself. Only these tools are ever called: notion-create-pages, notion-update-page, notion-fetch,
notion-query-data-sources (listing, `view` mode) and notion-update-data-source (ADD COLUMN of the six backup columns).

Every call first checks that the database id is the CURRENT backup database and shares no database / data-source id
with the memory database; page calls also require the page's parent to be the backup database or one of its data
sources (an unresolvable parent is refused). Arguments are built from constants and app-made values only. Notion
content (responses, error text) is never logged and never put into an exception message.
"""

import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from .. import ids, parsers, tool_call
from ..access import FetchParentResolver
from ..db_info import DatabaseInfo
from ..tool_call import NotionWriteError, PERMANENT, TRANSIENT
from ..writer import page_id_from
from . import transcript

PROP_DATE = "日時"
PROP_CHARACTER = "キャラ"
PROP_LLM = "LLM"
PROP_SESSION = "セッションID"
PROP_COUNT = "メッセージ数"
PROP_UPDATED = "最終更新"

PAGE_SIZE = 100
MAX_PROP = 200
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TEXTLIKE = {parsers.TEXT, parsers.SELECT}
_REQUIRED_WRITE = [(PROP_DATE, parsers.DATE), (PROP_SESSION, parsers.TEXT), (PROP_COUNT, parsers.NUMBER),
                   (PROP_UPDATED, parsers.DATE)]
_COLUMNS = [(PROP_DATE, "DATE"), (PROP_CHARACTER, "RICH_TEXT"), (PROP_LLM, "RICH_TEXT"),
            (PROP_SESSION, "RICH_TEXT"), (PROP_COUNT, "NUMBER"), (PROP_UPDATED, "DATE")]
_ADD = "|".join(f'ADD COLUMN "{n}" {t}' for n, t in _COLUMNS)
_SAFE_STATEMENT = re.compile(f"(?:{_ADD})(?:; (?:{_ADD}))*")
# `<view url="view://ID">`; older Notion output wrote `<view url="{{view://ID}}">`, so the braces are optional
_VIEW = re.compile(r'^<view url="(?:\{\{)?view://([0-9a-fA-F-]{32,36})(?:\}\})?">$', re.M)

_MSG = {PERMANENT: "Notionの操作を実行できませんでした", TRANSIENT: "Notionとの通信に失敗しました"}
_SAME_AS_MEMORY = "メモリ用データベースにはバックアップできません"
SAME_AS_MEMORY = _SAME_AS_MEMORY  # public: the settings screen tells this refusal apart from other permanent ones


class BackupError(NotionWriteError):
    """kind is TRANSIENT or PERMANENT (as memory.tool_call). Messages are constants, never Notion text."""


@dataclass(frozen=True)
class BackupSessionSummary:
    page_id: str
    sync_id: str
    title: str
    character_name: str
    message_count: int
    updated_at_ms: int
    started_at_ms: int


@dataclass(frozen=True)
class BackupListPage:
    items: List[BackupSessionSummary]
    next_cursor: Optional[str]


def is_safe_statement(s):
    """Hard guard for the app's DDL: only ADD COLUMN of the six backup columns with their exact types."""
    return _SAFE_STATEMENT.fullmatch(s) is not None


def shares_ids(a, b):
    """True when a and b share the database id or any data-source id (in either role)."""
    mine = set(a.data_source_ids) | {a.database_id}
    return b.database_id in mine or any(x in mine for x in b.data_source_ids)


def _short(s):
    t = "".join(" " if (ord(c) < 32 or 127 <= ord(c) < 160) else c for c in s).strip()
    return t[:MAX_PROP]


def _parse_ms(s):
    if not isinstance(s, str):
        return 0
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        if len(s) != 10:
            return 0
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - _EPOCH) // timedelta(milliseconds=1)


def _error(kind, message=None):
    return BackupError(kind, message or _MSG[kind])


class McpBackupWriter:
    def __init__(self, raw_host, server_id, info_provider, page_database_of=None, *, backup_database_id,
                 memory_database_id, memory_info_provider, parent_resolver=None, tz=None, timeout=60):
        """backup_database_id / memory_database_id: callables (memory's may return None when no memory database is
        configured). memory_info_provider may be None only when no memory database is ever configured: None with a
        configured memory id fails closed (TRANSIENT). Use quiet=True providers (no Notion text in logs)."""
        self._raw = raw_host
        self._info = info_provider
        self._page_db = page_database_of or (lambda _: None)
        self._parents = parent_resolver or FetchParentResolver(raw_host, f"{server_id}__")
        self._memory_info = memory_info_provider
        self._backup_id = backup_database_id
        self._memory_id = memory_database_id
        self._tz = tz
        self._timeout = timeout
        self._create = f"{server_id}__notion-create-pages"
        self._update = f"{server_id}__notion-update-page"
        self._fetch = f"{server_id}__notion-fetch"
        self._query = f"{server_id}__notion-query-data-sources"
        self._ddl = f"{server_id}__notion-update-data-source"
        self._view_ids = {}
        self._view_lock = threading.Lock()

    is_safe_statement = staticmethod(is_safe_statement)
    shares_ids = staticmethod(shares_ids)

    def create_session_page(self, database_id, title, character_name, llm_label, started_at_ms, header):
        db = self._check_database(database_id)
        decoded = transcript.decode(header)
        if not isinstance(decoded, transcript.Ok):
            raise _error(PERMANENT, "ヘッダーが正しくありません")
        self._require_columns(db, _REQUIRED_WRITE)
        if not db.data_source_ids:
            raise _error(PERMANENT, "データソースを特定できません")
        ds = db.data_source_ids[0]
        props = {db.title_property: _short(title),
                 f"date:{PROP_DATE}:start": self._iso(started_at_ms), f"date:{PROP_DATE}:is_datetime": 1}
        for name, value in ((PROP_CHARACTER, character_name), (PROP_LLM, llm_label)):
            if db.properties.get(name) in _TEXTLIKE:
                props[name] = _short(value)
        props[PROP_SESSION] = _short(decoded.sync_id)
        props[PROP_COUNT] = 0
        props[f"date:{PROP_UPDATED}:start"] = self._iso(started_at_ms)
        props[f"date:{PROP_UPDATED}:is_datetime"] = 1
        args = {"parent": {"type": "data_source_id", "data_source_id": ids.dashed(ds)},
                "pages": [{"properties": props, "content": header}], "allow_async": False}
        pid = page_id_from(self._call(self._create, args))
        if pid is None or pid == db.database_id or pid in db.data_source_ids:
            raise _error(PERMANENT, "ページIDを取得できませんでした")
        return pid

    def append_transcript(self, database_id, page_id, markdown, message_count, at_ms):
        db, page = self._check_page(database_id, page_id)
        self._require_columns(db, [(PROP_COUNT, parsers.NUMBER), (PROP_UPDATED, parsers.DATE)])
        dashed = ids.dashed(page)
        self._call(self._update, {"page_id": dashed, "command": "insert_content", "content": markdown,
                                  "position": {"type": "end"}, "allow_async": False})
        self._call(self._update, {"page_id": dashed, "command": "update_properties",
                                  "properties": {PROP_COUNT: message_count, f"date:{PROP_UPDATED}:start": self._iso(at_ms),
                                                 f"date:{PROP_UPDATED}:is_datetime": 1},
                                  "allow_async": False})

    def list_sessions(self, database_id, cursor):
        db = self._check_database(database_id)
        data = {"mode": "view", "view_url": f"https://app.notion.com/p/{db.database_id}?v={self._view_id(db.database_id)}",
                "page_size": PAGE_SIZE}
        if cursor is not None:
            data["start_cursor"] = cursor
        out = self._call(self._query, {"data": data})
        try:
            obj = json.loads(out)
        except ValueError:
            obj = None
        rows = obj.get("results") if isinstance(obj, dict) else None
        if not isinstance(rows, list):
            raise _error(PERMANENT, "一覧を解釈できません")
        items = [s for s in (self._summary(r, db.title_property) for r in rows if isinstance(r, dict)) if s is not None]
        nxt = obj.get("next_cursor") if obj.get("has_more") in (True, "true") else None
        return BackupListPage(items, nxt if isinstance(nxt, str) and nxt else None)

    def read_page(self, database_id, page_id):
        """The page body exactly as Notion returns it (feed it to transcript.decode)."""
        _, page = self._check_page(database_id, page_id)
        out = self._call(self._fetch, {"id": ids.dashed(page)})
        content = self._content_of(out)
        if content is None:
            raise _error(PERMANENT, "本文を読み取れません")
        return content

    def ensure_database_properties(self, database_id):
        db = self._check_database(database_id, force_refresh=True)
        if not db.data_source_ids:
            raise _error(PERMANENT, "データソースを特定できません")
        missing = [(n, t) for n, t in _COLUMNS if n not in db.properties]
        if not missing:
            return
        statements = "; ".join(f'ADD COLUMN "{n}" {t}' for n, t in missing)
        if not is_safe_statement(statements):
            raise _error(PERMANENT, "内部エラー（列の追加）")
        self._call(self._ddl, {"data_source_id": "collection://" + ids.dashed(db.data_source_ids[0]),
                               "statements": statements})
        self._provider_get(self._info, database_id, force_refresh=True)

    def shares_data_with_memory(self, database_id):
        """True when the CANDIDATE database_id is the memory database or shares a database / data-source id with it.
        Saves nothing and needs no configured backup id. Fails closed: BackupError (TRANSIENT/PERMANENT) when the
        candidate's or the memory database's info cannot be read; the caller then saves nothing."""
        wanted = ids.normalize(database_id) if database_id else None
        if wanted is None:
            raise _error(PERMANENT, "データベースIDが正しくありません")
        mem_raw = self._memory_id()
        memory = ids.normalize(mem_raw) if mem_raw else None
        if memory is None:
            return False
        if memory == wanted:
            return True
        db = self._provider_get(self._info, wanted)
        return shares_ids(db, self._memory_info_of(memory))

    def shares_data_with_database(self, candidate_id, other_id):
        """True when the two databases are the same or share a database / data-source id (either way round). Reads both
        infos (quiet, in memory only) and saves nothing. Fails closed: BackupError (TRANSIENT/PERMANENT) when either
        cannot be read; the caller then saves nothing."""
        a = ids.normalize(candidate_id) if candidate_id else None
        b = ids.normalize(other_id) if other_id else None
        if a is None or b is None:
            raise _error(PERMANENT, "データベースIDが正しくありません")
        if a == b:
            return True
        return shares_ids(self._provider_get(self._info, a), self._provider_get(self._info, b))

    # ---- scope ----------------------------------------------------------------------------------------------------

    @staticmethod
    def _provider_get(provider, database_id, **kw):
        try:
            return provider.get(database_id, **kw)
        except NotionWriteError as e:
            raise _error(e.kind) from None

    def _check_database(self, database_id, force_refresh=False):
        wanted = ids.normalize(database_id) if database_id else None
        raw = self._backup_id()
        current = ids.normalize(raw) if raw else None
        mem_raw = self._memory_id()
        memory = ids.normalize(mem_raw) if mem_raw else None
        if wanted is None or current is None or wanted != current:
            raise _error(PERMANENT, "バックアップ先のデータベースではありません")
        if memory is not None and memory == current:
            raise _error(PERMANENT, _SAME_AS_MEMORY)
        db = self._provider_get(self._info, wanted, force_refresh=force_refresh)
        if db.database_id in db.data_source_ids:
            raise _error(PERMANENT, "データソースではなくデータベースを指定してください")
        if memory is not None and shares_ids(db, self._memory_info_of(memory)):
            raise _error(PERMANENT, _SAME_AS_MEMORY)
        return db

    def _memory_info_of(self, memory):
        if self._memory_info is None:
            raise _error(TRANSIENT, "メモリ用データベースを確認できません")
        try:
            return self._memory_info.get(memory)
        except Exception:
            cached = self._memory_info.cached(memory)
            if cached is None:
                raise _error(TRANSIENT, "メモリ用データベースを確認できません") from None
            return cached

    def _check_page(self, database_id, page_id):
        db = self._check_database(database_id)
        page = ids.normalize(page_id)
        if page is None:
            raise _error(PERMANENT, "ページIDが正しくありません")
        recorded = self._page_db(page)
        recorded = ids.normalize(recorded) if recorded else None
        if recorded is not None and recorded != db.database_id:
            raise _error(PERMANENT, "バックアップ先のページではありません")
        parent = self._parents.parent_of(page)
        if parent is None:
            raise _error(TRANSIENT, "ページの親を確認できません")
        if parent != db.database_id and parent not in db.data_source_ids:
            raise _error(PERMANENT, "バックアップ先のページではありません")
        return db, page

    @staticmethod
    def _require_columns(db, wanted):
        for name, typ in wanted:
            have = db.properties.get(name)
            if have != typ and not (typ == parsers.TEXT and have == parsers.SELECT):
                raise _error(PERMANENT, "バックアップ用の列がありません")

    # ---- helpers --------------------------------------------------------------------------------------------------

    def _call(self, tool, args):
        try:
            return tool_call.call(self._raw, tool, json.dumps(args, ensure_ascii=False), self._timeout, quiet=True)
        except NotionWriteError as e:
            raise _error(e.kind) from None

    def _iso(self, ms):
        return (_EPOCH + timedelta(milliseconds=ms)).astimezone(self._tz).isoformat(timespec="seconds")

    def _view_id(self, db_id):
        with self._view_lock:
            cached = self._view_ids.get(db_id)
        if cached:
            return cached
        out = self._call(self._fetch, {"id": ids.dashed(db_id)})
        vid = self._view_id_of(out)
        if vid is None:
            raise _error(PERMANENT, "ビューを特定できません")
        with self._view_lock:
            self._view_ids[db_id] = vid
        return vid

    @staticmethod
    def _view_id_of(output):
        """First view of the LAST <views> block: the description (user text) may contain a forged section."""
        text = parsers.unwrap(output)
        if text is None:
            return None
        start = text.rfind("\n<views>\n")
        if start < 0:
            return None
        m = _VIEW.search(text, start)
        return ids.normalize(m.group(1)) if m else None

    @staticmethod
    def _content_of(output):
        text = parsers.unwrap(output)
        if text is None:
            return None
        marker = "\n<content>\n"
        i = text.find(marker)
        if i < 0:
            return None
        open_ = i + len(marker)
        close = text.rfind("\n</content>")
        if close >= open_:
            return text[open_:close]
        return "" if close == open_ - 1 else None

    @staticmethod
    def _summary(row, title_property):
        def s(k):
            v = row.get(k)
            return v if isinstance(v, str) else None

        sync_id = s(PROP_SESSION)
        if not sync_id or not sync_id.strip():
            return None
        url = s("url")
        page_id = ids.normalize(url) if url else None
        if page_id is None:
            return None
        title = (s(title_property) or "").replace("\\[", "[").replace("\\]", "]")
        c = row.get(PROP_COUNT)
        count = c if isinstance(c, int) and not isinstance(c, bool) else int(c) if isinstance(c, float) and c == int(c) else 0
        return BackupSessionSummary(page_id, sync_id, title, s(PROP_CHARACTER) or "", count,
                                    _parse_ms(s(f"date:{PROP_UPDATED}:start")), _parse_ms(s(f"date:{PROP_DATE}:start")))
