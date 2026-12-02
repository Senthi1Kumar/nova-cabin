"""Declarative surface routing & dynamic AutoToolsetCoordinator across Layer 1 and A2A peers."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_ROUTING_PATH = Path(__file__).with_name("surface_routing.json")

_DOMAIN_KEYWORDS: dict[str, re.Pattern[str]] = {
    "vehicle": re.compile(
        r"\b(ac|air|temp|climate|heat|heater|seat|fan|window|sunroof|light|battery|range|tire|diagnostic|volume|music|car|cabin)\b",
        re.IGNORECASE,
    ),
    "navigation": re.compile(
        r"\b(nav|navigate|route|drive|directions?|traffic|map|gps|where am i|near|nearby|charger|ev|supercharger|stop|waypoint|home|work|office|school|eta|detour|3d|overview|north)\b",
        re.IGNORECASE,
    ),
    "workspace_read": re.compile(
        r"\b(mail|email|gmail|inbox|message|calendar|schedule|meeting|event|agenda|drive|doc|docs|document|file|folder|task|tasks|todo|workspace|brief|contact|contacts|people|draft|cc|bcc|reply|compose)\b",
        re.IGNORECASE,
    ),
    "commerce": re.compile(
        r"\b(order|buy|food|coffee|menu|cart|checkout|pay|card|wallet|purchase|shop|store|restaurant|delivery)\b",
        re.IGNORECASE,
    ),
}


def load_surface_routing(path: Path | None = None) -> dict[str, Any]:
    target = path or _ROUTING_PATH
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "domains": {}, "a2a_backends": {}}


class AutoToolsetCoordinator:
    """Selects active foreground tool schemas dynamically from utterance + live cockpit state.

    Guarantees that:
    - Core + Gateway task/delegation tools (``agent_deep``, ``agent_research``,
      ``agent_task_*``, ``respond_permission``, etc.) are always available.
    - When the utterance or live cockpit state (active navigation, open cart, running jobs)
      indicates specific domains, matching toolsets are attached cleanly without bloating prompts.
    - When intent is open/ambiguous (no strong domain signal), all schemas remain available
      so tool recall is never hurt.
    """

    def __init__(self, routing: dict[str, Any] | None = None) -> None:
        self.routing = routing or load_surface_routing()
        domains = self.routing.get("domains") or {}
        self._by_domain: dict[str, set[str]] = {
            name: set(cfg.get("tools") or [])
            for name, cfg in domains.items()
            if isinstance(cfg, dict)
        }
        self._tool_to_domain: dict[str, str] = {}
        for dom, names in self._by_domain.items():
            for n in names:
                self._tool_to_domain[n] = dom

    def active_domains(self, user_text: str, engine=None) -> set[str]:
        matched: set[str] = {"core", "gateway_contract"}
        text = (user_text or "").strip()
        hits = 0
        for domain, rx in _DOMAIN_KEYWORDS.items():
            if rx.search(text):
                matched.add(domain)
                hits += 1

        # Include live state-active domains regardless of exact wording (follow-up turns).
        if engine is not None:
            if getattr(engine, "nav_open", False) or getattr(getattr(getattr(engine, "nav", None), "agent", None), "active", False):
                matched.add("navigation")
            shop = getattr(engine, "shop", None)
            if shop is not None and (getattr(shop, "co", None) is not None or getattr(shop, "place", None) is not None):
                matched.add("commerce")
            pay = getattr(engine, "payment", None)
            if pay is not None and getattr(pay, "co", None) is not None:
                matched.add("commerce")

        # Ambiguous conversational turn -> keep all foreground tools available for 100% recall.
        if hits == 0:
            matched.update(self._by_domain.keys())
        return matched

    def select_schemas(self, schemas: list[dict], user_text: str, engine=None) -> list[dict]:
        if not schemas:
            return []
        active = self.active_domains(user_text, engine=engine)
        out: list[dict] = []
        for s in schemas:
            name = str((s.get("function") or {}).get("name") or "")
            dom = self._tool_to_domain.get(name)
            # Any plugin-registered tool not listed in static surface_routing stays exposed.
            if dom is None or dom in active:
                out.append(s)
        return out or list(schemas)

    def match_a2a_peers(self, objective: str, mesh=None) -> list[str]:
        """Rank registered A2A peer agent IDs whose AgentCard skills match ``objective``."""
        text = (objective or "").lower()
        scores: list[tuple[int, str]] = []
        if mesh is not None:
            for card in mesh.list_cards():
                score = sum(
                    1
                    for sk in card.skills
                    for tag in sk.tags
                    if tag.lower() in text
                )
                if score > 0:
                    scores.append((score, card.id))
        else:
            for peer_id, tags in (self.routing.get("a2a_backends") or {}).items():
                score = sum(1 for t in tags if str(t).lower() in text)
                if score > 0:
                    scores.append((score, peer_id))
        scores.sort(key=lambda item: (-item[0], item[1]))
        return [pid for _, pid in scores]


__all__ = ["AutoToolsetCoordinator", "load_surface_routing"]
