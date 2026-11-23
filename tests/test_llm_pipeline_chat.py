"""``LLM_PIPELINE=pipecat``: plain chat through the Pipecat stages, and the service pieces under it."""
import asyncio
import json

import httpx
from openai import AsyncOpenAI
from pipecat.processors.aggregators.llm_context import LLMContext
from respond_rig import ScriptedLLM, Telemetry, call, make_rig, run, said, text

from cabin.brain.sentences import split_sentences
from cabin.config import Settings
from cabin.engine import Engine
from cabin.pipeline.speech_format import format_speech
from cabin.pipeline.llm_service import (CabinLLMService, CabinOpenRouterLLMService, make_llm_service,
                                        rejects_stream_options)
from cabin.telemetry.spans import TurnSpans


# ── same answer as the engine loop ───────────────────────────────
def _turn(kind, script, **kw):
    rig = make_rig(kind, llm=ScriptedLLM(*script), **kw)
    run(rig.turn("hello there"))
    return rig


def test_reply_history_and_speech_match_the_engine_loop():
    script = [[text("  **Bold** hello. "), text("Second sentence is here, see https://x.y/z. "), text("And a tail")]]
    engine, pipecat = _turn("engine", script), _turn("pipecat", script)
    assert [v for k, v in pipecat.events if k == "reply"] == [v for k, v in engine.events if k == "reply"]
    assert said(pipecat) == [format_speech(s) for s in said(engine)]
    assert [m["role"] for m in pipecat.messages] == ["user", "assistant"]
    assert pipecat.messages[0] == engine.messages[0]
    assert pipecat.messages[1]["content"].split() == engine.messages[1]["content"].split()
    assert pipecat.llm.seen[0][0]["role"] == "system" and pipecat.llm.seen[0][1:] == engine.llm.seen[0][1:]


def test_speech_is_cut_with_the_engine_rule():
    chunks = [text("Sure. "), text("Here is the answer you wanted. "), text("A" * 70 + ", " + "b" * 100 + ", " + "c" * 80)]
    engine, pipecat = _turn("engine", [chunks]), _turn("pipecat", [chunks])
    assert said(pipecat) == said(engine)


def test_split_sentences_rule():
    assert split_sentences("Sure. Here is the answer you wanted. And mo") == (["Sure. Here is the answer you wanted. "], "And mo")
    assert split_sentences("Hi. ") == ([], "Hi. ")
    assert split_sentences("a" * 70 + ", " + "b" * 100 + ", " + "c" * 80) == (["a" * 70 + ", " + "b" * 100 + ","], " " + "c" * 80)


def test_states_go_idle_thinking_speaking_idle():
    rig = _turn("pipecat", [[text("This is the whole reply.")]])
    assert rig.kinds("state") == [("state", "thinking"), ("state", "speaking"), ("state", "idle")]
    assert rig.eng.state == "idle"
    assert rig.kinds("card")[0] == ("card", None)


def test_one_first_token_and_one_first_audio_mark_and_one_llm_record():
    class Spans(TurnSpans):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.calls = []

        def mark(self, name, at=None, replace=False):
            self.calls.append(name)
            super().mark(name, at=at, replace=replace)

    made = []

    class Tel(Telemetry):
        def turn(self):
            made.append(Spans("t", on_done=lambda rec: made.append(rec)))
            return made[0]

    rig = make_rig("pipecat", llm=ScriptedLLM([text("One sentence here. "), text("And another one.")]))
    tel = rig.eng.telemetry = Tel()
    run(rig.turn("hello there"))
    spans, rec = made[0], made[1]
    assert spans.calls.count("first_token") == 1 and "first_audio" in spans.calls and spans.calls[-1] == "done"
    assert rec["first_token_ms"] is not None and rec["first_audio_ms"] is not None and rec["ttfa_ms"] >= 0
    assert len(tel.llms) == 1
    model, provider, pt, ct, cost, first_s, total_s = tel.llms[0]
    assert (model, provider) == ("fake-model", "fake") and 0 <= first_s <= total_s


