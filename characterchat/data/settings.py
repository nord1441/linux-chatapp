"""App settings (the DataStore of the Android app) as one JSON file, written atomically.

A corrupt file is replaced by empty defaults. [changed] is emitted with the key after every write.
"""

import json
import os
import threading

from ..util import Observable

PROVIDERS = ("OPENAI", "SAKANA", "ANTHROPIC", "GEMINI", "FASTMETAL")


class SettingsStore:
    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._data = self._load()
        self.changed = Observable()

    def _load(self):
        if not self._path or not os.path.exists(self._path):
            return {}
        try:
            with open(self._path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save(self):
        if not self._path:
            return
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._path)

    def get(self, key, default=None):
        with self._lock:
            return self._data.get(key, default)

    def set(self, key, value):
        with self._lock:
            if value is None:
                self._data.pop(key, None)
            else:
                self._data[key] = value
            self._save()
        self.changed.emit(key)

    def set_many(self, values):
        with self._lock:
            for k, v in values.items():
                if v is None:
                    self._data.pop(k, None)
                else:
                    self._data[k] = v
            self._save()
        for k in values:
            self.changed.emit(k)

    # ---- typed accessors -------------------------------------------------------------------------------------

    def llm_selection(self):
        """(provider, model) or None."""
        p, m = self.get("llm.provider"), self.get("llm.model")
        if p in PROVIDERS and isinstance(m, str) and m:
            return (p, m)
        return None

    def set_llm_selection(self, provider, model):
        self.set_many({"llm.provider": provider, "llm.model": model, f"llm.model.{provider}": model})

    def llm_models(self):
        """Last selected model per provider."""
        out = {}
        for p in PROVIDERS:
            m = self.get(f"llm.model.{p}")
            if isinstance(m, str) and m:
                out[p] = m
        return out

    def notion_database_id(self):
        v = self.get("notion.databaseId")
        return v if isinstance(v, str) else None

    def set_notion_database_id(self, v):
        self.set("notion.databaseId", v)

    def notion_database_info_json(self):
        v = self.get("notion.databaseInfo")
        return v if isinstance(v, str) else None

    def set_notion_database_info_json(self, v):
        self.set("notion.databaseInfo", v)

    def selected_character_id(self):
        v = self.get("chat.selectedCharacterId")
        return v if isinstance(v, int) else None

    def set_selected_character_id(self, v):
        self.set("chat.selectedCharacterId", v)

    def background(self):
        """(path, type 'IMAGE'|'VIDEO') or None."""
        path = self.get("background.path")
        if not isinstance(path, str):
            return None
        t = self.get("background.type")
        return (path, t if t in ("IMAGE", "VIDEO") else "IMAGE")

    def set_background(self, value):
        if value is None:
            self.set_many({"background.path": None, "background.type": None})
        else:
            self.set_many({"background.path": value[0], "background.type": value[1]})

    def onboarding_done(self):
        return self.get("onboarding.done") is True

    def set_onboarding_done(self, v):
        self.set("onboarding.done", bool(v))

    def consent_accepted_at(self):
        v = self.get("consent.acceptedAt")
        return v if isinstance(v, int) else None

    def set_consent_accepted_at(self, millis):
        self.set("consent.acceptedAt", int(millis))

    # ---- Notion chat backup ---------------------------------------------------------------------------------------

    def backup_enabled(self):
        """Notion chat backup on/off. Missing or wrongly typed = False."""
        return self.get("backup.enabled") is True

    def set_backup_enabled(self, on):
        self.set("backup.enabled", bool(on))

    def backup_pull_enabled(self):
        """Catching up with / importing other devices' conversations (needs the backup on). Missing or wrongly typed = True."""
        return self.get("backup.pullEnabled") is not False

    def set_backup_pull_enabled(self, on):
        self.set("backup.pullEnabled", bool(on))

    def backup_database_id(self):
        """The backup database (never the memory database); None = none chosen."""
        v = self.get("backup.databaseId")
        return v if isinstance(v, str) else None

    def set_backup_database_id(self, v):
        self.set("backup.databaseId", v)

    def backup_not_before(self):
        """Only sessions started at/after this epoch millis are backed up (0 = everything, also the past)."""
        v = self.get("backup.notBefore")
        if isinstance(v, bool) or not isinstance(v, int):
            return 0
        return max(v, 0)

    def set_backup_not_before(self, epoch_ms):
        self.set("backup.notBefore", max(int(epoch_ms), 0))

    def backup_last_checked_at(self):
        """When the last catch-up with the backup database succeeded (epoch millis); None = never."""
        v = self.get("backup.lastCheckedAt")
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
        return v

    def set_backup_last_checked_at(self, epoch_ms):
        self.set("backup.lastCheckedAt", None if epoch_ms is None else max(int(epoch_ms), 0))

    # ---- history transparency / delayed replies ---------------------------------------------------------------

    HISTORY_TRANSPARENCY_DEFAULT = 0.1
    HISTORY_TRANSPARENCY_MAX = 0.9

    def history_transparency(self):
        """How see-through the history bubbles are (0 = solid)."""
        v = self.get("history.transparency")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
            return self.HISTORY_TRANSPARENCY_DEFAULT
        return min(max(float(v), 0.0), self.HISTORY_TRANSPARENCY_MAX)

    def set_history_transparency(self, v):
        self.set("history.transparency", min(max(float(v), 0.0), self.HISTORY_TRANSPARENCY_MAX))

    def delayed_reply_enabled(self):
        """Answer after a random delay, like a person would. Missing or wrongly typed = False."""
        return self.get("reply.delayed") is True

    def set_delayed_reply_enabled(self, v):
        self.set("reply.delayed", bool(v))

    def pending_replies(self):
        """[(session_id, deadline_epoch_ms)] of the delays still running when the app was last closed."""
        v = self.get("reply.pending")
        out = []
        if isinstance(v, list):
            for e in v:
                if (isinstance(e, list) and len(e) == 2 and all(isinstance(x, int) and not isinstance(x, bool) for x in e)):
                    out.append((e[0], e[1]))
        return out

    def put_pending_reply(self, session_id, deadline_ms):
        cur = [e for e in self.pending_replies() if e[0] != session_id] + [(session_id, int(deadline_ms))]
        self.set("reply.pending", [list(e) for e in cur])

    def remove_pending_reply(self, session_id=None):
        """Forgets the wait of one session (None = of every session)."""
        cur = [] if session_id is None else [e for e in self.pending_replies() if e[0] != session_id]
        self.set("reply.pending", [list(e) for e in cur] or None)
