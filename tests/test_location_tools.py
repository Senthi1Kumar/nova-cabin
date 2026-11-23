import asyncio
from types import SimpleNamespace

from cabin.config import Settings
from cabin.tools import Toolbox


class FakeMaps:
    async def reverse(self, lat, lon):
        return {"name": "", "city": "Tiruchirappalli", "region": "Tamil Nadu", "country": "India"}


class FakeSearch:
    def __init__(self):
        self.calls = []

    async def run(self, query, n=5, news=False):
        self.calls.append((query, news))
        return {"answer": "", "image": "", "results": [
            {"title": "t", "url": "https://x.com/a", "snippet": "s", "source": "x.com"}]}


def box(fix_state, search=None):
    v = SimpleNamespace(lat=10.8, lon=78.69, place="Palo Alto, CA", fix_state=fix_state)
    t = Toolbox(Settings({}), FakeMaps(), search or FakeSearch(), None, None, v)
    return t, v


def test_location_uses_the_gps_fix():
    t, v = box("fix")
    res, _, _ = asyncio.run(t.t_get_current_location())
    assert res["known"] and res["city"] == "Tiruchirappalli" and v.place == "Tiruchirappalli, Tamil Nadu"


def test_location_admits_no_fix():
    t, _ = box("sim")
    res, _, _ = asyncio.run(t.t_get_current_location())
    assert res["known"] is False


def test_local_news_search_names_the_real_city():
    s = FakeSearch()
    t, _ = box("fix", s)
    asyncio.run(t.t_web_search("latest news", local=True, news=True))
    assert s.calls == [("latest news Tiruchirappalli, Tamil Nadu", True)]


def test_search_without_fix_never_adds_a_city():
    s = FakeSearch()
    t, _ = box("sim", s)
    asyncio.run(t.t_web_search("latest news", local=True))
    assert s.calls[0][0] == "latest news"


def test_datetime_tool():
    t, _ = box("fix")
    res, _, _ = asyncio.run(t.t_get_datetime())
    assert {"date", "time", "timezone"} <= set(res)


def test_every_tool_sees_the_real_city():
    t, v = box("fix")
    asyncio.run(t.run("get_datetime", {}))
    assert v.place == "Tiruchirappalli, Tamil Nadu" and v.place_resolved


def test_unreachable_destination_is_a_plain_error():
    from cabin.services.maps import Maps

    class Http:
        async def get(self, url, **kw):
            return SimpleNamespace(status_code=400, json=lambda: {"code": "NoRoute"}, raise_for_status=lambda: None)
    m = Maps(Settings({}), Http(), __import__("pathlib").Path(__import__("tempfile").mkdtemp()))
    try:
        asyncio.run(m.route((10.8, 78.7), (38.9, -120.0)))
    except Exception as e:                                           # noqa: BLE001
        assert type(e).__name__ == "NoRoute"
    else:
        raise AssertionError("expected NoRoute")


def test_last_known_fix_counts_as_real_and_default_never_does():
    t, v = box("last")
    asyncio.run(t.run("get_datetime", {}))
    assert v.place == "Tiruchirappalli, Tamil Nadu"
    t2, v2 = box("sim")
    res, _, _ = asyncio.run(t2.t_get_weather())
    assert "location unknown" in res["error"] and v2.place == "Palo Alto, CA"   # untouched, and never reported


def test_time_zone_follows_the_gps_not_the_system_clock():
    t, _ = box("fix")
    res, _, _ = asyncio.run(t.t_get_datetime())
    assert res["timezone"] == "Asia/Kolkata" and res["from"] == "GPS position"


def test_mic_channel_choice(monkeypatch):
    from cabin import audio
    monkeypatch.setattr(audio, "pipewire_default_source", lambda: "alsa_input.usb-Seeed_reSpeaker_XVF3800-00.analog-stereo")
    assert audio.mic_channel("XVF3800", "auto") == 1 and audio.mic_channel("XVF3800", "comms") == 0
    assert audio.mic_channel("XVF3800", "mix") is None
    monkeypatch.setattr(audio, "pipewire_default_source", lambda: "alsa_input.usb-Logi_Webcam")
    assert audio.mic_channel("", "auto") is None
