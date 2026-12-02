"""PII redaction on every cloud call: placeholders out, real values back in."""
import asyncio
import json
import sys
from pathlib import Path
from typing import ClassVar

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cabin.guard import get_redactor, pii_enabled
from cabin.guard.pii import Redactor
from cabin.llm import ChatClient

sys.path.insert(0, str(Path(__file__).parent))


def test_redact_restore_round_trip():
    r = Redactor()
    text = ("Mail jo.doe@example.com, call +1 415 555 0132 or 415-555-0199, card 4111 1111 1111 1111, "
            "ship to 221 Baker Street please")
    out = r.redact(text)
    for raw in ("jo.doe@example.com", "415 555 0132", "415-555-0199", "4111", "221 Baker"):
        assert raw not in out
    for ph in ("<EMAIL_1>", "<PHONE_1>", "<PHONE_2>", "<CARD_1>", "<ADDR_1>"):
        assert ph in out
    assert r.restore(out) == text


def test_same_value_same_placeholder():
    r = Redactor()
    a = r.redact("x a@b.co y")
    b = r.redact("again A@B.co and c@d.io")
    assert a == "x <EMAIL_1> y"
    assert b == "again <EMAIL_1> and <EMAIL_2>"


def test_luhn_only_cards():
    r = Redactor()
    assert r.redact("4111 1111 1111 1111") == "<CARD_1>"
    assert r.redact("4111-1111-1111-1111") == "<CARD_1>"
    assert r.redact("1234567890123456") == "1234567890123456"
    assert r.redact("order 4111 1111 1111 1112 shipped") == "order 4111 1111 1111 1112 shipped"


def test_names_and_merchants_are_not_redacted():
    r = Redactor()
    assert r.redact("Priya at Blue Bottle Coffee") == "Priya at Blue Bottle Coffee"


def test_disabled_is_passthrough():
    r = Redactor(enabled=False)
    assert r.redact("a@b.co") == "a@b.co"
    assert r.restore("<EMAIL_1>") == "<EMAIL_1>"


def test_pii_enabled_reads_config():
    from cabin.config import Settings
    try:
        assert pii_enabled(Settings({"PII_FILTER": "off"})) is False
        assert get_redactor().enabled is False
        assert pii_enabled(Settings({})) is True
        assert get_redactor().enabled is True
    finally:
        get_redactor().enabled = True


def test_stream_restorer_handles_split_placeholder():
    r = Redactor()
    r.redact("a@b.co")
    rs = r.stream_restorer()
    out = rs("Mail <EMA") + rs("IL_1> now")
    assert out == "Mail a@b.co now"
    assert rs("lone <EMA") == "lone "
    assert rs.flush() == "<EMA"


def test_coarse_coords():
    assert Redactor and __import__("cabin.guard", fromlist=["x"]).coarse_coords(12.34567, 77.98765) == (12.35, 77.99)


def test_redact_messages_covers_every_role_and_part():
    r = Redactor()
    msgs = [{"role": "system", "content": "owner a@b.co"},
            {"role": "user", "content": [{"type": "text", "text": "call 415-555-0199"}, {"type": "image_url"}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "f", "arguments": '{"to": "a@b.co"}'}}]},
            {"role": "tool", "content": '{"addr": "221 Baker Street"}'}]
    out = json.dumps(r.redact_messages(msgs))
    for raw in ("a@b.co", "415-555-0199", "221 Baker"):
        assert raw not in out
    assert msgs[0]["content"] == "owner a@b.co"


SSE = (b'data: {"choices":[{"delta":{"content":"Mail <EMA"}}]}\n\n'
       b'data: {"choices":[{"delta":{"content":"IL_1> now"}}]}\n\n'
       b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"send","arguments":"{\\"to\\": \\"<EMAIL_1>\\"}"}}]}}]}\n\n'
       b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
       b"data: [DONE]\n\n")


def test_chat_client_sends_redacted_and_streams_restored():
    get_redactor().reset()
    seen = []

    def handler(req):
        seen.append(req.content.decode())
        return httpx.Response(200, content=SSE)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    c = ChatClient(http, {"provider": "openai", "label": "X", "base_url": "http://x", "api_key": "k", "model": "m"})

    async def go():
        return [ev async for ev in c.stream([{"role": "user", "content": "write to a@b.co"}])]
    evs = asyncio.run(go())
    assert "a@b.co" not in seen[0] and "<EMAIL_1>" in seen[0]
    assert "".join(e[1] for e in evs if e[0] == "text") == "Mail a@b.co now"
    calls = next(e[1] for e in evs if e[0] == "tool_calls")
    assert json.loads(calls[0]["arguments"]) == {"to": "a@b.co"}


