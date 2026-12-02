"""Pydantic schemas for the research brief and the claim verification rule."""

from __future__ import annotations

import ipaddress
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

OVERVIEW_MAX = 320
SPOKEN_LIMIT = 200


class Subtopic(BaseModel):
    title: str = Field(description="Short name of the subtopic to research.")
    queries: list[str] = Field(
        min_length=1, max_length=3,
        description="One to three web search queries for this subtopic.",
    )


class ResearchPlan(BaseModel):
    purpose: Literal[
        "meeting_prep", "competitor_scan", "buying_decision",
        "how_to", "local_conditions", "general",
    ] = Field(description="What the driver needs the research for.")
    audience_note: str = Field(
        description="One sentence on who the brief is for and what they already know."
    )
    subtopics: list[Subtopic] = Field(
        min_length=3, max_length=5, description="Three to five subtopics to research."
    )


OFFICIAL_SUFFIXES = (".gov.in", ".nic.in", ".gov", ".gov.uk", ".edu", ".ac.in")
LOW_DOMAINS = ("scribd.com", "slideshare.net", "blogspot.com", "medium.com", "wordpress.com", "quora.com",
               "reddit.com", "youtube.com", "facebook.com", "x.com", "twitter.com", "instagram.com")


def source_tier(url: str) -> str:
    """official, low or web, from the host of the URL."""
    try:
        host = (urlsplit(url if "//" in url else f"//{url}").hostname or "").lower()
    except ValueError:
        return "web"
    if any(host.endswith(x) for x in OFFICIAL_SUFFIXES):
        return "official"
    if any(host == d or host.endswith("." + d) for d in LOW_DOMAINS):
        return "low"
    return "web"


class Source(BaseModel):
    url: str = Field(description="Full URL of the page the claim comes from.")
    title: str = Field(default="", description="Page title.")
    date: str = Field(default="", description="Publication date if known.")
    primary: bool = Field(
        default=False,
        description="True when the page is the original or official source of the claim.",
    )
    tier: SkipJsonSchema[str] = Field(default="")

    @model_validator(mode="after")
    def _set_tier(self) -> Source:
        self.tier = source_tier(self.url)
        return self


class Claim(BaseModel):
    text: str = Field(description="One factual statement, self-contained.")
    sources: list[Source] = Field(description="Pages that support the statement.")
    status: Literal["confirmed", "single_source", "conflicting", "unverified"] = Field(
        default="single_source",
        description="confirmed needs two independent sites or one primary source; "
        "conflicting when sources disagree.",
    )


class Findings(BaseModel):
    subtopic: str = Field(description="Subtopic title these findings answer.")
    claims: list[Claim] = Field(description="Claims found for the subtopic.")
    covered: bool = Field(
        default=True, description="False when nothing usable was found."
    )


class BriefClaim(BaseModel):
    text: str = Field(description="The claim as written in the bullet.")
    status: Literal["confirmed", "single_source", "conflicting", "unverified"] = "single_source"
    sources: list[Source] = Field(default_factory=list)


class BriefSection(BaseModel):
    heading: str = Field(description="Section heading.")
    bullets: list[str] = Field(description="Short factual bullets.")
    claims: list[BriefClaim] = Field(
        default_factory=list, description="The claims behind the bullets, with status and sources.")
    confidence: Literal["high", "medium", "low"] = Field(
        description="How well the sources back this section."
    )


class WriterPlan(BaseModel):
    title: str = Field(max_length=80, description="Title of the brief, at most 80 characters.")
    lead_claim_ids: list[int] = Field(
        min_length=1, max_length=2, description="One or two claim numbers that summarise the brief."
    )
    talking_point_ids: list[int] = Field(
        max_length=5, description="Up to five claim numbers worth raising aloud."
    )
    questions_to_ask: list[str] = Field(description="Questions the driver can ask, no digits.")


def cut_words(text: str, limit: int) -> str:
    """Cut to the limit at a word boundary, marking the cut with an ellipsis."""
    t = " ".join(text.split())
    if len(t) <= limit:
        return t
    cut = t[: limit - 1]
    if t[limit - 1] != " ":
        cut = cut.rsplit(" ", 1)[0] if " " in cut else cut
    return cut.rstrip(" ,;:-") + "\u2026"


class Brief(BaseModel):
    title: str = Field(description="Title of the brief.")
    overview: str = Field(
        description=f"Spoken summary in plain language, at most {OVERVIEW_MAX} characters."
    )
    spoken: str = Field(default="", description=f"Short spoken line, at most {SPOKEN_LIMIT} characters.")
    sections: list[BriefSection] = Field(description="Body of the brief.")
    talking_points: list[str] = Field(description="Points the driver can raise.")
    questions_to_ask: list[str] = Field(description="Questions the driver can ask.")
    sources: list[Source] = Field(description="All sources used.")
    not_covered: list[str] = Field(
        default_factory=list, description="Subtopics that could not be researched."
    )

    @field_validator("spoken")
    @classmethod
    def _cap_spoken(cls, v: str) -> str:
        return cut_words(v, SPOKEN_LIMIT)

    @field_validator("overview")
    @classmethod
    def _cap_overview(cls, v: str) -> str:
        if len(v) <= OVERVIEW_MAX:
            return v
        cut = v[:OVERVIEW_MAX]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        if cut[-1:] in ".!?":
            end = max(end, len(cut) - 1)
        if end > 0:
            return cut[: end + 1]
        return cut.rstrip()


_SECOND_LEVEL = {"co", "com", "org", "net", "gov", "ac", "edu", "nic", "ltd", "plc"}


def registrable_domain(url: str) -> str:
    try:
        host = (urlsplit(url if "//" in url else f"//{url}").hostname or "").lower()
    except ValueError:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = [p for p in host.split(".") if p]
    if labels and labels[0] == "www":
        labels = labels[1:]
    if len(labels) <= 2:
        return ".".join(labels)
    last, second = labels[-1], labels[-2]
    if len(last) == 2 and last.isalpha() and second in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def enforce_status(claim: Claim) -> Claim:
    if claim.status == "conflicting":
        return claim
    if claim.sources and all(source_tier(s.url) == "low" for s in claim.sources):
        return claim.model_copy(update={"status": "unverified"})
    domains = {registrable_domain(s.url): source_tier(s.url) for s in claim.sources if registrable_domain(s.url)}
    ok = (len(domains) >= 2 and any(t != "low" for t in domains.values())) or any(
        s.primary and source_tier(s.url) == "official" for s in claim.sources)
    return claim.model_copy(update={"status": "confirmed" if ok else "single_source"})
