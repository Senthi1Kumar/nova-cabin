"""Shared types and helpers for search providers."""
from dataclasses import dataclass
from urllib.parse import urlsplit

from .costs import CostLedger  # noqa: F401

CONTENT_CAP = 3000

_COUNTRIES = {
    "IN": "india", "US": "united states", "GB": "united kingdom", "UK": "united kingdom",
    "DE": "germany", "FR": "france", "ES": "spain", "IT": "italy", "NL": "netherlands",
    "CA": "canada", "AU": "australia", "JP": "japan", "KR": "south korea", "CN": "china",
    "BR": "brazil", "MX": "mexico", "AE": "united arab emirates", "SG": "singapore",
    "SE": "sweden", "NO": "norway", "CH": "switzerland", "PL": "poland", "ZA": "south africa",
}


@dataclass
class Hit:
    url: str
    title: str
    content: str
    date: str
    provider: str


@dataclass
class Page:
    url: str
    content: str
    provider: str


class ProviderError(Exception):
    """A provider call failed in a way that should trigger failover."""

    def __init__(self, provider: str, status: int = 0):
        super().__init__(f"{provider} failed ({status})")
        self.provider = provider
        self.status = status


def tavily_country(code: str) -> str:
    key = (code or "").strip()
    if key.upper() in _COUNTRIES:
        return _COUNTRIES[key.upper()]
    low = key.lower()
    return low if low in set(_COUNTRIES.values()) else ""


def domain_list(raw: str) -> list[str]:
    return [d for d in (x.strip().lower().removeprefix("www.") for x in (raw or "").split(",")) if d]


def blocked(url: str, exclude) -> bool:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in exclude or ())


def clean_hits(hits: list[Hit], exclude=()) -> list[Hit]:
    return [h for h in hits if (h.url or "").startswith(("http://", "https://")) and not blocked(h.url, exclude)]

PAGE_CAP = 6000
MAX_URLS = 20


def dicts(xs) -> list[dict]:
    return [x for x in xs if isinstance(x, dict)] if isinstance(xs, list) else []


def s(x) -> str:
    return x if isinstance(x, str) else ""


def rows(data) -> list[dict]:
    """Result rows from a response that is either {"results": [...]} or a bare list."""
    return dicts(data.get("results") if isinstance(data, dict) else data)


def num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0
