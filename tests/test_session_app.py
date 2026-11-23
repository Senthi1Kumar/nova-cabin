"""Session server front door: auth refusals, admission over HTTP and WebSocket, a real WebRTC handshake, settings checks."""
import asyncio
import importlib.util
import json
import logging
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("aiortc")
import httpx                                                          # noqa: E402
from starlette.testclient import TestClient                          # noqa: E402
from starlette.websockets import WebSocketDisconnect                 # noqa: E402

from cabin.config import Settings                                    # noqa: E402
from cabin.server import auth                                        # noqa: E402
from cabin.server.app import DEFAULT_HOST, build_server, config_problem, create_app, is_loopback   # noqa: E402
from cabin.server.session import SessionManager                      # noqa: E402
from test_pipeline_room import settle, sim_engine                     # noqa: E402
from test_pipeline_room import settings as make_settings             # noqa: E402
from test_session_server import SECRET, aio, claims, no_front, track   # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def rig(**env):
    eng = sim_engine()
    manager = track(SessionManager(make_settings(**env), eng, transcribe=None, frontend_factory=no_front))
    return eng, manager, create_app(manager, SECRET)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def good():
    return auth.mint_token(SECRET, subject="phone", ttl_s=60)


# ── static page ──────────────────────────────────────────────────────────────────────

def test_the_test_page_is_served_with_a_locked_down_policy():
    _e, _m, app = rig()
    client = TestClient(app)
    res = client.get("/")
    assert res.status_code == 200 and "Nova Cabin" in res.text
    csp = res.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert res.headers["cache-control"] == "no-store" and res.headers["referrer-policy"] == "no-referrer"
    assert client.get("/app.js").status_code == 200 and client.get("/style.css").status_code == 200
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/docs").status_code == 404 and client.get("/openapi.json").status_code == 404


def test_the_page_script_has_no_inline_handlers_and_keeps_the_token_out_of_requests():
    html = (ROOT / "cabin/server/static/index.html").read_text()
    js = (ROOT / "cabin/server/static/app.js").read_text()
    assert "onclick" not in html and "<script>" not in html
    assert "location.hash" in js and "?token=" not in js and "localStorage" not in js


# ── HTTP auth and admission ──────────────────────────────────────────────────────────

@aio
async def test_offers_without_a_valid_token_are_refused_before_any_session():
    eng, manager, app = rig()
    expired = auth.mint_token(SECRET, ttl_s=60, now=time.time() - 600)
    forged = auth.mint_token("another-secret-that-is-long-enough-too", ttl_s=60)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        for headers in ({}, bearer("garbage"), bearer(expired), bearer(forged)):
            res = await client.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=headers)
            assert res.status_code == 401 and res.json() == {"detail": "unauthorized"}
    assert manager.sessions == {}


@aio
async def test_a_second_client_gets_409_while_one_is_connected():
    eng, manager, app = rig()
    held = manager.admit(claims(), "webrtc")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        res = await client.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=bearer(good()))
    assert res.status_code == 409 and res.json() == {"error": "busy"}
    manager.release(held)


@aio
async def test_malformed_requests_are_rejected_and_an_offer_that_never_connects_frees_the_slot():
    eng = sim_engine()
    manager = track(SessionManager(make_settings(), eng, transcribe=None, frontend_factory=no_front, connect_timeout_s=0.5))
    app = create_app(manager, SECRET)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        res = await client.post("/api/offer", content=b"{nope", headers=bearer(good()))
        assert res.status_code == 400
        res = await client.post("/api/offer", content=b"x" * 70000, headers=bearer(good()))
        assert res.status_code == 413
        res = await client.patch("/api/offer", json={"pc_id": "nope", "candidates": []}, headers=bearer(good()))
        assert res.status_code == 404
        assert manager.sessions == {}
        res = await client.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=bearer(good()))
        if res.status_code == 200:                        # the peer accepted it but nobody ever connects
            await settle(lambda: manager.sessions == {}, tries=1000)
        else:
            assert manager.sessions == {}
    await manager.close_all()
    await app.state.close()


