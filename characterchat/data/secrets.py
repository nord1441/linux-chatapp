"""Small secrets (API keys, tokens) in the desktop keyring via libsecret.

Inside Flatpak, libsecret stores them through the Secret portal in an encrypted keyring private to this app
(the Linux counterpart of the Android Keystore). Values are never logged.
"""

import threading

_SCHEMA_NAME = "uk.nordtek.CharacterChat.Secret"


class SecretStore:
    """get() never raises (None = absent/unreadable); put/remove may raise when the keyring is unavailable."""

    def get(self, key):
        raise NotImplementedError

    def put(self, key, value):
        raise NotImplementedError

    def remove(self, key):
        raise NotImplementedError

    # The keyring writes synchronously, so the durable variants are the same calls.
    def put_durable(self, key, value):
        self.put(key, value)

    def remove_durable(self, key):
        self.remove(key)


class MemorySecretStore(SecretStore):
    def __init__(self):
        self._d = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            return self._d.get(key)

    def put(self, key, value):
        with self._lock:
            self._d[key] = value

    def remove(self, key):
        with self._lock:
            self._d.pop(key, None)


class LibSecretStore(SecretStore):
    def __init__(self):
        import gi

        gi.require_version("Secret", "1")
        from gi.repository import Secret

        self._Secret = Secret
        self._schema = Secret.Schema.new(_SCHEMA_NAME, Secret.SchemaFlags.NONE, {"key": Secret.SchemaAttributeType.STRING})
        self._lock = threading.Lock()
        self._cache = {}

    def get(self, key):
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        try:
            v = self._Secret.password_lookup_sync(self._schema, {"key": key}, None)
        except Exception:
            return None
        with self._lock:
            self._cache[key] = v
        return v

    def put(self, key, value):
        ok = self._Secret.password_store_sync(self._schema, {"key": key}, self._Secret.COLLECTION_DEFAULT,
                                             f"Character Chat: {key.split('.')[0]}", value, None)
        if not ok:
            raise OSError("secret store write failed")
        with self._lock:
            self._cache[key] = value

    def remove(self, key):
        try:
            self._Secret.password_clear_sync(self._schema, {"key": key}, None)
        finally:
            with self._lock:
                self._cache[key] = None
