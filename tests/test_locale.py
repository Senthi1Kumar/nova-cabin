import datetime as dt

from cabin.locale import locale_for


class Cfg:
    def __init__(self, **kw):
        self.kw = kw

    def get(self, key, default=""):
        return self.kw.get(key, default)


class Gps:
    lat, lon, fix_state = 37.2358, -121.9624, "fix"


def test_locale_los_gatos_is_pacific_imperial_usd():
    loc = locale_for(Cfg(), Gps())
    assert loc.tz.key == "America/Los_Angeles"
    assert loc.imperial is True
    assert loc.currency == "USD"
    assert loc.now().tzinfo is not None and isinstance(loc.now(), dt.datetime)


def test_no_fix_uses_cfg_timezone_and_currency():
    class NoFix:
        lat = lon = 0.0
        fix_state = "no_fix"
    loc = locale_for(Cfg(TIMEZONE="Asia/Kolkata", CURRENCY="INR"), NoFix())
    assert loc.tz.key == "Asia/Kolkata" and loc.currency == "INR" and loc.imperial is False
