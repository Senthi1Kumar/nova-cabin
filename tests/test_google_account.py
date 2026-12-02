import asyncio
import logging
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from aio_helper import aio

from cabin import vault
from cabin.config import Settings
from cabin.google import oauth
from cabin.google.account import (
    GoogleAccount,
    GoogleError,
    GoogleNotConnected,
    default_open_url,
)
from cabin.google.tokens import StoredAccount, TokenStore

SECRET = "client-secret-VALUE"
RT, AT = "REFRESH-TOKEN-VALUE", "ACCESS-TOKEN-VALUE"
SCOPES = "openid https://www.googleapis.com/auth/userinfo.email"


class Google:
    """A fake Google: records requests, answers token, revoke and userinfo."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.token_status = 200
        self.revoke_status = 200
        self.granted = SCOPES
        self.refreshes = 0
        self.rotate_to = ""

    def __call__(self, req: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        self.calls.append((req.url.path, form))
        if req.url.path == "/token":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            if form["grant_type"] == "refresh_token":
                self.refreshes += 1
                body = {"access_token": f"{AT}-{self.refreshes}", "expires_in": 3600}
                if self.rotate_to:
                    body["refresh_token"] = self.rotate_to
                    body["scope"] = "openid"
                return httpx.Response(200, json=body)
            return httpx.Response(200, json={"access_token": AT, "refresh_token": RT, "expires_in": 3600,
                                             "scope": self.granted})
        if req.url.path == "/revoke":
            return httpx.Response(self.revoke_status)
        if req.url.path == "/v1/userinfo":
            return httpx.Response(200, json={"email": "driver@elevatics.ai", "hd": "elevatics.ai"})
        return httpx.Response(404)


class Rig:
    pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "vault.key"))
    r = Rig()
    r.g = Google()
    r.g.granted = " ".join(oauth.scopes_for(None))
    r.http = httpx.AsyncClient(transport=httpx.MockTransport(r.g))
    r.cfg = Settings({"GOOGLE_OAUTH_CLIENT_ID": "cid", "GOOGLE_OAUTH_CLIENT_SECRET": SECRET,
                      "GOOGLE_SCOPES": SCOPES, "GOOGLE_OAUTH_REDIRECT_URI": "http://127.0.0.1:0/oauth/callback"})
    r.opened, r.browser = [], {}
    r.store = TokenStore(tmp_path / "google")

    async def browser(url, error=None):
        q = parse_qs(urlsplit(url).query)
        u = urlsplit(q["redirect_uri"][0])
        tail = f"error={error}" if error else "code=AUTH-CODE"
        rd, wr = await asyncio.open_connection(u.hostname, u.port)
        wr.write(f"GET {u.path}?state={q['state'][0]}&{tail} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await wr.drain()
        await rd.read()
        wr.close()

    tasks = []

    def open_url(url):
        r.opened.append(url)
        tasks.append(asyncio.get_running_loop().create_task(browser(url, **r.browser)))

    r.acct = GoogleAccount(r.cfg, r.http, r.store, open_url=open_url)
    return r


@aio
async def test_account_connect_screen(rig, caplog):
    caplog.set_level(logging.DEBUG)
    st = await rig.acct.connect("p1")
    assert st == {"connected": True, "email": "driver@elevatics.ai"}
    assert rig.acct.status("p1") == st and rig.acct.status("p2") == {"connected": False, "email": ""}
    q = parse_qs(urlsplit(rig.opened[0]).query)
    assert set(q["scope"][0].split()) == set(oauth.BASE_SCOPES)
    assert q["include_granted_scopes"] == ["false"] and q["code_challenge_method"] == ["S256"]
    exch = next(f for p, f in rig.g.calls if p == "/token")
    assert exch["code"] == "AUTH-CODE" and exch["client_secret"] == SECRET and exch["code_verifier"]
    assert rig.store.load("p1").refresh_token == RT
    for s in (SECRET, RT, AT, "AUTH-CODE", exch["code_verifier"]):
        assert s not in caplog.text


@aio
async def test_connect_requires_client_config(rig):
    rig.cfg.set("GOOGLE_OAUTH_CLIENT_SECRET", None)
    with pytest.raises(GoogleError, match="isn't set up"):
        await rig.acct.connect("p1")
    assert not rig.opened


@aio
async def test_connect_phone_is_not_implemented(rig):
    with pytest.raises(NotImplementedError):
        await rig.acct.connect("p1", via="phone")


@aio
async def test_connect_denied(rig):
    rig.browser = {"error": "access_denied"}
    with pytest.raises(GoogleError, match="cancelled"):
        await rig.acct.connect("p1")
    assert rig.acct.status("p1")["connected"] is False
    assert not any(p == "/token" for p, _ in rig.g.calls)


@aio
async def test_code_exchange_failure_is_one_plain_sentence(rig, caplog):
    caplog.set_level(logging.DEBUG)
    rig.g.token_status = 400
    with pytest.raises(GoogleError) as ei:
        await rig.acct.connect("p1")
    text = str(ei.value) + repr(ei.value)
    for s in (SECRET, "AUTH-CODE"):
        assert s not in text and s not in caplog.text
    assert rig.acct.status("p1")["connected"] is False


@aio
async def test_all_apps_partial_grant_is_saved_without_a_revoke(rig):
    rig.g.granted = "openid"
    st = await rig.acct.connect("p1")
    assert st["connected"] is True
    assert not any(p == "/revoke" for p, _ in rig.g.calls)
    assert rig.acct.service_enabled("p1", "gmail") is False


@aio
async def test_refresh_rotation_keeps_disabled_and_merged_scopes(rig):
    await rig.acct.connect("p1")
    saved = rig.store.load("p1")
    rig.store.save("p1", StoredAccount(saved.refresh_token, saved.email, saved.scopes, saved.connected_at, ("tasks",)))
    rig.acct._access.clear()
    rig.g.rotate_to = "RT-ROTATED"
    await rig.acct.access_token("p1")
    got = rig.store.load("p1")
    assert got.refresh_token == "RT-ROTATED"
    assert got.disabled == ("tasks",) and got.scopes == saved.scopes
    assert "openid" != " ".join(got.scopes)


@aio
async def test_gate_seam_can_refuse(rig):
    seen = []

    async def gate(pid, action):
        seen.append((pid, action))
        return False
    rig.acct._gate = gate
    with pytest.raises(GoogleError):
        await rig.acct.connect("p1")
    with pytest.raises(GoogleError):
        await rig.acct.disconnect("p1")
    assert seen == [("p1", "connect"), ("p1", "disconnect")] and not rig.opened


@aio
async def test_access_token_cached_then_refreshed_near_expiry(rig):
    await rig.acct.connect("p1")
    assert await rig.acct.access_token("p1") == AT and rig.g.refreshes == 0
    rig.acct._access[("p1", "")] = (AT, time.time() + 30)         # under the 60 s margin
    assert await rig.acct.access_token("p1") == f"{AT}-1"
    assert await rig.acct.access_token("p1") == f"{AT}-1" and rig.g.refreshes == 1


@aio
async def test_refresh_is_serialised_per_profile(rig):
    await rig.acct.connect("p1")
    rig.acct._access.clear()
    toks = await asyncio.gather(*(rig.acct.access_token("p1") for _ in range(5)))
    assert rig.g.refreshes == 1 and len(set(toks)) == 1


@aio
async def test_access_token_not_connected_and_invalid_grant(rig):
    with pytest.raises(GoogleNotConnected):
        await rig.acct.access_token("p1")
    await rig.acct.connect("p1")
    rig.acct._access.clear()
    rig.g.token_status = 400
    with pytest.raises(GoogleNotConnected, match="expired"):
        await rig.acct.access_token("p1")
    assert rig.acct.status("p1")["connected"] is False


@aio
async def test_disconnect_revokes_and_deletes(rig):
    await rig.acct.connect("p1")
    purged = []
    rig.acct.on_disconnect.append(purged.append)
    await rig.acct.disconnect("p1")
    rev = next(f for p, f in rig.g.calls if p == "/revoke")
    assert rev["token"] == RT
    assert not rig.store.path("p1").exists() and purged == ["p1"]
    assert rig.acct.status("p1")["connected"] is False
    with pytest.raises(GoogleNotConnected):
        await rig.acct.access_token("p1")


@aio
async def test_disconnect_deletes_even_if_revoke_fails(rig, caplog):
    caplog.set_level(logging.DEBUG)
    await rig.acct.connect("p1")
    rig.g.revoke_status = 500
    await rig.acct.disconnect("p1")
    assert not rig.store.path("p1").exists()
    assert "revoke failed" in caplog.text and RT not in caplog.text


@aio
async def test_disconnect_when_not_connected_is_fine(rig):
    await rig.acct.disconnect("nobody")


@aio
async def test_profiles_do_not_share_tokens(rig):
    rig.store.save("a", StoredAccount("RT-A", "a@x", (), ""))
    rig.store.save("b", StoredAccount("RT-B", "b@x", (), ""))
    await rig.acct.disconnect("a")
    assert rig.acct.status("b") == {"connected": True, "email": "b@x"}


@aio
async def test_secrets_never_in_repr(rig):
    await rig.acct.connect("p1")
    text = repr(rig.acct) + str(rig.acct) + repr(rig.store.load("p1"))
    for s in (SECRET, RT, AT):
        assert s not in text


@aio
async def test_concurrent_connect_for_same_profile_is_refused(rig):
    first = asyncio.create_task(rig.acct.connect("p1"))
    await asyncio.sleep(0)
    with pytest.raises(GoogleError, match="already in progress"):
        await rig.acct.connect("p1")
    await first


@aio
async def test_bad_profile_id_rejected(rig):
    with pytest.raises(ValueError):
        await rig.acct.connect("../x")


def test_default_open_url_uses_webbrowser_without_qt_app(monkeypatch):
    called = []
    monkeypatch.setattr("webbrowser.open", lambda u: called.append(u) or True)
    monkeypatch.setattr("PySide6.QtGui.QGuiApplication.instance", staticmethod(lambda: None))
    assert default_open_url("https://example.invalid") is True
    assert called == ["https://example.invalid"]


def test_default_scopes_when_unconfigured():
    assert GoogleAccount(Settings({}), None).scopes == oauth.DEFAULT_SCOPES


@aio
async def test_redirect_uri_comes_from_config_and_custom_path_is_served(rig):
    rig.cfg.set("GOOGLE_OAUTH_REDIRECT_URI", "http://127.0.0.1:0/custom/cb")
    await rig.acct.connect("p1")
    q = parse_qs(urlsplit(rig.opened[0]).query)
    assert urlsplit(q["redirect_uri"][0]).path == "/custom/cb"
    exch = next(f for p, f in rig.g.calls if p == "/token")
    assert exch["redirect_uri"] == q["redirect_uri"][0]


def test_redirect_uri_defaults_to_the_registered_one_and_bad_ones_are_refused():
    acct = GoogleAccount(Settings({}), None)
    assert acct.redirect_uri == "http://127.0.0.1:8765/oauth/callback"


@aio
async def test_invalid_redirect_uri_is_refused(rig):
    rig.cfg.set("GOOGLE_OAUTH_REDIRECT_URI", "https://evil.example/cb")
    with pytest.raises(GoogleError, match="redirect address"):
        await rig.acct.connect("p1")
    assert not rig.opened


@aio
async def test_allowed_hd_filters_auth_url_and_rejects_foreign_domain(rig):
    rig.cfg.set("GOOGLE_ALLOWED_HD", "example.org")
    with pytest.raises(GoogleError, match="@example.org"):
        await rig.acct.connect("p1")
    q = parse_qs(urlsplit(rig.opened[0]).query)
    assert q["hd"] == ["example.org"]
    assert any(path == "/revoke" for path, _ in rig.g.calls)
    assert rig.store.load("p1") is None

    rig.opened.clear()
    rig.cfg.set("GOOGLE_ALLOWED_HD", "elevatics.ai")
    status = await rig.acct.connect("p1")
    assert status["connected"] is True
    assert parse_qs(urlsplit(rig.opened[0]).query)["hd"] == ["elevatics.ai"]
