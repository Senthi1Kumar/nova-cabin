"""systemd readiness and watchdog notifications over ``$NOTIFY_SOCKET`` (standard library only)."""
from __future__ import annotations

import asyncio
import logging
import os
import socket

log = logging.getLogger("sdnotify")


def notify(msg: str) -> bool:
    """Send one datagram to ``$NOTIFY_SOCKET``; False when it is unset or the send fails."""
    path = os.environ.get("NOTIFY_SOCKET", "")
    if not path:
        return False
    addr = "\0" + path[1:] if path.startswith("@") else path
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.connect(addr)
            sock.sendall(msg.encode())
    except OSError:
        log.warning("could not notify systemd")
        return False
    return True


def watchdog_interval_s() -> float | None:
    """Half the watchdog period systemd asked for, or None when no watchdog is armed."""
    try:
        usec = int(os.environ.get("WATCHDOG_USEC", "0"))
    except ValueError:
        return None
    return usec / 2e6 if usec > 0 else None


def start_watchdog(loop: asyncio.AbstractEventLoop) -> bool:
    """Ping ``WATCHDOG=1`` every half interval from ``loop`` itself, so a blocked loop stops the pings and systemd
    restarts the app. Call it from the loop's thread; False (nothing scheduled) without ``WATCHDOG_USEC``
    and ``NOTIFY_SOCKET``."""
    interval = watchdog_interval_s()
    if interval is None or not os.environ.get("NOTIFY_SOCKET"):
        return False

    def ping() -> None:
        loop.call_later(interval, ping)
        notify("WATCHDOG=1")

    loop.call_soon(ping)
    return True
