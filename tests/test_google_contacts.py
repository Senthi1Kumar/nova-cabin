
import httpx
from aio_helper import aio

from cabin.google.contacts import NEEDS_PERMISSION, Contacts, ContactsError


def person(*emails):
    return {"person": {"names": [{"displayName": "N"}], "emailAddresses": [{"value": e} for e in emails]}}


def contacts(saved=(), other=(), status=200, seen=None):
    def handler(req):
        if seen is not None:
            seen.append((req.url.path, req.url.params.get("query"), req.headers["authorization"]))
        if status != 200:
            return httpx.Response(status, json={})
        rows = saved if req.url.path.endswith("searchContacts") else other
        return httpx.Response(200, json={"results": list(rows) if req.url.params.get("query") else []})

    async def token(pid):
        return "tok"
    return Contacts(httpx.AsyncClient(transport=httpx.MockTransport(handler)), token)


@aio
async def test_one_match():
    assert await contacts(saved=[person("Priya@Acme.com")]).find("p", "Priya") == ["priya@acme.com"]


@aio
async def test_zero_matches():
    assert await contacts().find("p", "Priya") == []


@aio
async def test_two_different_addresses_are_both_returned():
    found = await contacts(saved=[person("a@x.com")], other=[person("b@x.com")]).find("p", "Priya")
    assert found == ["a@x.com", "b@x.com"]


@aio
async def test_other_contacts_only_match():
    assert await contacts(other=[person("o@x.com")]).find("p", "Sam") == ["o@x.com"]


@aio
async def test_same_address_in_both_lists_counts_once():
    assert await contacts(saved=[person("a@x.com")], other=[person("A@x.com")]).find("p", "P") == ["a@x.com"]


@aio
async def test_permission_missing():
    try:
        await contacts(status=403).find("p", "Priya")
    except ContactsError as e:
        assert str(e) == NEEDS_PERMISSION
    else:
        raise AssertionError("no error")


@aio
async def test_cache_is_warmed_once_with_an_empty_query_and_token_is_sent(caplog):
    caplog.set_level("INFO")
    seen = []
    c = contacts(saved=[person("a@x.com")], seen=seen)
    await c.find("p", "Priya")
    await c.find("p", "Priya")
    assert seen[0] == ("/v1/people:searchContacts", "", "Bearer tok")
    assert [q for _, q, _ in seen].count("") == 1
    own = " ".join(r.getMessage() for r in caplog.records if r.name == "google.contacts")
    assert own and "Priya" not in own and "a@x.com" not in own
