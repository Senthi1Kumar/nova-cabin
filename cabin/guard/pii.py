"""Personal-data placeholders for text that leaves the device for a cloud model.

    r = Redactor()
    r.redact("mail a@b.co")        # "mail <EMAIL_1>"
    r.restore("ok <EMAIL_1>")      # "ok a@b.co"

A distinct value keeps one placeholder for the life of the Redactor, so a model can refer to it across turns. The
mapping lives in memory only and is never logged or written out.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_ADDR = re.compile(
    r"(?<![\w])\d{1,6}(?:[ ]+[A-Za-z][A-Za-z.'-]*){1,4}[ ]+"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Way|Court|Ct)\b\.?")
_CARD = re.compile(r"(?<![\d.])\d(?:[ -]?\d){12,18}(?!\d)")
_PHONE = re.compile(
    r"(?<![\w+])(?:"
    r"\+\d{1,3}[ .-]?\(?\d{1,4}\)?(?:[ .-]?\d{2,4}){2,4}"          # E.164 and international groupings
    r"|(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}"            # 10-digit US
    r"|\d{5}[ -]\d{5}"                                              # 10-digit IN, 5+5
    r")(?!\d)")
_PLACEHOLDER = re.compile(r"<(EMAIL|PHONE|CARD|ADDR)_(\d+)>")
_PARTIAL = re.compile(r"<[A-Z_0-9]{0,11}$")
HOLD_BACK = 12
_NEUTRAL = {"EMAIL": "that email", "PHONE": "that number", "CARD": "that card", "ADDR": "that address"}


def luhn_ok(digits: str) -> bool:
    if not 13 <= len(digits) <= 19 or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


class StreamRestorer:
    """Restores placeholders in streamed chunks, holding back a trailing partial ``<...`` until it completes."""

    def __init__(self, redactor: Redactor) -> None:
        self._r = redactor
        self._tail = ""

    def __call__(self, chunk: str) -> str:
        text = self._tail + chunk
        self._tail = ""
        cut = text.rfind("<")
        if cut >= 0 and len(text) - cut <= HOLD_BACK and _PARTIAL.match(text, cut):
            self._tail, text = text[cut:], text[:cut]
        return self._r.restore(text)

    def flush(self) -> str:
        tail, self._tail = self._tail, ""
        return self._r.restore(tail)


class Redactor:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._by_value: dict[tuple[str, str], str] = {}
        self._by_placeholder: dict[str, str] = {}
        self._counts: dict[str, int] = {}

    def reset(self) -> None:
        self._by_value.clear()
        self._by_placeholder.clear()
        self._counts.clear()

    def _placeholder(self, kind: str, key: str, raw: str) -> str:
        found = self._by_value.get((kind, key))
        if found is not None:
            return found
        n = self._counts.get(kind, 0) + 1
        self._counts[kind] = n
        ph = f"<{kind}_{n}>"
        self._by_value[(kind, key)] = ph
        self._by_placeholder[ph] = raw
        return ph

    def redact(self, text: str) -> str:
        if not self.enabled or not text:
            return text
        text = _EMAIL.sub(lambda m: self._placeholder("EMAIL", m.group(0).lower(), m.group(0)), text)
        text = _ADDR.sub(lambda m: self._placeholder("ADDR", " ".join(m.group(0).lower().split()), m.group(0)), text)

        def card(m: re.Match) -> str:
            digits = re.sub(r"\D", "", m.group(0))
            return self._placeholder("CARD", digits, m.group(0)) if luhn_ok(digits) else m.group(0)
        text = _CARD.sub(card, text)
        return _PHONE.sub(lambda m: self._placeholder("PHONE", re.sub(r"\D", "", m.group(0)), m.group(0)), text)

    def restore(self, text: str) -> str:
        if not self.enabled or not text or "<" not in text:
            return text
        return _PLACEHOLDER.sub(lambda m: self._by_placeholder.get(m.group(0), _NEUTRAL[m.group(1)]), text)

    def stream_restorer(self) -> StreamRestorer:
        return StreamRestorer(self)

    def redact_obj(self, obj: Any) -> Any:
        """``redact`` over every string in a nested dict/list/str; other values pass through."""
        return self._walk(obj, self.redact)

    def restore_obj(self, obj: Any) -> Any:
        return self._walk(obj, self.restore)

    def _walk(self, obj: Any, fn: Callable[[str], str]) -> Any:
        if isinstance(obj, str):
            return fn(obj)
        if isinstance(obj, dict):
            return {k: self._walk(v, fn) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._walk(v, fn) for v in obj]
        return obj

    def redact_messages(self, messages: list) -> list:
        """OpenAI-style chat messages with every text (content, tool-call arguments) redacted; input is untouched."""
        if not self.enabled:
            return messages
        out = []
        for msg in messages:
            if not isinstance(msg, dict):
                out.append(msg)
                continue
            msg = dict(msg)
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = self.redact(content)
            elif isinstance(content, list):
                msg["content"] = [
                    {**p, "text": self.redact(p["text"])} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
                    for p in content]
            calls = msg.get("tool_calls")
            if isinstance(calls, list):
                msg["tool_calls"] = [self._redact_call(c) for c in calls]
            out.append(msg)
        return out

    def _redact_call(self, call: Any) -> Any:
        fn = call.get("function") if isinstance(call, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
            return {**call, "function": {**fn, "arguments": self.redact(fn["arguments"])}}
        return call

    def restore_arguments(self, arguments: Any) -> Any:
        """Tool-call arguments (a JSON string or parsed value) with placeholders put back."""
        if not self.enabled:
            return arguments
        if isinstance(arguments, str):
            if "<" not in arguments:
                return arguments
            import json
            try:
                return json.dumps(self.restore_obj(json.loads(arguments)))
            except ValueError:
                return self.restore(arguments)
        return self.restore_obj(arguments)


def coarse_coords(lat: float, lon: float) -> tuple[float, float]:
    return round(lat, 2), round(lon, 2)
