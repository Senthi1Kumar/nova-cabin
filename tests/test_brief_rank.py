import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aio_helper import aio

from cabin.brief.items import Item, Judgement
from cabin.brief.judge import judge
from cabin.brief.rank import DEFAULT_WEIGHTS, parse_weights, rank, time_pressure
from cabin.guard.firewall import Flags, assess

NOW = datetime(2026, 3, 2, 7, 30, tzinfo=UTC)
MORNINGS = sorted((Path(__file__).parent / "fixtures" / "mornings").glob("m*.json"))


def test_rank_weights_and_time_pressure():
    soon = Item("soon", "calendar", "a", when=NOW + timedelta(minutes=30))
    mid = Item("mid", "calendar", "b", when=NOW + timedelta(minutes=130))
    far = Item("far", "calendar", "c", when=NOW + timedelta(hours=5))
    none = Item("none", "tasks", "d")
    assert time_pressure(soon, NOW, 20) == 1.0           # 30 <= 20 + 15
    assert time_pressure(far, NOW, 20) == 0.0
    assert 0 < time_pressure(mid, NOW, 20) < 1
    assert time_pressure(none, NOW, 20) == 0.0
    j = Judgement(0, 0, 0.0, 0.0)
    assert [i.id for i in rank([far, mid, soon], {i: j for i in ("soon", "mid", "far")}, NOW, 20)] == ["soon", "mid", "far"]
    hi = Judgement(3, 3, 1.0, 0.0)
    out = rank([soon, Item("m", "gmail", "m")], {"soon": j, "m": hi}, NOW, 20)
    assert out[0].id == "m"                              # 1.0 beats 0.25
    by_urg = rank([Item("u", "gmail", "u"), Item("i", "gmail", "i")],
                  {"u": Judgement(3, 0, 0, 0), "i": Judgement(0, 3, 0, 0)}, NOW, None, (0.1, 0.9, 0, 0))
    assert by_urg[0].id == "i"
    assert parse_weights("0.5, 0.2, 0.2, 0.1") == (0.5, 0.2, 0.2, 0.1)
    assert parse_weights("junk") == DEFAULT_WEIGHTS


def test_flagged_items_collapse_to_warning():
    ok = Item("ok", "gmail", "fine")
    bad1 = Item("b1", "gmail", "x", flags=Flags(0.9, 0.0, ("r",)))
    bad2 = Item("b2", "gmail", "y", flags=Flags(0.0, 0.7))
    sens = Item("s", "gmail", "z", sensitive="finance")
    j = {i: Judgement(2, 2, 0.5, 0.0) for i in ("ok", "b1", "b2", "s")}
    out = rank([bad1, ok, bad2, sens], j, NOW)
    assert [i.kind for i in out].count("warning") == 1
    assert out[-1].id == "b1" and out[-1].ref["warning_count"] == 2
    assert next(i for i in out if i.id == "s").kind == "sensitive"
    assert {i.id for i in out} == {"ok", "s", "b1"}


class LabelTS:
    available = True

    def __init__(self, labels):
        self.labels = labels

    async def ask(self, state, questions):
        lab = self.labels[state["title"]]
        return {"urgency": {"type": "score", "score": lab["u"], "probabilities": {}, "confidence": 1},
                "importance": {"type": "score", "score": lab["i"], "probabilities": {}, "confidence": 1},
                "needs_reply": {"type": "noul", "noul": lab["r"]},
                "before_next_stop": {"type": "noul", "noul": lab["b"]}}


@aio
async def test_fixture_top5_overlap_at_least_0_6():
    assert len(MORNINGS) == 30
    overlaps = []
    for path in MORNINGS:
        m = json.loads(path.read_text())
        now = datetime.fromisoformat(m["now"])
        items = [Item(r["id"], r["source"], r["title"], r["who"],
                      datetime.fromisoformat(r["when"]) if r["when"] else None, r["snippet"]) for r in m["items"]]
        for it, fl in zip(items, await assess([f"{i.title}\n{i.snippet}" for i in items], None), strict=True):
            it.flags = fl
        if path.stem in ("m01", "m02", "m03", "m04", "m05"):
            assert sum(i.kind == "warning" for i in items) == 4
        ts = LabelTS({r["title"]: r["label"] for r in m["items"]})
        j = await judge(items, ts, None, now)
        ranked = [i for i in rank(items, j, now, m["eta_min"]) if i.kind != "warning"]
        top = {i.id for i in ranked[:5]}
        overlaps.append(len(top & set(m["expected_top5"])) / 5)
    assert sum(overlaps) / len(overlaps) >= 0.6
    assert min(overlaps) >= 0.6


def test_time_pressure_rules_past_in_progress_all_day_and_mail():
    past = Item("p", "calendar", "a", when=NOW - timedelta(hours=2), end=NOW - timedelta(hours=1))
    running = Item("r", "calendar", "b", when=NOW - timedelta(minutes=30), end=NOW + timedelta(minutes=30))
    allday = Item("d", "calendar", "c", when=NOW.replace(hour=0), all_day=True)
    old_mail = Item("m", "gmail", "d", when=NOW - timedelta(hours=6))
    assert time_pressure(past, NOW, 20) == 0.0
    assert time_pressure(running, NOW, 20) == 1.0
    assert time_pressure(allday, NOW, 20) == 0.0
    assert time_pressure(old_mail, NOW, 20) == 0.0
    j = Judgement(1, 1, 0.0, 0.0)
    event = Item("e", "calendar", "e", when=NOW + timedelta(hours=2))
    out = rank([old_mail, event], {"m": j, "e": j}, NOW, 20)
    assert out[0].id == "e"


def test_time_only_prefers_upcoming_over_past():
    from cabin.brief.judge import time_only
    past = Item("p", "calendar", "a", when=NOW - timedelta(hours=2))
    soon = Item("s", "calendar", "b", when=NOW + timedelta(minutes=30))
    assert time_only(soon, NOW).urgency > time_only(past, NOW).urgency
