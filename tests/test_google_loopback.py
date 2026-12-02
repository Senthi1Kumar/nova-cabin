import asyncio
import socket

import pytest
from aio_helper import aio

from cabin.google import loopback


async def fetch(port: int, request: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(request)
    await w.drain()
    data = await asyncio.wait_for(r.read(), 5)
    w.close()
    return data


def get(path: str) -> bytes:
    return f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode()


async def start(state="STATE", **kw):
    ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(loopback.wait_for_code(state, port=0, on_ready=ready.set_result, **kw))
    return task, await asyncio.wait_for(ready, 5)


@aio
async def test_returns_code_for_matching_state():
    task, port = await start()
    resp = await fetch(port, get(f"{loopback.PATH}?state=STATE&code=THE-CODE"))
    assert resp.startswith(b"HTTP/1.1 200") and b"close this tab" in resp
    assert await task == "THE-CODE"


@aio
async def test_wrong_state_gets_400_and_listener_keeps_waiting():
    task, port = await start()
    for q in ("state=WRONG&code=EVIL", "code=EVIL", "state=&code=EVIL"):
        assert (await fetch(port, get(f"{loopback.PATH}?{q}"))).startswith(b"HTTP/1.1 400")
    assert not task.done()
    await fetch(port, get(f"{loopback.PATH}?state=STATE&code=GOOD"))
    assert await task == "GOOD"


@aio
async def test_denied_raises_denied():
    task, port = await start()
    await fetch(port, get(f"{loopback.PATH}?state=STATE&error=access_denied"))
    with pytest.raises(loopback.LoopbackError) as ei:
        await task
    assert ei.value.code == "denied"


@aio
async def test_denied_with_wrong_state_is_ignored():
    task, port = await start()
    assert (await fetch(port, get(f"{loopback.PATH}?state=X&error=access_denied"))).startswith(b"HTTP/1.1 400")
    assert not task.done()
    task.cancel()


@aio
async def test_timeout_raises_and_releases_the_port():
    task, port = await start(timeout_s=0.3)
    with pytest.raises(loopback.LoopbackError) as ei:
        await task
    assert ei.value.code == "timeout"
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


@aio
async def test_other_paths_get_404_and_post_gets_405():
    task, port = await start()
    assert (await fetch(port, get("/other?state=STATE&code=X"))).startswith(b"HTTP/1.1 404")
    post = f"POST {loopback.PATH}?state=STATE&code=X HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    assert (await fetch(port, post)).startswith(b"HTTP/1.1 405")
    assert not task.done()
    task.cancel()


@aio
async def test_bound_address_is_127_0_0_1(monkeypatch):
    seen = {}
    real = asyncio.start_server

    async def spy(cb, host, port, **kw):
        seen["host"] = host
        return await real(cb, host, port, **kw)
    monkeypatch.setattr(asyncio, "start_server", spy)
    task, _ = await start()
    assert seen["host"] == "127.0.0.1"
    task.cancel()


@aio
async def test_response_never_echoes_the_query():
    task, port = await start()
    resp = await fetch(port, get(f"{loopback.PATH}?state=STATE&code=ABC&x=%3Cscript%3Ealert(1)%3C/script%3E"))
    assert b"ABC" not in resp and b"script" not in resp and b"STATE" not in resp
    await task


@aio
async def test_port_in_use_raises_port_busy():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with pytest.raises(loopback.LoopbackError) as ei:
            await loopback.wait_for_code("S", port=s.getsockname()[1], timeout_s=1)
    assert ei.value.code == "port_busy"


@aio
async def test_cancellation_closes_the_server():
    task, port = await start()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


@aio
async def test_oversized_request_is_dropped_and_listener_survives():
    task, port = await start()
    await fetch(port, b"GET /" + b"a" * 9000 + b" HTTP/1.1\r\n\r\n")
    assert not task.done()
    await fetch(port, get(f"{loopback.PATH}?state=STATE&code=OK"))
    assert await task == "OK"


def test_redirect_uri():
    assert loopback.redirect_uri(1234) == "http://127.0.0.1:1234/oauth/callback"


@aio
async def test_serves_a_custom_path():
    ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(loopback.wait_for_code("S", port=0, path="/oauth/callback", on_ready=ready.set_result))
    port = await asyncio.wait_for(ready, 5)
    assert (await fetch(port, get("/oauth/google/callback?state=S&code=X"))).startswith(b"HTTP/1.1 404")
    await fetch(port, get("/oauth/callback?state=S&code=X"))
    assert await task == "X"


def test_parse_redirect():
    assert loopback.parse_redirect("http://127.0.0.1:8765/oauth/callback") == (8765, "/oauth/callback")
    assert loopback.DEFAULT_REDIRECT == "http://127.0.0.1:8765/oauth/callback"
    for bad in ("https://127.0.0.1:1/cb", "http://example.com:1/cb", "http://127.0.0.1:1/cb?x=1"):
        with pytest.raises(ValueError):
            loopback.parse_redirect(bad)
