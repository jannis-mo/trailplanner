"""Split a hike into day stages that end at a place to sleep (mountain hut or youth hostel).

:func:`plan_stages` is pure: it takes the route's coordinates, the places to sleep near it
and the number of days, and picks the overnight stops that make the days as even as
possible in hiking time (Swiss / DIN 33466 rule of thumb, :func:`sports.hike_minutes`).
A stop off the route costs its walk there; where no hut is near the right spot, the day
ends on the route itself and says so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from . import sports
from .models import Coord, haversine_m

MAX_OFF_ROUTE_M = 1500        # huts further from the route are not considered
NO_HUT_PENALTY = 1.5          # cost of ending a day on the trail, against (day / ideal - 1)^2
MIN_DAY_SHARE = 0.35          # no day shorter than this share of an even day
UNCONFIRMED_PENALTY = 0.06    # a "hut" known only as a restaurant: fine, but a confirmed one is better


@dataclass
class _Point:
    idx: int                  # index into the route coordinates
    minutes: float            # hiking time from the start to here, along the route
    place: dict[str, Any] | None
    off_m: float = 0.0


def _cumulative(coords: list[Coord], ascent_m: float, descent_m: float) -> tuple[list[float], list[float], list[float]]:
    """Distance, ascent and descent from the start to every point (ascent/descent scaled to the route totals)."""
    dist, up, down = [0.0], [0.0], [0.0]
    for a, b in zip(coords, coords[1:]):
        dist.append(dist[-1] + haversine_m(a[:2], b[:2]))
        dz = (b[2] - a[2]) if a[2] is not None and b[2] is not None else 0.0
        up.append(up[-1] + max(dz, 0.0))
        down.append(down[-1] + max(-dz, 0.0))
    ku = ascent_m / up[-1] if up[-1] and ascent_m else 1.0
    kd = descent_m / down[-1] if down[-1] and descent_m else 1.0
    return dist, [u * ku for u in up], [d * kd for d in down]


def _nearest(coords: list[Coord], lat: float, lon: float) -> tuple[int, float]:
    kx = 111_320.0 * math.cos(math.radians(lat))
    best, best_d = 0, math.inf
    for i, c in enumerate(coords):
        d = math.hypot((c[1] - lon) * kx, (c[0] - lat) * 110_540.0)
        if d < best_d:
            best, best_d = i, d
    return best, best_d


def plan_stages(coords: list[Coord], places: list[dict[str, Any]], days: int, *,
                ascent_m: float = 0.0, descent_m: float = 0.0) -> dict[str, Any]:
    if len(coords) < 2:
        raise ValueError("The route has no line to split.")
    days = max(1, min(int(days), 14))
    dist, up, down = _cumulative(coords, ascent_m, descent_m)

    def minutes(i: int, j: int) -> float:
        return sports.hike_minutes(dist[j] - dist[i], up[j] - up[i], down[j] - down[i])

    total = minutes(0, len(coords) - 1)
    ideal = total / days

    # candidates: the places near the route, by where along the route they are reached
    cands: list[_Point] = []
    for p in places:
        idx, off = _nearest(coords, p["lat"], p["lon"])
        if off > MAX_OFF_ROUTE_M or idx in (0, len(coords) - 1):
            continue
        cands.append(_Point(idx, minutes(0, idx), p, off))
    # the trail itself, at the ideal spots, for days without a hut in reach
    for k in range(1, days):
        target = k * ideal
        idx = min(range(len(coords)), key=lambda i, t=target: abs(minutes(0, i) - t))
        cands.append(_Point(idx, minutes(0, idx), None))
    cands.sort(key=lambda c: (c.minutes, c.off_m))

    def detour(c: _Point) -> float:   # there and back again next morning, on the flat
        return 2 * 60 * c.off_m / 1000 / sports.HIKE_FLAT_KMH

    def cost(day_minutes: float, c: _Point | None) -> float:
        if day_minutes < MIN_DAY_SHARE * ideal:
            return math.inf
        extra = 0.0 if c is None else (NO_HUT_PENALTY if c.place is None else 0.05 * c.off_m / 1000
                                       + (UNCONFIRMED_PENALTY if c.place.get("kind") == "hut_unconfirmed" else 0.0))
        return (day_minutes / ideal - 1) ** 2 + extra

    # dp[k][j]: best cost with k overnight stops, the last one being cands[j]
    n = len(cands)
    inf = math.inf
    dp = [[inf] * n for _ in range(days)]
    back = [[-1] * n for _ in range(days)]
    if days > 1:
        for j, c in enumerate(cands):
            dp[1][j] = cost(c.minutes + detour(c) / 2, c)
    for k in range(2, days):
        for j, c in enumerate(cands):
            for i in range(j):
                p = cands[i]
                if p.idx >= c.idx or dp[k - 1][i] == inf:
                    continue
                v = dp[k - 1][i] + cost(c.minutes - p.minutes + detour(p) / 2 + detour(c) / 2, c)
                if v < dp[k][j]:
                    dp[k][j], back[k][j] = v, i
    stops: list[_Point] = []
    if days > 1:
        best_j, best_v = -1, inf
        for j, c in enumerate(cands):
            if dp[days - 1][j] == inf:
                continue
            v = dp[days - 1][j] + cost(total - c.minutes + detour(c) / 2, None)
            if v < best_v:
                best_j, best_v = j, v
        if best_j < 0:
            raise ValueError(f"This route is too short to split into {days} days.")
        k, j = days - 1, best_j
        while j >= 0 and k >= 1:
            stops.append(cands[j])
            j, k = back[k][j], k - 1
        stops.reverse()

    out = []
    prev = _Point(0, 0.0, None)
    for day, stop in enumerate([*stops, _Point(len(coords) - 1, total, None)], start=1):
        a, b = prev.idx, stop.idx
        walk = minutes(a, b) + detour(prev) / 2 + detour(stop) / 2
        end = None
        if stop.place is not None:
            p = stop.place
            end = {k: p.get(k) for k in ("name", "kind", "lat", "lon", "operator", "beds", "capacity", "website", "ele")
                   if p.get(k) not in (None, "")}
            end["off_route_m"] = round(stop.off_m)
        out.append({
            "day": day, "from_km": round(dist[a] / 1000, 1), "to_km": round(dist[b] / 1000, 1),
            "km": round((dist[b] - dist[a]) / 1000, 1), "ascent_m": round(up[b] - up[a]),
            "descent_m": round(down[b] - down[a]), "minutes": round(walk),
            "end": end, "last": day == len(stops) + 1,
            "on_trail": stop.place is None and day <= len(stops),
            "at": [round(coords[b][1], 6), round(coords[b][0], 6)],
        })
        prev = stop
    return {"days": len(out), "total_minutes": round(total), "ideal_minutes": round(ideal),
            "places_considered": sum(1 for c in cands if c.place is not None), "stages": out}
