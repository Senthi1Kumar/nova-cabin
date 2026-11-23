"""``short_tts`` thermal step: the spoken reply stops at the sentence that reaches the word limit, on both turn loops."""
import asyncio
import logging

from respond_rig import ScriptedLLM, run, said, text

from cabin.brain.short_tts import ShortTTS, active_limit, short_tts_gate, word_count

REPLY = ("The first sentence has six words. The second sentence also has six. "
         "The third sentence here has six. The fourth sentence closes it all.")
S = ["The first sentence has six words.", "The second sentence also has six.",
     "The third sentence here has six.", "The fourth sentence closes it all."]


def heat(rig, limit=8, on=True):
    rig.eng.thermal_flags = {"short_tts": on}
    rig.eng.short_tts_max_words = limit


def full_reply(rig):
    return [m for m in rig.messages if m["role"] == "assistant"][-1]["content"].strip()


# ── pure function ────────────────────────────────────────────────
def test_word_count_ignores_bare_punctuation():
    assert word_count("Turn left — now, please!") == 4
    assert word_count("") == 0 and word_count(" ** ") == 0


def test_gate_without_a_limit_speaks_everything_and_counts():
    assert short_tts_gate("one two three", 0, None) == (True, 3)
    assert short_tts_gate("one two three", 50, 0) == (True, 53)


def test_gate_always_speaks_the_first_sentence_even_when_longer_than_the_limit():
    assert short_tts_gate("a b c d e f g h i j", 0, 3) == (True, 10)


def test_gate_speaks_the_sentence_that_reaches_the_limit_and_nothing_after_it():
    assert short_tts_gate("a b c d", 4, 6) == (True, 8)
    assert short_tts_gate("a b c d", 6, 6) == (False, 6)
    assert short_tts_gate("a b c d", 8, 6) == (False, 8)


def test_short_tts_state_cuts_once_and_resets_per_turn(caplog):
    st = ShortTTS()
    with caplog.at_level(logging.INFO, logger="short_tts"):
        assert [st.admit(s, 8) for s in S] == [True, True, False, False]
    assert [r.getMessage() for r in caplog.records] == ["short_tts cut after 12 words"]
    st.reset()
    assert st.admit(S[2], 8) is True


def test_active_limit_follows_the_engine_flag():
    class E:
        thermal_flags = {"short_tts": True}
        short_tts_max_words = 12
    e = E()
    assert active_limit(e) == 12
    e.thermal_flags = {"short_tts": False}
    assert active_limit(e) is None
    assert active_limit(object()) is None


# ── both turn loops ──────────────────────────────────────────────
def test_cool_speaks_the_full_reply(brain):
    rig = brain(llm=ScriptedLLM([text(REPLY)]))
    run(rig.turn("tell me something"))
    assert said(rig) == S


def test_hot_cuts_the_spoken_reply_at_the_sentence_boundary(brain, caplog):
    rig = brain(llm=ScriptedLLM([text(REPLY)]))
    heat(rig, 8)
    with caplog.at_level(logging.INFO, logger="short_tts"):
        run(rig.turn("tell me something"))
    assert said(rig) == S[:2]
    assert [r.getMessage() for r in caplog.records] == ["short_tts cut after 12 words"]


def test_hot_reply_events_and_history_keep_the_full_text(brain):
    rig = brain(llm=ScriptedLLM([text(REPLY)]))
    heat(rig, 8)
    run(rig.turn("tell me something"))
    assert said(rig) == S[:2]
    replies = [v for k, v in rig.events if k == "reply"]
    assert replies[-1] == REPLY
    assert full_reply(rig) == REPLY


def test_hot_first_long_sentence_is_still_spoken(brain):
    rig = brain(llm=ScriptedLLM([text(REPLY)]))
    heat(rig, 3)
    run(rig.turn("tell me something"))
    assert said(rig) == S[:1]
    assert full_reply(rig) == REPLY


def test_hot_reply_within_the_limit_is_not_cut(brain, caplog):
    rig = brain(llm=ScriptedLLM([text(S[0] + " " + S[1])]))
    heat(rig, 12)
    with caplog.at_level(logging.INFO, logger="short_tts"):
        run(rig.turn("tell me something"))
    assert said(rig) == S[:2]
    assert not caplog.records


def test_out_of_turn_speech_is_never_shortened_while_hot(brain):
    rig = brain(llm=ScriptedLLM([text("Hello there, driver.")]))
    heat(rig, 3)
    eng = rig.eng
    line = "Your payment of twelve dollars is ready. Say the four digit code to confirm it now."

    async def go():
        await rig.ready()
        q = asyncio.Queue()
        q.put_nowait(line)
        q.put_nowait(None)
        await eng._speak_loop(q)
    run(go())
    assert said(rig) == [line]


def test_flag_toggling_between_turns(brain):
    rig = brain(llm=ScriptedLLM([text(REPLY)]))

    async def go():
        heat(rig, 8)
        await rig.turn("first question")
        hot = said(rig)[:]
        rig.spoken.clear()
        heat(rig, 8, on=False)
        await rig.turn("second question")
        cool = said(rig)[:]
        rig.spoken.clear()
        heat(rig, 8)
        await rig.turn("third question")
        return hot, cool, said(rig)[:]
    hot, cool, hot_again = run(go())
    assert hot == S[:2] and cool == S and hot_again == S[:2]


def test_flag_engaged_mid_reply_counts_what_was_already_spoken(brain):
    rig = brain(llm=ScriptedLLM([text(S[0] + " "), ("pause",), text(S[1] + " "), ("pause",), text(S[2] + " " + S[3])]))

    def tap(kind, value):
        if kind == "reply" and value and S[1] in value:
            heat(rig, 8)
    rig.eng.event_taps.append(tap)
    run(rig.turn("tell me something"))
    assert said(rig)[0] == S[0] and S[3] not in said(rig)
    assert full_reply(rig).count("sentence") == 4
