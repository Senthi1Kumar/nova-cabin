---
name: navigation-mapbox
description: Search nearby POIs and EV chargers via Mapbox/Places, inspect route distance and toll status, and start or stop in-car turn-by-turn navigation.
---

# Navigation & Mapbox Skill

1. **Resolve first:** Use `mapbox_search_places` or `find_places` (`T0`) before routing when the destination is ambiguous.
2. **Coarse privacy:** Pass only current coarse vehicle location; never leak exact home addresses in external web searches.
3. **Toll & delay disclosures:** If a route includes tolls (`toll` / `has_tolls`), explicitly mention it in your final summary (`toll_road` obligation).
4. **Live UI handoff:** Starting navigation (`navigate_to` or `mapbox_directions`) updates the cockpit `NavPanel`.
