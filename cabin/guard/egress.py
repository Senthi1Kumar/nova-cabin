"""Outbound host allowlist for httpx clients.

``EGRESS=log`` (default) warns once per host that is not listed. ``EGRESS=enforce`` raises ``EgressBlocked`` before
the request leaves. Only the host is ever logged, never the path or query. Clients built with ``requests`` (the
Stripe and Twilio SDKs) are not covered, and neither are
httpx clients created before ``install_egress`` ran (other than one passed to it).
"""
from __future__ import annotations

import logging
import threading

import httpx

log = logging.getLogger("egress")

EGRESS_ALLOW: tuple[str, ...] = (
    "googleapis.com", "accounts.google.com", "oauth2.googleapis.com", "openrouter.ai", "api.typesafe.ai",
    "api.tavily.com", "api.exa.ai", "verify.twilio.com", "api.stripe.com", "api.mapbox.com",
    "connectivitycheck.gstatic.com",
    # hosts the code reaches today
    "api.twilio.com", "api.openai.com", "api.groq.com", "api.deepgram.com", "api.elevenlabs.io", "api.anthropic.com",
    "api.x.ai", "api.keenable.ai", "api.search.brave.com", "google.serper.dev", "api.open-meteo.com",
    "api.openweathermap.org", "api.openchargemap.io", "nominatim.openstreetmap.org", "router.project-osrm.org",
    "wikipedia.org", "ipinfo.io", "ipapi.co", "connect.squareup.com", "connect.squareupsandbox.com",
)
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
CONNECTIVITY_URL = "http://connectivitycheck.gstatic.com/generate_204"
_MODES = ("log", "enforce")


class EgressBlocked(Exception):
    """A request went to a host that is not on the allowlist (``EGRESS=enforce``)."""


_state = {"mode": "log", "installed": False, "extra": ()}
_warned: set[str] = set()
_orig: dict[str, object] = {}
_lock = threading.Lock()


def mode() -> str:
    return _state["mode"]


def host_allowed(host: str) -> bool:
    host = (host or "").lower().strip(".")
    if host in _LOOPBACK:
        return True
    return any(host == s or host.endswith("." + s) for s in (*EGRESS_ALLOW, *_state["extra"]))


def _check(request: httpx.Request) -> None:
    host = request.url.host
    if host_allowed(host):
        return
    if _state["mode"] == "enforce":
        raise EgressBlocked(f"egress to {host} is not allowed")
    if host not in _warned:
        _warned.add(host)
        log.warning("egress to unlisted host %s", host)


def _hook_sync(request: httpx.Request) -> None:
    _check(request)


async def _hook_async(request: httpx.Request) -> None:
    _check(request)


def _attach(client) -> None:
    hook = _hook_async if isinstance(client, httpx.AsyncClient) else _hook_sync
    hooks = client.event_hooks
    if hook in hooks.get("request", []):
        return
    hooks["request"] = [*hooks.get("request", []), hook]
    client.event_hooks = hooks


def _patch(cls) -> None:
    original = cls.__init__
    _orig[cls.__name__] = original

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        _attach(self)

    init.__wrapped__ = original
    cls.__init__ = init


def install_egress(http=None, mode: str = "log", extra: tuple[str, ...] = ()) -> None:
    """Hook every httpx client created from now on, and ``http`` when given. Safe to call again."""
    _state["mode"] = mode if mode in _MODES else "log"
    _state["extra"] = tuple(h.strip().lower() for h in extra if h.strip())
    with _lock:
        if not _state["installed"]:
            _patch(httpx.Client)
            _patch(httpx.AsyncClient)
            _state["installed"] = True
    if http is not None:
        _attach(http)


def uninstall_egress() -> None:
    """Undo ``install_egress`` for new clients and forget warned hosts (used by tests)."""
    with _lock:
        for cls in (httpx.Client, httpx.AsyncClient):
            original = _orig.pop(cls.__name__, None)
            if original is not None:
                cls.__init__ = original
        _state.update(mode="log", installed=False, extra=())
    _warned.clear()


async def online(http: httpx.AsyncClient) -> bool:
    """True only when the connectivity probe answers 204. A redirect (captive portal), any other status or an
    error counts as offline."""
    try:
        r = await http.get(CONNECTIVITY_URL, follow_redirects=False, timeout=3.0)
    except httpx.HTTPError:
        return False
    return r.status_code == 204
