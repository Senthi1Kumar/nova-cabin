"""The unit the Day Brief works on."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..guard.firewall import Flags

SNIPPET_MAX = 300


def cap(text: object, n: int = SNIPPET_MAX) -> str:
    s = " ".join(str(text or "").split())
    return s[:n]


@dataclass
class Item:
    id: str
    source: str                      # calendar | tasks | gmail | chat
    title: str
    who: str = ""
    when: datetime | None = None
    snippet: str = ""
    ref: dict = field(default_factory=dict)
    sensitive: str | None = None
    flags: Flags | None = None
    end: datetime | None = None
    all_day: bool = False

    @property
    def kind(self) -> str:
        if self.flags is not None and self.flags.flagged:
            return "warning"
        if self.sensitive:
            return "sensitive"
        return "normal"


@dataclass(frozen=True)
class Judgement:
    urgency: int          # 0-3
    importance: int       # 0-3
    needs_reply: float    # probability
    before_next_stop: float
