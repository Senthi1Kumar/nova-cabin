import base64
import hashlib
import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from aio_helper import aio

from cabin.google import oauth

SECRET = "s3cr3t-client-value"


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_pkce_challenge_is_s256_of_verifier():
    p = oauth.new_pkce()
    want = base64.urlsafe_b64encode(hashlib.sha256(p.verifier.encode()).digest()).rstrip(b"=").decode()
    assert p.challenge == want and "=" not in p.challenge
    assert oauth.challenge_for("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_new_pkce_values_are_unique_and_url_safe():
    a, b = oauth.new_pkce(), oauth.new_pkce()
    assert a.verifier != b.verifier and a.state != b.state
    assert 43 <= len(a.verifier) <= 128
    assert len(a.state) >= 43                      # 32 random bytes
    assert all(c.isalnum() or c in "-_" for c in a.verifier + a.state)


def test_auth_url_has_offline_consent_state_challenge_and_scopes():
    p = oauth.new_pkce()
    q = parse_qs(urlsplit(oauth.auth_url("cid", "http://127.0.0.1:1/cb", p, ("openid", "x"))).query)
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"] == [p.challenge]
    assert q["state"] == [p.state] and q["scope"] == ["openid x"] and q["response_type"] == ["code"]
    assert "code_verifier" not in q and p.verifier not in oauth.auth_url("cid", "u", p)


def test_parse_scopes_config_and_default():
    assert oauth.parse_scopes("a  b\tc") == ("a", "b", "c")
    assert oauth.parse_scopes("") == oauth.DEFAULT_SCOPES
    assert oauth.parse_scopes(None) == oauth.DEFAULT_SCOPES


@aio
async def test_exchange_posts_code_verifier_and_secret_and_parses_tokens():
    seen = {}

    def h(req):
        seen.update(parse_qs(req.content.decode()))
        return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT", "expires_in": 3600,
                                         "scope": "openid email"})
    async with client(h) as c:
        t = await oauth.exchange_code(c, client_id="cid", client_secret=SECRET, code="CODE",
                                      redirect_uri="http://127.0.0.1:1/cb", verifier="VER")
    assert seen["code_verifier"] == ["VER"] and seen["client_secret"] == [SECRET] and seen["code"] == ["CODE"]
    assert seen["grant_type"] == ["authorization_code"]
    assert (t.access_token, t.refresh_token, t.scopes) == ("AT", "RT", ("openid", "email"))
    assert t.expires_at > 0


@aio
async def test_exchange_error_raises_code_without_the_body(caplog):
    body = {"error": "invalid_grant", "error_description": f"bad code CODE-123 {SECRET}"}
    async with client(lambda r: httpx.Response(400, json=body)) as c:
        with pytest.raises(oauth.OAuthError) as ei:
            await oauth.exchange_code(c, client_id="cid", client_secret=SECRET, code="CODE-123",
                                      redirect_uri="u", verifier="VER-XYZ")
    assert ei.value.code == "invalid_grant"
    text = str(ei.value) + repr(ei.value)
    assert "CODE-123" not in text and SECRET not in text and "VER-XYZ" not in text


@aio
async def test_exchange_unparseable_error_uses_http_status():
    async with client(lambda r: httpx.Response(502, text="<html>oops</html>")) as c:
        with pytest.raises(oauth.OAuthError) as ei:
            await oauth.exchange_code(c, client_id="c", client_secret="s", code="x", redirect_uri="u", verifier="v")
    assert ei.value.code == "http_502"


@aio
async def test_exchange_without_refresh_token_fails():
    async with client(lambda r: httpx.Response(200, json={"access_token": "AT", "expires_in": 10})) as c:
        with pytest.raises(oauth.OAuthError) as ei:
            await oauth.exchange_code(c, client_id="c", client_secret="s", code="x", redirect_uri="u", verifier="v")
    assert ei.value.code == "no_refresh_token"


@aio
async def test_exchange_network_error_raises_network():
    def h(req):
        raise httpx.ConnectError("boom", request=req)
    async with client(h) as c:
        with pytest.raises(oauth.OAuthError) as ei:
            await oauth.exchange_code(c, client_id="c", client_secret="s", code="x", redirect_uri="u", verifier="v")
    assert ei.value.code == "network"


@aio
async def test_refresh_keeps_old_refresh_token_when_absent():
    async with client(lambda r: httpx.Response(200, json={"access_token": "NEW", "expires_in": 100})) as c:
        t = await oauth.refresh(c, client_id="c", client_secret="s", refresh_token="OLD")
    assert t.access_token == "NEW" and t.refresh_token == "OLD"


@aio
async def test_refresh_invalid_grant_raises_invalid_grant():
    async with client(lambda r: httpx.Response(400, json={"error": "invalid_grant"})) as c:
        with pytest.raises(oauth.OAuthError) as ei:
            await oauth.refresh(c, client_id="c", client_secret="s", refresh_token="OLD")
    assert ei.value.code == "invalid_grant"


@aio
async def test_revoke_true_on_200_false_on_400():
    async with client(lambda r: httpx.Response(200)) as c:
        assert await oauth.revoke(c, "T") is True
    async with client(lambda r: httpx.Response(400, json={"error": "invalid_token"})) as c:
        assert await oauth.revoke(c, "T") is False
    async with client(lambda r: httpx.Response(500)) as c:
        with pytest.raises(oauth.OAuthError):
            await oauth.revoke(c, "T")


@aio
async def test_userinfo_returns_email_and_domain():
    def h(req):
        assert req.headers["authorization"] == "Bearer AT"
        return httpx.Response(200, json={"email": "a@elevatics.ai", "hd": "elevatics.ai", "sub": "1"})
    async with client(h) as c:
        assert await oauth.userinfo(c, "AT") == {"email": "a@elevatics.ai", "hd": "elevatics.ai"}


def test_missing_scopes_lists_what_was_not_granted():
    req = ("openid", "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/drive.file")
    assert oauth.missing_scopes(("openid", "email", "https://www.googleapis.com/auth/drive.file"), req) == []
    assert oauth.missing_scopes(("openid",), req) == list(req[1:])


def test_reprs_hide_tokens_and_verifier():
    p = oauth.new_pkce()
    t = oauth.TokenSet("ACCESS-VALUE", "REFRESH-VALUE", 1.0, ("openid",))
    text = repr(p) + repr(t) + str(p) + str(t)
    for s in (p.verifier, p.state, "ACCESS-VALUE", "REFRESH-VALUE"):
        assert s not in text


@aio
async def test_nothing_secret_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
    async with client(lambda r: httpx.Response(400, json={"error": "invalid_grant"})) as c:
        with pytest.raises(oauth.OAuthError):
            await oauth.exchange_code(c, client_id="c", client_secret=SECRET, code="CODE-9", redirect_uri="u", verifier="VER-9")
    assert SECRET not in caplog.text and "CODE-9" not in caplog.text and "VER-9" not in caplog.text
