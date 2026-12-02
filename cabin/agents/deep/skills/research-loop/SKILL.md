---
name: research-loop
description: Conduct multi-source grounded research with Exa and Tavily, offload heavy synthesis to research-local or Cloud MDA research-mda, and return source-cited executive briefs.
---

# Research Loop Skill

1. **Workspace pre-check (`T0`):** Before or while running deep research on user/project topics, call `workspace_check_existing` via `google-workspace` to see existing Drive docs, recent file activity, Gmail threads, Calendar context, or Tasks.
2. **Quick vs. Deep:** Use single-shot `exa_search` or `tavily_search` (`T0`) for straightforward factual lookups; delegate comparisons, multi-topic surveys, or deep reports to `research-local` or `research-mda`.
3. **Error failover:** If Exa fails or returns `ERROR:`, immediately fall back to `tavily_search` and report the primary source limitation if needed.
4. **Strict grounding:** Cite only retrieved URLs/domains and numbers observed in tool outputs; never invent prices, specs, or URLs.
5. **Structured Google Docs export (`T2`):** Format deep research with an Executive Summary, Key Findings Summary, Detailed Sections, Open Questions, and numbered Sources; use `workspace_export_research_doc` (which requires voice/touch HITL confirmation). Keep spoken driving summaries concise (~40 words).
