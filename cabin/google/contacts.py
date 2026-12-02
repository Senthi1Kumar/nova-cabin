"""Look a person's email address up in the driver's Google Contacts (People API), by name.

Two searches, both read-only: the saved contacts (``people:searchContacts``) and the people the driver has mailed
before (``otherContacts:search``). The caller decides what to do with the addresses; nothing here guesses one.
Logs carry counts only.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import httpx

from .account import GoogleError

log = logging.getLogger("google.contacts")

BASE = "https://people.googleapis.com/v1"
TIMEOUT_S = 4.0
READ_MASK = "names,emailAddresses,phoneNumbers"
NEEDS_PERMISSION = "I need permission to read your contacts; reconnect Contacts in the Apps page."


class ContactsError(GoogleError):
    """Contacts could not be searched; the message is a sentence for the driver."""


class Contacts:
    def __init__(self, http: httpx.AsyncClient, token_provider: Callable[[str], Awaitable[str]]) -> None:
        self._http = http
        self._token = token_provider
        self._warm = False

    async def _search(self, path: str, query: str, token: str) -> list[dict]:
        try:
            r = await self._http.get(f"{BASE}/{path}", params={"query": query, "readMask": READ_MASK, "pageSize": 10},
                                     headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT_S)
        except httpx.HTTPError as e:
            raise ContactsError(f"Contacts is unreachable ({type(e).__name__}).") from None
        if r.status_code in (401, 403):
            raise ContactsError(NEEDS_PERMISSION)
        if r.status_code >= 400:
            raise ContactsError("Contacts could not be searched.")
        try:
            results = r.json().get("results") or []
        except ValueError:
            return []
        return [x.get("person") or {} for x in results if isinstance(x, dict)]

    async def find(self, pid: str, name: str) -> list[str]:
        """Every distinct address (lowercased) for people matching ``name`` in either list."""
        token = await self._token(pid)
        if not self._warm:                                   # Google asks for an empty query first to warm its cache
            self._warm = True
            try:
                await self._search("people:searchContacts", "", token)
            except ContactsError:
                pass
        people = (await self._search("people:searchContacts", name, token)
                  + await self._search("otherContacts:search", name, token))
        found: set[str] = set()
        for p in people:
            for e in p.get("emailAddresses") or ():
                v = e.get("value") if isinstance(e, dict) else None
                if isinstance(v, str) and v.strip():
                    found.add(v.strip().lower())
        log.info("contacts search: %d match(es), %d address(es)", len(people), len(found))
        return sorted(found)

    async def _get(self, path: str, params: dict, token: str) -> dict:
        try:
            r = await self._http.get(
                f"{BASE}/{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=TIMEOUT_S,
            )
        except httpx.HTTPError as e:
            raise ContactsError(f"Contacts is unreachable ({type(e).__name__}).") from None
        if r.status_code in (401, 403):
            raise ContactsError(NEEDS_PERMISSION)
        if r.status_code >= 400:
            raise ContactsError("Contacts could not be loaded.")
        try:
            data = r.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    @staticmethod
    def _normalize_person(person: dict) -> dict | None:
        if not isinstance(person, dict):
            return None
        names = [n.get("displayName") for n in (person.get("names") or ()) if isinstance(n, dict) and n.get("displayName")]
        emails = [
            str(e.get("value")).strip().lower()
            for e in (person.get("emailAddresses") or ())
            if isinstance(e, dict) and isinstance(e.get("value"), str) and e.get("value").strip()
        ]
        phones = [
            str(p.get("value")).strip()
            for p in (person.get("phoneNumbers") or ())
            if isinstance(p, dict) and isinstance(p.get("value"), str) and p.get("value").strip()
        ]
        if not names and not emails and not phones:
            return None
        return {
            "name": str(names[0]) if names else (emails[0] if emails else ""),
            "emails": list(dict.fromkeys(emails)),
            "phones": list(dict.fromkeys(phones)),
        }

    async def list_people(self, pid: str, query: str = "", limit: int = 20) -> list[dict]:
        """List or search saved + recent Google Contacts for *pid*. Logs counts only."""
        token = await self._token(pid)
        cap = max(1, min(50, int(limit or 20)))
        q = (query or "").strip()
        raw_people: list[dict] = []
        if q:
            if not self._warm:
                self._warm = True
                try:
                    await self._search("people:searchContacts", "", token)
                except ContactsError:
                    pass
            raw_people.extend(await self._search("people:searchContacts", q, token))
            try:
                raw_people.extend(await self._search("otherContacts:search", q, token))
            except ContactsError:
                pass
        else:
            conn = await self._get(
                "people/me/connections",
                {"personFields": READ_MASK, "pageSize": cap, "sortOrder": "LAST_MODIFIED_DESCENDING"},
                token,
            )
            raw_people.extend(conn.get("connections") or ())
            if len(raw_people) < cap:
                try:
                    other = await self._get("otherContacts", {"readMask": READ_MASK, "pageSize": cap}, token)
                    raw_people.extend(other.get("otherContacts") or ())
                except ContactsError:
                    pass

        seen: set[tuple[str, str]] = set()
        out: list[dict] = []
        for p in raw_people:
            norm = self._normalize_person(p)
            if norm is None:
                continue
            key = (norm["name"].lower(), norm["emails"][0] if norm["emails"] else "")
            if key in seen:
                continue
            seen.add(key)
            out.append(norm)
            if len(out) >= cap:
                break
        log.info("contacts list: %d contact(s)", len(out))
        return out
