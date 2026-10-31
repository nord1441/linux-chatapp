"""MCP authorization (OAuth 2.1 public client): discovery (RFC 9728 + 8414), dynamic client registration (RFC 7591),
authorization code + PKCE S256, RFC 8707 `resource`, RFC 9207 `iss` check, refresh serialized per server.

Tokens live in the keyring (TokenStore). The browser redirects to `uk.nordtek.characterchat://oauth`, which the
desktop file registers as an x-scheme-handler so the running app receives it. Nothing here logs secrets.
"""

import base64
import hashlib
import json
import secrets as pysecrets
import threading
import time
import urllib.parse
from dataclasses import dataclass

from .. import net
from .client import McpError
from .servers import OAUTH, origin_of

REDIRECT_SCHEME = "uk.nordtek.characterchat"
REDIRECT_URI = f"{REDIRECT_SCHEME}://oauth"
CLIENT_NAME = "Character Chat"
REFRESH_MARGIN = 60
PENDING_TTL = 600
DEFAULT_EXPIRES_IN = 3600
MAX_EXPIRES_IN = 365 * 24 * 3600
MAX_BODY_BYTES = 1024 * 1024
DEFAULT_SCOPE = "default"
CALL_TIMEOUT = 30


class McpOAuthError(McpError):
    pass


def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def s256(v):
    return _b64url(hashlib.sha256(v.encode("ascii")).digest())


def _strip(s):
    return s.rstrip("/")


def error_code(raw):
    ok = isinstance(raw, str) and len(raw) <= 40 and all((c.isascii() and c.isalnum()) or c == "_" for c in raw)
    return raw if ok else "unknown_error"


# ---- token store ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class OAuthTokens:
    access_token: str
    refresh_token: str
    expires_at: float

    def __repr__(self):
        return f"OAuthTokens(accessToken=***, expiresAt={self.expires_at})"


class TokenStore:
    PENDING_KEY = "oauth.pending"

    def __init__(self, secrets):
        self.secrets = secrets

    def _read(self, key):
        raw = self.secrets.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            self.secrets.remove(key)
            return None

    def load(self, sid, origin):
        d = self._read(f"oauth.tokens.{sid}")
        if not isinstance(d, dict) or not d.get("accessToken") or d.get("origin") != origin:
            return None
        return OAuthTokens(d["accessToken"], d.get("refreshToken"), d["expiresAtMillis"] / 1000)

    def save(self, sid, origin, t):
        self.secrets.put_durable(f"oauth.tokens.{sid}", json.dumps({
            "accessToken": t.access_token, "refreshToken": t.refresh_token,
            "expiresAtMillis": int(t.expires_at * 1000), "origin": origin}))

    def clear(self, sid):
        self.secrets.remove_durable(f"oauth.tokens.{sid}")

    def load_client(self, sid, origin):
        d = self._read(f"oauth.client.{sid}")
        if not isinstance(d, dict) or not d.get("clientId") or d.get("origin") != origin:
            return None
        return d

    def save_client(self, sid, origin, client_id, redirect_uri, issuer):
        self.secrets.put_durable(f"oauth.client.{sid}", json.dumps(
            {"clientId": client_id, "redirectUri": redirect_uri, "issuer": issuer, "origin": origin}))

    def clear_client(self, sid):
        self.secrets.remove_durable(f"oauth.client.{sid}")

    def has_any(self, sid):
        return self.secrets.get(f"oauth.tokens.{sid}") is not None or self.secrets.get(f"oauth.client.{sid}") is not None or \
            any(p.get("serverId") == sid for p in self.load_pending())

    def clear_all(self, sid):
        self.clear(sid)
        self.clear_client(sid)
        pending = self.load_pending()
        if any(p.get("serverId") == sid for p in pending):
            self.save_pending([p for p in pending if p.get("serverId") != sid])

    def load_pending(self):
        v = self._read(self.PENDING_KEY)
        return [p for p in v if isinstance(p, dict)] if isinstance(v, list) else []

    def save_pending(self, lst):
        if not lst:
            self.secrets.remove_durable(self.PENDING_KEY)
        else:
            self.secrets.put_durable(self.PENDING_KEY, json.dumps(lst))


