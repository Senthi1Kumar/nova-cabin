"""One-shot loopback listener that receives Google's redirect.

Binds 127.0.0.1 only. A request whose ``state`` does not match is answered with 400 and ignored. The reply pages
are fixed strings; nothing from the request is echoed. The server is always closed on return, error, timeout and
cancellation.
"""
from __future__ import annotations

import asyncio
import hmac
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

HOST, PORT, PATH = "127.0.0.1", 8765, "/oauth/callback"
DEFAULT_REDIRECT = f"http://{HOST}:{PORT}{PATH}"
TIMEOUT_S = 180.0
_LINE_MAX = 4096
_HEADERS_MAX = 16384
_READ_S = 5.0

_PAGE = ("<!doctype html><meta charset=utf-8><title>Nova</title>"
         "<body style='font-family:sans-serif;text-align:center;margin-top:20vh'>"
         "<p>You can close this tab and return to the car screen.</p>")
_REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed"}


class LoopbackError(RuntimeError):
    """``code`` is ``denied``, ``timeout`` or ``port_busy``."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Google sign-in could not finish ({code})")
        self.code = code


def redirect_uri(port: int = PORT, path: str = PATH) -> str:
    return f"http://{HOST}:{port}{path}"


def parse_redirect(uri: str) -> tuple[int, str]:
    """The (port, path) a redirect URI asks for; ``ValueError`` unless it is plain http on the loopback host."""
    u = urlsplit(uri)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost") or u.query or u.fragment:
        raise ValueError("The Google redirect URI must be http://127.0.0.1:<port>/<path>")
    return (u.port if u.port is not None else 80), (u.path or "/")


def _response(status: int) -> bytes:
    body = _PAGE.encode() if status == 200 else b""
    head = (f"HTTP/1.1 {status} {_REASONS[status]}\r\nContent-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
            "Connection: close\r\n\r\n")
    return head.encode() + body


async def wait_for_code(state: str, *, port: int = PORT, path: str = PATH, timeout_s: float = TIMEOUT_S,
                        on_ready: Callable[[int], None] | None = None) -> str:
    """The authorization code for ``state``. ``on_ready(bound_port)`` runs once the socket is listening."""
    loop = asyncio.get_running_loop()
    result: asyncio.Future[str | LoopbackError] = loop.create_future()
    want = state.encode()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status = 400
        try:
            async def read_request() -> int:
                line = await reader.readline()
                if len(line) > _LINE_MAX or not line.endswith(b"\n"):
                    raise ValueError
                total = 0
                while True:
                    h = await reader.readline()
                    total += len(h)
                    if total > _HEADERS_MAX:
                        raise ValueError
                    if h in (b"\r\n", b"\n", b""):
                        break
                parts = line.decode("latin-1").split()
                if len(parts) < 2:
                    return 400
                if parts[0] != "GET":
                    return 405
                u = urlsplit(parts[1])
                if u.path != path:
                    return 404
                q = parse_qs(u.query, keep_blank_values=True)
                got = (q.get("state") or [""])[0].encode()
                if not hmac.compare_digest(got, want):
                    return 400
                if "error" in q:
                    if not result.done():
                        result.set_result(LoopbackError("denied"))
                    return 200
                code = (q.get("code") or [""])[0]
                if not code:
                    return 400
                if not result.done():
                    result.set_result(code)
                return 200

            status = await asyncio.wait_for(read_request(), _READ_S)
            writer.write(_response(status))
            await writer.drain()
        except (TimeoutError, ValueError, ConnectionError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    try:
        server = await asyncio.start_server(handle, HOST, port, limit=_LINE_MAX * 2)
    except OSError:
        raise LoopbackError("port_busy") from None
    try:
        if on_ready is not None:
            on_ready(server.sockets[0].getsockname()[1])
        try:
            out = await asyncio.wait_for(result, timeout_s)
        except TimeoutError:
            raise LoopbackError("timeout") from None
        if isinstance(out, LoopbackError):
            raise out
        return out
    finally:
        server.close()
        await server.wait_closed()