@aio
async def test_a_real_webrtc_handshake_reaches_bot_ready_and_a_second_offer_is_refused():
    from aiortc import RTCPeerConnection, RTCSessionDescription
    eng, manager, app = rig()
    pc = RTCPeerConnection()
    got: list[dict] = []
    pc.addTransceiver("audio", direction="sendrecv")
    channel = pc.createDataChannel("rtvi")

    @channel.on("message")
    def on_message(message):
        got.append(json.loads(message))

    @channel.on("open")
    def on_open():
        channel.send(json.dumps({"label": "rtvi-ai", "type": "client-ready", "id": "1",
                                 "data": {"version": "1.0.0", "about": {"library": "test"}}}))

    try:
        await pc.setLocalDescription(await pc.createOffer())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            res = await client.post("/api/offer", headers=bearer(good()),
                                    json={"sdp": pc.localDescription.sdp, "type": "offer"})
            assert res.status_code == 200, res.text
            answer = res.json()
            assert answer["pc_id"] and answer["type"] == "answer"
            assert len(manager.sessions) == 1
            again = await client.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=bearer(good()))
            assert again.status_code == 409
            other = await client.post("/api/offer", json={"sdp": "v=0", "type": "offer", "pc_id": answer["pc_id"]},
                                      headers=bearer(auth.mint_token(SECRET, subject="tablet", ttl_s=60)))
            assert other.status_code == 404                    # a connection belongs to the client that opened it
            await pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type=answer["type"]))
            await settle(lambda: any(m.get("type") == "bot-ready" for m in got), tries=1000)
    finally:
        await pc.close()
        await manager.close_all()
        await app.state.close()
    assert manager.sessions == {}


# ── WebSocket ────────────────────────────────────────────────────────────────────────

def test_websocket_refuses_missing_and_bad_tokens():
    eng, manager, app = rig()
    client = TestClient(app)
    expired = auth.mint_token(SECRET, ttl_s=60, now=time.time() - 600)
    for url, headers in (("/ws", {}), ("/ws?token=garbage", {}), (f"/ws?token={expired}", {})):
        with pytest.raises(WebSocketDisconnect) as e:
            with client.websocket_connect(url, headers=headers):
                pass
        assert e.value.code == 4401
    assert manager.sessions == {}


def test_websocket_accepts_a_token_in_the_header_or_the_query_and_cleans_up():
    eng, manager, app = rig()
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers=bearer(good())):
            deadline = time.monotonic() + 5
            while not manager.sessions and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(manager.sessions) == 1
            with pytest.raises(WebSocketDisconnect) as e:       # one at a time
                with client.websocket_connect("/ws", headers=bearer(good())):
                    pass
            assert e.value.code == 4409
        deadline = time.monotonic() + 10
        while manager.sessions and time.monotonic() < deadline:
            time.sleep(0.02)
        assert manager.sessions == {}
        with client.websocket_connect(f"/ws?token={good()}"):
            pass
        deadline = time.monotonic() + 10
        while manager.sessions and time.monotonic() < deadline:
            time.sleep(0.02)
        assert manager.sessions == {}


def test_no_token_or_url_reaches_the_logs(caplog):
    eng, manager, app = rig()
    token = good()
    with caplog.at_level(logging.DEBUG):
        with TestClient(app) as client:
            client.post("/api/offer", json={}, headers=bearer("x" + token))
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(f"/ws?token=x{token}"):
                    pass
    assert token not in caplog.text and SECRET not in caplog.text


# ── settings ─────────────────────────────────────────────────────────────────────────

def cfg(**env):
    return Settings({**Settings.load(ROOT / "tests" / "empty.env").raw, **env})


def test_loopback_detection():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("192.0.2.10")
    assert DEFAULT_HOST == "127.0.0.1"