# ---- OAuth ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Meta:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    iss_supported: bool
    resource: str
    scope: str


class McpOAuth:
    def __init__(self, tokens, clock=time.time, allow_insecure_host=lambda h: False):
        self.tokens = tokens
        self._clock = clock
        self._insecure = allow_insecure_host
        self._meta = {}
        self._locks = {}
        self._locks_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._last_issued = {}
        self._spent = set()

    def _lock(self, sid):
        with self._locks_lock:
            return self._locks.setdefault(sid, threading.Lock())

    # ---- authorization ------------------------------------------------------------------------------------------

    def begin_authorization(self, server):
        """The authorization URL to open in the browser."""
        origin = origin_of(server.url)
        if origin is None:
            raise McpOAuthError("サーバーのURLが正しくありません")
        meta = self._discover(server.url)
        with self._lock(server.id):
            client = self._ensure_client(server.id, meta, origin)
        verifier = _b64url(pysecrets.token_bytes(64))
        state = _b64url(pysecrets.token_bytes(32))
        now = self._clock()
        with self._pending_lock:
            keep = [p for p in self.tokens.load_pending() if p.get("serverId") != server.id and not self._expired(p, now)]
            keep.append({"state": state, "verifier": verifier, "serverId": server.id, "serverUrl": server.url,
                         "issuer": meta.issuer, "createdAtMillis": int(now * 1000)})
            self.tokens.save_pending(keep)
        q = {"response_type": "code", "client_id": client["clientId"], "redirect_uri": REDIRECT_URI,
             "code_challenge": s256(verifier), "code_challenge_method": "S256", "state": state, "scope": meta.scope,
             "resource": meta.resource}
        sep = "&" if urllib.parse.urlsplit(meta.authorization_endpoint).query else "?"
        return meta.authorization_endpoint + sep + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)

    @staticmethod
    def _expired(p, now):
        age = now * 1000 - p.get("createdAtMillis", 0)
        return not (0 <= age <= PENDING_TTL * 1000)

    def complete_authorization(self, redirect):
        """Completes a login from the redirect URI; returns the server id now logged in."""
        u = urllib.parse.urlsplit(redirect)
        if u.scheme != REDIRECT_SCHEME or u.hostname != "oauth" or u.port is not None or u.username or u.password \
                or u.path not in ("", "/"):
            raise McpOAuthError("不正なリダイレクトです")
        q = urllib.parse.parse_qs(u.query, keep_blank_values=True)

        def single(name):
            v = q.get(name)
            return v[0] if v and len(v) == 1 else None

        state = single("state")
        if state is None:
            raise McpOAuthError("ログイン要求が見つかりません")
        with self._pending_lock:
            now = self._clock()
            all_p = self.tokens.load_pending()
            match = next((p for p in all_p if p.get("state") == state), None)
            keep = [p for p in all_p if p is not match and not self._expired(p, now)]
            if len(keep) != len(all_p):
                self.tokens.save_pending(keep)
            pending = match if match is not None and not self._expired(match, now) else None
        if pending is None:
            raise McpOAuthError("ログイン要求が見つからないか期限切れです。もう一度ログインしてください")
        if single("error") is not None:
            raise McpOAuthError(f"認可されませんでした ({error_code(single('error'))})")
        meta = self._discover(pending["serverUrl"])
        if meta.issuer != pending["issuer"]:
            raise McpOAuthError("認可サーバーが変わりました。もう一度ログインしてください")
        iss = single("iss")
        if iss is not None and _strip(iss) != meta.issuer:
            raise McpOAuthError("認可サーバーの応答が一致しません")
        if iss is None and meta.iss_supported:
            raise McpOAuthError("認可サーバーの応答が不完全です")
        code = single("code")
        if not code:
            raise McpOAuthError("認可コードがありません")
        origin = origin_of(pending["serverUrl"])
        if origin is None:
            raise McpOAuthError("サーバーのURLが正しくありません")
        sid = pending["serverId"]
        with self._lock(sid):
            client = self.tokens.load_client(sid, origin)
            if client is None or client.get("issuer") != meta.issuer or client.get("redirectUri") != REDIRECT_URI:
                raise McpOAuthError("クライアント登録がありません。もう一度ログインしてください")
            r = self._token_request(meta, {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
                                           "client_id": client["clientId"], "code_verifier": pending["verifier"],
                                           "resource": meta.resource}, None)
            if r[0] == "ok":
                try:
                    self.tokens.save(sid, origin, r[1])
                except Exception:
                    raise McpOAuthError("ログイン情報を保存できませんでした") from None
                self._last_issued.pop(sid, None)
            elif r[0] == "oauth_error":
                if r[1] == "invalid_client":
                    self.tokens.clear_client(sid)
                    self.tokens.clear(sid)
                    raise McpOAuthError("クライアント登録が無効になりました。もう一度ログインしてください")
                raise McpOAuthError(f"トークンを取得できませんでした ({r[1]})")
            else:
                raise McpOAuthError("トークンを取得できませんでした（通信エラー）。もう一度ログインしてください")
        return sid

    def logout(self, sid):
        with self._lock(sid):
            self.tokens.clear(sid)
            self._last_issued.pop(sid, None)

    def is_logged_in(self, server):
        origin = origin_of(server.url)
        return origin is not None and self.tokens.load(server.id, origin) is not None

    # ---- auth provider ------------------------------------------------------------------------------------------

    def authorization_header(self, server):
        if server.auth != OAUTH:
            return None
        origin = origin_of(server.url)
        if origin is None:
            return None
        current = self.tokens.load(server.id, origin)
        if current is None:
            return None
        if not self._needs_refresh(current):
            return self._issue(server.id, current.access_token)
        with self._lock(server.id):
            fresh = self.tokens.load(server.id, origin)
            if fresh is None:
                return None
            access = fresh.access_token if not self._needs_refresh(fresh) else self._refresh_locked(server, origin, fresh)
        return self._issue(server.id, access) if access else None

    def on_unauthorized(self, server):
        if server.auth != OAUTH:
            return
        origin = origin_of(server.url)
        if origin is None:
            return
        with self._lock(server.id):
            stored = self.tokens.load(server.id, origin)
            if stored is None:
                return
            failed = self._last_issued.get(server.id)
            if failed is not None and failed != stored.access_token:
                return
            self._refresh_locked(server, origin, stored, rejected=True)

    def _issue(self, sid, access):
        self._last_issued[sid] = access
        return f"Bearer {access}"

    def _needs_refresh(self, t):
        return t.expires_at <= self._clock() + REFRESH_MARGIN

    def _refresh_locked(self, server, origin, current, rejected=False):
        still_valid = current.access_token if (not rejected and current.expires_at > self._clock()) else None
        refresh = current.refresh_token
        if refresh is None or s256(refresh) in self._spent:
            if still_valid is None:
                self.tokens.clear(server.id)
            return still_valid
        try:
            meta = self._discover(server.url)
            client = self.tokens.load_client(server.id, origin)
            if client is None or client.get("issuer") != meta.issuer:
                self.tokens.clear(server.id)
                return None
            result = self._token_request(meta, {"grant_type": "refresh_token", "refresh_token": refresh,
                                                "client_id": client["clientId"], "resource": meta.resource}, refresh)
        except Exception:
            result = ("transient",)
        if result[0] == "ok":
            self._spent.add(s256(refresh))
            try:
                self.tokens.save(server.id, origin, result[1])
                return result[1].access_token
            except Exception:
                try:
                    self.tokens.clear(server.id)
                except Exception:
                    pass
                return None
        if result[0] == "oauth_error":
            if result[1] in ("invalid_grant", "unauthorized_client"):
                self.tokens.clear(server.id)
                return None
            if result[1] == "invalid_client":
                self.tokens.clear_client(server.id)
                self.tokens.clear(server.id)
                return None
        return still_valid

    # ---- token endpoint -----------------------------------------------------------------------------------------

    def _token_request(self, meta, fields, previous_refresh):
        try:
            code, body = self._fetch("POST", meta.token_endpoint, net.form(fields),
                                     {"Content-Type": "application/x-www-form-urlencoded"})
        except net.NetworkError:
            return ("transient",)
        obj = self._parse(body)
        if code in (400, 401):
            err = obj.get("error") if obj else None
            return ("oauth_error", error_code(err)) if isinstance(err, str) else ("transient",)
        if not (200 <= code <= 299) or obj is None:
            return ("transient",)
        access = obj.get("access_token")
        if not isinstance(access, str) or not access or not all(0x21 <= ord(c) <= 0x7E for c in access):
            return ("transient",)
        ttype = obj.get("token_type")
        if ttype is not None and str(ttype).lower() != "bearer":
            return ("transient",)
        new_refresh = obj.get("refresh_token") if isinstance(obj.get("refresh_token"), str) and obj.get("refresh_token") else None
        try:
            expires_in = int(obj.get("expires_in"))
            expires_in = max(0, min(expires_in, MAX_EXPIRES_IN))
        except Exception:
            expires_in = DEFAULT_EXPIRES_IN
        return ("ok", OAuthTokens(access, new_refresh or previous_refresh, self._clock() + expires_in))

    # ---- discovery / registration -------------------------------------------------------------------------------

    def _require_secure(self, url):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "https" and not self._insecure(u.hostname or ""):
            raise McpOAuthError("https 以外の認可URLは使えません")

    @staticmethod
    def _origin_url(u):
        return urllib.parse.urlunsplit((u.scheme, u.netloc, "/", "", ""))

    def _discover(self, server_url):
        if server_url in self._meta:
            return self._meta[server_url]
        try:
            mcp = urllib.parse.urlsplit(server_url)
        except ValueError:
            raise McpOAuthError("サーバーURLが不正です") from None
        if not mcp.hostname:
            raise McpOAuthError("サーバーURLが不正です")
        self._require_secure(server_url)
        origin = f"{mcp.scheme}://{mcp.netloc}"
        path = mcp.path.rstrip("/")
        prm_candidates = ([f"{origin}/.well-known/oauth-protected-resource{path}"] if path else []) + \
            [f"{origin}/.well-known/oauth-protected-resource"]
        prm = self._first_json(prm_candidates)
        if prm is None:
            raise McpOAuthError("認可情報（protected resource metadata）を取得できません")
        servers = prm.get("authorization_servers")
        as_text = servers[0] if isinstance(servers, list) and servers and isinstance(servers[0], str) else None
        if as_text is None:
            raise McpOAuthError("認可サーバーが指定されていません")
        try:
            as_url = urllib.parse.urlsplit(as_text)
            if not as_url.hostname:
                raise ValueError
        except ValueError:
            raise McpOAuthError("認可サーバーのURLが不正です") from None
        self._require_secure(as_text)
        issuer_expected = _strip(as_text)
        as_origin = f"{as_url.scheme}://{as_url.netloc}"
        as_path = as_url.path.rstrip("/")
        as_candidates = [f"{as_origin}/.well-known/oauth-authorization-server{as_path}",
                         f"{as_origin}/.well-known/openid-configuration{as_path}"] + \
            ([f"{as_origin}{as_path}/.well-known/openid-configuration"] if as_path else [])
        asm = self._first_json(as_candidates)
        if asm is None:
            raise McpOAuthError("認可サーバーの情報を取得できません")
        issuer = _strip(asm["issuer"]) if isinstance(asm.get("issuer"), str) else None
        if issuer != issuer_expected:
            raise McpOAuthError("認可サーバーの issuer が一致しません")
        methods = [m for m in (asm.get("code_challenge_methods_supported") or []) if isinstance(m, str)]
        if "S256" not in methods:
            raise McpOAuthError("認可サーバーが PKCE (S256) に対応していません")

        def endpoint(name, missing):
            v = asm.get(name)
            if not isinstance(v, str) or not urllib.parse.urlsplit(v).hostname:
                raise McpOAuthError(missing)
            self._require_secure(v)
            return v

        scopes = [s for s in (prm.get("scopes_supported") or []) if isinstance(s, str) and s.strip()]
        meta = _Meta(issuer, endpoint("authorization_endpoint", "認可エンドポイントがありません"),
                     endpoint("token_endpoint", "トークンエンドポイントがありません"),
                     endpoint("registration_endpoint", "認可サーバーが動的クライアント登録に対応していません"),
                     asm.get("authorization_response_iss_parameter_supported") in (True, "true"),
                     self._resource_for(mcp, prm.get("resource") if isinstance(prm.get("resource"), str) else None),
                     " ".join(scopes) or DEFAULT_SCOPE)
        self._meta[server_url] = meta
        return meta

    @staticmethod
    def _resource_for(mcp, advertised):
        self_url = _strip(urllib.parse.urlunsplit((mcp.scheme, mcp.netloc, mcp.path, "", "")))
        if advertised is None:
            return self_url
        try:
            r = urllib.parse.urlsplit(advertised)
            same = r.scheme == mcp.scheme and r.hostname == mcp.hostname and (r.port or None) == (mcp.port or None)
        except ValueError:
            return self_url
        r_path = r.path.rstrip("/")
        covers = mcp.path == r_path or mcp.path.startswith(r_path + "/")
        return _strip(advertised) if same and covers and not r.query else self_url

    def _ensure_client(self, sid, meta, origin):
        c = self.tokens.load_client(sid, origin)
        if c is not None and c.get("issuer") == meta.issuer and c.get("redirectUri") == REDIRECT_URI:
            return c
        body = json.dumps({"client_name": CLIENT_NAME, "redirect_uris": [REDIRECT_URI],
                           "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                           "token_endpoint_auth_method": "none"}).encode()
        try:
            code, text = self._fetch("POST", meta.registration_endpoint, body, {"Content-Type": "application/json"})
        except net.NetworkError:
            raise McpOAuthError("クライアント登録に失敗しました（通信エラー）") from None
        if not (200 <= code <= 299):
            raise McpOAuthError(f"クライアント登録に失敗しました (HTTP {code})")
        obj = self._parse(text)
        client_id = obj.get("client_id") if obj else None
        if not isinstance(client_id, str) or not client_id:
            raise McpOAuthError("クライアント登録の応答が不正です")
        self.tokens.save_client(sid, origin, client_id, REDIRECT_URI, meta.issuer)
        return {"clientId": client_id, "redirectUri": REDIRECT_URI, "issuer": meta.issuer}

    def _first_json(self, candidates):
        for url in candidates:
            try:
                code, body = self._fetch("GET", url, None, {})
            except net.NetworkError:
                raise McpOAuthError("認可情報を取得できません（通信エラー）") from None
            if 300 <= code <= 399:
                raise McpOAuthError("認可情報の取得でリダイレクトされました（拒否しました）")
            if 200 <= code <= 299:
                o = self._parse(body)
                if o is not None:
                    return o
        return None

    @staticmethod
    def _fetch(method, url, body, headers):
        h = {"Accept": "application/json"}
        h.update(headers)
        resp = net.open(method, url, h, body, timeout=CALL_TIMEOUT)
        with resp:
            try:
                text = resp.text(MAX_BODY_BYTES)
            except net.LimitExceeded:
                text = ""
            return resp.status, text

    @staticmethod
    def _parse(s):
        try:
            o = json.loads(s)
        except Exception:
            return None
        return o if isinstance(o, dict) else None
