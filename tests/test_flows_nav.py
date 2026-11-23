"""Navigation confirm flow on the Pipecat brain: ask_destination -> confirm_place -> route."""
import asyncio
import time

from flows_rig import FlowRig, until
from respond_rig import ScriptedLLM, call, run, said, text

from cabin.flows.runtime import flows_enabled


def go(coro_fn, rig):
    async def body():
        await rig.ready()
        await coro_fn(rig)
    run(body())


def test_model_enters_confirm_then_yes_routes_without_the_model():
    llm = ScriptedLLM([call("confirm_navigation", {"destination": "sfo airport"})], [text("Navigate to Sfo Airport?")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("take me to the airport but ask me first")
        assert r.nodes() == ["free", "confirm_place"] and r.rt.flow is not None
        assert {"confirm_destination", "change_destination", "cancel_navigation", "get_weather"} <= set(r.tool_names())
        asked = len(llm.seen)
        await r.say("yes")
        assert len(llm.seen) == asked                       # the yes never reached the model
        assert r.nodes() == ["free", "confirm_place", "route", "free"]
    go(body, rig)
    assert rig.nav_started == ["Sfo Airport"]
    assert rig.rt.flow is None
    assert any(k == "nav" for k, _ in rig.rig.events)


def test_ask_destination_set_destination_confirm_by_function_calls():
    llm = ScriptedLLM([call("confirm_navigation", {})], [text("Where to?")],
                      [call("set_destination", {"destination": "pier 39"})], [text("Navigate to Pier 39?")],
                      [call("confirm_destination", {})], [text("Starting navigation.")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("navigate somewhere")
        assert r.nodes() == ["free", "ask_destination"]
        await r.say("pier 39")
        assert r.nodes() == ["free", "ask_destination", "confirm_place"]
        await r.say("yeah that one please")
        assert r.nodes() == ["free", "ask_destination", "confirm_place", "route", "free"]
    go(body, rig)
    assert rig.nav_started == ["Pier 39"]


def test_no_cancels_and_nothing_starts():
    llm = ScriptedLLM([call("confirm_navigation", {"destination": "sfo"})], [text("Navigate to Sfo?")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("ask me before going to sfo")
        await r.say("no thanks")
        assert r.nodes() == ["free", "confirm_place", "free"]
    go(body, rig)
    assert rig.nav_started == [] and rig.rt.flow is None


def test_unknown_place_leaves_free_conversation():
    llm = ScriptedLLM([call("confirm_navigation", {"destination": "nowhere land"})], [text("I can't find that.")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("ask me before going to nowhere land")
        assert r.nodes() == ["free"] and r.rt.flow is None
    go(body, rig)


def test_free_tools_run_through_the_toolbox_while_in_a_flow():
    llm = ScriptedLLM([call("confirm_navigation", {"destination": "sfo"})], [text("Navigate to Sfo?")],
                      [call("get_weather", {"location": "sfo"})], [text("Sunny.")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("ask me before going to sfo")
        await r.say("what is the weather there")
        assert r.nodes() == ["free", "confirm_place"]        # still confirming
        assert r.rig.tool_calls == [("get_weather", {"location": "sfo"})]
    go(body, rig)


def test_stale_confirmation_is_dropped():
    llm = ScriptedLLM([text("Fine.")])
    rig = FlowRig(llm)

    async def body(r):
        from cabin.flows.nav import NavFlow
        flow = NavFlow(r.rt, {"name": "Cafe", "lat": 1.0, "lon": 2.0})
        await flow.start()
        flow.entered = time.monotonic() - 60
        await r.say("yes")                                   # too late: a normal turn
        assert r.rt.flow is None and r.nav_started == []
    go(body, rig)


def test_flag_needs_the_pipecat_loop():
    from cabin.config import Settings
    assert not flows_enabled(Settings(raw={"FLOWS_ENABLED": "true"}))
    assert not flows_enabled(Settings(raw={"LLM_PIPELINE": "pipecat"}))
    assert flows_enabled(Settings(raw={"FLOWS_ENABLED": "true", "LLM_PIPELINE": "pipecat"}))


def _paid_cart():
    return {"lines": [{"item_id": "i1", "name": "Latte", "qty": 1, "unit_price": 4.0, "options": {}}],
            "total": 4.0, "currency": "USD",
            "place": {"id": "p_cafe", "name": "Blue Bottle", "lat": 37.78, "lon": -122.41, "address": "66 Mint St"}}


def _paid(r):
    async def pay():
        r.pay.known_merchant = lambda _id: True
        await r.pay.begin(_paid_cart())
        await r.say("approve")
        await until(lambda: r.rt.node == "confirm_place", 10)
    return pay()


def test_the_receipt_offer_is_a_flow_and_yes_starts_the_route():
    rig = FlowRig(ScriptedLLM([text("The model must not be asked.")]), payment=True, PAY_SIM_STEP_S="0.01")

    async def body(r):
        await _paid(r)
        await until(lambda: r.pay._drive is None)                 # the old yes/no intercept is not armed
        assert r.nodes()[-4:] == ["capture", "receipt", "free", "confirm_place"]
        assert any(k == "ask" and v["kind"] == "drive_there" for k, v in r.rig.events)
        await r.say("yes")
        assert r.nodes()[-3:] == ["confirm_place", "route", "free"]
    go(body, rig)
    assert rig.nav_started == ["Blue Bottle"] and rig.llm.seen == []


def test_the_receipt_button_confirms_the_drive():
    rig = FlowRig(ScriptedLLM([text("x")]), payment=True, PAY_SIM_STEP_S="0.01")

    async def body(r):
        await _paid(r)
        await r.eng.action_handlers["drive_there"]({})
        assert r.nodes()[-2:] == ["route", "free"]
    go(body, rig)
    assert rig.nav_started == ["Blue Bottle"]


def test_the_receipt_offer_declined_by_no_starts_nothing():
    rig = FlowRig(ScriptedLLM([text("x")]), payment=True, PAY_SIM_STEP_S="0.01")

    async def body(r):
        await _paid(r)
        await r.say("no")
        assert r.nodes()[-2:] == ["confirm_place", "free"]
    go(body, rig)
    assert rig.nav_started == []


def test_the_node_guidance_reaches_the_system_message():
    llm = ScriptedLLM([call("confirm_navigation", {"destination": "sfo"})], [text("Navigate to Sfo?")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("ask me before going to sfo")
    go(body, rig)
    assert "Navigation: ask the driver" in llm.systems[-1] and "Sfo" in llm.systems[-1]
    assert "Navigation:" not in llm.systems[0]


def test_a_tool_added_later_is_offered_on_the_current_node():
    llm = ScriptedLLM([text("ok")], [text("ok")])
    rig = FlowRig(llm)

    async def body(r):
        await r.say("hello")
        r.eng.tools.schemas.append({"type": "function", "function": {
            "name": "late_tool", "description": "x", "parameters": {"type": "object", "properties": {}}}})
        await r.say("hello again")
        await r.say("and again")
    go(body, rig)
    assert "late_tool" not in [t["function"]["name"] for t in llm.tools_seen[0]]
    assert "late_tool" in [t["function"]["name"] for t in llm.tools_seen[-1]]


def test_the_receipt_offer_takes_a_natural_yes():
    rig = FlowRig(ScriptedLLM([text("The model must not be asked.")]), payment=True, PAY_SIM_STEP_S="0.01")

    async def body(r):
        await _paid(r)
        await r.say("Yes, of course.")                       # heard on the Pi after a paid order
        assert r.nodes()[-3:] == ["confirm_place", "route", "free"]
    go(body, rig)
    assert rig.nav_started == ["Blue Bottle"] and rig.llm.seen == []


def test_the_receipt_offer_takes_a_natural_no():
    rig = FlowRig(ScriptedLLM([text("x")]), payment=True, PAY_SIM_STEP_S="0.01")

    async def body(r):
        await _paid(r)
        await r.say("No, not now thanks.")
        assert r.nodes()[-2:] == ["confirm_place", "free"]
    go(body, rig)
    assert rig.nav_started == []
