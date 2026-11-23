"""Characterization of the turn loop: history, errors, speech splitting, captions, tool messages, cancel.

Pins what the engine does today (items 1-11 and 14 of the plan's no-test list) so the same tests can run
against another LLM pipeline later through the ``brain`` fixture.
"""
import asyncio
import json

from respond_rig import ScriptedLLM, call, calls, needs_increment, run, said, text, tool_msgs

from cabin.engine import clean_for_speech


# ── 1. history trim and orphan tool pop ──────────────────────────
def _history(fillers, tools, tail):
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"f{i}"} for i in range(fillers)]
    msgs += [{"role": "tool", "tool_call_id": f"t{i}", "content": "{}"} for i in range(tools)]
    msgs += [{"role": "assistant" if i % 2 == 0 else "user", "content": f"x{i}"} for i in range(tail)]
    return msgs


def test_history_is_trimmed_to_history_and_orphan_tools_are_popped(brain):
    rig = brain(llm=ScriptedLLM([text("ok")]))
    rig.eng.messages = _history(30, 2, 15)          # new user message makes the window start on 2 tools
    run(rig.turn("hello there"))
    sent = rig.llm.seen[0][1:]
    assert sent[0]["role"] != "tool" and len(sent) == 16
    assert sent[-1] == {"role": "user", "content": "hello there"}
    assert rig.messages[-1] == {"role": "assistant", "content": "ok"}


def test_history_window_is_four_times_larger_with_memory(brain):
    rig = brain(llm=ScriptedLLM([text("ok")]), memory=True)
    rig.eng.messages = _history(200, 0, 0)
    run(rig.turn("hello there"))
    assert len(rig.llm.seen[0][1:]) == rig.eng.HISTORY * 4
    assert rig.recorded and rig.recorded[0][0] == rig.eng.HISTORY * 4 - 1


# ── 2. no LLM ────────────────────────────────────────────────────
def test_no_llm_toasts_and_goes_idle_without_recording(brain):
    rig = brain(llm=None, memory=True)
    run(rig.turn("hello there"))
    assert ("toast", "No LLM configured — add a key to .env") in rig.events
    assert rig.eng.state == "idle" and ("state", "idle") in rig.events
    assert rig.messages == [{"role": "user", "content": "hello there"}]
    assert rig.recorded == [] and rig.spoken == []


# ── 3. turn exception ────────────────────────────────────────────
def test_turn_exception_toasts_marks_error_cancels_speaker_and_idles(brain):
    rig = brain(llm=ScriptedLLM(RuntimeError("boom " + "x" * 300)), speak="hold", memory=True)

    async def go():
        await rig.turn("hello there")
        await asyncio.sleep(0)
        return rig.eng._speaker
    speaker = run(go())
    toast = rig.kinds("toast")[0][1]
    assert toast.startswith("RuntimeError: boom x") and len(toast) == len("RuntimeError: ") + 120
    assert rig.messages[-1] == {"role": "assistant", "content": "(error)"}
    if rig.kind == "engine":
        assert speaker.cancelled()
    assert rig.eng.state == "idle"
    assert rig.recorded                                   # memory still records the failed turn


# ── 4. MAX_ROUNDS exhausted with spoken text ─────────────────────
@needs_increment(3)
def test_rounds_exhausted_with_spoken_text_adds_no_merge_sentence(brain):
    rounds = [[text("Working on that for you now."), call("get_datetime", {"n": i})] for i in range(5)]
    rig = brain(llm=ScriptedLLM(*rounds), planner=True)
    run(rig.turn("set it to 20 degrees and find shopping centres"))
    assert len(rig.llm.seen) == rig.eng.MAX_ROUNDS
    assert rig.spoken and all("working on that" in s.lower() for s in rig.spoken)
    assert not any("set to" in s.lower() for s in rig.spoken)
    assert not any(m.get("content", "") and "Set to" in str(m["content"]) for m in rig.messages
                   if m["role"] == "assistant")


