"""The three sports: running, road cycling ("Rennrad") and hiking.

A sport decides the OpenRouteService profile, how long a route takes, and how its
line is coloured (see ``service.run_class`` for running / hiking and
:func:`bike_class` for the road bike).
"""

from __future__ import annotations

from typing import Any

SPORTS = ("run", "bike", "hike")
SPORT_LABELS = {"run": "Running", "bike": "Road cycling", "hike": "Hiking"}
PROFILES = {"run": "foot-hiking", "hike": "foot-hiking", "bike": "cycling-road"}
MAX_KM = {"run": 100.0, "hike": 60.0, "bike": 100.0}  # public ORS: round trips up to 100 km

# Hiking time after the Swiss / DIN 33466 rule of thumb: 4 km/h on the flat, 300 m/h up,
# 500 m/h down; the larger of horizontal and vertical time counts fully, the smaller half.
HIKE_FLAT_KMH, HIKE_UP_MH, HIKE_DOWN_MH = 4.0, 300.0, 500.0
HIKE_PLAN_KMH = 3.3          # first guess to turn "3 hours" into a distance, before the climb is known
# Road bike: a steady recreational pace, and the extra time climbing costs.
BIKE_FLAT_KMH, BIKE_UP_MH = 26.0, 900.0
RUN_FLAT_KMH, RUN_UP_MH = 10.0, 700.0   # easy pace; only shown as a rough guide

# ORS "traildifficulty" for foot profiles is the SAC hiking scale (0 = not tagged).
SAC_LABELS = {1: "T1 hiking", 2: "T2 mountain hiking", 3: "T3 demanding mountain hiking",
              4: "T4 alpine hiking", 5: "T5 demanding alpine hiking", 6: "T6 difficult alpine hiking"}


def normalise(sport: str | None) -> str:
    s = (sport or "run").strip().lower()
    s = {"running": "run", "jogging": "run", "cycling": "bike", "road": "bike", "rennrad": "bike",
         "roadbike": "bike", "hiking": "hike", "walk": "hike", "wandern": "hike"}.get(s, s)
    if s not in SPORTS:
        raise ValueError(f"sport must be one of: {', '.join(SPORTS)}")
    return s


def hike_minutes(distance_m: float, ascent_m: float, descent_m: float) -> float:
    horizontal = distance_m / 1000 / HIKE_FLAT_KMH
    vertical = ascent_m / HIKE_UP_MH + descent_m / HIKE_DOWN_MH
    return 60 * (max(horizontal, vertical) + min(horizontal, vertical) / 2)


def minutes(sport: str, distance_m: float, ascent_m: float, descent_m: float) -> int:
    """Rough moving time for a route, without breaks."""
    if sport == "hike":
        return round(hike_minutes(distance_m, ascent_m, descent_m))
    if sport == "bike":
        return round(60 * (distance_m / 1000 / BIKE_FLAT_KMH + ascent_m / BIKE_UP_MH))
    return round(60 * (distance_m / 1000 / RUN_FLAT_KMH + ascent_m / RUN_UP_MH))


# --------------------------------------------------------------------------- road bike colours
BIKE_CLASSES = {
    "fast": "Fast road, no cycle lane",
    "main": "Main road, no cycle lane",
    "lane": "Road with a cycle lane",
    "quiet": "Quiet road",
    "cycleway": "Separate cycle path",
    "cycleway_green": "Cycle path in nature",
    "unpaved": "Unpaved (not for a road bike)",
    "unknown": "Unknown",
}
# codes stored per segment in route.extras["bike"] (from the offline road index)
ROAD_NONE, ROAD_FAST, ROAD_MAIN, ROAD_LANE = 0, 1, 2, 3
OFF_ROAD_WAYTYPES = {4, 5, 6, 7}   # path, track, cycleway, footway: no cars


def bike_class(surface_class: str, waytype_id: int | None, road: int | None, green: bool) -> str:
    """Colour class of one segment for the road bike.

    ``road`` is the nearest classified road from the road index (ROAD_*), or None when
    there is no index for the area; then the ORS way type is the fallback.
    """
    if surface_class in ("trail", "gravel"):
        return "unpaved"
    if waytype_id in OFF_ROAD_WAYTYPES:
        return "cycleway_green" if green else "cycleway"
    if road == ROAD_LANE:
        return "lane"
    if road == ROAD_FAST or (road is None and waytype_id == 1):
        return "fast"
    if road == ROAD_MAIN or (road is None and waytype_id == 2):
        return "main"
    if waytype_id is None and surface_class == "unknown":
        return "unknown"
    return "quiet"


def difficulty(extras: dict[str, Any], lengths: list[float]) -> dict[str, Any] | None:
    """Hardest SAC grade on a hike and how much of it there is, from ORS "traildifficulty"."""
    runs = extras.get("traildifficulty") or []
    worst, metres = 0, 0.0
    for start, end, value in runs:
        v = int(value)
        if not 1 <= v <= 6:
            continue
        length = sum(lengths[max(start, 0):min(end, len(lengths))])
        if v > worst:
            worst, metres = v, length
        elif v == worst:
            metres += length
    if not worst:
        return None
    return {"sac": worst, "label": SAC_LABELS[worst], "km": round(metres / 1000, 1)}
