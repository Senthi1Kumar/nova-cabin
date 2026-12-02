"""Settings from .env (no external dependency) with process-env override."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def models_dir() -> Path:
    """Folder for nova-cabin's own model files; not created here."""
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "nova-cabin" / "models"

# Names read from the process environment even when .env does not list them.
ENV_KEYS = ("AIC_SDK_LICENSE", "AIC_MODEL_DIR", "AIC_VAD_MODEL", "AIC_ENHANCE_MODEL",
            "AIC_ENHANCEMENT_LEVEL", "AIC_TYTO_ENABLED", "VAD_ENGINE", "VAD_ENHANCE",
            "VAD_MIN_VOLUME", "VOICE_PIPELINE", "LLM_PIPELINE",
            "STT_FALLBACK_BACKLOG_MS", "STT_FINAL_TIMEOUT_MS", "STT_FALLBACK_THERMAL_LEVEL", "LISTENER_WATCHDOG_S", "PARAKEET_PARTIALS", "SPEAKER_TAG",
            "SPEAKER_TAG_DRIVER_MIN", "SPEAKER_TAG_PASSENGER_MAX", "SPEAKER_GATE", "SPEAKER_GATE_MIN_SCORE",
            "MAPBOX_SECRET_TOKEN", "MAPBOX_MCP_URL", "MAPBOX_MCP_CMD", "AUTO_TOOLSET_ROUTING",
            "LIVEKIT_ROOM_ENABLED", "LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_ROOM",
            "LIVEKIT_WAKE_REQUIRED", "SESSION_SERVER_ENABLED", "SESSION_HOST", "SESSION_PORT", "SESSION_TOKEN_SECRET",
            "SESSION_TLS_CERT", "SESSION_TLS_KEY", "SESSION_IDLE_TIMEOUT_S", "SESSION_WAKE_REQUIRED", "AGENT_TIMEOUT_S", "AGENT_JOB_TIMEOUT_S", "AGENT_JOB_AGENTS",
            "AGENT_JOB_ANNOUNCE", "FLOWS_ENABLED", "STRIPE_SECRET_KEY", "TWILIO_ACCOUNT_SID",
            "TWILIO_VERIFY_SERVICE_SID", "TWILIO_API_KEY_SID", "TWILIO_API_KEY_SECRET", "DRIVER_PHONE",
            "OTEL_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME", "MLFLOW_EXPERIMENT_ID",
            "FINCHVOX_ENDPOINT", "FILLER_AFTER_MS", "BARGE_VERIFY_S", "LLM_FALLBACK_MODELS")

PROVIDERS = {
    #            base_url                                                key env              model env
    "openrouter": ("https://openrouter.ai/api/v1",                      "OPENROUTER_API_KEY", "OPENROUTER_MODEL"),
    "openai":     (None,                                                "OPENAI_API_KEY",     "OPENAI_MODEL"),
    "gemini":     ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "GEMINI_MODEL"),
    "xai":        ("https://api.x.ai/v1",                               "XAI_API_KEY",        "XAI_MODEL"),
    "anthropic":  ("https://api.anthropic.com/v1",                      "ANTHROPIC_API_KEY",  "ANTHROPIC_MODEL"),
    "groq":       ("https://api.groq.com/openai/v1",                    "GROQ_API_KEY",       "GROQ_MODEL"),
}
DEFAULT_FALLBACK_MODEL = "deepseek/deepseek-v4.1-flash"
PROVIDER_LABEL = {"openrouter": "OpenRouter", "openai": "OpenAI", "gemini": "Gemini",
                  "xai": "Grok", "anthropic": "Claude", "groq": "Groq"}


def load_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in "\"'" and v[-1:] == v[:1] and len(v) >= 2:
            v = v[1:-1]
        elif v.startswith("#"):
            v = ""                                  # empty value followed by a comment
        else:
            v = v.split(" #", 1)[0].split("\t#", 1)[0].strip()
        out[k.strip()] = v
    return out