class _Echo(BaseChatModel):
    seen: ClassVar[list] = []

    @property
    def _llm_type(self) -> str:
        return "echo"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        self.seen.append([m.content for m in messages])
        msg = AIMessage(content=f"sure: {messages[-1].content}",
                        tool_calls=[{"name": "send", "args": {"to": "<EMAIL_1>"}, "id": "c1", "type": "tool_call"}])
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_lc_model_wrapper_redacts_input_restores_output():
    from cabin.agents.lc.models import redacting
    get_redactor().reset()
    _Echo.seen = []
    model = redacting(_Echo)()
    out = model.invoke([HumanMessage("mail a@b.co")])
    assert model.seen == [["mail <EMAIL_1>"]]
    assert out.content == "sure: mail a@b.co"
    assert out.tool_calls[0]["args"] == {"to": "a@b.co"}
    out = asyncio.run(model.ainvoke([HumanMessage("again a@b.co")]))
    assert model.seen[-1] == ["again <EMAIL_1>"] and out.content == "sure: again a@b.co"


def test_pipecat_llm_params_redacted_and_text_restored():
    from openai._types import NOT_GIVEN
    from pipecat.frames.frames import LLMTextFrame
    from test_llm_pipeline_providers import chunk, one_round, run, settings

    from cabin.pipeline.llm_service import make_llm_service

    red = get_redactor()
    red.reset()
    svc = make_llm_service(settings("openai"), system=lambda: {"role": "system", "content": "owner a@b.co"})
    params = svc.build_chat_completion_params({"messages": [
        {"role": "user", "content": "call 415-555-0199"},
        {"role": "assistant", "content": [{"type": "text", "text": "ok a@b.co"}]}],
        "tools": NOT_GIVEN, "tool_choice": NOT_GIVEN})
    dumped = json.dumps(params["messages"])
    assert "a@b.co" not in dumped and "415-555-0199" not in dumped
    assert "<EMAIL_1>" in dumped and "<PHONE_1>" in dumped

    frames, _seen, _svc, _called = run(one_round("openai", [chunk(content="Mail <EMA"), chunk(content="IL_1> now")]))
    assert "".join(f.text for f in frames if isinstance(f, LLMTextFrame)) == "Mail a@b.co now"

    call = [chunk(tool_calls=[{"index": 0, "id": "call_a", "type": "function",
                               "function": {"name": "send", "arguments": '{"to": "<EMAIL_1>", "n": ["<PHONE_1>"]}'}}])]
    _f, _s, _v, called = run(one_round("openai", call))
    assert called == [("send", {"to": "a@b.co", "n": ["415-555-0199"]})]
    red.reset()


def test_unknown_placeholder_never_spoken_raw():
    r = Redactor()
    r.redact("a@b.co")
    assert r.restore("to <EMAIL_1> and <EMAIL_7>, <PHONE_2>, <CARD_1>, <ADDR_3>") == (
        "to a@b.co and that email, that number, that card, that address")
    rs = r.stream_restorer()
    assert rs("see <PHO") + rs("NE_9> ok") == "see that number ok"


def test_reset_clears_mapping():
    r = Redactor()
    assert r.redact("a@b.co") == "<EMAIL_1>"
    r.reset()
    assert r.restore("<EMAIL_1>") == "that email"
    assert r.redact("c@d.io") == "<EMAIL_1>"
    assert r.restore("<EMAIL_1>") == "c@d.io"
    get_redactor().reset()


def test_stream_restorer_flushes_partial_tail_at_end():
    rs = Redactor().stream_restorer()
    assert rs("Mail <EMA") == "Mail "
    assert rs.flush() == "<EMA"
    assert rs.flush() == ""


def test_stream_restorer_does_not_delay_plain_less_than():
    rs = Redactor().stream_restorer()
    assert rs("a < b") == "a < b"
    assert rs("if x<y then") == "if x<y then"


def test_tool_arguments_split_across_deltas_restored():
    get_redactor().reset()
    get_redactor().redact("write a@b.co")
    d = [{"index": 0, "id": "c1", "function": {"name": "send", "arguments": '{"to": "<EMA'}}]
    parts = [d, [{"index": 0, "function": {"arguments": 'IL_1'}}], [{"index": 0, "function": {"arguments": '>"}'}}]]
    body = "".join(f"data: {json.dumps({'choices': [{'delta': {'tool_calls': p}}]})}\n\n" for p in parts)
    body += 'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n'
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body.encode())))
    c = ChatClient(http, {"provider": "openai", "label": "X", "base_url": "http://x", "api_key": "k", "model": "m"})

    async def go():
        return [ev async for ev in c.stream([{"role": "user", "content": "hi"}])]
    calls = next(e[1] for e in asyncio.run(go()) if e[0] == "tool_calls")
    assert json.loads(calls[0]["arguments"]) == {"to": "a@b.co"}
    get_redactor().reset()
