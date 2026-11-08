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
from .data.db import Database, PendingOpDao
from .data.settings import SettingsStore
from .llm.registry import LlmKeyStore, LlmSettingsService, ProviderRegistry
from .mcp.client import McpClient, McpUnauthorized
from .mcp.hub import McpHub
from .mcp.oauth import McpOAuth, McpOAuthError, TokenStore
from .mcp.servers import AuthRouter, BearerAuthProvider, McpServerRepository
from .mcp.tool_host import SwitchingToolHost
from .memory import routing, scope_policy
from .memory.access import NotionAccess
from .memory.db_info import SettingsDatabaseInfoStore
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


class AppContainer:
    def __init__(self, secrets, data_root=None, settings=None, in_memory=False):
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

    def on_notion_auth_changed(self):
        with self._route_lock:
            r = self._route
        if r is not None:
            r[1].invalidate_caches()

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
