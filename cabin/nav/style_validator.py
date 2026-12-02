"""Offline Mapbox token security and style quality checks."""
from __future__ import annotations

from typing import Any


def audit_mapbox_token(token: str | None) -> dict[str, Any]:
    """Classify a Mapbox token safely without ever returning or logging the token value."""
    t = str(token or "").strip()
    if not t:
        return {"present": False, "kind": "missing", "valid": False, "warnings": ["MAPBOX_ACCESS_TOKEN is empty."]}
    low = t.lower()
    if any(ch.isspace() for ch in t) or "your_" in low or "placeholder" in low or "example" in low:
        return {
            "present": True,
            "kind": "placeholder",
            "valid": False,
            "warnings": ["MAPBOX_ACCESS_TOKEN looks like an unconfigured placeholder."],
        }
    if t.startswith("sk."):
        return {
            "present": True,
            "kind": "secret",
            "valid": True,
            "warnings": ["Secret sk.* token configured in client runtime; prefer public pk.* with URL/scope bounds."],
        }
    if t.startswith("pk."):
        return {"present": True, "kind": "public", "valid": True, "warnings": []}
    if t.startswith("tk."):
        return {"present": True, "kind": "temporary", "valid": True, "warnings": []}
    return {
        "present": True,
        "kind": "other",
        "valid": low not in ("none", "null", "unset", "disabled"),
        "warnings": ["Non-standard Mapbox token prefix."],
    }


def _parse_hex_rgb(color: str) -> tuple[float, float, float] | None:
    s = str(color or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) not in (6, 8):
        return None
    try:
        r = int(s[0:2], 16) / 255.0
        g = int(s[2:4], 16) / 255.0
        b = int(s[4:6], 16) / 255.0
    except ValueError:
        return None
    return (r, g, b)


def _rel_luminance(rgb: tuple[float, float, float]) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = lin(rgb[0]), lin(rgb[1]), lin(rgb[2])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def wcag_contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Compute WCAG 2.1 contrast ratio between two hex colors (#RGB / #RRGGBB)."""
    fg = _parse_hex_rgb(fg_hex)
    bg = _parse_hex_rgb(bg_hex)
    if fg is None or bg is None:
        return 0.0
    l1 = _rel_luminance(fg)
    l2 = _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def validate_cabin_layers(layers: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate custom Mapbox Style Spec JSON layers against cockpit quality rules."""
    errors: list[str] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    for idx, layer in enumerate(layers or ()):
        if not isinstance(layer, dict):
            errors.append(f"layer[{idx}] is not a dict")
            continue
        lid = str(layer.get("id") or "")
        ltype = str(layer.get("type") or "")
        src = str(layer.get("source") or "")
        if not lid:
            errors.append(f"layer[{idx}] missing id")
        elif lid in seen_ids:
            errors.append(f"duplicate layer id {lid!r}")
        seen_ids.add(lid)
        if not ltype:
            errors.append(f"layer {lid or idx} missing type")
        if ltype != "background" and not src:
            errors.append(f"layer {lid or idx} missing source")
        if ltype == "fill-extrusion":
            minz = float(layer.get("minzoom", 0) or 0)
            if minz < 14.0:
                warnings.append(f"fill-extrusion layer {lid} minzoom={minz} < 14 may hurt Pi GPU frame rate")
        paint = layer.get("paint") or {}
        if ltype == "symbol" and isinstance(paint, dict):
            tc = paint.get("text-color")
            hc = paint.get("text-halo-color")
            if isinstance(tc, str) and isinstance(hc, str) and tc.startswith("#") and hc.startswith("#"):
                ratio = wcag_contrast_ratio(tc, hc)
                if ratio < 4.5:
                    warnings.append(f"symbol layer {lid} text/halo contrast {ratio:.2f} < 4.5")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "layer_count": len(layers or ())}


__all__ = ["audit_mapbox_token", "validate_cabin_layers", "wcag_contrast_ratio"]
