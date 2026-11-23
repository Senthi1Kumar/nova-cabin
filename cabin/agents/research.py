"""Research specialist: Exa through an MCP server, the built-in web search as the fallback."""
from __future__ import annotations

import asyncio
import logging

from ..services.mcp_client import McpClient, McpError, result_text
from .base import Agent, AgentRequest, AgentResult

log = logging.getLogger("agents.research")

MAX_DEEP_SEARCHES = 3
CALL_TIMEOUT_S = 8.0          # one Exa MCP call
DEEP_TIMEOUT_S = 9.0          # the whole multi-search answer
JOB_CALL_TIMEOUT_S = 30.0     # one Exa MCP call inside a background job
JOB_DEEP_SHARE = 0.7          # share of a job's budget for the multi-search answer; the rest is the fallback
QUICK_BUDGET_S = 6.0          # the one plain web search after deep research gives up
QUICK_NOTE = "I only had time for a quick web search, not deep research."
EXA_TOOL = "web_search_exa"
_DEEP_HINTS = ("research", "deep", "compare", "in depth", "in-depth", "everything about")
_NEWS_WORDS = ("news", "latest", "headlines", "today", "breaking")
_LOCAL_WORDS = ("near me", "my area", "around me", "nearby", "local", "in my city", "here")


class ResearchAgent(Agent):
    description = ("Research specialist: current facts, news, prices and comparisons from the web. "
                   "Set context.deep=true for a multi-search answer with a short synthesis; a deep request runs in the "
                   "background and returns status 'started', so tell the driver you are looking into it and "
                   "do not answer yet.")

    def __init__(self, engine) -> None:
        super().__init__("research", engine)
        self.mcp: McpClient | None = None

    def wants_job(self, request: AgentRequest) -> bool:
        """Only a deep, multi-search request is worth a background job; a plain lookup stays inside the turn."""
        return self._is_deep(request)

    @staticmethod
    def _is_deep(request: AgentRequest) -> bool:
        return bool(request.context.get("deep")) or any(h in request.request.lower() for h in _DEEP_HINTS)

    @property
    def timeout_s(self) -> float:
        """Room for deep research and then the quick search, so the fallback is never cut off."""
        return max(super().timeout_s, DEEP_TIMEOUT_S + QUICK_BUDGET_S)

    # ── transport ─────────────────────────────────────────────
    def _mcp_client(self) -> McpClient | None:
        if self.mcp is None:
            cmd = self.engine.cfg.get("EXA_MCP_CMD").split()
            if not cmd:
                return None
            key = self.engine.cfg.get("EXA_API_KEY")
            self.mcp = McpClient(cmd, env={"EXA_API_KEY": key} if key else None)
        return self.mcp

    async def _one(self, query: str, mcp: bool = True, call_timeout_s: float = CALL_TIMEOUT_S) -> dict:
        client = self._mcp_client() if mcp else None
        if client is not None:
            try:
                res = await client.call(EXA_TOOL, {"query": query, "numResults": 5}, timeout_s=call_timeout_s)
                text = result_text(res)
                if text and not res.get("isError"):
                    return {"source": "exa", "query": query, "text": text[:2400]}
                log.warning("exa via MCP returned %s; using web search",
                            "an error: " + text[:120] if res.get("isError") else "no text")
            except (McpError, OSError, TimeoutError) as e:
                log.warning("exa via MCP failed (%s: %s); using web search", type(e).__name__, str(e)[:120])
        low = query.lower()
        out, _card, _nav = await self.engine.tools.run("web_search", {
            "query": query, "news": any(w in low for w in _NEWS_WORDS),
            "local": any(w in low for w in _LOCAL_WORDS)})
        if out.get("error"):
            raise RuntimeError(out["error"])
        return {"source": "web_search", "query": query, "answer": out.get("answer", ""),
                "results": out.get("results", [])}

    # ── public API ────────────────────────────────────────────
    async def search(self, query: str) -> AgentResult:
        return await self.run(AgentRequest(query))

    async def execute(self, request: AgentRequest) -> tuple[dict, str]:
        query = request.request.strip()
        if not self._is_deep(request):
            hit = await self._one(query)
            return {"searches": [hit]}, self._brief(hit)
        deep_s = request.budget_s * JOB_DEEP_SHARE if request.is_job and request.budget_s else DEEP_TIMEOUT_S
        await request.report("Searching the web")
        try:
            return await asyncio.wait_for(self._deep(query, request), deep_s)
        except Exception as e:                                       # noqa: BLE001
            log.warning("deep research gave up (%s); answering from one web search", type(e).__name__)
        await request.report("Falling back to a quick search")
        hit = await self._one(query, mcp=False)                       # straight to Exa search, no MCP retry
        return ({"searches": [hit], "searches_run": 1, "degraded": True, "note": QUICK_NOTE},
                f"{QUICK_NOTE} {self._brief(hit)}")

    async def _deep(self, query: str, request: AgentRequest) -> tuple[dict, str]:
        queries = [query]
        for extra in request.context.get("queries") or []:
            if len(queries) < MAX_DEEP_SEARCHES and str(extra).strip():
                queries.append(str(extra).strip())
        for suffix in (" latest", " overview"):
            if len(queries) < MAX_DEEP_SEARCHES and len(request.context.get("queries") or []) == 0:
                queries.append(query + suffix)
        call_s = JOB_CALL_TIMEOUT_S if request.is_job else CALL_TIMEOUT_S
        done = 0

        async def search(q: str):
            nonlocal done
            try:
                return await (self._one(q, call_timeout_s=call_s) if request.is_job else self._one(q))
            finally:
                done += 1
                await request.report(f"Search {done} of {len(queries[:MAX_DEEP_SEARCHES])} done")
        outcomes = await asyncio.gather(*(search(q) for q in queries[:MAX_DEEP_SEARCHES]),
                                        return_exceptions=True)
        hits = [o for o in outcomes if isinstance(o, dict)]
        if not hits:
            raise next(o for o in outcomes if isinstance(o, BaseException))
        await request.report("Writing the summary")
        summary = await self._synthesise(query, hits)
        return {"searches": hits, "searches_run": len(hits)}, summary

    @staticmethod
    def _brief(hit: dict) -> str:
        if hit.get("answer"):
            return str(hit["answer"])[:400]
        if hit.get("results"):
            return "; ".join(str(r.get("title", "")) for r in hit["results"][:3])
        return str(hit.get("text", ""))[:400]

    async def _synthesise(self, query: str, hits: list[dict]) -> str:
        material = "\n\n".join(f"[{h['query']}] {self._brief(h)}" for h in hits)
        try:
            client = self.llm()
        except RuntimeError:
            return material[:600]
        messages = [
            {"role": "system", "content": "Answer in exactly two short sentences using only the notes given."},
            {"role": "user", "content": f"Question: {query}\n\nNotes:\n{material}"}]
        parts: list[str] = []
        try:
            async for kind, val in client.stream(messages):
                if kind == "text":
                    parts.append(val)
        except Exception as e:                                       # noqa: BLE001
            log.warning("synthesis failed: %s", type(e).__name__)
            return material[:600]
        return "".join(parts).strip() or material[:600]
