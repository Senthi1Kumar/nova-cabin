"""Rig for the flows tests: the Pipecat brain over a scripted model with a ``FlowRuntime`` on the speaker worker."""
import asyncio
import time
from types import SimpleNamespace

from respond_rig import make_rig

from driveos.domain.models import Menu, MenuItem
from driveos.domain.money import Money

from cabin import commerce
from cabin.flows.runtime import FlowRuntime
from cabin.payment import Payment
from cabin.services.driveos_shop import PlaceView, Shop
from cabin.services.maps import Place

WEATHER = {"type": "function", "function": {
    "name": "get_weather", "description": "Weather.",
    "parameters": {"type": "object", "properties": {"location": {"type": "string"}}, "required": []}}}


async def until(pred, limit=8.0):
    t0 = time.monotonic()
    while not pred():
        assert time.monotonic() - t0 < limit, "condition not met in time"
        await asyncio.sleep(0.02)


class FlowRig:
    """``rig`` (the Pipecat rig), ``rt`` (the runtime), ``pay`` (the payment, when asked for)."""

    def __init__(self, llm, *, payment=False, charger=None, verify=None, shop=False, **kw):
        if shop:
            kw["run"] = self._shop_run
        self.rig = make_rig("pipecat", llm=llm, schemas=[WEATHER, *(commerce.SCHEMAS if shop else [])], **kw)
        self.eng = self.rig.eng
        self.commerce = None
        if shop:
            self.eng.shop = Shop(pos=lambda: self.eng.vehicle.pos)
            self.eng.system_extra.append(self.eng.shop.summary())
            self.commerce = self.eng.commerce = commerce.Commerce(self.eng)
            self.eng.tools.dist = lambda m: f"{m / 1609.344:.1f} mi"
            self.methods = {"shop_find_places": self.commerce.t_find, "shop_open_place": self.commerce.t_open,
                            "shop_add_to_cart": self.commerce.t_add, "shop_set_qty": self.commerce.t_set_qty,
                            "shop_remove": self.commerce.t_remove, "shop_view_cart": self.commerce.t_view,
                            "shop_clear_cart": self.commerce.t_clear, "shop_request_checkout": self.commerce.t_checkout}
        self.llm = llm
        self.charger, self.verify, self.with_payment = charger, verify, payment
        self.rt = self.pay = None
        self.started: list[tuple] = []
        self.eng.tools.extend = lambda *a, **k: None
        self.eng.tools._resolve = self._resolve
        self.eng.tools.navigate_place = self._navigate
        self.nav_started: list[str] = []

    async def _shop_run(self, name, args):
        if name == "get_weather":
            return {"ok": True}, None, None
        return await self.methods[name](**args)

    def seed_menu(self):
        """An open place with a menu that has the dishes of the recorded failure."""
        view = PlaceView(id="p_spice", name="Spice Garden", address="1 Main St", category="restaurant",
                         tags=["food"], lat=37.78, lon=-122.41, distance_m=800.0, rating=4.5, hours="",
                         cover="", tax_rate="0.08", prep_minutes=10)
        items = [MenuItem(id=f"p_spice:{n.lower().replace(' ', '-')}", name=n, category="Tiffin",
                          base_price=Money(amount=c, currency="USD"), available=True)
                 for n, c in (("Masala Dosa", 1295), ("Idli", 895), ("Samosa", 595), ("Lime Soda", 350))]
        menu = Menu(merchant_id=view.id, currency="USD", categories=["Tiffin"], items=items)
        self.commerce._live[view.id] = (view, menu)
        self.eng.shop.place, self.eng.shop.menu, self.eng.shop.view = view, menu, "menu"
        self.eng.shop.results = [view]
        return view

    async def _resolve(self, text):
        if "nowhere" in text:
            raise LookupError(text)
        return Place(name=text.title(), lat=37.6, lon=-122.4, address="1 Main St")

    async def _navigate(self, dest):
        self.nav_started.append(dest.name)
        return ({"navigating_to": dest.name, "distance": "3 mi", "eta": "5:00 PM"}, None,
                {"name": dest.name, "distance": "3 mi"})

    async def ready(self):
        self.rig.turn_loop.flows_own_handlers = True       # as the engine sets it before the first bind
        await self.rig.ready()
        if self.with_payment:
            self.pay = Payment(self.eng)
            self.pay.install()
        brain = self.rig.turn_loop
        self.rt = FlowRuntime(self.eng, brain, charger=self.charger, verify=self.verify)
        await self.rt.start()
        return self

    async def say(self, words):
        """The driver's words as a typed turn."""
        await self.rig.turn(words)
        await until(lambda: self.eng.state == "idle")
        await asyncio.sleep(0.05)

    def nodes(self):
        return list(self.rt.trace)

    def tool_names(self, n=-1):
        return [t["function"]["name"] for t in self.llm.tools_seen[n]]
