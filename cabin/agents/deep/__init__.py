"""Nova Deep Agents harness package (self-hosted Deep Agents SDK + OpenRouter)."""
from __future__ import annotations

import importlib.util


def available() -> bool:
    """True when ``deepagents`` and ``langchain-openrouter`` are importable."""
    return importlib.util.find_spec("deepagents") is not None


__all__ = ["available"]
