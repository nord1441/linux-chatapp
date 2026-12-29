"""Provider clients, API-key storage and the LLM settings service."""

import re

from .anthropic import AnthropicClient
from .gemini import GeminiClient
from .openai_compat import OpenAiCompatClient
from .types import Capabilities, LlmException, OTHER

PROVIDERS = ("OPENAI", "SAKANA", "ANTHROPIC", "GEMINI", "FASTMETAL")

# Sakana: verified on a device (sakana-namazu and fugu): streaming and tool calls both work.
SAKANA_CAPABILITIES = Capabilities(streaming=True, tools=True, images=True)

# FastMetal (https://fastmetal.jp, OpenAI-compatible at https://api.fastmetal.ai/v1). The docs do not state tool/image
# support, so both are enabled optimistically; still to be verified on a device (same as the Android app).
FASTMETAL_CAPABILITIES = Capabilities(streaming=True, tools=True, images=True)


def provider_label(p):
    return {"OPENAI": "OpenAI", "SAKANA": "Sakana", "ANTHROPIC": "Anthropic", "GEMINI": "Gemini",
            "FASTMETAL": "FastMetal"}[p]


def secret_key(provider):
    return f"llm.key.{provider}"


class ProviderRegistry:
    def __init__(self, secrets):
        self._secrets = secrets

    def client(self, provider):
        """None when no (non-blank) API key is stored."""
        key = self._secrets.get(secret_key(provider))
        if not key or not key.strip():
            return None
        if provider == "OPENAI":
            return OpenAiCompatClient("https://api.openai.com", key, Capabilities(streaming=True, tools=True, images=True))
        if provider == "SAKANA":
            return OpenAiCompatClient("https://api.sakana.ai", key, SAKANA_CAPABILITIES)
        if provider == "FASTMETAL":
            return OpenAiCompatClient("https://api.fastmetal.ai", key, FASTMETAL_CAPABILITIES)
        if provider == "ANTHROPIC":
            return AnthropicClient(key)
        if provider == "GEMINI":
            return GeminiClient(key)
        return None


# ---- API keys ----------------------------------------------------------------------------------------------------

MAX_KEY_LENGTH = 512
EMPTY, TOO_LONG, ILLEGAL_CHARACTER = "EMPTY", "TOO_LONG", "ILLEGAL_CHARACTER"


def validate_key(raw):
    """(key, None) for a valid key (trimmed) or (None, reason). Only printable ASCII 0x21..0x7E is allowed."""
    key = raw.strip()
    if not key:
        return None, EMPTY
    if len(key) > MAX_KEY_LENGTH:
        return None, TOO_LONG
    if any(not (0x21 <= ord(c) <= 0x7E) for c in key):
        return None, ILLEGAL_CHARACTER
    return key, None


class LlmKeyStore:
    MASK = "••••"

    def __init__(self, secrets):
        self._secrets = secrets

    def has(self, provider):
        v = self._secrets.get(secret_key(provider))
        return bool(v and v.strip())

    def masked(self, provider):
        key = self._secrets.get(secret_key(provider))
        if not key or not key.strip():
            return None
        return self.MASK + (key[-4:] if len(key) >= 12 else "")

    def set(self, provider, raw):
        """Stores only a valid key; returns the validation reason (None = saved)."""
        key, reason = validate_key(raw)
        if key is not None:
            self._secrets.put_durable(secret_key(provider), key)
        return reason

    def clear(self, provider):
        self._secrets.remove(secret_key(provider))


MODEL_NAME = re.compile(r"[A-Za-z0-9._:/-]{1,128}")


def is_valid_model_name(model):
    return MODEL_NAME.fullmatch(model) is not None


class LlmSettingsService:
    def __init__(self, keys, settings, registry):
        self.keys = keys
        self.settings = settings
        self.registry = registry

    def choices(self):
        """Selectable LLMs for the chat's switcher: per provider with a key, its last selected model."""
        sel = self.settings.llm_selection()
        models = self.settings.llm_models()
        out = []
        for p in PROVIDERS:
            if not self.keys.has(p):
                continue
            model = sel[1] if sel and sel[0] == p else models.get(p)
            if model:
                out.append((p, model))
        return out

    def key_statuses(self):
        return {p: self.keys.masked(p) for p in PROVIDERS}

    def save_key(self, provider, raw):
        """('saved', masked) | ('invalid', reason) | ('store_failed', None)."""
        try:
            reason = self.keys.set(provider, raw)
        except Exception:
            return ("store_failed", None)
        if reason is not None:
            return ("invalid", reason)
        masked = self.keys.masked(provider)
        return ("saved", masked) if masked else ("store_failed", None)

    def clear_key(self, provider):
        self.keys.clear(provider)

    def fetch_models(self, provider):
        """('nokey',) | ('ok', models) | ('fail', kind). Only the failure KIND leaves (server texts may echo the key)."""
        client = self.registry.client(provider)
        if client is None:
            return ("nokey", None)
        try:
            return ("ok", sorted(dict.fromkeys(client.list_models_or_throw()), key=str.lower))
        except LlmException as e:
            return ("fail", e.kind)
        except Exception:
            return ("fail", OTHER)

    def select(self, provider, model):
        model = model.strip()
        if not is_valid_model_name(model):
            return False
        self.settings.set_llm_selection(provider, model)
        return True