def test_usage_and_cost_reach_the_llm_record():
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Fine."), ("usage", {"prompt_tokens": 100, "completion_tokens": 5,
                                                                         "cost": 0.002})]))
    tel = rig.eng.telemetry = Telemetry()
    run(rig.turn("hello there"))
    assert tel.llms[0][2:5] == (100, 5, 0.002)


def test_history_is_the_llm_context_and_survives_reassignment():
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Fine.")], [text("Again.")]))

    async def go():
        await rig.turn("hello there")
        ctx = rig.eng.brain.context
        assert rig.eng.messages is ctx.messages
        rig.eng.messages = rig.eng.messages[-1:]                   # what a memory compaction does
        assert ctx.messages == [{"role": "assistant", "content": "Fine."}]
        await rig.turn("and now")
    run(go())
    assert [m["role"] for m in rig.messages] == ["assistant", "user", "assistant"]
    assert rig.llm.seen[1][1:] == [{"role": "assistant", "content": "Fine."}, {"role": "user", "content": "and now"}]


# ── barge-in ─────────────────────────────────────────────────────
def test_barge_in_mid_reply_interrupts_and_stores_the_interrupted_note():
    rig = make_rig("pipecat", llm=ScriptedLLM([text("First sentence is here. "), text("Second one follows later.")],
                                              [text("Back to you.")]), speak="hold", memory=True)

    async def go():
        await rig.ready()
        rig.eng.submit_text("hello there")
        for _ in range(300):
            await asyncio.sleep(0.01)
            if rig.eng._spoken.strip():
                break
        assert rig.eng.state == "speaking"
        before = rig.speaker.interrupts
        await rig.eng._cancel_turn()
        assert rig.speaker.interrupts == before + 1 and rig.eng.player.flushes >= 1
        rig.tts.hold = False
        await rig.turn("never mind, what's up")
    run(go())
    note = rig.messages[1]
    assert note["role"] == "assistant" and note["content"].endswith("…(interrupted by the driver)")
    assert note["content"].startswith("First sentence is here.") and "Second" not in note["content"]
    assert [m["role"] for m in rig.messages] == ["user", "assistant", "user", "assistant"]
    assert rig.messages[3] == {"role": "assistant", "content": "Back to you."}
    assert [idx for idx, _card in rig.recorded] == [0, 2]


# ── routing ──────────────────────────────────────────────────────
def test_a_turn_the_guarantee_could_force_takes_the_pipecat_path(caplog):
    caplog.set_level("INFO", logger="engine")
    schemas = [{"type": "function", "function": {"name": "find_places", "parameters": {}}}]
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Done.")], [text("Done.")], [text("Done.")]), planner=True,
                   schemas=schemas)
    run(rig.turn("find a coffee shop nearby"))
    assert "brain_path=pipecat reason=tool" in caplog.text and "brain_path=engine" not in caplog.text
    assert rig.tool_calls == [("find_places", {"query": "coffee"})]


def test_a_tool_turn_without_a_forcing_rule_takes_the_pipecat_path(caplog):
    caplog.set_level("INFO", logger="engine")
    rig = make_rig("pipecat", llm=ScriptedLLM([call("get_datetime")], [text("It is noon.")]), planner=True)
    run(rig.turn("what time is it"))
    assert "brain_path=pipecat reason=tool" in caplog.text
    assert rig.tool_calls == [("get_datetime", {})]


def test_unset_llm_pipeline_keeps_the_speaker_pipeline_as_it_was(tmp_path):
    from respond_rig import FakePlayer, FakeTTS

    from cabin.pipeline.speaker import build_speaker
    from cabin.pipeline.speech_format import SpeechFormat
    from cabin.pipeline.tts_service import CabinTTSService
    from cabin.pipeline.player_sink import PlayerSink
    cfg = Settings.load(tmp_path / "empty.env")
    eng = Engine(cfg, lambda *a: None, tmp_path, sim=True)
    assert eng._make_brain() is None and eng.brain is None and eng.messages == []
    eng.tts, eng.player = FakeTTS(), FakePlayer()
    sp = build_speaker(cfg, eng)
    stages = sp.worker._pipeline.processors[2].processors[1:-1]
    assert [type(p) for p in stages] == [SpeechFormat, CabinTTSService, PlayerSink]
    eng.messages = [{"role": "user", "content": "x"}]
    assert eng.messages == [{"role": "user", "content": "x"}] and eng._messages is eng.messages


