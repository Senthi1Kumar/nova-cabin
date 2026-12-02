from datetime import UTC, datetime, timedelta

from aio_helper import aio

from cabin.brief.items import Item
from cabin.brief.judge import judge
from cabin.typesafe import TypeSafeError

NOW = datetime(2026, 3, 2, 7, 30, tzinfo=UTC)


def _items():
    return [Item("a", "gmail", "Deck", "Priya", NOW, "mail me at priya.n@example.com"),
            Item("b", "calendar", "Board sync", "Tom", NOW + timedelta(minutes=30), ""),
            Item("c", "tasks", "File form", "", None, "")]


class FakeTS:
    available = True

    def __init__(self, fail=False):
        self.states, self.fail = [], fail

    async def ask(self, state, questions):
        self.states.append((state, questions))
        if self.fail:
            raise TypeSafeError("down")
        return {"urgency": {"type": "score", "score": 2.0, "probabilities": {}, "confidence": 0.9},
                "importance": {"type": "score", "score": 3, "probabilities": {}, "confidence": 0.9},
                "needs_reply": {"type": "noul", "noul": 0.8}, "before_next_stop": {"type": "noul", "noul": 0.1}}


class FakeLLM:
    def __init__(self, text=None, fail=False):
        self.text, self.fail, self.n = text, fail, 0

    async def stream(self, messages, tools=None):
        self.n += 1
        if self.fail:
            raise RuntimeError("llm down")
        yield ("text", self.text)
        yield ("done", "stop")


@aio
async def test_judge_one_request_per_item_redacted_state():
    ts = FakeTS()
    out = await judge(_items(), ts, None, NOW)
    assert len(ts.states) == 3
    state, qs = ts.states[0]
    assert set(state) == {"source", "who", "when_local", "title", "snippet"}
    assert "priya.n@example.com" not in str(state)
    assert qs["urgency"]["criteria"] == ["can wait", "this week", "today", "within the hour"]
    assert qs["importance"]["criteria"] == ["noise", "low", "normal", "high"]
    assert qs["needs_reply"]["type"] == "noul"
    j = out["a"]
    assert (j.urgency, j.importance, j.needs_reply, j.before_next_stop) == (2, 3, 0.8, 0.1)


@aio
async def test_judge_falls_back_to_llm_then_time():
    llm = FakeLLM('{"urgency": 3, "importance": 1, "needs_reply": 0.4, "before_next_stop": 1}')
    out = await judge(_items(), FakeTS(fail=True), llm, NOW)
    assert llm.n == 3 and out["b"].urgency == 3 and out["b"].importance == 1 and out["b"].needs_reply == 0.4
    out = await judge(_items(), None, FakeLLM(fail=True), NOW)
    assert out["b"].urgency == 3 and out["c"].urgency == 1      # b starts in 30 min; c has no time
    out = await judge(_items(), FakeTS(fail=True), FakeLLM("not json"), NOW)
    assert set(out) == {"a", "b", "c"}


@aio
async def test_judge_skips_flagged_items():
    from cabin.guard.firewall import Flags
    ts = FakeTS()
    bad = Item("x", "gmail", "evil", flags=Flags(0.9, 0.0))
    out = await judge([bad, Item("y", "gmail", "ok")], ts, None, NOW)
    assert len(ts.states) == 1 and set(out) == {"x", "y"}
