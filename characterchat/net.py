"""Minimal HTTP over urllib that never follows redirects (API keys / tokens must not travel elsewhere).

[open] returns an [HttpResponse] for any status (3xx included); network failures raise [NetworkError].
A [CancelToken] closes the connection, which ends a blocked read.
"""

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from .util import Cancelled

CONNECT_TIMEOUT = 20
READ_TIMEOUT = 60
LLM_READ_TIMEOUT = 180


class NetworkError(Exception):
    """Transport failure. The message is only the exception class name (never URLs, headers or bodies)."""


class LimitExceeded(Exception):
    """A response line or body exceeded its byte limit."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))


class HttpResponse:
    def __init__(self, raw, status, headers):
        self._raw = raw
        self.status = status
        self.headers = headers

    @property
    def ok(self):
        return 200 <= self.status <= 299

    def header(self, name):
        v = self.headers.get(name) if self.headers is not None else None
        return v

    def content_type(self):
        return (self.header("Content-Type") or "").split(";")[0].strip().lower()

    def read(self, limit=None):
        """Body bytes; with a limit, more than limit bytes raises [LimitExceeded]."""
        try:
            if limit is None:
                return self._raw.read()
            data = self._raw.read(limit + 1)
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise NetworkError(type(e).__name__) from None
        if len(data) > limit:
            raise LimitExceeded()
        return data

    def text(self, limit=None):
        return self.read(limit).decode("utf-8", errors="replace")

    def lines(self, max_line=8 * 1024 * 1024, max_total=None):
        """Yields decoded lines without the terminator (\\n or \\r\\n)."""
        total = 0
        while True:
            try:
                raw = self._raw.readline(max_line + 2)
            except (OSError, http.client.HTTPException, ValueError) as e:
                raise NetworkError(type(e).__name__) from None
            if not raw:
                return
            total += len(raw)
            if max_total is not None and total > max_total:
                raise LimitExceeded()
            if not raw.endswith(b"\n") and len(raw) > max_line:
                raise LimitExceeded()
            line = raw.rstrip(b"\n").rstrip(b"\r")
            if len(line) > max_line:
                raise LimitExceeded()
            yield line.decode("utf-8", errors="replace")

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open(method, url, headers=None, body=None, timeout=READ_TIMEOUT, cancel=None):
    """Performs one request; body may be bytes, str or a JSON-able dict/list (sent as application/json)."""
    data = None
    hdrs = dict(headers or {})
    if isinstance(body, (dict, list)):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, str):
        data = body.encode("utf-8")
    elif body is not None:
        data = body
    hdrs.setdefault("User-Agent", "CharacterChat-Linux/0.1")
    try:
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    except ValueError:
        raise NetworkError("InvalidRequest") from None
    if cancel is not None and cancel.cancelled:
        raise Cancelled()
    try:
        raw = _opener.open(req, timeout=timeout)
        resp = HttpResponse(raw, raw.status, raw.headers)
    except urllib.error.HTTPError as e:  # non-2xx (incl. 3xx: redirects are refused)
        resp = HttpResponse(e, e.code, e.headers)
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        if cancel is not None and cancel.cancelled:
            raise Cancelled() from None
        reason = getattr(e, "reason", None)
        raise NetworkError(type(reason).__name__ if isinstance(reason, BaseException) else type(e).__name__) from None
    if cancel is not None:
        cancel.on_cancel(resp.close)
    return resp


def form(fields):
    """application/x-www-form-urlencoded body."""
    return urllib.parse.urlencode(fields).encode("ascii")


def is_timeout(e):
    return isinstance(e, (socket.timeout, TimeoutError))