# ── 5. sentence boundary rules ───────────────────────────────────
def test_short_first_sentence_is_merged_with_the_next_and_tail_is_flushed(brain):
    rig = brain(llm=ScriptedLLM([text("Sure. "), text("Here is the answer you wanted. "), text("And more")]))
    run(rig.turn("hello there"))
    assert said(rig) == ["Sure. Here is the answer you wanted.", "And more"]


def test_long_sentence_without_boundary_is_cut_at_the_last_comma_after_220_chars(brain):
    long = "a" * 70 + ", " + "b" * 100 + ", " + "c" * 80
    rig = brain(llm=ScriptedLLM([text(long)]))
    run(rig.turn("hello there"))
    assert said(rig) == ["a" * 70 + ", " + "b" * 100 + ",", "c" * 80]


def test_comma_cut_needs_a_comma_after_position_60(brain):
    early = "a" * 10 + ", " + "b" * 230
    rig = brain(llm=ScriptedLLM([text(early)]))
    run(rig.turn("hello there"))
    assert said(rig) == [early]


def test_buffer_of_220_chars_or_less_is_not_cut(brain):
    s = "a" * 70 + ", " + "b" * 100 + ", " + "c" * 40
    rig = brain(llm=ScriptedLLM([text(s)]))
    run(rig.turn("hello there"))
    assert said(rig) == [s]


# ── 6. clean_for_speech on the emitted reply ─────────────────────
def test_reply_events_are_cleaned_of_markdown_and_urls(brain):
    rig = brain(llm=ScriptedLLM([text("**Bold** see [the site](http://x.com/a) "), text("https://y.com `code` ok.")]))
    run(rig.turn("hello there"))
    replies = [v for k, v in rig.events if k == "reply"]
    assert replies[-1] == "Bold see the site code ok."
    assert all(not any(c in r for c in "*`[]") and "http" not in r for r in replies)
    assert replies[-1] == clean_for_speech("**Bold** see [the site](http://x.com/a) https://y.com `code` ok.")


def test_reply_events_are_cumulative_and_first_chunk_is_left_stripped(brain):
    rig = brain(llm=ScriptedLLM([text("  Hi"), text(" there.")]))
    run(rig.turn("hello there"))
    assert [v for k, v in rig.events if k == "reply"] == ["Hi", "Hi there."]


# ── 7. held text with a tool call ────────────────────────────────
@needs_increment(2)
def test_held_text_with_a_tool_call_is_stored_and_spoken_once_in_history(brain):
    rig = brain(llm=ScriptedLLM([text("Let me look that up. "), call("get_datetime", id="c9")],
                                [text("It is noon.")]))
    run(rig.turn("what time is it"))
    first = next(m for m in rig.messages if m["role"] == "assistant" and m.get("tool_calls"))
    assert first["content"].strip() == "Let me look that up."
    # current behaviour; see report: held text is still flushed to the speaker when a tool call follows
    assert said(rig) == ["Let me look that up.", "It is noon."]


@needs_increment(4)
def test_held_text_without_tool_call_nudges_then_forces_the_rules_call(brain):
    schemas = [{"type": "function", "function": {"name": "find_places", "parameters": {}}}]
    rig = brain(llm=ScriptedLLM([text("I can't do that.")], [text("I can't do that.")], [text("Found one.")]),
                planner=True, schemas=schemas)
    run(rig.turn("find a coffee shop nearby"))
    assert [("Use a tool for this" in s) for s in rig.llm.systems] == [False, True, False]
    assert rig.tool_calls == [("find_places", {"query": "coffee"})]
    assert rig.spoken == ["Let me try that.", "Found one."]
    assert [m["role"] for m in rig.messages] == ["user", "assistant", "tool", "assistant"]


# ── 8. captions and state flips ──────────────────────────────────
@needs_increment(2)
def test_caption_and_state_flips_across_a_tool_round(brain):
    rig = brain(llm=ScriptedLLM([call("find_places", {"query": "x"})], [text("Found one nearby.")]),
                captions={"find_places": "Searching"})
    run(rig.turn("tell me something"))
    seq = [(k, v) for k, v in rig.events if k in ("caption", "state") and (k, v) != ("caption", "")]
    assert seq == [("caption", "Thinking"), ("state", "thinking"),
                   ("caption", "Searching"), ("state", "thinking"),
                   ("caption", "Thinking"),
                   ("state", "speaking"),
                   ("state", "idle")]


