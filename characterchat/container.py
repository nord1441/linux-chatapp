"""App dependency container (the Android AppContainer): storage, LLM, MCP/Notion wiring and background work.

Security wiring: the only ToolHost handed to the chat is [llm_tool_host]. The single exact Notion MCP server is
reachable only through its policy host (own hub containing only that server); other Notion-like servers are
excluded; every remaining server goes through a hub that never contains a Notion-like server.
"""

import os
import threading
import time

from . import paths
from .background import BackgroundManager
from .character import CharacterAssets, CharacterRepository
from .chat.attachments import AttachmentFiles
from .chat.photos import PhotoImporter
from .chat.repository import ChatRepository
from .data.db import BackupStateDao, Database, PendingOpDao
from .data.settings import SettingsStore
from .llm.registry import LlmKeyStore, LlmSettingsService, ProviderRegistry
from .mcp.client import McpClient, McpUnauthorized
from .mcp.hub import McpHub
from .mcp.oauth import McpOAuth, McpOAuthError, TokenStore
from .mcp.servers import AuthRouter, BearerAuthProvider, McpServerRepository
from .mcp.tool_host import SwitchingToolHost
from .memory import routing, scope_policy
from .memory import ids as notion_ids
from .memory.access import NotionAccess
from .memory.backup.catchup import BackupCatchUp
from .memory.backup.poller import BackupPoller
from .memory.backup.restorer import BackupRestorer
from .memory.backup.sync import BackupConfig, BackupSync
from .memory.backup.writer import BackupError, McpBackupWriter
from .memory.db_info import NotionDatabaseInfoProvider, SettingsDatabaseInfoStore
from .memory.recorder import FlushScheduler, MemoryRecorder
from .memory.summarizer import Summarizer
from .memory.tool_call import NotionWriteError, TRANSIENT
from .memory.writer import has_required_columns
from .util import log, run_async

LOGIN_FAILED = "ログインに失敗しました"
TOOL_LIST_TIMEOUT = 20


class _CurrentWriter:
    def __init__(self, container):
        self._c = container

    def _current(self):
        a = self._c.current_notion_access()
        if a is None:
            raise NotionWriteError(TRANSIENT, "Notionが未接続です")
        return a.writer

    def create_session_page(self, *a):
        return self._current().create_session_page(*a)

    def append_summary(self, *a):
        return self._current().append_summary(*a)

    def ensure_database_properties(self, database_id):
        return self._current().ensure_database_properties(database_id)


class _CurrentBackupWriter:
    """Resolves the backup writer at call time, so a changed Notion account or database never keeps a stale one. No
    Notion connection = TRANSIENT (as Android: the session stays pending; the config is off without a server anyway)."""

    def __init__(self, container):
        self._c = container

    def _current(self):
        w = self._c.current_backup_writer()
        if w is None:
            raise BackupError(TRANSIENT, "Notionが未接続です")
        return w

    def create_session_page(self, *a):
        return self._current().create_session_page(*a)

    def append_transcript(self, *a):
        return self._current().append_transcript(*a)

    def list_sessions(self, database_id, cursor):
        return self._current().list_sessions(database_id, cursor)

    def read_page(self, database_id, page_id):
        return self._current().read_page(database_id, page_id)

    def ensure_database_properties(self, database_id):
        return self._current().ensure_database_properties(database_id)


class _VolatileInfoStore:
    """The backup database's schema is kept in memory only (the settings slot belongs to the memory database)."""

    def load(self, _database_id):
        return None

    def save(self, _info):
        pass

    def clear(self):
        pass


# setting keys after whose change the backup writer is rebuilt (its schema / isolation caches are then stale)
_WRITER_KEYS = ("notion.databaseId", "backup.databaseId", "backup.enabled", "backup.pullEnabled", "backup.notBefore")


