from datetime import datetime

from cabin.home.greeting import greeting, prompt_line


def at(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute)          # 23 Nov 2026 is a Monday


def test_greeting_buckets():
    assert greeting(at(24, 5), None) == "Good morning"
    assert greeting(at(24, 12), None) == "Good afternoon"
    assert greeting(at(24, 21, 30), None) == "Working late"            # Tuesday
    assert greeting(at(28, 21, 30), None) == "Good evening"            # Saturday
    assert greeting(at(24, 2), None) == "Late night drive"
    assert greeting(at(24, 18), "Alex") == "Good evening, Alex"


def test_prompt_rain_wins():
    wx = {"precip": "rain", "at": at(24, 18)}
    line = prompt_line(at(24, 9), wx, 3, True, "10:00")
    assert line == "Rain after 6 pm — warm the seat?"


def test_prompt_fallbacks_in_order():
    assert prompt_line(at(24, 9), None, 3, True, "10:00") == "3 things before 10:00"
    assert prompt_line(at(28, 9), None, None, True) == "Weekend's here — want a plan?"
    assert prompt_line(at(24, 9), None, None, False) == "Where to this morning?"
    assert prompt_line(at(24, 13), None, 0, False) == "Where should we begin?"
    assert prompt_line(at(24, 19), None, None, False) == "Heading home?"
