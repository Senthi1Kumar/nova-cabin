"""Per-service Google connect: one app's scopes, union of grants, local disable."""
import asyncio
import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from aio_helper import aio

from cabin import vault
from cabin.config import Settings
from cabin.driver.google_tab import GoogleRow
from cabin.google import oauth
from cabin.google.account import GoogleAccount, GoogleError
from cabin.google.tokens import StoredAccount, TokenStore

API = "https://www.googleapis.com/auth/"
RT = "REFRESH-UNION-KEEP"


def _norm(scope: str) -> str:
    return API + "userinfo.email" if scope == "email" else scope


class Google:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.granted = "openid email"
        self.refresh = RT
        self.omit_refresh = False
        self.email = "driver@elevatics.ai"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()} if req.content else {}
        self.calls.append((req.url.path, form))
        if req.url.path == "/token":
            body = {"access_token": "AT", "expires_in": 3600, "scope": self.granted}
            if not self.omit_refresh:
                body["refresh_token"] = self.refresh
            return httpx.Response(200, json=body)
        if req.url.path == "/revoke":
            return httpx.Response(200)
        if req.url.path == "/v1/userinfo":
            return httpx.Response(200, json={"email": self.email, "hd": "elevatics.ai"})
        return httpx.Response(404)


class Rig:
    pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "vault.key"))
    r = Rig()
    r.g = Google()
    r.http = httpx.AsyncClient(transport=httpx.MockTransport(r.g))
    r.cfg = Settings({"GOOGLE_OAUTH_CLIENT_ID": "cid", "GOOGLE_OAUTH_CLIENT_SECRET": "client-secret-VALUE",
                      "GOOGLE_OAUTH_REDIRECT_URI": "http://127.0.0.1:0/oauth/callback"})
    r.opened = []
    r.store = TokenStore(tmp_path / "google")

    def open_url(url):
        r.opened.append(url)
        asyncio.get_running_loop().create_task(_browser(url))

    r.acct = GoogleAccount(r.cfg, r.http, r.store, open_url=open_url)
    return r


