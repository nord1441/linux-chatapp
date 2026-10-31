"""MCP server configuration (SQLite; secrets in the keyring), URL rules, form validation and id slugs."""

import json
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field

from ..llm.registry import validate_key, TOO_LONG

NONE, BEARER, OAUTH = "NONE", "BEARER", "OAUTH"
AUTHS = (NONE, BEARER, OAUTH)
ID_REGEX = re.compile(r"[a-z][a-z0-9-]{0,31}")
DEV_HOSTS = {"localhost", "127.0.0.1"}


@dataclass(frozen=True)
class McpServer:
    id: str
    name: str
    url: str
    auth: str
    enabled: bool = True
    disabled_tools: frozenset = field(default_factory=frozenset)

    def __repr__(self):
        return f"McpServer(id={self.id}, name={self.name}, url={self.url}, auth={self.auth}, enabled={self.enabled})"


def origin_of(url):
    """`scheme://host:port` (host lowercased, default port explicit) or None."""
    try:
        u = urllib.parse.urlsplit(url.strip())
        if u.scheme.lower() not in ("http", "https") or not u.hostname:
            return None
        port = u.port or (443 if u.scheme.lower() == "https" else 80)
    except ValueError:
        return None
    return f"{u.scheme.lower()}://{u.hostname.lower()}:{port}"


def is_allowed_url(url):
    s = url.strip()
    https = s.lower().startswith("https://")
    if not https and not s.lower().startswith("http://"):
        return False
    authority = re.split(r"[/?#]", s[8 if https else 7:], maxsplit=1)[0]
    if not authority or any(c in "@\\" or c.isspace() or ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in authority):
        return False
    raw_host = (authority[1:].split("]")[0] if authority.startswith("[") else authority.split(":")[0]).lower()
    if not raw_host:
        return False
    try:
        u = urllib.parse.urlsplit(s)
        _ = u.port
    except ValueError:
        return False
    if u.username or u.password or (u.hostname or "") != raw_host:
        return False
    return https or raw_host in DEV_HOSTS


def has_user_info(url):
    s = url.strip()
    after = s.split(":", 1)[1] if ":" in s else ""
    authority = re.split(r"[/?#]", after.lstrip("/\\"), maxsplit=1)[0]
    return "@" in authority


def bearer_secret_key(sid):
    return f"mcp.bearer.{sid}"


def bearer_origin_key(sid):
    return f"mcp.bearerOrigin.{sid}"


class McpServerRepository:
    def __init__(self, db, secrets, tokens):
        self.db = db
        self.secrets = secrets
        self.tokens = tokens

    def all(self):
        return [McpServer(r["id"], r["name"], r["url"], r["auth"] if r["auth"] in AUTHS else NONE, bool(r["enabled"]),
                          frozenset(decode_tools(r["disabledToolsJson"])))
                for r in self.db.query("SELECT * FROM mcp_servers ORDER BY name, id")]

    def get(self, sid):
        return next((s for s in self.all() if s.id == sid), None)

    def save(self, server, bearer_token):
        """Returns credentials_cleared. Raises ValueError for an invalid id / url / token."""
        server = McpServer(server.id, server.name, server.url.strip(), server.auth, server.enabled, server.disabled_tools)
        if not ID_REGEX.fullmatch(server.id):
            raise ValueError("サーバーIDは英小文字で始まる英小文字・数字・ハイフンの1〜32文字にしてください")
        if not is_allowed_url(server.url):
            raise ValueError("URLはhttps://で始まる必要があります")
        if bearer_token is not None and not all(0x20 <= ord(c) <= 0x7E for c in bearer_token):
            raise ValueError("トークンに使えない文字が含まれています")
        origin = origin_of(server.url)
        existing = self.get(server.id)
        cleared = False
        if existing is not None and (origin_of(existing.url) != origin or existing.auth != server.auth):
            cleared = self._has_credentials(server.id)
            self._clear_credentials(server.id)
        if server.auth != BEARER:
            self.secrets.remove_durable(bearer_secret_key(server.id))
            self.secrets.remove_durable(bearer_origin_key(server.id))
        elif bearer_token:
            self.secrets.put_durable(bearer_origin_key(server.id), origin)
            self.secrets.put_durable(bearer_secret_key(server.id), bearer_token)
        self.db.execute("INSERT INTO mcp_servers (id, name, url, auth, enabled, disabledToolsJson) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, url=excluded.url, auth=excluded.auth, "
                        "enabled=excluded.enabled, disabledToolsJson=excluded.disabledToolsJson",
                        (server.id, server.name, server.url, server.auth, int(server.enabled),
                         encode_tools(server.disabled_tools)), table="mcp_servers")
        return cleared

    def delete(self, sid):
        self.db.execute("DELETE FROM mcp_servers WHERE id = ?", (sid,), table="mcp_servers")
        self._clear_credentials(sid)

    def _has_credentials(self, sid):
        return self.secrets.get(bearer_secret_key(sid)) is not None or self.tokens.has_any(sid)

    def _clear_credentials(self, sid):
        self.secrets.remove_durable(bearer_secret_key(sid))
        self.secrets.remove_durable(bearer_origin_key(sid))
        self.tokens.clear_all(sid)

    def has_bearer_token(self, server):
        if server.auth != BEARER:
            return False
        origin = origin_of(server.url)
        return origin is not None and self.secrets.get(bearer_origin_key(server.id)) == origin and \
            bool(self.secrets.get(bearer_secret_key(server.id)))

    def set_enabled(self, sid, enabled):
        self.db.execute("UPDATE mcp_servers SET enabled = ? WHERE id = ?", (int(enabled), sid), table="mcp_servers")

    def set_tool_enabled(self, sid, tool, enabled):
        s = self.get(sid)
        if s is None:
            return
        tools = set(s.disabled_tools)
        if enabled:
            tools.discard(tool)
        else:
            tools.add(tool)
        self.db.execute("UPDATE mcp_servers SET disabledToolsJson = ? WHERE id = ?", (encode_tools(tools), sid), table="mcp_servers")


