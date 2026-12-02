"""OpenTelemetry tracing for the Pipecat pipelines, exported over OTLP/HTTP.

Off unless ``OTEL_ENABLED`` is true. When on, ``setup_tracing`` installs a tracer provider whose
spans leave through a ``BatchSpanProcessor`` (a background thread, so the audio path never waits on
the network) to ``OTEL_EXPORTER_OTLP_ENDPOINT``. The pipeline builders ask ``worker_kwargs`` for the
``PipelineWorker`` arguments that make Pipecat emit a ``conversation`` span with one ``turn`` span per
turn, and ``attach`` the worker so the engine's turn marks (``speech_end``, ``stt_done``,
``first_token``, ``first_audio``, ...) land as events on the turn span that is open.

OTLP/HTTP (port 4318) is used rather than gRPC: the Pi needs no ``grpcio`` wheel, and MLflow only
accepts OTLP/HTTP. A collector in front can still fan out to gRPC backends.
"""
from __future__ import annotations

import atexit
import logging
import os
import socket
import threading
import uuid
import weakref
from collections.abc import Sequence
from importlib import metadata
from typing import Any

log = logging.getLogger("nova.otel")

DEFAULT_ENDPOINT = "http://localhost:4318"
DEFAULT_SERVICE = "nova-cabin"
_GRPC_PORT, _HTTP_PORT = ":4317", ":4318"

_lock = threading.Lock()
_provider: Any = None
_session_id: str | None = None
_workers: list[tuple[str, weakref.ref]] = []


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _get(settings, key: str, default: str = "") -> str:
    val = settings.get(key) if settings is not None else ""
    return str(val or os.environ.get(key) or default)


def _version() -> str:
    try:
        return metadata.version("nova-cabin")
    except metadata.PackageNotFoundError:
        from .. import __version__
        return __version__


def _traces_url(endpoint: str) -> str:
    """The OTLP/HTTP traces URL for a base endpoint; a gRPC port is mapped to its HTTP sibling."""
    base = endpoint.strip().rstrip("/")
    if base.endswith("/v1/traces"):
        return base
    if base.endswith(_GRPC_PORT):
        log.warning("OTLP/HTTP is used; sending to port 4318 instead of 4317")
        base = base[: -len(_GRPC_PORT)] + _HTTP_PORT
    return base + "/v1/traces"


class _SafeExporter:
    """Wraps a span exporter: the first failure is logged once and the exporter switches itself off."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self._dead = False

    def export(self, spans: Sequence):
        from opentelemetry.sdk.trace.export import SpanExportResult
        if self._dead:
            return SpanExportResult.FAILURE
        try:
            return self._inner.export(spans)
        except Exception:
            self._dead = True
            log.exception("trace export failed; tracing export is off for this run")
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        try:
            self._inner.shutdown()
        except Exception:                                            # noqa: BLE001, S110
            pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def session_id() -> str | None:
    """The conversation id shared by every worker of this run; None while tracing is off."""
    return _session_id


def active() -> bool:
    return _provider is not None


def setup_tracing(settings, exporter=None) -> bool:
    """Install the tracer provider; False (and nothing installed) when tracing is off or cannot start.

    ``exporter`` replaces the OTLP exporter (tests pass an in-memory one)."""
    global _provider, _session_id
    if not _truthy(_get(settings, "OTEL_ENABLED")):
        return False
    with _lock:
        if _provider is not None:
            return True
        try:
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            if exporter is None:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )
                exporter = OTLPSpanExporter(endpoint=_traces_url(_get(settings, "OTEL_EXPORTER_OTLP_ENDPOINT",
                                                                       DEFAULT_ENDPOINT)), timeout=5)
            resource = Resource.create({
                "service.name": _get(settings, "OTEL_SERVICE_NAME", DEFAULT_SERVICE),
                "service.version": _version(),
                "service.instance.id": socket.gethostname(),
                "host.name": socket.gethostname(),
            })
            provider = TracerProvider(resource=resource)
            provider.add_span_processor(BatchSpanProcessor(_SafeExporter(exporter)))
            trace.set_tracer_provider(provider)
        except Exception:
            log.exception("could not start OpenTelemetry tracing; it stays off")
            return False
        _provider, _session_id = provider, uuid.uuid4().hex[:16]
        atexit.register(shutdown)
        log.info("tracing on, session %s", _session_id)
        return True


def shutdown() -> None:
    """Flush pending spans and drop the provider (end of run, and between tests)."""
    global _provider, _session_id
    with _lock:
        provider, _provider, _session_id = _provider, None, None
        _workers.clear()
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:                                            # noqa: BLE001, S110
            pass


def worker_kwargs(role: str) -> dict[str, Any]:
    """``PipelineWorker`` arguments that turn Pipecat tracing on; empty while tracing is off."""
    if _provider is None:
        return {}
    return {"enable_tracing": True, "conversation_id": _session_id,
            "additional_span_attributes": {"nova.role": role}}


def attach(worker, role: str) -> None:
    """Register a traced worker so engine marks can be added to its open turn span."""
    if _provider is None:
        return
    _workers.append((role, weakref.ref(worker)))


def _current_span():
    for _, ref in tuple(_workers):
        worker = ref()
        span = getattr(getattr(worker, "_turn_trace_observer", None), "_current_span", None)
        if span is not None:
            return span
    return None


def mark(name: str, wall_time: float) -> None:
    """Add an engine turn mark as an event on the open turn span (none open: dropped)."""
    if _provider is None:
        return
    try:
        span = _current_span()
        if span is not None:
            span.add_event(f"nova.{name}", timestamp=int(wall_time * 1e9))
    except Exception:                                                # noqa: BLE001, S110
        pass


def turn_done(rec: dict) -> None:
    """Stage durations of a finished turn as attributes on the open turn span."""
    if _provider is None:
        return
    try:
        span = _current_span()
        if span is None:
            return
        span.set_attribute("nova.turn_id", str(rec.get("turn_id")))
        for key in ("stt_ms", "first_token_ms", "tools_ms", "tts_first_ms", "first_audio_ms", "total_ms",
                    "ttfa_ms"):
            if rec.get(key) is not None:
                span.set_attribute(f"nova.{key}", float(rec[key]))
    except Exception:                                                # noqa: BLE001, S110
        pass


def span_event(name: str, attributes: dict | None = None) -> None:
    """Add an event to the open turn span (none open, or tracing off: dropped)."""
    if _provider is None:
        return
    try:
        span = _current_span()
        if span is not None:
            span.add_event(name, attributes=attributes or {})
    except Exception:                                                # noqa: BLE001, S110
        pass
