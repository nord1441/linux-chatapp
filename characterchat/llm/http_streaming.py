"""HTTP plumbing shared by the provider clients: one streamed POST read as SSE `data:` payloads."""

from .. import net
from ..util import Cancelled
from .types import LlmException, OTHER, error_from_response, network_error

DEFAULT_MAX_LINE_BYTES = 8 * 1024 * 1024


def sse_data(lines):
    """Payload of each `data:` line (one optional leading space stripped); comments and other fields skipped."""
    for line in lines:
        if not line.startswith("data:"):
            continue
        payload = line[5:]
        yield payload[1:] if payload.startswith(" ") else payload


def stream_call(method, url, headers, body, read_body, cancel=None, timeout=net.LLM_READ_TIMEOUT):
    """Runs the request and hands the response to read_body(resp) (a generator of events), yielding its events."""
    try:
        resp = net.open(method, url, headers, body, timeout=timeout, cancel=cancel)
    except net.NetworkError as e:
        raise network_error(e) from None
    with resp:
        if not resp.ok:
            raise error_from_response(resp)
        try:
            yield from read_body(resp)
        except net.LimitExceeded:
            raise LlmException(OTHER, "応答が大きすぎます") from None
        except net.NetworkError as e:
            if cancel is not None and cancel.cancelled:
                raise Cancelled() from None
            raise network_error(e) from None
        except (OSError, ValueError) as e:
            if cancel is not None and cancel.cancelled:
                raise Cancelled() from None
            raise network_error(type(e).__name__) from None


def fetch_text(url, headers, timeout=net.READ_TIMEOUT):
    """GET returning the body of a 2xx; failures as [LlmException] (never with request headers)."""
    try:
        resp = net.open("GET", url, headers, None, timeout=timeout)
    except net.NetworkError as e:
        raise network_error(e) from None
    with resp:
        if not resp.ok:
            raise error_from_response(resp)
        try:
            return resp.text(16 * 1024 * 1024)
        except net.LimitExceeded:
            raise LlmException(OTHER, "応答が大きすぎます") from None
        except net.NetworkError as e:
            raise network_error(e) from None
