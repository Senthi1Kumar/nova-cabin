"""Pure-Python local geospatial calculations for sub-millisecond corridor, bearing, and waypoint optimization."""
from __future__ import annotations

import math
from typing import Any

_EARTH_R = 6_371_000.0
_METERS_PER_DEG_LAT = 111_320.0


def _latlon(item: Any) -> tuple[float, float]:
    if isinstance(item, dict):
        return float(item["lat"]), float(item["lon"])
    lat = getattr(item, "lat", None)
    lon = getattr(item, "lon", None)
    if lat is not None and lon is not None:
        return float(lat), float(lon)
    return float(item[0]), float(item[1])


def haversine_m(a: Any, b: Any) -> float:
    """Great-circle distance in meters between two points."""
    la1, lo1 = _latlon(a)
    la2, lo2 = _latlon(b)
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    h = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * _EARTH_R * math.asin(math.sqrt(min(1.0, h)))


def bearing_deg(a: Any, b: Any) -> float:
    """Initial forward bearing in degrees [0, 360) from *a* to *b*."""
    la1, lo1 = map(math.radians, _latlon(a))
    la2, lo2 = map(math.radians, _latlon(b))
    dl = lo2 - lo1
    y = math.sin(dl) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def destination_point(origin: Any, bearing: float, distance_m: float) -> tuple[float, float]:
    """Return ``(lat, lon)`` reached by travelling *distance_m* along *bearing* degrees."""
    lat1, lon1 = map(math.radians, _latlon(origin))
    ang = float(distance_m) / _EARTH_R
    brng = math.radians(bearing)
    sin_lat2 = math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(brng)
    lat2 = math.asin(max(-1.0, min(1.0, sin_lat2)))
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0


def point_to_segment_m(p: Any, a: Any, b: Any) -> tuple[float, float]:
    """Return ``(distance_m, fraction_t)`` from *p* to segment ``a -> b`` using local equirectangular projection."""
    pla, plo = _latlon(p)
    ala, alo = _latlon(a)
    bla, blo = _latlon(b)
    scale = math.cos(math.radians(0.5 * (ala + bla)))
    ax, ay = alo * scale, ala
    bx, by = blo * scale, bla
    px, py = plo * scale, pla
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    t = 0.0 if denom <= 1e-18 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    dist_m = math.hypot(px - (ax + t * dx), py - (ay + t * dy)) * _METERS_PER_DEG_LAT
    return dist_m, t


def corridor_filter(
    places: list[Any],
    route_coords: list[Any],
    *,
    max_detour_m: float = 1500.0,
) -> list[dict[str, Any]]:
    """Rank *places* within *max_detour_m* of *route_coords* by ``(detour_m, along_route_m)``."""
    pts = [_latlon(c) for c in (route_coords or ())]
    if len(pts) < 2:
        return []
    cum = [0.0]
    for idx in range(len(pts) - 1):
        cum.append(cum[-1] + haversine_m(pts[idx], pts[idx + 1]))

    ranked: list[dict[str, Any]] = []
    for place in places or ():
        pla, plo = _latlon(place)
        best_dist = float("inf")
        best_along = 0.0
        for idx in range(len(pts) - 1):
            dist_m, t = point_to_segment_m((pla, plo), pts[idx], pts[idx + 1])
            if dist_m < best_dist:
                best_dist = dist_m
                best_along = cum[idx] + t * (cum[idx + 1] - cum[idx])
        if best_dist <= max_detour_m:
            name = place.get("name", "") if isinstance(place, dict) else getattr(place, "name", "")
            addr = place.get("address", "") if isinstance(place, dict) else getattr(place, "address", "")
            ranked.append({
                "name": str(name or ""),
                "address": str(addr or ""),
                "lat": pla,
                "lon": plo,
                "detour_m": round(best_dist, 1),
                "along_m": round(best_along, 1),
                "place": place,
            })
    ranked.sort(key=lambda item: (item["detour_m"], item["along_m"]))
    return ranked


def _tour_length(origin: Any, order: list[Any], destination: Any | None) -> float:
    total = 0.0
    cur = origin
    for stop in order:
        total += haversine_m(cur, stop)
        cur = stop
    if destination is not None:
        total += haversine_m(cur, destination)
    return total


def optimize_waypoints_tsp(
    origin: Any,
    stops: list[Any],
    destination: Any | None = None,
) -> list[Any]:
    """Order up to 12 intermediate *stops* using nearest-neighbor + 2-opt refinement."""
    remaining = list(stops or ())
    if len(remaining) <= 1:
        return remaining
    ordered: list[Any] = []
    cur = origin
    while remaining:
        nxt_idx = min(range(len(remaining)), key=lambda i: haversine_m(cur, remaining[i]))
        nxt = remaining.pop(nxt_idx)
        ordered.append(nxt)
        cur = nxt

    if len(ordered) <= 12:
        improved = True
        best_len = _tour_length(origin, ordered, destination)
        while improved:
            improved = False
            for i in range(len(ordered) - 1):
                for j in range(i + 1, len(ordered)):
                    cand = ordered[:i] + list(reversed(ordered[i:j + 1])) + ordered[j + 1:]
                    cand_len = _tour_length(origin, cand, destination)
                    if cand_len + 1e-6 < best_len:
                        ordered = cand
                        best_len = cand_len
                        improved = True
                        break
                if improved:
                    break
    return ordered


def bbox_around(points: list[Any], buffer_m: float = 500.0) -> tuple[float, float, float, float]:
    """Return ``(south, west, north, east)`` expanded by *buffer_m* meters."""
    pts = [_latlon(p) for p in (points or ())]
    if not pts:
        return (0.0, 0.0, 0.0, 0.0)
    south = min(p[0] for p in pts)
    north = max(p[0] for p in pts)
    west = min(p[1] for p in pts)
    east = max(p[1] for p in pts)
    mid_lat = 0.5 * (south + north)
    dlat = float(buffer_m) / _METERS_PER_DEG_LAT
    cos_lat = max(0.1, math.cos(math.radians(mid_lat)))
    dlon = float(buffer_m) / (_METERS_PER_DEG_LAT * cos_lat)
    return (south - dlat, west - dlon, north + dlat, east + dlon)


__all__ = [
    "bbox_around",
    "bearing_deg",
    "corridor_filter",
    "destination_point",
    "haversine_m",
    "optimize_waypoints_tsp",
    "point_to_segment_m",
]
