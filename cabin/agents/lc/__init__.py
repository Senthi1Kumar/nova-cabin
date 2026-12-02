"""LangChain research pipeline. Nothing outside ``cabin.agents`` imports this package."""
from __future__ import annotations


def available() -> bool:
    """True when the LangChain packages the pipeline needs are importable."""
    try:
        import langchain  # noqa: F401
        import langchain_openai  # noqa: F401
    except ImportError:
        return False
    return True
