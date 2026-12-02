import httpx

from .base import CONTENT_CAP, PAGE_CAP, Hit, Page, rows, s

BASE = "https://api.keenable.ai/v1"


class Keenable:
    name = "keenable"

    def __init__(self, key: str, http: httpx.AsyncClient, ledger, post):
        self.key, self.http, self.ledger, self._post = key, http, ledger, post

    def _h(self):
        return {"X-API-Key": self.key} if self.key else {"X-Keenable-Title": "nova-cabin"}

    def _path(self, op):
        return f"{BASE}/{op}" if self.key else f"{BASE}/{op}/public"

    async def search(self, query, country, news, k, prefer=(), exclude=()) -> list[Hit]:
        r = await self._post(self.name, self._path("search"), json={"query": query}, timeout=15, headers=self._h())
        out = []
        for x in rows(r.json())[:k]:
            text = s(x.get("snippet")) or s(x.get("content")) or s(x.get("text"))
            out.append(Hit(s(x.get("url")), s(x.get("title")), text[:CONTENT_CAP],
                           s(x.get("published_date")) or s(x.get("date")), self.name))
        return out

    async def extract(self, urls, query, failed: list) -> list[Page]:
        pages = []
        for u in urls[:5]:
            try:
                r = await self._post(self.name, self._path("fetch"), method="GET", params={"url": u},
                                     timeout=15, headers=self._h())
                d = r.json()
                text = (s(d.get("content")) or s(d.get("text")) or s(d.get("markdown")))[:PAGE_CAP] if isinstance(d, dict) else ""
            except (httpx.HTTPError, ValueError):
                text = ""
            if text:
                pages.append(Page(u, text, self.name))
            else:
                failed.append(u)
        return pages