# ── provider selection ───────────────────────────────────────────
def test_make_llm_service_wires_every_provider():
    def conf(**raw):
        return Settings(raw)
    s = make_llm_service(conf(LLM_PROVIDER="openrouter", OPENROUTER_API_KEY="k", OPENROUTER_MODEL="a/b", LLM_TEMPERATURE="0.3"))
    assert isinstance(s, CabinOpenRouterLLMService) and s._settings.model == "a/b" and s._settings.temperature == 0.3
    o = make_llm_service(conf(LLM_PROVIDER="openai", OPENAI_API_KEY="k", OPENAI_MODEL="m", OPENAI_BASE_URL="http://127.0.0.1:1/v1"))
    assert type(o) is CabinLLMService and str(o._client.base_url).startswith("http://127.0.0.1:1/v1")
    assert type(make_llm_service(conf(LLM_PROVIDER="groq", GROQ_API_KEY="k"))).__name__ == "CabinGroqLLMService"
    assert type(make_llm_service(conf(LLM_PROVIDER="xai", XAI_API_KEY="k"))).__name__ == "CabinGrokLLMService"
    assert make_llm_service(conf()) is None
    g = make_llm_service(conf(LLM_PROVIDER="gemini", GEMINI_API_KEY="k", GEMINI_MODEL="gm"))
    assert type(g) is CabinLLMService and g.send_usage is True and g._settings.model == "gm"
    assert str(g._client.base_url).startswith("https://generativelanguage.googleapis.com/v1beta/openai")
    a = make_llm_service(conf(LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY="k", ANTHROPIC_MODEL="cm"))
    assert type(a) is CabinLLMService and a.send_usage is False and str(a._client.base_url).startswith("https://api.anthropic.com/v1")


# ── service behaviour over a mocked provider ─────────────────────
def sse(*chunks):
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


def delta(**d):
    return {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [{"index": 0, "delta": d}]}


def tc(**kw):
    return delta(tool_calls=[kw])


