"""OpenRouter live credit and key budget checker for in-cabin voice and coordinator agents."""
from __future__ import annotations

import logging
from typing import Any

import httpx

log = logging.getLogger("openrouter.credits")

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
DEFAULT_LOW_CREDIT_USD = 1.00


def _clean_num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), 4)
    except (TypeError, ValueError):
        return None


def _credit_summary(eff: float | None, acct_rem: float | None, key_rem: float | None, low: bool) -> str:
    if eff is None and acct_rem is None and key_rem is None:
        return "OpenRouter key is active with no fixed spend limit."
    parts: list[str] = []
    if acct_rem is not None:
        parts.append(f"account ${acct_rem:.2f} remaining")
    if key_rem is not None:
        parts.append(f"key limit ${key_rem:.2f} remaining")
    joined = " and ".join(parts) if parts else f"${eff:.2f} remaining"
    warn = " Low credit — consider topping up before long deep research." if low else ""
    return f"OpenRouter has {joined}.{warn}"


async def fetch_openrouter_credits(cfg, http: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Check remaining OpenRouter API key budget and (when permitted) account credit balance.

    Never logs or returns API keys, management keys, or key prefixes.
    """
    api_key = (cfg.get("OPENROUTER_API_KEY", "") if cfg is not None else "").strip()
    if not api_key:
        return {
            "available": False,
            "error": "OPENROUTER_API_KEY is not configured.",
            "low_credit": False,
            "summary": "OpenRouter is not configured with an API key.",
        }

    mgmt_key = (cfg.get("OPENROUTER_MANAGEMENT_KEY", "") if cfg is not None else "").strip() or api_key
    try:
        low_thresh = float(cfg.get("OPENROUTER_LOW_CREDIT_USD") or DEFAULT_LOW_CREDIT_USD) if cfg is not None else DEFAULT_LOW_CREDIT_USD
    except (TypeError, ValueError):
        low_thresh = DEFAULT_LOW_CREDIT_USD

    owns_client = http is None
    client = http or httpx.AsyncClient(timeout=8.0)
    try:
        key_data: dict[str, Any] = {}
        try:
            kr = await client.get(OPENROUTER_KEY_URL, headers={"Authorization": f"Bearer {api_key}"})
            if kr.status_code < 400:
                key_data = (kr.json() or {}).get("data") or {}
            elif kr.status_code in (401, 403):
                return {
                    "available": False,
                    "error": f"OpenRouter key rejected (HTTP {kr.status_code}).",
                    "low_credit": True,
                    "summary": "OpenRouter API key was rejected; please check credentials.",
                }
        except httpx.HTTPError as e:
            return {
                "available": False,
                "error": f"OpenRouter unreachable ({type(e).__name__}).",
                "low_credit": False,
                "summary": "Could not reach OpenRouter to check credits right now.",
            }

        acct_total = None
        acct_usage = None
        acct_rem = None
        acct_ok = False
        try:
            cr = await client.get(OPENROUTER_CREDITS_URL, headers={"Authorization": f"Bearer {mgmt_key}"})
            if cr.status_code < 400:
                cdata = (cr.json() or {}).get("data") or {}
                acct_total = _clean_num(cdata.get("total_credits"))
                acct_usage = _clean_num(cdata.get("total_usage"))
                if acct_total is not None and acct_usage is not None:
                    acct_rem = round(max(0.0, acct_total - acct_usage), 4)
                    acct_ok = True
        except httpx.HTTPError:
            pass

        key_limit = _clean_num(key_data.get("limit"))
        key_rem = _clean_num(key_data.get("limit_remaining"))
        key_usage = _clean_num(key_data.get("usage"))
        candidates = [v for v in (acct_rem, key_rem) if v is not None]
        effective = min(candidates) if candidates else None
        low = bool(effective is not None and effective <= low_thresh)
        return {
            "available": True,
            "is_free_tier": bool(key_data.get("is_free_tier", False)),
            "key_limit_usd": key_limit,
            "key_remaining_usd": key_rem,
            "key_usage_usd": key_usage,
            "account_credits_available": acct_ok,
            "account_total_usd": acct_total,
            "account_usage_usd": acct_usage,
            "account_remaining_usd": acct_rem,
            "effective_remaining_usd": effective,
            "low_credit": low,
            "low_credit_threshold_usd": low_thresh,
            "summary": _credit_summary(effective, acct_rem, key_rem, low),
        }
    finally:
        if owns_client:
            await client.aclose()


SCHEMA = {
    "type": "function",
    "function": {
        "name": "openrouter_credits_get",
        "description": (
            "Check remaining OpenRouter API credit and key budget before starting long conversations "
            "or background deep research."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}


def install(engine) -> None:
    tools = getattr(engine, "tools", None)
    if tools is None:
        return

    async def openrouter_credits_get():
        res = await fetch_openrouter_credits(getattr(engine, "cfg", None), getattr(engine, "http", None))
        return res, None, None

    tools.extend([SCHEMA], {"openrouter_credits_get": openrouter_credits_get}, {"openrouter_credits_get": "Checking credits"})