async def _browser(url: str) -> None:
    q = parse_qs(urlsplit(url).query)
    u = urlsplit(q["redirect_uri"][0])
    rd, wr = await asyncio.open_connection(u.hostname, u.port)
    wr.write(f"GET {u.path}?state={q['state'][0]}&code=AUTH-CODE HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await wr.drain()
    await rd.read()
    wr.close()


def _query(url: str) -> dict:
    return parse_qs(urlsplit(url).query)


def _grant(service: str) -> str:
    return " ".join((*oauth.BASE_SCOPES, *oauth.SERVICE_SCOPES[service]))


def _grant_legacy_calendar() -> str:
    return " ".join((*oauth.BASE_SCOPES, API + "calendar.events"))


def _view(granted: bool, enabled: bool | None = None) -> dict:
    if enabled is None:
        enabled = granted
    return {"granted": granted, "enabled": enabled, "needs_permission": not granted}


@aio
async def test_connect_service_requests_only_its_scopes_plus_base(rig):
    assert oauth.BASE_SCOPES == ("openid", "email")
    assert tuple(oauth.SERVICE_SCOPES) == (
        "gmail", "drive", "calendar", "tasks", "contacts", "slides", "chat", "docs", "sheets")
    assert oauth.SERVICE_SCOPES["gmail"] == (API + "gmail.readonly", API + "gmail.compose")
    assert oauth.SERVICE_SCOPES["drive"] == (API + "drive.file", API + "drive.readonly")
    assert oauth.SERVICE_SCOPES["calendar"] == (
        API + "calendar.calendarlist.readonly",
        API + "calendar.events.freebusy",
        API + "calendar.events.readonly",
        API + "calendar.events",
    )
    assert oauth.SERVICE_SCOPES["tasks"] == (API + "tasks",)
    assert oauth.SERVICE_SCOPES["contacts"] == (API + "contacts.readonly", API + "contacts.other.readonly")
    assert oauth.SERVICE_SCOPES["slides"] == (API + "presentations.readonly",)
    assert oauth.SERVICE_SCOPES["chat"] == (API + "chat.messages.readonly", API + "chat.spaces.readonly")
    assert oauth.SERVICE_SCOPES["docs"] == (API + "documents.readonly", API + "documents")
    assert oauth.SERVICE_SCOPES["sheets"] == (API + "spreadsheets.readonly",)
    rig.g.granted = _grant("gmail")
    await rig.acct.connect("p1", service="gmail")
    q = _query(rig.opened[0])
    got = set(q["scope"][0].split())
    assert got == set(oauth.BASE_SCOPES) | set(oauth.SERVICE_SCOPES["gmail"])
    others = {s for name, group in oauth.SERVICE_SCOPES.items() if name != "gmail" for s in group}
    assert got.isdisjoint(others)
    assert q["include_granted_scopes"] == ["false"]


@aio
async def test_per_app_isolated_tokens_persist_encrypted_and_do_not_merge(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.granted = _grant("calendar")
    rig.g.refresh = "RT-CAL"
    await rig.acct.connect("p1", service="calendar")
    q = _query(rig.opened[1])
    assert set(q["scope"][0].split()) == set(oauth.BASE_SCOPES) | set(oauth.SERVICE_SCOPES["calendar"])
    assert API + "gmail.readonly" not in q["scope"][0]
    assert q["include_granted_scopes"] == ["false"]

    store = TokenStore(rig.store.home)
    gmail_tok = store.load_service("p1", "gmail")
    cal_tok = store.load_service("p1", "calendar")
    assert gmail_tok is not None and cal_tok is not None
    assert gmail_tok.refresh_token == "RT-GMAIL" and cal_tok.refresh_token == "RT-CAL"
    assert API + "gmail.readonly" not in {_norm(s) for s in cal_tok.scopes}
    assert API + "calendar.events" not in {_norm(s) for s in gmail_tok.scopes}
    assert b"RT-GMAIL" not in rig.store.service_path("p1", "gmail").read_bytes()
    assert not any(path == "/revoke" for path, _ in rig.g.calls)


@aio
async def test_disable_service_revokes_its_isolated_token(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    assert rig.acct.service_enabled("p1", "gmail") is True
    await rig.acct.disable("p1", "gmail")
    revoked = [form["token"] for path, form in rig.g.calls if path == "/revoke"]
    assert revoked == ["RT-GMAIL"]
    assert rig.acct.status("p1")["connected"] is False
    assert not rig.store.service_path("p1", "gmail").exists()


@aio
async def test_disable_one_service_keeps_other_app_isolated_token(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.granted = _grant("calendar")
    rig.g.refresh = "RT-CAL"
    await rig.acct.connect("p1", service="calendar")
    await rig.acct.disable("p1", "gmail")
    revoked = [form["token"] for path, form in rig.g.calls if path == "/revoke"]
    assert revoked == ["RT-GMAIL"]
    assert rig.acct.status("p1")["connected"] is True
    info = rig.acct.services("p1")
    assert info["gmail"] == {"granted": False, "enabled": False, "needs_permission": False}
    assert info["calendar"] == _view(True)
    assert rig.acct.service_enabled("p1", "gmail") is False
    assert rig.store.load_service("p1", "gmail") is None
    assert rig.store.load_service("p1", "calendar") is not None


@aio
async def test_connect_reenables_revoked_service(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.granted = _grant("calendar")
    rig.g.refresh = "RT-CAL"
    await rig.acct.connect("p1", service="calendar")
    await rig.acct.disable("p1", "calendar")
    assert rig.acct.service_enabled("p1", "calendar") is False
    rig.g.granted = _grant("calendar")
    rig.g.refresh = "RT-CAL-2"
    await rig.acct.connect("p1", service="calendar")
    assert rig.acct.services("p1")["calendar"] == _view(True)
    assert rig.acct.service_enabled("p1", "gmail") is True


@aio
async def test_incomplete_single_app_grant_leaves_other_apps_untouched(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.granted = "openid email"
    rig.g.refresh = "RT-NEW"
    with pytest.raises(GoogleError, match="Google did not grant Calendar"):
        await rig.acct.connect("p1", service="calendar")
    revoked = [form["token"] for path, form in rig.g.calls if path == "/revoke"]
    assert revoked == ["RT-NEW"]
    kept = rig.store.load_service("p1", "gmail")
    assert kept is not None and kept.refresh_token == "RT-GMAIL"
    assert rig.store.load_service("p1", "calendar") is None
    assert rig.acct.service_enabled("p1", "gmail") is True


def test_service_enabled_false_when_not_granted(tmp_path, monkeypatch):
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "vault.key"))
    store = TokenStore(tmp_path / "google")
    store.save("p1", StoredAccount(
        "RT-CAL", "driver@elevatics.ai",
        ("openid", "email", *oauth.SERVICE_SCOPES["calendar"]), "2026-01-01T00:00:00+00:00"))
    acct = GoogleAccount(Settings({}), None, store)
    assert acct.service_enabled("p1", "gmail") is False
    assert acct.service_enabled("p1", "drive") is False
    info = acct.services("p1")
    assert list(info) == ["gmail", "drive", "calendar", "tasks", "contacts", "slides", "chat", "docs", "sheets"]
    assert info["gmail"] == _view(False)
    assert info["calendar"] == _view(True)
    assert acct.service_enabled("p1", "calendar") is True
    assert acct.service_enabled("nobody", "calendar") is False
    assert all(v == {"granted": False, "enabled": False, "needs_permission": False}
               for v in acct.services("nobody").values())


class _Rec:
    def __init__(self):
        self.calls = []
        self.map = {"gmail": {"granted": True, "enabled": False}, "drive": {"granted": False, "enabled": False}}

    def status(self, pid):
        return {"connected": True, "email": "a@elevatics.ai"}

    def services(self, pid):
        return self.map

    async def connect(self, pid, via="screen", service=None):
        self.calls.append(("connect", pid, service))

    async def disable(self, pid, svc):
        self.calls.append(("disable", pid, svc))


@aio
async def test_row_connect_and_disable_pass_service():
    rec = _Rec()
    row = GoogleRow(SimpleNamespace(google=rec), lambda: None)
    assert row.state("p1")["services"] == rec.map
    await row.connect({"id": "p1", "service": "gmail"})
    await row._task
    await row.handlers()["driver_google_disable"]({"id": "p1", "service": "gmail"})
    assert rec.calls == [("connect", "p1", "gmail"), ("disable", "p1", "gmail")]
    assert "driver_google_disable" in row.handlers()


@aio
async def test_profile_connect_requests_identity_only_not_all_apps(rig):
    rig.g.granted = "openid email"
    rig.g.refresh = "RT-ID"
    await rig.acct.connect("p1")
    q = _query(rig.opened[0])
    assert set(q["scope"][0].split()) == {"openid", "email"}
    assert q["include_granted_scopes"] == ["false"]
    got = rig.store.load("p1")
    assert got.refresh_token == "RT-ID"
    assert all(v == {"granted": False, "enabled": False, "needs_permission": False}
               for v in rig.acct.services("p1").values())


@aio
async def test_different_account_replaces_isolated_service_token_only(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.email = "other@example.com"
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL-OTHER"
    await rig.acct.connect("p1", service="gmail")
    revoked = [form["token"] for path, form in rig.g.calls if path == "/revoke"]
    assert revoked == ["RT-GMAIL"]
    got = rig.store.load_service("p1", "gmail")
    assert got.refresh_token == "RT-GMAIL-OTHER" and got.email == "other@example.com"


def _legacy_account(tmp_path, monkeypatch):
    monkeypatch.setenv(vault.KEY_ENV, str(tmp_path / "vault.key"))
    store = TokenStore(tmp_path / "google")
    payload = json.dumps({
        "refresh_token": "OLD-RT", "email": "driver@elevatics.ai",
        "scopes": ["openid", API + "userinfo.email", API + "drive.file", API + "documents",
                   API + "gmail.compose", API + "calendar.events"],
        "connected_at": "2026-01-01T00:00:00+00:00"}).encode()
    path = store.path("legacy")
    path.parent.mkdir(parents=True, exist_ok=True)
    vault._write_private(path, vault.load_key(store._key, create=True).encrypt(payload))
    return store, GoogleAccount(Settings({}), None, store)


def test_old_format_file_keeps_covered_services_and_offers_reconnect(tmp_path, monkeypatch):
    store, acct = _legacy_account(tmp_path, monkeypatch)
    assert store.load("legacy").disabled == ()
    kept = {"docs"}
    assert acct.services("legacy") == {name: _view(name in kept) for name in oauth.SERVICE_SCOPES}
    shown = _legacy_row(acct, [])[0].state("legacy")["services"]
    assert shown["gmail"]["action"] == "Reconnect" and shown["drive"]["action"] == "Reconnect"
    assert shown["calendar"]["action"] == "Reconnect"
    assert "action" not in shown["docs"]


def _legacy_row(acct, calls):
    class Api:
        def status(self, pid):
            return acct.status(pid)

        def services(self, pid):
            return acct.services(pid)

        async def connect(self, pid, via="screen", service=None):
            calls.append((pid, service))

    return GoogleRow(SimpleNamespace(google=Api()), lambda: None), calls


@aio
async def test_reconnect_calls_the_single_app_connect(tmp_path, monkeypatch):
    _store, acct = _legacy_account(tmp_path, monkeypatch)
    calls = []
    row, _calls = _legacy_row(acct, calls)
    await row.connect({"id": "legacy", "service": "gmail"})
    await row._task
    assert calls == [("legacy", "gmail")]


@aio
async def test_row_logs_identity_when_the_payload_has_no_service(caplog):
    caplog.set_level(logging.INFO, logger="driver.google")
    rec = _Rec()
    row = GoogleRow(SimpleNamespace(google=rec), lambda: None)
    await row.connect({"id": "p1"})
    await row._task
    assert rec.calls == [("connect", "p1", None)]
    assert "identity only" in caplog.text and "p1" in caplog.text


@aio
async def test_legacy_imported_token_continues_to_work_until_migrated(rig, tmp_path):
    legacy = tmp_path / "tokens.json"
    legacy.write_text(json.dumps({
        "refresh_token": "LEGACY-RT", "access_token": "LEGACY-AT",
        "scopes": ["openid", *oauth.SERVICE_SCOPES["calendar"]], "updated_at": "2026-01-01T00:00:00+00:00"}))
    imported = rig.store.import_plain("p1", legacy)
    assert imported.email == ""
    assert rig.acct.service_enabled("p1", "calendar") is True
    assert rig.acct.service_enabled("p1", "gmail") is False
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL-ISO"
    rig.g.email = "driver@elevatics.ai"
    await rig.acct.connect("p1", service="gmail")
    assert rig.store.load_service("p1", "gmail").refresh_token == "RT-GMAIL-ISO"
    assert rig.acct.service_enabled("p1", "gmail") is True
    assert rig.acct.service_enabled("p1", "calendar") is True
    assert not any(path == "/revoke" for path, _ in rig.g.calls)


@aio
async def test_short_single_app_from_a_different_account_revokes_only_the_new_token(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.email = "other@example.com"
    rig.g.granted = "openid email"
    rig.g.refresh = "RT-ORPHAN"
    with pytest.raises(GoogleError, match="Google did not grant Calendar"):
        await rig.acct.connect("p1", service="calendar")
    revoked = [form["token"] for path, form in rig.g.calls if path == "/revoke"]
    assert revoked == ["RT-ORPHAN"]
    kept = rig.store.load_service("p1", "gmail")
    assert kept is not None and kept.refresh_token == "RT-GMAIL"
    assert rig.store.load_service("p1", "calendar") is None
    assert rig.acct.service_enabled("p1", "gmail") is True


@aio
async def test_disable_uses_the_disconnect_gate(rig):
    rig.g.granted = _grant("gmail")
    rig.g.refresh = "RT-GMAIL"
    await rig.acct.connect("p1", service="gmail")
    rig.g.granted = _grant("calendar")
    rig.g.refresh = "RT-CAL"
    await rig.acct.connect("p1", service="calendar")
    seen = []

    async def gate(pid, action):
        seen.append((pid, action))
        return False

    rig.acct._gate = gate
    with pytest.raises(GoogleError, match="not allowed"):
        await rig.acct.disable("p1", "gmail")
    assert seen == [("p1", "disconnect")]
    assert rig.acct.service_enabled("p1", "gmail") is True
    assert rig.store.load_service("p1", "gmail") is not None
    assert not any(path == "/revoke" for path, _ in rig.g.calls)


@aio
async def test_enable_turns_a_legacy_disabled_app_on_without_google(tmp_path, monkeypatch):
    store, acct = _legacy_account(tmp_path, monkeypatch)
    saved = store.load("legacy")
    store.save("legacy", StoredAccount(
        saved.refresh_token, saved.email, (*saved.scopes, *oauth.SERVICE_SCOPES["tasks"]), saved.connected_at,
    ))
    await acct.disable("legacy", "docs")
    assert acct.service_enabled("legacy", "docs") is False
    assert acct.service_enabled("legacy", "tasks") is True
    await acct.enable("legacy", "docs")
    assert acct.service_enabled("legacy", "docs") is True
