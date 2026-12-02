import asyncio
import os
import socket
import time

from aio_helper import aio

from cabin.orchestra import sdnotify


def bound(tmp_path):
    path = os.path.join(os.path.expanduser("~/.cache/nova-cabin"), f"sd-{os.getpid()}-{time.monotonic_ns()}.sock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    srv.bind(path)
    srv.settimeout(2)
    return srv, path


def test_notify_sends_to_socket_and_false_without_env(monkeypatch, tmp_path):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert sdnotify.notify("READY=1") is False
    srv, path = bound(tmp_path)
    try:
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        assert sdnotify.notify("READY=1") is True
        assert srv.recv(64) == b"READY=1"
    finally:
        srv.close()
        os.unlink(path)


def test_no_watchdog_without_env(monkeypatch):
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert sdnotify.start_watchdog(asyncio.new_event_loop()) is False


def test_watchdog_pings_from_loop_and_stops_when_loop_blocked(monkeypatch, tmp_path):
    srv, path = bound(tmp_path)
    srv.setblocking(False)
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    monkeypatch.setenv("WATCHDOG_USEC", "100000")                   # pings every 50 ms

    def drain():
        n = 0
        while True:
            try:
                assert srv.recv(64) == b"WATCHDOG=1"
                n += 1
            except BlockingIOError:
                return n

    @aio
    async def go():
        assert sdnotify.start_watchdog(asyncio.get_running_loop()) is True
        await asyncio.sleep(0.3)
        running = drain()
        time.sleep(0.4)  # noqa: ASYNC251                                           # the loop is blocked: no pings
        blocked = drain()
        return running, blocked

    try:
        running, blocked = go()
    finally:
        srv.close()
        os.unlink(path)
    assert running >= 3
    assert blocked <= 1