def service(handler, **kw):
    svc = CabinLLMService(api_key="k", base_url="http://x/v1", **kw)
    svc._client = AsyncOpenAI(api_key="k", base_url="http://x/v1", max_retries=0,
                              http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return svc


def ctx(*msgs):
    return LLMContext(list(msgs) or [{"role": "user", "content": "hi"}])


async def collect(svc, context=None):
    stream = await svc.get_chat_completions(context or ctx())
    return [c async for c in stream]


def tool_deltas(chunks):
    return [(c.choices[0].delta.tool_calls[0].index, c.choices[0].delta.tool_calls[0].id,
             getattr(c.choices[0].delta.tool_calls[0].function, "name", None),
             getattr(c.choices[0].delta.tool_calls[0].function, "arguments", None))
            for c in chunks if c.choices and c.choices[0].delta and c.choices[0].delta.tool_calls]


def test_chunks_without_index_or_id_are_indexed_and_identified():
    body = sse(tc(id="a", function={"name": "f", "arguments": '{"x"'}),
               tc(function={"arguments": ": 1}"}),
               tc(id="b", function={"name": "g", "arguments": "{}"}),
               tc(id="a", function={"arguments": " "}))
    chunks = asyncio.run(collect(service(lambda req: httpx.Response(200, content=body))))
    assert tool_deltas(chunks) == [(0, "a", "f", '{"x"'), (0, None, None, ": 1}"), (1, "b", "g", "{}"), (0, "a", None, " ")]


def test_a_call_without_an_id_gets_a_positional_one():
    body = sse(tc(function={"name": "f", "arguments": "{}"}), tc(function={"name": "g", "arguments": "{}"}, id="b"))
    chunks = asyncio.run(collect(service(lambda req: httpx.Response(200, content=body))))
    assert [(i, c) for i, c, *_ in tool_deltas(chunks)] == [(0, "call_0"), (1, "b")]


def test_several_calls_in_one_chunk_become_one_chunk_each():
    body = sse(delta(tool_calls=[{"index": 0, "id": "a", "function": {"name": "f", "arguments": "{}"}},
                                 {"index": 1, "id": "b", "function": {"name": "g", "arguments": "{}"}}]))
    chunks = asyncio.run(collect(service(lambda req: httpx.Response(200, content=body))))
    assert tool_deltas(chunks) == [(0, "a", "f", "{}"), (1, "b", "g", "{}")]


def test_indexed_calls_and_text_pass_through_untouched():
    body = sse(delta(content="Hi "), tc(index=0, id="a", function={"name": "get_", "arguments": ""}),
               tc(index=0, function={"name": "one", "arguments": "{}"}))
    chunks = asyncio.run(collect(service(lambda req: httpx.Response(200, content=body))))
    assert chunks[0].choices[0].delta.content == "Hi "
    assert tool_deltas(chunks) == [(0, "a", "get_", ""), (0, "a", "one", "{}")]


def test_stream_options_rejection_retries_once_without_it_and_is_remembered():
    bodies = []

    def handler(req):
        body = json.loads(req.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "Unknown parameter: stream_options.include_usage"}})
        return httpx.Response(200, content=sse(delta(content="ok")))
    svc = service(handler)
    chunks = asyncio.run(collect(svc))
    assert chunks[0].choices[0].delta.content == "ok"
    assert ["stream_options" in b for b in bodies] == [True, False] and svc.send_usage is False
    asyncio.run(collect(svc))
    assert ["stream_options" in b for b in bodies] == [True, False, False]


def test_other_bad_requests_are_not_retried_and_send_usage_false_drops_the_option():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(400, json={"error": {"message": "model not found"}})
    svc = service(handler)
    try:
        asyncio.run(collect(svc))
    except Exception as e:                                           # noqa: BLE001
        assert not rejects_stream_options(e)
    else:
        raise AssertionError("expected the 400 to surface")
    assert len(calls) == 1 and svc.send_usage is True
    quiet = service(lambda req: httpx.Response(200, content=sse(delta(content="ok"))), send_usage=False)
    seen = []
    quiet._client = service(lambda r: (seen.append(json.loads(r.content)), httpx.Response(200, content=sse(delta(content="ok"))))[1])._client
    asyncio.run(collect(quiet))
    assert "stream_options" not in seen[0]


def test_system_message_is_rebuilt_per_inference_and_replaces_a_leading_one():
    seen, n = [], iter(range(10))
    svc = service(lambda req: (seen.append(json.loads(req.content)["messages"]), httpx.Response(200, content=sse(delta(content="ok"))))[1],
                  system=lambda: {"role": "system", "content": f"S{next(n)}"})
    asyncio.run(collect(svc))
    asyncio.run(collect(svc, ctx({"role": "system", "content": "old"}, {"role": "user", "content": "hi"})))
    assert seen[0] == [{"role": "system", "content": "S0"}, {"role": "user", "content": "hi"}]
    assert seen[1] == [{"role": "system", "content": "S1"}, {"role": "user", "content": "hi"}]


def test_usage_without_a_total_is_completed_and_cost_is_kept():
    from openai.types import CompletionUsage
    svc = service(lambda req: httpx.Response(200))
    usage = CompletionUsage.model_construct(prompt_tokens=3, completion_tokens=None, cost=0.5)
    tokens = svc._token_usage(usage)
    assert (tokens.prompt_tokens, tokens.completion_tokens, tokens.total_tokens) == (3, 0, 3) and svc.usage_cost == 0.5
