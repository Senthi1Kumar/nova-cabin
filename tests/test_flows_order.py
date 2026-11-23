"""Ordering flow on the Pipecat brain: browse -> cart -> checkout, then the payment flow takes over."""
import json

from flows_rig import FlowRig, until
from respond_rig import ScriptedLLM, call, calls, run, said, text

from cabin.config import Settings
from cabin.flows.order import OrderFlow
from cabin.flows.nav import NavFlow
from cabin.flows.pay import PaymentFlow
from cabin.flows.runtime import flows_enabled


def rig(llm, **kw):
    return FlowRig(llm, shop=True, payment=True, PAY_SIM_STEP_S="0.01", **kw)


def go(r, body):
    async def main():
        await r.ready()
        r.seed_menu()
        await body(r)
    run(main())


def cart_names(r):
    cart = r.eng.shop.cart
    return [ln.name for ln in cart.lines] if cart else []


def tool_results(r):
    out = []
    for m in r.eng.messages:
        if m["role"] == "tool":
            try:
                out.append(json.loads(m["content"]))
            except (TypeError, ValueError):
                out.append({"raw": m["content"]})
    return out


# ── the path ─────────────────────────────────────────────────────
def test_find_open_add_walk_browse_then_cart():
    llm = ScriptedLLM([call("shop_find_places", {"category": "food"})], [text("Spice Garden is close.")],
                      [call("shop_open_place", {"place_id": "p_spice"})], [text("Dosa, idli, samosa.")],
                      [call("shop_add_to_cart", {"item_id": "Masala Dosa"})], [text("Added the masala dosa.")])
    r = rig(llm)

    async def body(r):
        await r.say("find me some food")
        assert r.nodes() == ["free", "browse"] and isinstance(r.rt.flow, OrderFlow)
        await r.say("open the first one")
        assert r.nodes() == ["free", "browse"]                      # a menu is still browsing
        await r.say("one masala dosa")
        assert r.nodes() == ["free", "browse", "cart"]
        assert cart_names(r) == ["Masala Dosa"]
        assert {"start_checkout", "cancel_order", "shop_add_to_cart", "get_weather"} <= set(r.tool_names())
    go(r, body)


def test_checkout_reads_the_cart_back_then_yes_hands_over_to_payment_without_the_model():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Masala Dosa", "qty": 2})], [text("Two dosas.")],
                      [call("start_checkout", {})], [text("Two masala dosas, 27.97 dollars. Shall I go ahead?")])
    r = rig(llm)

    async def body(r):
        await r.say("two masala dosas")
        await r.say("that's all, let me pay")
        assert r.nodes() == ["free", "cart", "checkout"]
        assert "2 x Masala Dosa" in llm.systems[-1] and "total" in llm.systems[-1]
        assert "never say it is placed" in llm.systems[-1]
        asked = len(llm.seen)
        await r.say("yes")
        assert len(llm.seen) == asked                               # the yes never reached the model
        assert isinstance(r.rt.flow, PaymentFlow) and r.pay.co is not None
        assert r.nodes()[-2:] == ["checkout", "review"]
        assert r.pay.co.cart["lines"][0]["qty"] == 2
        assert r.pay.co.cart["place"]["name"] == "Spice Garden"
    go(r, body)


def test_model_yes_through_shop_request_checkout_also_hands_over():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")],
                      [call("shop_request_checkout", {})], [text("One idli, 9.67 dollars. Go ahead?")],
                      [call("shop_request_checkout", {})], [text("Your total is on screen. Say approve.")])
    r = rig(llm)

    async def body(r):
        await r.say("an idli")
        await r.say("pay for it")
        assert r.nodes()[-1] == "checkout" and r.pay.co is None     # a request to pay reads back first
        await r.say("go ahead please then")                         # not a plain yes: the model decides
        assert isinstance(r.rt.flow, PaymentFlow) and r.pay.co is not None
        assert "not placed" in str(tool_results(r)[-1]["instruction"])
    go(r, body)


def test_no_or_change_at_checkout_returns_to_cart_with_the_cart_kept():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")],
                      [call("start_checkout", {})], [text("One idli. Go ahead?")])
    r = rig(llm)

    async def body(r):
        await r.say("an idli")
        await r.say("check out")
        await r.say("no")
        assert r.nodes()[-2:] == ["checkout", "cart"] and cart_names(r) == ["Idli"]
        assert r.pay.co is None and isinstance(r.rt.flow, OrderFlow)
        await r.say("check out")                                    # the model again reads it back
        await r.say("change it")
        assert r.nodes()[-1] == "cart"
    go(r, body)


