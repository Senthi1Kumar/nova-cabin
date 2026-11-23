import asyncio
import datetime as dt

import httpx

from cabin.config import Settings
from cabin.services.info import Weather

KEY = "owm-test-key-123"
IST = dt.timezone(dt.timedelta(seconds=19800))
NOW = int(dt.datetime.combine(dt.datetime.now(IST).date(), dt.time(6, 0), IST).timestamp())   # 06:00 today, city time


def _item(hours: int, t: float, lo: float, hi: float, pop: float, desc: str) -> dict:
    return {"dt": NOW + hours * 3600, "main": {"temp": t, "temp_min": lo, "temp_max": hi},
            "weather": [{"main": desc.title(), "description": desc}], "pop": pop}


def _owm(request: httpx.Request) -> httpx.Response:
    assert request.url.params["appid"] == KEY
    if request.url.path.endswith("/weather"):
        return httpx.Response(200, json={"main": {"temp": 27.6, "humidity": 70}, "wind": {"speed": 5.0},
                                         "weather": [{"main": "Clouds", "description": "broken clouds"}],
                                         "timezone": 19800})
    items = [_item(h, 25 + h / 10, 24 + h / 10, 26 + h / 10, 0.2 if h < 24 else 0.65, "light rain")
             for h in range(0, 72, 3)]
    return httpx.Response(200, json={"city": {"timezone": 19800}, "list": items})


def _meteo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
        "current": {"temperature_2m": 20.0, "weather_code": 0, "wind_speed_10m": 3, "relative_humidity_2m": 50},
        "daily": {"time": ["2026-11-21"], "temperature_2m_min": [15], "temperature_2m_max": [22],
                  "weather_code": [0], "precipitation_probability_max": [5]}})


def _weather(handler, key: str = KEY) -> Weather:
    cfg = Settings({"OPENWEATHER_API_KEY": key, "UNITS": "metric"})
    return Weather(cfg, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_openweather_used_when_key_set():
    out = asyncio.run(_weather(_owm).forecast(12.97, 77.59, days=3))
    assert out["source"] == "openweather"
    assert out["now"] == {"temp": 28, "cond": "Broken clouds", "wind": 18, "humidity": 70}
    assert len(out["days"]) == 3
    assert out["days"][0]["day"] == "Today"
    assert out["days"][0]["cond"] == "Light rain"
    assert all(d["lo"] <= d["hi"] for d in out["days"])
    assert out["days"][-1]["rain"] == 65


def test_falls_back_to_open_meteo_without_leaking_key(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if "openweathermap" in request.url.host:
            return httpx.Response(401, json={"message": "Invalid API key"})
        return _meteo(request)

    with caplog.at_level("WARNING"):
        out = asyncio.run(_weather(handler).forecast(1.0, 2.0))
    assert "source" not in out and out["now"]["temp"] == 20
    assert "openweather failed" in caplog.text and "401" in caplog.text
    assert KEY not in caplog.text


def test_no_key_goes_straight_to_open_meteo():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return _meteo(request)

    asyncio.run(_weather(handler, key="").forecast(1.0, 2.0))
    assert seen == ["api.open-meteo.com"]
