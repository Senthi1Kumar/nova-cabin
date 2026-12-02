import asyncio
import json
import os

import httpx
import pytest
from aio_helper import aio

from cabin.typesafe import TypeSafe, TypeSafeError, choice, noul, score

STATE = "SECRET STATE TEXT"


@aio
async def test_typesafe_posts_bearer_and_parses_answers():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"answers": {"q": {"value": 1}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ts = TypeSafe(http, "k")
        assert ts.available
        qs = {"q": noul("is it urgent")}
        out = await ts.ask(STATE, qs)
    assert out == {"q": {"value": 1}}
    assert seen["url"] == "https://api.typesafe.ai/v1/systemone"
    assert seen["auth"] == "Bearer k"
    assert seen["body"] == {"model": "jev-latest", "state": STATE, "questions": qs}


@aio
async def test_typesafe_timeout_raises_without_state_in_message():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        try:
            await TypeSafe(http, "sk-secret-4242").ask(STATE, {"q": noul("x")})
        except TypeSafeError as e:
            for text in (str(e), repr(e)):
                assert STATE not in text and "sk-secret-4242" not in text and "Bearer" not in text
        else:
            raise AssertionError("no error")


@aio
async def test_no_key_is_unavailable_and_makes_no_call():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"answers": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ts = TypeSafe(http, None)
        assert not ts.available
        try:
            await ts.ask(STATE, {})
        except TypeSafeError:
            pass
        else:
            raise AssertionError("no error")
    assert calls == []


def test_question_helpers():
    assert noul("a") == {"type": "noul", "instructions": "a"}
    assert score("a", ["lo", "hi"]) == {"type": "score", "instructions": "a", "criteria": ["lo", "hi"]}
    assert choice("a", {"x": "d"}) == {"type": "choice", "instructions": "a", "criteria": {"x": "d"}}


@aio
async def test_typesafe_strips_openrouter_prefix_for_direct_api():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"answers": {"q": {"noul": 0.9}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ts = TypeSafe(http, "k", model="typesafe/jev-1.14")
        out = await ts.ask("hi", {"q": noul("x")})
    assert out == {"q": {"noul": 0.9}}
    assert seen["url"] == "https://api.typesafe.ai/v1/systemone"
    assert seen["body"]["model"] == "jev-1.14"


@aio
async def test_typesafe_openrouter_decisions_mode_and_answer_normalization():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"answers": {
            "inj": {"value": False, "probability": 0.95},
            "ok": {"value": True, "probability": 0.88},
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ts = TypeSafe(http, None, model="typesafe/jev-1.14", openrouter_key="or-k")
        assert ts.available
        out = await ts.ask("turn on defrost", {"inj": noul("inj"), "ok": noul("ok")})
    assert seen["url"] == "https://openrouter.ai/api/alpha/decisions"
    assert seen["auth"] == "Bearer or-k"
    assert seen["body"]["model"] == "typesafe/jev-1.14"
    assert out["inj"]["noul"] == 0.05
    assert out["ok"]["noul"] == 0.88


@aio
async def test_typesafe_falls_back_from_direct_error_to_openrouter():
    bare_calls = []

    def handler_bare(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        bare_calls.append((str(req.url), body["model"]))
        if "api.typesafe.ai" in str(req.url):
            return httpx.Response(503, json={"error": "down"})
        return httpx.Response(200, json={"answers": {"q": {"value": True, "probability": 0.91}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bare)) as http:
        ts = TypeSafe(
            http,
            "ts-k",
            model="jev-latest",
            openrouter_key="or-k",
            fallback_model="perplexity/pplx-decider-v1.3:free",
        )
        out = await ts.ask("test", {"q": noul("x")})
    assert bare_calls == [
        ("https://api.typesafe.ai/v1/systemone", "jev-latest"),
        ("https://openrouter.ai/api/alpha/decisions", "perplexity/pplx-decider-v1.3:free"),
    ]
    assert out["q"]["noul"] == 0.91

    slug_calls = []

    def handler_slug(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        slug_calls.append((str(req.url), body["model"]))
        if body["model"] == "perplexity/pplx-decider-v1.3:free":
            return httpx.Response(200, json={"answers": {"q": {"value": True, "probability": 0.88}}})
        return httpx.Response(503, json={"error": "down"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_slug)) as http:
        ts_slug = TypeSafe(
            http,
            "ts-k",
            model="typesafe/jev-1.14",
            openrouter_key="or-k",
            fallback_model="perplexity/pplx-decider-v1.3:free",
        )
        out_slug = await ts_slug.ask("test", {"q": noul("x")})
    assert slug_calls == [
        ("https://openrouter.ai/api/alpha/decisions", "typesafe/jev-1.14"),
        ("https://api.typesafe.ai/v1/systemone", "jev-latest"),
        ("https://openrouter.ai/api/alpha/decisions", "perplexity/pplx-decider-v1.3:free"),
    ]
    assert out_slug["q"]["noul"] == 0.88


def test_events_install_wires_typesafe_model_from_settings():
    from types import SimpleNamespace

    from cabin.config import Settings
    from cabin.events import install

    engine = SimpleNamespace(
        cfg=Settings({
            "TYPESAFE_API_KEY": "ts-k",
            "TYPESAFE_MODEL": "typesafe/jev-1.14",
            "OPENROUTER_API_KEY": "or-k",
        }),
        emit=lambda *_a: None,
        closers=[],
    )
    install(engine)
    assert engine.typesafe.model == "typesafe/jev-1.14"
    assert engine.typesafe._key == "ts-k"
    assert engine.typesafe._openrouter_key == "or-k"
    assert engine.typesafe.fallback_model == "perplexity/pplx-decider-v1.3:free"


@pytest.mark.skipif(not os.environ.get("TYPESAFE_LIVE"), reason="set TYPESAFE_LIVE=1 and TYPESAFE_API_KEY to call the real API")
def test_live_schema_is_accepted():
    async def go():
        async with httpx.AsyncClient() as http:
            ts = TypeSafe(http, os.environ.get("TYPESAFE_API_KEY"), timeout_s=10.0)
            a = await ts.ask("The driver said: set the cabin to 21 degrees",
                             {"car": noul("Is this a car control request?"),
                              "kind": choice("Which kind of request?", {"car": "Car controls", "other": "Anything else"}),
                              "calm": score("How calm is the driver?", ["upset", "neutral", "calm"])})
            assert a["car"]["noul"] > 0.5 and a["kind"]["choice"] == "car" and "score" in a["calm"]
    asyncio.run(go())