@needs_increment(2)
def test_unknown_tool_caption_is_working(brain):
    rig = brain(llm=ScriptedLLM([call("mystery")], [text("Found one nearby.")]))
    run(rig.turn("tell me something"))
    assert ("caption", "Working") in rig.events


@needs_increment(2)
def test_no_thinking_flip_when_already_speaking_during_a_tool_round(brain):
    rig = brain(llm=ScriptedLLM([text("One moment please. "), ("pause",), call("find_places", {"query": "x"})],
                                [text("Found one nearby.")]), captions={"find_places": "Searching"})
    run(rig.turn("tell me something"))
    after = rig.events[next(i for i, e in enumerate(rig.events) if e == ("caption", "Searching")):]
    assert ("state", "thinking") not in after and ("caption", "Thinking") not in after
    assert ("state", "idle") in after


# ── 9. vehicle / card / nav emits ────────────────────────────────
@needs_increment(2)
def test_card_cleared_at_turn_start_and_tool_card_nav_and_vehicle_emitted(brain):
    card, nav = {"kind": "places"}, {"route": 1}

    async def tools(name, args):
        return ({"ok": True}, card, nav) if name == "find_places" else ({"ok": True}, None, None)
    rig = brain(llm=ScriptedLLM([calls(("find_places", {"query": "x"}), ("set_climate", {"temperature_f": 70}))],
                                [text("Found one nearby.")]), run=tools)
    rig.eng.last_card = {"kind": "old"}
    run(rig.turn("tell me something"))
    cards = rig.kinds("card")
    assert cards[0] == ("card", None) and cards[1] == ("card", card)
    assert rig.eng.last_card == card and rig.eng.nav_open is True
    assert ("nav", nav) in rig.events
    assert any(k == "vehicle" and "cabin_temp_f" in v for k, v in rig.events)


def test_last_card_survives_a_turn_without_a_new_card(brain):
    rig = brain(llm=ScriptedLLM([text("Fine.")]))
    rig.eng.last_card = {"kind": "old"}
    run(rig.turn("hello there"))
    assert rig.kinds("card")[0] == ("card", None)
    assert rig.eng.last_card == {"kind": "old"}            # current behaviour; see report


@needs_increment(2)
def test_no_vehicle_emit_for_other_tools(brain):
    rig = brain(llm=ScriptedLLM([call("get_datetime")], [text("Done now.")]))
    run(rig.turn("tell me something"))
    assert rig.kinds("vehicle") == []


# ── 10. already_done tool message ────────────────────────────────
@needs_increment(3)
def test_repeat_of_a_rule_action_gets_the_already_done_tool_message(brain):
    rig = brain(llm=ScriptedLLM([call("set_climate", {"temperature_f": 68}, id="dup1")], [text("Done now.")]),
                planner=True)
    run(rig.turn("set the temperature to 20 degrees"))
    assert [c[0] for c in rig.tool_calls] == ["set_climate"]          # only the rule action ran
    assert tool_msgs(rig) == [{"role": "tool", "tool_call_id": "dup1",
                               "content": '{"ok": true, "already_done": true}'}]
    assert "Already done this turn, do not call again: set_climate {'temperature_f': 68}" in rig.llm.systems[0]


# ── 11. tool result cap and freshness ────────────────────────────
@needs_increment(2)
def test_tool_result_is_capped_at_6000_chars(brain):
    async def big(name, args):
        return {"blob": "x" * 9000}, None, None
    rig = brain(llm=ScriptedLLM([call("web_search")], [text("Done now.")]), run=big)
    run(rig.turn("tell me something"))
    content = tool_msgs(rig)[0]["content"]
    assert len(content) <= 6000
    body = json.loads(content)                     # still valid JSON after the cap
    assert body["truncated"] is True and "as_of" in body and body["partial"].startswith('{"blob": "xxx')


