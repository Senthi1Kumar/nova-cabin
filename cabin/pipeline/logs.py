"""Pipecat's loguru output, routed through the standard ``logging`` setup.

Pipecat writes its own loguru records (DEBUG by default) straight to stderr. At DEBUG that includes the whole LLM
context on every inference (the system prompt with the memory profile and location, and the conversation) and every
frame link. ``route_pipecat_logging`` replaces that sink with one that forwards records to the ``pipecat`` logger,
so they share the app's handlers and level, at INFO unless ``LOG_LEVEL=DEBUG`` or ``PIPECAT_LOG_LEVEL`` says
otherwise. Below DEBUG the context logging is also switched off at its source.
"""
from __future__ import annotations

import logging
import os

from loguru import logger

LEVELS = ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL")
_PY_LEVEL = {"TRACE": 5, "DEBUG": logging.DEBUG, "INFO": logging.INFO, "SUCCESS": logging.INFO,
             "WARNING": logging.WARNING, "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}
_forwarder: int | None = None


def pipecat_level(cfg=None) -> str:
    """``PIPECAT_LOG_LEVEL`` when it names a level, else DEBUG when ``LOG_LEVEL=DEBUG``, else INFO."""
    get = getattr(cfg, "get", None)
    explicit = (get("PIPECAT_LOG_LEVEL", "") if get else os.environ.get("PIPECAT_LOG_LEVEL", "")).strip().upper()
    if explicit in LEVELS:
        return explicit
    app = (get("LOG_LEVEL", "INFO") if get else os.environ.get("LOG_LEVEL", "INFO")).strip().upper()
    return "DEBUG" if app == "DEBUG" else "INFO"


def _forward(message) -> None:
    record = message.record
    exc = record["exception"]
    logging.getLogger("pipecat").log(_PY_LEVEL.get(record["level"].name, logging.INFO), "%s", record["message"],
                                     exc_info=(exc.type, exc.value, exc.traceback) if exc else None)


def route_pipecat_logging(cfg=None) -> str:
    """Install the forwarding sink once (a second call replaces it) and return the level it passes."""
    global _forwarder
    level = pipecat_level(cfg)
    if _forwarder is None:
        logger.remove()                                              # Pipecat's own stderr sink
    else:
        logger.remove(_forwarder)
    if level not in ("TRACE", "DEBUG"):
        os.environ.setdefault("PIPECAT_LOG_LLM_CONTEXT", "off")
    _forwarder = logger.add(_forward, level=level, format="{message}", backtrace=False, diagnose=False)
    logging.getLogger("pipecat").setLevel(_PY_LEVEL[level])
    return level


__all__ = ["pipecat_level", "route_pipecat_logging"]