class AppContainer:
    def __init__(self, secrets, data_root=None, settings=None, in_memory=False, backup_timer_factory=None,
                 backup_runner=None):
        """backup_timer_factory / backup_runner: the backup poller's timer and runner (tests inject fakes)."""
        self.data_root = data_root or paths.data_dir()
        self.secrets = secrets
        self.db = Database(":memory:" if in_memory else os.path.join(self.data_root, "characterchat.db"))
        self.settings = settings or SettingsStore(None if in_memory else os.path.join(paths.config_dir(), "settings.json"))
        self.characters = CharacterRepository(self.db)
        self.attachments = AttachmentFiles(os.path.join(self.data_root, "attachments"))
        self.chats = ChatRepository(self.db, self.attachments)
        self.photos = PhotoImporter(self.attachments)
        # Drop photo files no message owns (a draft abandoned at exit, a failed save); files younger than an hour may still
        # be a draft being composed, so they stay.
        run_async(lambda: self.chats.sweep_orphan_attachments(int((time.time() - 3600) * 1000)))
        self.pending = PendingOpDao(self.db)
        self.tokens = TokenStore(secrets)
        self.mcp_servers = McpServerRepository(self.db, secrets, self.tokens)
        self.registry = ProviderRegistry(secrets)
        self.oauth = McpOAuth(self.tokens)
        self.mcp_auth = AuthRouter(BearerAuthProvider(secrets), lambda: self.oauth)
        self.llm_keys = LlmKeyStore(secrets)
        self.llm_settings = LlmSettingsService(self.llm_keys, self.settings, self.registry)
        self.info_store = SettingsDatabaseInfoStore(self.settings)
        self.character_assets = CharacterAssets(self.data_root, self.characters, self.settings)
        self.background_manager = BackgroundManager(self.data_root, self.settings)
        self._route_lock = threading.Lock()
        self._route = None  # (server_id, NotionAccess)
        self._others_hub = McpHub(lambda: routing.unwrapped_servers(self.mcp_servers.all()), self._client_factory)
        self.llm_tool_host = SwitchingToolHost(self._resolve_tools)
        self.summarizer = Summarizer(self._summary_client, lambda: (self.settings.llm_selection() or ("", ""))[1])
        self.flush_scheduler = FlushScheduler(lambda: self.recorder.flush())
        self.recorder = MemoryRecorder(_CurrentWriter(self), self.summarizer, self.chats, self.pending,
                                       self.memory_database_id, self.flush_scheduler)
        self._init_backup(backup_timer_factory, backup_runner)
        self._last_db_id = self.settings.notion_database_id()
        self.settings.changed.connect(self._on_setting)

    # ---- wiring ---------------------------------------------------------------------------------------------------

    def _client_factory(self, server):
        return McpClient(server, self.mcp_auth)

    def _summary_client(self):
        sel = self.settings.llm_selection()
        return self.registry.client(sel[0]) if sel else None

    def _route_for(self, server_id):
        stale = None
        with self._route_lock:
            cur = self._route
            if cur is not None and cur[0] == server_id:
                return cur
            result = (server_id, self._create_access(server_id)) if server_id else None
            stale = cur[1] if cur else None
            self._route = result
        if stale is not None:
            stale.invalidate_caches()
        return result

    def _create_access(self, server_id):
        hub = McpHub(lambda: [s for s in self.mcp_servers.all() if s.id == server_id and routing.is_notion_mcp_url(s.url)],
                     self._client_factory)
        return NotionAccess(hub, server_id, self._database_id, self.chats, self.info_store)

    def _database_id(self):
        v = self.settings.notion_database_id()
        return v if v and v.strip() else None

    def current_notion_access(self):
        s = routing.choose_notion_server(self.mcp_servers.all())
        r = self._route_for(s.id if s else None)
        return r[1] if r else None

    def _resolve_tools(self):
        s = routing.choose_notion_server(self.mcp_servers.all())
        r = self._route_for(s.id if s else None)
        if r is None:
            return self._others_hub
        return routing.NotionRoutedToolHost(r[0], r[1].llm_tool_host, self._others_hub)

    def memory_database_id(self):
        """Notion database id for memory and the system prompt: None unless a Notion server is configured."""
        if routing.choose_notion_server(self.mcp_servers.all()) is None:
            return None
        return self._database_id()

    def _on_setting(self, key):
        if key == "notion.databaseId":
            v = self.settings.notion_database_id()
            if v != self._last_db_id:
                self._last_db_id = v
                self.on_notion_auth_changed()
        if key in _WRITER_KEYS:
            self._invalidate_backup_writer()
        if key == "backup.enabled" and self._backup_started:
            self.backup_poller.set_enabled(self.settings.backup_enabled())
        if key == "backup.pullEnabled" and self._backup_started and self.settings.backup_pull_enabled():
            self._request_backup_sync()  # turning pull back on checks at once

    def on_notion_auth_changed(self):
        with self._route_lock:
            r = self._route
        if r is not None:
            r[1].invalidate_caches()
        self._invalidate_backup_writer()

    # ---- chat backup (its own lane: never touches the memory recorder, pending_ops or the FlushScheduler) -------

    def _init_backup(self, timer_factory, runner):
        self._started = False
        self._controller_attached = False
        self._backup_started = False
        self._busy_fn = lambda: set()
        self._backup_lock = threading.Lock()
        self._backup_writer = None  # (NotionAccess, McpBackupWriter) for the current access
        self.backup_state = BackupStateDao(self.db)
        self.backup_config = BackupConfig(enabled=self._backup_enabled, database_id=self._backup_database_id,
                                          not_before=self.settings.backup_not_before,
                                          pull_enabled=self.settings.backup_pull_enabled)
        self._backup_writer_proxy = _CurrentBackupWriter(self)
        self.backup_catchup = BackupCatchUp(self._backup_writer_proxy, self.chats, self.characters, self.backup_state,
                                            self.backup_config, busy_session_ids=lambda: self._busy_fn(),
                                            on_checked=self._persist_last_checked)
        self.backup_sync = BackupSync(self._backup_writer_proxy, self.chats, self.backup_state, self.backup_config,
                                      catch_up=self.backup_catchup, character_name=self._character_name)
        # the cycle is sync_all (it runs the catch-up itself, under its lock, when pull is on); late-bound so the
        # poller always calls the current sync_all
        poller_kw = {k: v for k, v in (("timer_factory", timer_factory), ("runner", runner)) if v is not None}
        self.backup_poller = BackupPoller(lambda: self.backup_sync.sync_all(), **poller_kw)
        self.backup_restorer = BackupRestorer(self._backup_writer_proxy, self.chats, self.characters, self.backup_config,
                                              state_dao=self.backup_state, lock=self.backup_sync.lock,
                                              on_imported=lambda: self.backup_sync.request_sync())

    def _backup_enabled(self):
        """Backup is on only with a Notion server (as Android)."""
        return self.settings.backup_enabled() and routing.choose_notion_server(self.mcp_servers.all()) is not None

    def _backup_database_id(self):
        """The backup database, never the memory database (the writer also refuses shared database / data-source ids)."""
        v = (self.settings.backup_database_id() or "").strip()
        if not v:
            return None
        memory = (self._database_id() or "").strip()
        if memory and (notion_ids.normalize(memory) or memory) == (notion_ids.normalize(v) or v):
            return None
        return v

    def _character_name(self, character_id):
        c = self.characters.get(character_id)
        return c.display_name if c is not None else None

    def _current_route(self):
        s = routing.choose_notion_server(self.mcp_servers.all())
        return self._route_for(s.id if s else None)

    def current_backup_writer(self):
        """The McpBackupWriter on the current Notion access's raw hub; None while Notion is not connected."""
        r = self._current_route()
        if r is None:
            return None
        server_id, access = r
        with self._backup_lock:
            cur = self._backup_writer
            if cur is not None and cur[0] is access:
                return cur[1]
            w = self._build_backup_writer(server_id, access)
            self._backup_writer = (access, w)
            return w

    backup_writer = current_backup_writer

    def _build_backup_writer(self, server_id, access):
        hub = access.raw_hub
        # both quiet: their failures would otherwise log Notion text
        backup_info = NotionDatabaseInfoProvider(hub, server_id, _VolatileInfoStore(), quiet=True)
        memory_info = NotionDatabaseInfoProvider(hub, server_id, self.info_store, current_database_id=self._database_id,
                                                 quiet=True)
        return McpBackupWriter(hub, server_id, backup_info, parent_resolver=access.parent_resolver,
                               backup_database_id=self._backup_database_id, memory_database_id=self._database_id,
                               memory_info_provider=memory_info)

    def _invalidate_backup_writer(self):
        with self._backup_lock:
            self._backup_writer = None

    def set_busy_session_ids(self, fn):
        """The chat controller (made by the window, not here) tells the catch-up which sessions to leave alone."""
        self._busy_fn = fn or (lambda: set())

    def _persist_last_checked(self, epoch_ms):
        try:
            self.settings.set_backup_last_checked_at(epoch_ms)
        except Exception as e:  # noqa: BLE001
            log("AppContainer", f"last-checked save failed: {type(e).__name__}")

    def _request_backup_sync(self):
        try:
            self.backup_sync.request_sync()
        except Exception as e:  # noqa: BLE001
            log("AppContainer", f"backup request failed: {type(e).__name__}")

    def attach_chat_controller(self, controller):
        self.set_busy_session_ids(controller.busy_session_ids)
        controller.turn_completed.connect(self._on_turn_completed)
        self._controller_attached = True
        self._maybe_start_backup()

    def _maybe_start_backup(self):
        """The poller and the first sync begin only once the app is started AND the chat controller is attached, so
        the first pull already knows which conversations are busy (once)."""
        if self._backup_started or not (self._started and self._controller_attached):
            return
        self._backup_started = True
        self.backup_poller.set_enabled(self.settings.backup_enabled())
        self.backup_sync.request_sync()

    def _on_turn_completed(self, _session_id):
        try:
            self.backup_sync.request_sync()
        except Exception as e:  # never let the backup disturb the turn (or the memory recording)
            log("AppContainer", f"backup request failed: {type(e).__name__}")

    # ---- lifecycle ------------------------------------------------------------------------------------------------

    def start(self):
        def work():
            try:
                self.character_assets.sweep_orphans()
                self.background_manager.sweep_orphans()
            except Exception as e:
                log("AppContainer", f"sweep failed: {type(e).__name__}")
            if self.pending.count_pending() > 0:
                self.flush_scheduler.schedule()

        threading.Thread(target=work, daemon=True).start()
        self._started = True
        self._maybe_start_backup()

    # ---- notion / mcp settings support (blocking: call off the UI thread) ---------------------------------------

    def retry_failed_notion_records(self):
        n = self.recorder.retry_failed()
        self.flush_scheduler.schedule()
        return n

    def complete_oauth(self, uri):
        """A fixed user-facing message."""
        try:
            self.oauth.complete_authorization(uri)
            self.on_notion_auth_changed()
            return "ログインしました"
        except McpOAuthError as e:
            return e.message or LOGIN_FAILED
        except Exception as e:
            log("AppContainer", f"OAuth completion failed: {type(e).__name__}")
            return LOGIN_FAILED

    def logout_mcp(self, sid):
        self.oauth.logout(sid)
        self.on_notion_auth_changed()

    def save_mcp_server(self, server, bearer_token):
        cleared = self.mcp_servers.save(server, bearer_token)
        if cleared:
            self.on_notion_auth_changed()
        return cleared

    def delete_mcp_server(self, sid):
        self.mcp_servers.delete(sid)
        self.on_notion_auth_changed()

    def set_mcp_tool_enabled(self, sid, tool, enabled):
        s = self.mcp_servers.get(sid)
        if s is None or routing.is_notion_mcp_url(s.url):
            return
        self.mcp_servers.set_tool_enabled(sid, tool, enabled)

    def list_mcp_tools(self, server):
        """('fixed', names) | ('loaded', [(name, desc)]) | ('failed', 'UNAUTHORIZED'|'TIMEOUT'|'FAILED')."""
        if routing.is_notion_mcp_url(server.url):
            return ("fixed", sorted(scope_policy.EXPOSED))
        result = {}

        def run():
            try:
                result["v"] = ("loaded", [(t.name, t.description) for t in self._client_factory(server).list_tools_or_throw()])
            except McpUnauthorized:
                result["v"] = ("failed", "UNAUTHORIZED")
            except Exception:
                result["v"] = ("failed", "FAILED")

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(TOOL_LIST_TIMEOUT)
        return result.get("v", ("failed", "TIMEOUT"))

    def cached_database_status(self, database_id):
        a = self.current_notion_access()
        if a is None:
            return None
        f = a.info_provider.last_failure(database_id)
        if f is not None:
            return f
        info = a.info_provider.cached(database_id)
        return "READY" if info is not None and has_required_columns(info) else None

    def onboarding_status(self):
        character = any(c.model_pmx for c in self.characters.all())
        llm = bool(self.llm_settings.choices())
        server = routing.choose_notion_server(self.mcp_servers.all())
        notion = server is not None and bool(self._database_id()) and self.oauth.is_logged_in(server)
        return character, llm, notion

    def now_ms(self):
        return int(time.time() * 1000)