def test_capped_result_keeps_meta_and_handles_escaping():
    from cabin.tools import TOOL_RESULT_MAX, tool_result_json
    r = {"ok": False, "error": "partial", "as_of": "2026-01-01T00:00:00+05:30", "stale": True,
         "rows": ['"quoted" \\ \n' * 50] * 40}
    text = tool_result_json(r)
    body = json.loads(text)
    assert len(text) <= TOOL_RESULT_MAX and body["truncated"] is True
    assert body["ok"] is False and body["error"] == "partial" and body["stale"] is True and body["as_of"]
    assert tool_result_json({"ok": True}) == '{"ok": true}'


@needs_increment(2)
def test_small_tool_result_carries_as_of_and_no_stale_flag(brain):
    rig = brain(llm=ScriptedLLM([call("web_search")], [text("Done now.")]))
    run(rig.turn("tell me something"))
    body = json.loads(tool_msgs(rig)[0]["content"])
    assert body["ok"] is True and "as_of" in body and "stale" not in body


@needs_increment(2)
def test_old_tool_result_is_labelled_stale(brain):
    async def old(name, args):
        return {"ok": True, "as_of": "2000-01-01T00:00:00+00:00"}, None, None
    rig = brain(llm=ScriptedLLM([call("web_search")], [text("Done now.")]), run=old)
    run(rig.turn("tell me something"))
    body = json.loads(tool_msgs(rig)[0]["content"])
    assert body["as_of"] == "2000-01-01T00:00:00+00:00" and body["stale"] is True


# ── 14. cancel during tool execution ─────────────────────────────
@needs_increment(2)
def test_cancel_during_tool_execution_leaves_calls_then_interrupted_note(brain):
    started = asyncio.Event()

    async def hang(name, args):
        started.set()
        await asyncio.sleep(3600)
    rig = brain(llm=ScriptedLLM([call("find_places", {"query": "x"}, id="c1")]), run=hang, memory=True)

    async def go():
        await rig.ready()
        rig.eng.submit_text("tell me something")
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.sleep(0.1)
        await rig.eng._cancel_turn()
        await asyncio.sleep(0)
    run(go())
    roles = [m["role"] for m in rig.messages]
    assert rig.messages[1]["tool_calls"][0]["id"] == "c1" and rig.messages[1]["content"] is None
    assert rig.messages[-1] == {"role": "assistant", "content": "(interrupted by the driver)"}
    # the engine loop leaves the call unanswered; the Pipecat loop settles it as CANCELLED so the next request is valid
    assert [m["content"] for m in tool_msgs(rig)] in ([], ["CANCELLED"])
    assert roles == (["user", "assistant", "assistant"] if rig.kind == "engine" else ["user", "assistant", "tool", "assistant"])
    assert rig.eng.state == "thinking"                  # current behaviour; see report: cancel does not idle the state
    assert rig.recorded and rig.eng._turn is None


def test_cancel_while_speaking_replaces_reply_with_what_was_heard(brain):
    rig = brain(llm=ScriptedLLM([text("First sentence is here. Second one follows.")]), speak="hold")

    async def go():
        await rig.ready()
        rig.eng.submit_text("hello there")
        for _ in range(200):
            await asyncio.sleep(0.01)
            if rig.spoken:
                break
        rig.eng._spoken = "First sentence is here."
        await rig.eng._cancel_turn()
    run(go())
    assert rig.messages[-1] == {"role": "assistant", "content": "First sentence is here. …(interrupted by the driver)"}


# ── entry points ─────────────────────────────────────────────────
@needs_increment(2)
def test_respond_and_submit_text_produce_the_same_history(brain):
    out = []
    for entry in ("submit_text", "respond"):
        rig = brain(llm=ScriptedLLM([call("get_datetime", id="c1")], [text("It is noon.")]))
        run(rig.turn("tell me something", entry=entry))
        out.append([{k: v for k, v in m.items()} for m in rig.messages if m["role"] != "tool"])
    assert out[0] == out[1]