def test_the_server_refuses_unsafe_settings(tmp_path):
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("x")
    key.write_text("x")
    assert "SESSION_TOKEN_SECRET" in config_problem(cfg())
    assert "32" in config_problem(cfg(SESSION_TOKEN_SECRET="short"))
    assert "TLS" in config_problem(cfg(SESSION_TOKEN_SECRET=SECRET, SESSION_HOST="0.0.0.0"))
    assert "TLS" in config_problem(cfg(SESSION_TOKEN_SECRET=SECRET, SESSION_HOST="192.0.2.10", SESSION_TLS_CERT=str(cert)))
    assert "file" in config_problem(cfg(SESSION_TOKEN_SECRET=SECRET, SESSION_TLS_CERT="/no/such", SESSION_TLS_KEY=str(key)))
    assert config_problem(cfg(SESSION_TOKEN_SECRET=SECRET)) == ""
    assert config_problem(cfg(SESSION_TOKEN_SECRET=SECRET, SESSION_HOST="0.0.0.0",
                              SESSION_TLS_CERT=str(cert), SESSION_TLS_KEY=str(key))) == ""


def test_the_server_is_off_by_default_and_when_unsafe(caplog):
    eng = sim_engine()
    assert build_server(cfg(), eng) is None
    assert build_server(cfg(SESSION_SERVER_ENABLED="true"), eng) is None            # no secret
    assert build_server(cfg(SESSION_SERVER_ENABLED="true", SESSION_TOKEN_SECRET=SECRET, SESSION_HOST="0.0.0.0"), eng) is None
    assert build_server(cfg(SESSION_SERVER_ENABLED="true", SESSION_TOKEN_SECRET=SECRET), eng, transcribe=lambda p: "") is not None
    assert SECRET not in caplog.text


@aio
async def test_the_engine_starts_and_closes_the_server_when_enabled():
    eng = sim_engine(SESSION_SERVER_ENABLED="true", SESSION_TOKEN_SECRET=SECRET, SESSION_PORT="0")
    assert eng.sessions is None
    eng.closers = []
    await eng._start_sessions()
    assert eng.sessions is not None and len(eng.closers) == 1
    assert eng._remote_outputs() is eng.sessions
    await eng.closers[0]()


@aio
async def test_the_engine_starts_nothing_when_disabled():
    eng = sim_engine()
    eng.closers = []
    await eng._start_sessions()
    assert eng.sessions is None and eng.closers == [] and eng._remote_outputs() is None


# ── token script ─────────────────────────────────────────────────────────────────────

def load_script():
    spec = importlib.util.spec_from_file_location("session_token", ROOT / "scripts" / "session_token.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_token_script_prints_a_verifiable_token_and_a_link_and_never_the_secret():
    lines: list[str] = []
    rc = load_script().main(["--host", "192.0.2.10", "--ttl-minutes", "2"],
                            cfg(SESSION_TOKEN_SECRET=SECRET, SESSION_TLS_CERT="/x"), lines.append)
    text = "\n".join(lines)
    token = next(line.split()[-1] for line in lines if line.startswith("token:"))
    assert rc == 0 and SECRET not in text
    assert auth.verify_token(SECRET, token).sub == "phone"
    assert f"https://192.0.2.10:7860/#token={token}" in text


def test_token_script_without_a_secret_fails_without_printing(capsys):
    lines: list[str] = []
    assert load_script().main([], cfg(), lines.append) == 2
    assert lines == [] and "SESSION_TOKEN_SECRET" in capsys.readouterr().err


def test_token_script_with_a_wildcard_host_asks_for_an_address():
    lines: list[str] = []
    load_script().main([], cfg(SESSION_TOKEN_SECRET=SECRET, SESSION_HOST="0.0.0.0"), lines.append)
    assert any("--host" in line for line in lines) and not any("#token=" in line for line in lines)