def test_cancel_anywhere_keeps_the_cart_and_charges_nothing():
    for at in ("browse", "cart", "checkout"):
        script = [[call("shop_find_places", {"category": "food"})], [text("Found.")]]
        if at != "browse":
            script += [[call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")]]
        if at == "checkout":
            script += [[call("start_checkout", {})], [text("Go ahead?")]]
        r = rig(ScriptedLLM(*script))

        async def body(r, at=at):
            await r.say("food")
            if at != "browse":
                await r.say("an idli")
            if at == "checkout":
                await r.say("pay")
            assert r.rt.node == at
            await r.say("cancel")
            assert r.rt.flow is None and r.rt.node == "free" and r.pay.co is None
            assert cart_names(r) == (["Idli"] if at != "browse" else [])
            assert any("nothing" in s.lower() and "charged" in s.lower() for s in said(r.rig))
        go(r, body)


def test_a_free_question_works_in_every_node():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")],
                      [call("start_checkout", {})], [text("Go ahead?")],
                      [call("get_weather", {"location": "here"})], [text("Sunny.")])
    r = rig(llm)

    async def body(r):
        await r.say("an idli")
        await r.say("pay")
        await r.say("what's the weather")
        assert r.nodes()[-1] == "checkout" and r.rig.tool_calls[-1][0] == "get_weather"
        assert cart_names(r) == ["Idli"]
    go(r, body)


# ── the recorded failure: "dosa and Somersault" ──────────────────
def test_misheard_item_is_asked_about_then_added_by_the_tool_on_yes():
    llm = ScriptedLLM(
        [calls(("shop_add_to_cart", {"item_id": "Masala Dosa"}), ("shop_add_to_cart", {"item_id": "Somersault"}))],
        [text("Added the masala dosa. Did you mean Samosa?")])
    r = rig(llm)

    async def body(r):
        await r.say("dosa and Somersault")
        assert cart_names(r) == ["Masala Dosa"]                     # said and done: the dosa is in the cart
        miss = [m for m in tool_results(r) if "did_you_mean" in m]
        assert miss and miss[0]["did_you_mean"] == ["Samosa"] and "Did you mean Samosa?" in miss[0]["instruction"]
        asked = len(llm.seen)
        await r.say("yes")
        assert len(llm.seen) == asked                               # the yes is handled by the flow
        assert cart_names(r) == ["Masala Dosa", "Samosa"]
        assert any("Samosa" in s for s in said(r.rig))
    go(r, body)


def test_misheard_item_not_added_when_the_driver_says_no():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Somersault"})], [text("Did you mean Samosa?")],
                      [text("Okay, what then?")])
    r = rig(llm)

    async def body(r):
        await r.say("somersault")
        await r.say("no")
        assert cart_names(r) == [] and r.nodes()[-1] == "cart"
    go(r, body)


def test_checkout_with_an_empty_cart_says_so_and_stays_in_cart():
    # the bot said "I'll add the masala dosa" but never called add; the driver then asks to pay
    llm = ScriptedLLM([text("I'll add the masala dosa.")], [call("shop_request_checkout", {})],
                      [text("Your cart is empty. What would you like?")],
                      [call("start_checkout", {})], [text("Still empty.")])
    r = rig(llm)

    async def body(r):
        await r.say("dosa and Somersault")                          # no tool call at all
        await r.say("check out")
        assert r.nodes() == ["free", "cart"] and r.pay.co is None
        assert tool_results(r)[-1]["error"] == "the cart is empty"
        await r.say("check out again")
        assert r.nodes() == ["free", "cart"] and r.pay.co is None   # stays, no second node entry
        assert "cart is empty" in llm.systems[-1]
    go(r, body)


def test_cart_guidance_demands_the_tool_for_every_item_said():
    llm = ScriptedLLM([call("shop_view_cart", {})], [text("Empty.")])
    r = rig(llm)

    async def body(r):
        await r.say("what's in my cart")
        assert r.nodes()[-1] == "cart"
    go(r, body)
    hint = llm.systems[-1]
    assert "must be added with shop_add_to_cart in this same turn" in hint and "Did you mean X?" in hint


# ── payment handoff and receipt ──────────────────────────────────
def test_the_payment_receipt_ends_ordering_and_releases_the_cart():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")],
                      [call("start_checkout", {})], [text("Go ahead?")])
    r = rig(llm)

    async def body(r):
        r.pay.known_merchant = lambda _id: True
        await r.say("an idli")
        await r.say("pay")
        await r.say("yes")
        await r.say("approve")
        await until(lambda: r.nodes()[-3:] == ["receipt", "free", "confirm_place"], 15)   # then the drive offer
        assert isinstance(r.rt.flow, NavFlow) and cart_names(r) == []
        assert any("Your order is placed" in s for s in said(r.rig))
    go(r, body)


def test_a_cancelled_payment_keeps_the_cart_and_ordering_can_start_again():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")],
                      [call("start_checkout", {})], [text("Go ahead?")],
                      [call("shop_request_checkout", {})], [text("Go ahead?")])
    r = rig(llm)

    async def body(r):
        await r.say("an idli")
        await r.say("pay")
        await r.say("yes")
        assert isinstance(r.rt.flow, PaymentFlow)
        await r.say("cancel")                                       # the payment flow's own cancel
        assert r.pay.co is None and r.rt.flow is None and cart_names(r) == ["Idli"]
        assert any("nothing was charged" in s.lower() for s in said(r.rig))
        await r.say("pay")                                          # from free conversation: read back first
        assert r.rt.node == "checkout" and r.pay.co is None
    go(r, body)


# ── off by default ───────────────────────────────────────────────
def test_without_the_runtime_the_shop_tools_run_as_before():
    llm = ScriptedLLM([call("shop_add_to_cart", {"item_id": "Idli"})], [text("Idli.")])
    r = FlowRig(llm, shop=True)

    async def main():
        await r.rig.ready()                                         # no FlowRuntime: FLOWS_ENABLED off
        r.seed_menu()
        await r.say("an idli")
        assert cart_names(r) == ["Idli"] and r.eng.flows is None
        assert all("Ordering, " not in s for s in llm.systems)
    run(main())


def test_flag_stays_off_by_default():
    assert not flows_enabled(Settings(raw={"LLM_PIPELINE": "pipecat"}))


def test_flow_tools_register_once_without_a_pipecat_warning_and_keep_protection():
    from loguru import logger
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    try:
        llm = ScriptedLLM([text("Hello.")])
        r = FlowRig(llm, shop=True)

        async def body():
            await r.ready()
            await r.say("hi")
        run(body())
    finally:
        logger.remove(sink)
    assert not [m for m in seen if "register_function()" in m]
    reg = r.rig.turn_loop.llm._functions
    assert reg["shop_request_checkout"].cancel_on_interruption is False
    assert reg["shop_find_places"].cancel_on_interruption is True
    assert None in reg                                   # the catch-all for an invented name stays