def _vault_secrets(root: Path) -> dict[str, str]:
    """The secrets in ``root/.env.vault``; empty, with one error logged, when the vault cannot be opened."""
    from . import vault
    try:
        return {k: v for k, v in vault.read(vault.vault_path(root)).items() if v}
    except vault.VaultError as e:
        if str(e) not in _VAULT_WARNED:
            _VAULT_WARNED.add(str(e))
            logging.getLogger("vault").error("secrets unavailable: %s", e)
        return {}


_VAULT_WARNED: set[str] = set()


@dataclass
class Settings:
    raw: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, env_file: Path | None = None) -> "Settings":
        env = env_file or ROOT / ".env"
        data = load_dotenv(env)
        data.update(_vault_secrets(env.parent))  # secrets decrypted into memory only
        for k, v in os.environ.items():          # real env wins
            if k in data or k in ENV_KEYS or k.endswith(("_API_KEY", "_TOKEN", "_MODEL", "_PROVIDER", "_URL")):
                data[k] = v
        return cls(data)

    # ── typed accessors ──
    def get(self, key: str, default: str = "") -> str:
        v = self.raw.get(key, "")
        return v if v != "" else default

    def set(self, key: str, value: str | None) -> None:
        """Change one value in memory only; ``None`` or an empty string removes it."""
        if value:
            self.raw[key] = value
        else:
            self.raw.pop(key, None)

    def num(self, key: str, default: float) -> float:
        try:
            return float(self.get(key, str(default)))
        except ValueError:
            return default

    def flag(self, key: str, default: bool = False) -> bool:
        return self.get(key, "true" if default else "false").lower() in ("1", "true", "yes", "on")

    # ── LLM ──
    def llm(self) -> dict | None:
        pref = self.get("LLM_PROVIDER", "openrouter").lower()
        order = [pref] + [p for p in PROVIDERS if p != pref]
        for p in order:
            if p not in PROVIDERS:
                continue
            base, key_env, model_env = PROVIDERS[p]
            key = self.get(key_env)
            if not key:
                continue
            if p == "openai":
                base = self.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            model = self.get("LLM_MODEL") if p == pref and self.get("LLM_MODEL") else self.get(model_env)
            return {"provider": p, "label": PROVIDER_LABEL[p], "base_url": base.rstrip("/"),
                    "api_key": key, "model": model,
                    "temperature": self.get("LLM_TEMPERATURE"),
                    "reasoning_effort": self.get("LLM_REASONING_EFFORT"),
                    "fallbacks": self.fallback_models(p)}

    def fallback_models(self, provider: str) -> list[str]:
        """Models OpenRouter may serve when the primary fails before streaming: ``LLM_FALLBACK_MODELS`` (comma
        list, empty for none), else one default. Other providers have no such routing and get none."""
        if provider != "openrouter":
            return []
        raw = self.raw.get("LLM_FALLBACK_MODELS")
        if raw is None:
            return [DEFAULT_FALLBACK_MODEL]
        return [m.strip() for m in raw.split(",") if m.strip()]
        return None

    def nemotron(self) -> dict | None:
        """Streaming Nemotron ASR settings, or None when no model path is configured."""
        model = self.get("NEMOTRON_MODEL")
        if not model:
            return None
        return {"model_path": model, "library": self.get("TRANSCRIBE_LIBRARY"),
                "n_threads": int(self.num("NEMOTRON_THREADS", 2)),
                "language": self.get("NEMOTRON_LANGUAGE", "en-US")}

    def stt_fallback(self) -> dict:
        """When the Pipecat listener hands a turn to the fallback recogniser, and when it gives up on itself."""
        return {"backlog_ms": self.num("STT_FALLBACK_BACKLOG_MS", 1000),
                "final_timeout_s": self.num("STT_FINAL_TIMEOUT_MS", 600) / 1000,
                "thermal_level": int(self.num("STT_FALLBACK_THERMAL_LEVEL", 3)),
                "watchdog_s": self.num("LISTENER_WATCHDOG_S", 5),
                "parakeet_partials": self.get("PARAKEET_PARTIALS", "off").lower()}

    @property
    def metric(self) -> bool:
        return self.get("UNITS", "imperial").lower() == "metric"

    def summary(self) -> dict[str, str]:
        llm = self.llm()
        return {"llm": f"{llm['label']} · {llm['model']}" if llm else "none"}
