"""Offline tests for cabin/services/openrouter_credits.py and openrouter_credits_get tool wiring."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cabin.guard.classes import tool_class
from cabin.plugins import MODULES
from cabin.services.openrouter_credits import fetch_openrouter_credits, install


def _cfg(vals: dict[str, str]):
    return SimpleNamespace(get=lambda k, d="": str(vals.get(k, d)))


def test_fetch_credits_with_management_and_key_endpoints():
    secret = "sk-or-v1-secret-must-never-leak"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"label": "sk-or-v1-abc...xyz", "limit": 10, "limit_remaining": 4.2, "usage": 5.8, "is_free_tier": False}})
        if request.url.path.endswith("/credits"):
            return httpx.Response(200, json={"data": {"total_credits": 15.0, "total_usage": 14.83}})
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_openrouter_credits(
                _cfg({"OPENROUTER_API_KEY": secret, "OPENROUTER_LOW_CREDIT_USD": "1.00"}),
                http=client,
            )

    res = asyncio.run(run())
    assert res["available"] is True
    assert res["account_credits_available"] is True
    assert res["account_remaining_usd"] == 0.17
    assert res["key_remaining_usd"] == 4.2
    assert res["effective_remaining_usd"] == 0.17
    assert res["low_credit"] is True
    assert "low credit" in res["summary"].lower()
    raw = json.dumps(res)
    assert secret not in raw
    assert "sk-or-v1" not in raw


def test_fetch_credits_standard_key_handles_403_on_credits():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit": 10.0, "limit_remaining": 8.5, "usage": 1.5, "is_free_tier": False}})
        return httpx.Response(403, json={"error": {"message": "Management key required"}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_openrouter_credits(_cfg({"OPENROUTER_API_KEY": "sk-std"}), http=client)

    res = asyncio.run(run())
    assert res["available"] is True
    assert res["account_credits_available"] is False
    assert res["key_remaining_usd"] == 8.5
    assert res["effective_remaining_usd"] == 8.5
    assert res["low_credit"] is False


def test_fetch_credits_missing_key_and_plugin_install():
    res = asyncio.run(fetch_openrouter_credits(_cfg({})))
    assert res["available"] is False
    assert "not configured" in res["error"].lower()

    assert tool_class("openrouter_credits_get") == "T0"
    assert "cabin.services.openrouter_credits" in MODULES

    class _FakeTools:
        def __init__(self) -> None:
            self.schemas = []
            self.methods = {}
            self.captions = {}

        def extend(self, schemas, methods, captions=None):
            self.schemas.extend(schemas)
            self.methods.update(methods)
            if captions:
                self.captions.update(captions)

    eng = SimpleNamespace(tools=_FakeTools(), cfg=_cfg({}), http=None)
    install(eng)
    assert "openrouter_credits_get" in eng.tools.methods
    out, card, nav = asyncio.run(eng.tools.methods["openrouter_credits_get"]())
    assert out["available"] is False
    assert card is None and nav is None
