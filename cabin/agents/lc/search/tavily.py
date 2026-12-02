import logging

import httpx

from .base import (
    CONTENT_CAP,
    PAGE_CAP,
    Hit,
    Page,
    ProviderError,
    clean_hits,
    dicts,
    num,
    rows,
    s,
    tavily_country,
)
from .costs import (
    TAVILY_CREDIT,
    TAVILY_RESEARCH_CREDITS,
    TAVILY_RESEARCH_DEFAULT,
    tavily_extract_cost,
    tavily_extract_credits,
    tavily_map_cost,
    tavily_map_credits,
    tavily_search_cost,
    tavily_search_credits,
)

log = logging.getLogger("nova.cabin.search")
BASE = "https://api.tavily.com"



class Tavily:
    name = "tavily"

    def __init__(self, key: str, http: httpx.AsyncClient, ledger, post, sleep=None):
        self.key, self.http, self.ledger, self._post, self._sleep = key, http, ledger, post, sleep

    async def _call(self, path: str, body: dict, timeout: float) -> dict:
        r = await self._post(self.name, f"{BASE}{path}", json=body, timeout=timeout,
                             headers={"Authorization": f"Bearer {self.key}"})
        data = r.json()
        return data if isinstance(data, dict) else {}

    async def _search_once(self, query, country, news, k, advanced, prefer, exclude) -> list[Hit]:
        body = {"query": query, "search_depth": "advanced" if advanced else "basic", "max_results": k,
                "topic": "news" if news else "general", "include_raw_content": "markdown",
                "include_answer": False}
        c = tavily_country(country)
        if c and not news:
            body["country"] = c
        if prefer:
            body.update(include_domains=list(prefer), include_domains_mode="prefer")
        if exclude:
            body["exclude_domains"] = list(exclude)
        data = await self._call("/search", body, 15)
        self.ledger.charge(tavily_search_cost(advanced), tavily_search_credits(advanced), "tavily search")
        out = []
        for r in rows(data):
            text = (s(r.get("raw_content")) or s(r.get("content")))[:CONTENT_CAP]
            out.append(Hit(s(r.get("url")), s(r.get("title")), text, s(r.get("published_date")), self.name))
        return clean_hits(out, exclude)

    async def search(self, query, country, news, k, prefer=(), exclude=()) -> list[Hit]:
        out = await self._search_once(query, country, news, k, False, prefer, exclude)
        if len(out) < min(3, k) and not self.ledger.search_over() and self.ledger.can_afford(
                tavily_search_cost(True), tavily_search_credits(True)):
            retry = await self._search_once(query, country, news, k, True, prefer, exclude)
            if len(retry) > len(out):
                return retry
        return out

    async def extract(self, urls, query, failed: list) -> list[Page]:
        body = {"urls": urls[:20], "extract_depth": "basic", "format": "markdown"}
        if query:
            body.update(query=query, chunks_per_source=3)
        data = await self._call("/extract", body, 15)
        self.ledger.charge(tavily_extract_cost(len(urls)), tavily_extract_credits(len(urls)), "tavily extract")
        failed.extend(s(f.get("url")) for f in dicts(data.get("failed_results")))
        return [Page(s(r.get("url")), s(r.get("raw_content"))[:PAGE_CAP], self.name)
                for r in rows(data) if s(r.get("url")) and s(r.get("raw_content"))]

    async def map_site(self, url, instructions) -> list[str]:
        data = await self._call("/map", {"url": url, "instructions": instructions, "max_depth": 2, "limit": 30}, 30)
        res = [u for u in data.get("results") or [] if isinstance(u, str)] if isinstance(data.get("results"), list) else []
        self.ledger.charge(tavily_map_cost(len(res)), tavily_map_credits(len(res)), "tavily map")
        return res

    async def crawl_site(self, url, instructions, limit) -> list[Page]:
        data = await self._call("/crawl", {"url": url, "instructions": instructions, "limit": limit,
                                           "max_depth": 2, "extract_depth": "basic", "format": "markdown"}, 30)
        pages = [Page(s(r.get("url")), s(r.get("raw_content"))[:PAGE_CAP], self.name)
                 for r in rows(data) if s(r.get("url")) and s(r.get("raw_content"))]
        self.ledger.charge(tavily_map_cost(len(pages)) + tavily_extract_cost(len(pages)),
                           tavily_map_credits(len(pages)) + tavily_extract_credits(len(pages)), "tavily crawl")
        return pages

    async def research(self, question, schema, deadline) -> dict:
        body = {"input": question, "model": "mini"}
        if schema:
            body["output_schema"] = schema
        h = {"Authorization": f"Bearer {self.key}"}
        r = await self._post(self.name, f"{BASE}/research", json=body, timeout=15, headers=h, deadline=deadline)
        rid = r.json().get("request_id") if isinstance(r.json(), dict) else None
        if not rid:
            raise ProviderError(self.name, 0)
        while True:
            g = await self._post(self.name, f"{BASE}/research/{rid}", method="GET", timeout=15, headers=h,
                                 deadline=deadline)
            d = g.json() if isinstance(g.json(), dict) else {}
            st = d.get("status")
            if st == "completed":
                usage = d.get("usage")
                credits = num(usage.get("credits")) if isinstance(usage, dict) else 0.0
                self.ledger.charge(credits * TAVILY_CREDIT if credits else TAVILY_RESEARCH_DEFAULT,
                                   credits or TAVILY_RESEARCH_CREDITS, "tavily research")
                return {"structured": d.get("structured") or d.get("content"), "text": s(d.get("content")),
                        "sources": d.get("sources") if isinstance(d.get("sources"), list) else [],
                        "provider": self.name}
            if st == "failed":
                raise ProviderError(self.name, 0)
            await self._sleep(deadline)