def encode_tools(tools):
    return json.dumps(sorted(tools), ensure_ascii=False)


def decode_tools(s):
    try:
        v = json.loads(s)
        return {x for x in v if isinstance(x, str)} if isinstance(v, list) else set()
    except Exception:
        return set()


class BearerAuthProvider:
    def __init__(self, secrets):
        self.secrets = secrets

    def authorization_header(self, server):
        if server.auth != BEARER:
            return None
        origin = origin_of(server.url)
        if origin is None or self.secrets.get(bearer_origin_key(server.id)) != origin:
            return None
        token = self.secrets.get(bearer_secret_key(server.id))
        return f"Bearer {token}" if token else None

    def on_unauthorized(self, server):
        pass


class AuthRouter:
    def __init__(self, bearer, oauth):
        self._bearer = bearer
        self._oauth = oauth

    def authorization_header(self, server):
        if server.auth == BEARER:
            return self._bearer.authorization_header(server)
        if server.auth == OAUTH:
            return self._oauth().authorization_header(server)
        return None

    def on_unauthorized(self, server):
        if server.auth == BEARER:
            self._bearer.on_unauthorized(server)
        elif server.auth == OAUTH:
            self._oauth().on_unauthorized(server)


# ---- form validation ----------------------------------------------------------------------------------------------

NAME_MAX = 40


def validate_name(raw):
    n = raw.strip()
    if not n:
        return "名前を入力してください"
    if len(n) > NAME_MAX:
        return "名前は40文字以内にしてください"
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in n):
        return "名前に使えない文字が含まれています"
    return None


def validate_url(raw, self_id, existing):
    from ..memory.routing import is_notion_mcp_url

    u = raw.strip()
    if not u:
        return "URLを入力してください"
    if has_user_info(u):
        return "URLにユーザー名やパスワードを含めないでください"
    if not is_allowed_url(u):
        return "URLはhttps://で始まる必要があります（localhost・127.0.0.1のみhttpも可）"
    if is_notion_mcp_url(u) and any(s.id != self_id and is_notion_mcp_url(s.url) for s in existing):
        return "Notionは1つだけ登録できます（Notion設定から接続してください）"
    return None


SECRET_KEYS = {"token", "key", "secret", "password", "auth", "api_key", "apikey", "access_token"}


def url_looks_secret(raw):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(raw.strip()).query, keep_blank_values=True)
    except ValueError:
        return False
    return any(k.lower() in SECRET_KEYS for k in q)


def token_required(original, has_stored, new_url, new_auth):
    if new_auth != BEARER:
        return False
    if original is None or original.auth != BEARER:
        return True
    if origin_of(original.url) != origin_of(new_url):
        return True
    return not has_stored


def validate_token(raw, auth, required):
    """('keep', None) | ('use', token) | ('error', message)."""
    if auth != BEARER:
        return ("keep", None)
    if not raw.strip():
        return ("error", "トークンを入力してください") if required else ("keep", None)
    key, reason = validate_key(raw)
    if key is not None:
        return ("use", key)
    return ("error", "トークンが長すぎます" if reason == TOO_LONG else "トークンに使えない文字が含まれています（半角の英数字と記号のみ）")


def slug(name, taken):
    """Immutable server id from the display name: always matches [a-z][a-z0-9-]{0,31}."""
    taken_lower = {t.lower() for t in taken}
    decomposed = unicodedata.normalize("NFKD", name).lower()
    sb = []
    for ch in decomposed:
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            sb.append(ch)
        elif unicodedata.category(ch) == "Mn":
            continue
        elif sb and sb[-1] != "-":
            sb.append("-")
    s = "".join(sb).strip("-")
    if s and s[0].isdigit():
        s = "s-" + s
    base = s[:32].rstrip("-") or "server"
    if base not in taken_lower:
        return base
    n = 2
    while True:
        suffix = f"-{n}"
        head = base[:32 - len(suffix)].rstrip("-") or "server"[:32 - len(suffix)]
        cand = head + suffix
        if cand not in taken_lower:
            return cand
        n += 1
