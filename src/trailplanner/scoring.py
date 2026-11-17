"""Weighted scoring of candidate loops.

Each criterion is a *scorer*: it returns a score in 0..1 (or None when the
route lacks the data, e.g. ORS didn't return green/noise) and a weight derived
from the user's preferences. The total is the weighted mean, shown as 0..100.

Adding a criterion later (lit paths, water fountains, safety via Overpass ...)
means writing one more Scorer and calling ``register_scorer``. Its weight can
come from ``Preferences.practical`` so it costs nothing until the user asks.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from . import sports
from .models import Preferences, Route, segment_lengths

# ORS surface ids, https://giscience.github.io/openrouteservice/api-reference/endpoints/directions/extra-info/surface
UNPAVED_SURFACES = {2, 8, 9, 10, 11, 12, 15, 16, 17}  # unpaved, gravel variants, dirt, ground, sand, woodchips, grass
PAVED_SURFACES = {1, 3, 4, 5, 6, 14, 18}
# ORS waytype ids: 4 path, 5 track, 7 footway
TRAIL_WAYTYPES = {4, 5}

HILLY_GAIN_PER_KM = 40.0  # m/km that counts as "fully hilly" (0..1 scale)
DISTANCE_TOLERANCE = 0.25  # 25 % off target -> distance score 0


# --------------------------------------------------------------------------- metrics
def _value_per_segment(route: Route, key: str) -> list[int | None] | None:
    ranges = route.extras.get(key)
    if not ranges:
        return None
    n = max(len(route.coords) - 1, 0)
    values: list[int | None] = [None] * n
    for start, end, value in ranges:
        for i in range(max(start, 0), min(end, n)):
            values[i] = value
    return values


def _share(lengths: list[float], flags: Iterable[bool | None]) -> float | None:
    """Length-weighted share of segments where flag is True (None = unknown, ignored)."""
    known = total = 0.0
    for length, flag in zip(lengths, flags):
        if flag is None:
            continue
        known += length
        if flag:
            total += length
    return total / known if known > 0 else None


def compute_metrics(route: Route) -> dict[str, Any]:
    lengths = segment_lengths(route.coords)
    surface = _value_per_segment(route, "surface")
    waytype = _value_per_segment(route, "waytype")
    green = _value_per_segment(route, "green")
    noise = _value_per_segment(route, "noise")

    trail_share = None
    if surface or waytype:
        flags: list[bool | None] = []
        for i in range(len(lengths)):
            s = surface[i] if surface else None
            w = waytype[i] if waytype else None
            if s in UNPAVED_SURFACES:
                flags.append(True)
            elif s in PAVED_SURFACES:
                flags.append(False)
            elif w is not None:  # surface unknown: fall back on way type
                flags.append(w in TRAIL_WAYTYPES)
            else:
                flags.append(None)
        trail_share = _share(lengths, flags)

    green_share = _share(lengths, (None if v is None else v >= 5 for v in green)) if green else None
    quiet_share = _share(lengths, (None if v is None else v <= 3 for v in noise)) if noise else None

    nature_source = "ors" if green_share is not None or quiet_share is not None else None
    nature_note = None
    if nature_source is None and route.nature:
        if "error" in route.nature:
            nature_note = route.nature["error"]
        else:
            nature_source = route.nature.get("source", "osm")
            green_share = route.nature["green_pct"] / 100
            quiet_share = route.nature["quiet_pct"] / 100

    busy_share = cyclepath_share = None
    if route.sport == "bike" and "bike" in route.extras:
        road = _value_per_segment(route, "bike") or [None] * len(lengths)
        off_road = [w in sports.OFF_ROAD_WAYTYPES if waytype else False for w in (waytype or [None] * len(lengths))]
        busy_share = _share(lengths, (not off_road[i] and road[i] in (sports.ROAD_FAST, sports.ROAD_MAIN)
                                      for i in range(len(lengths))))
        cyclepath_share = _share(lengths, (off_road[i] or road[i] == sports.ROAD_LANE for i in range(len(lengths))))

    km = route.distance_m / 1000
    return {
        "sport": route.sport,
        "time_min": sports.minutes(route.sport, route.distance_m, route.ascent_m, route.descent_m),
        "difficulty": sports.difficulty(route.extras, lengths) if route.sport == "hike" else None,
        "nature_source": nature_source,
        "nature_note": nature_note,
        "distance_km": round(km, 2),
        "target_km": round(route.target_m / 1000, 2),
        "distance_error_pct": round(100 * (route.distance_m - route.target_m) / route.target_m, 1),
        "ascent_m": round(route.ascent_m),
        "descent_m": round(route.descent_m),
        "gain_per_km": round(route.ascent_m / km, 1) if km > 0 else 0.0,
        "trail_pct": None if trail_share is None else round(100 * trail_share),
        "green_pct": None if green_share is None else round(100 * green_share),
        "quiet_pct": None if quiet_share is None else round(100 * quiet_share),
        "repeat_pct": route.repeat_pct,
        "busy_road_pct": None if busy_share is None else round(100 * busy_share),
        "cycle_path_pct": None if cyclepath_share is None else round(100 * cyclepath_share),
    }


# --------------------------------------------------------------------------- scorers
class Scorer(Protocol):
    """A scoring criterion.

    Optionally a scorer can also define ``prepare(routes, prefs)``. ``rank``
    calls it once per planning call, before scoring, so that scorers needing
    external data (Overpass for nature, later lit paths / fountains) can fetch
    it in one batch for all candidates and attach it to the routes.
    """

    name: str

    def weight(self, prefs: Preferences) -> float: ...

    def score(self, route: Route, metrics: dict[str, Any], prefs: Preferences) -> float | None: ...


@dataclass
class FunctionScorer:
    """Convenience wrapper so a scorer can be two small functions."""

    name: str
    weight_fn: Callable[[Preferences], float]
    score_fn: Callable[[Route, dict[str, Any], Preferences], float | None]

    def weight(self, prefs: Preferences) -> float:
        return self.weight_fn(prefs)

    def score(self, route: Route, metrics: dict[str, Any], prefs: Preferences) -> float | None:
        return self.score_fn(route, metrics, prefs)


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def _elevation(route: Route, m: dict[str, Any], p: Preferences) -> float:
    hilliness = _clamp(m["gain_per_km"] / HILLY_GAIN_PER_KM)
    return 1.0 - abs(hilliness - (1.0 - p.flatness))


def _surface(route: Route, m: dict[str, Any], p: Preferences) -> float | None:
    """One-sided: someone who wants trails is never unhappy about *more* trail
    (and someone who wants roads about more road); falling short costs linearly."""
    if m["trail_pct"] is None:
        return None
    share, want = m["trail_pct"] / 100, p.trail_preference
    if want >= 0.5:
        return _clamp(share / want) if want > 0 else 1.0
    return _clamp((1 - share) / (1 - want))


def _nature(route: Route, m: dict[str, Any], p: Preferences) -> float | None:
    parts = [m[k] / 100 for k in ("green_pct", "quiet_pct") if m[k] is not None]
    return sum(parts) / len(parts) if parts else None


def _traffic(route: Route, m: dict[str, Any], p: Preferences) -> float | None:
    """Road bike: main roads without a cycle lane cost (at 2/3 of the loop the score is 0),
    cycle paths and lanes earn a little back."""
    if m.get("busy_road_pct") is None:
        return None
    return _clamp(1.0 - 1.5 * m["busy_road_pct"] / 100 + 0.5 * (m.get("cycle_path_pct") or 0) / 100)


def _distance(route: Route, m: dict[str, Any], p: Preferences) -> float:
    return _clamp(1.0 - abs(m["distance_error_pct"]) / 100 / DISTANCE_TOLERANCE)


_SCORERS: list[Scorer] = [
    # Weight grows the further the preference is from neutral, but never hits 0.
    FunctionScorer("elevation", lambda p: 0.5 + 2 * abs(p.flatness - 0.5), _elevation),
    # surface counts more than terrain: trails are what makes a run nice (weight 2.0 at the extremes)
    FunctionScorer("surface", lambda p: 0.5 + 3 * abs(p.trail_preference - 0.5), _surface),
    FunctionScorer("nature", lambda p: 2 * p.nature_preference, _nature),
    FunctionScorer("distance", lambda p: 1.5, _distance),
    # Road bike: stay off busy roads, use cycle paths and lanes (needs the offline road index).
    FunctionScorer("traffic", lambda p: 2.5 if p.sport == "bike" else 0.0, _traffic),
    # "No repeats": only active when the user asks for something new.
    FunctionScorer("novelty", lambda p: 2.0 if p.avoid_repeats else 0.0,
                   lambda r, m, p: None if m.get("repeat_pct") is None else 1.0 - m["repeat_pct"] / 100),
]


def register_scorer(scorer: Scorer) -> None:
    """Hook for 'practical' criteria (lit, water, safety). Not used yet.

    Example::

        register_scorer(FunctionScorer(
            "lit", lambda p: p.practical.get("lit", 0.0), lit_share_from_overpass))
    """
    _SCORERS[:] = [s for s in _SCORERS if s.name != scorer.name] + [scorer]


def scorers() -> list[Scorer]:
    return list(_SCORERS)


def score_route(route: Route, prefs: Preferences) -> Route:
    metrics = compute_metrics(route)
    total = weight_sum = 0.0
    breakdown: dict[str, int] = {}
    for scorer in _SCORERS:
        w = scorer.weight(prefs)
        if w <= 0:
            continue
        s = scorer.score(route, metrics, prefs)
        if s is None:
            continue
        breakdown[scorer.name] = round(100 * s)
        total += w * s
        weight_sum += w
    metrics["score_breakdown"] = breakdown
    route.metrics = metrics
    route.score = round(100 * total / weight_sum, 1) if weight_sum else 0.0
    return route


def prepare(routes: list[Route], prefs: Preferences) -> None:
    """Run each active scorer's optional batch ``prepare`` hook."""
    for scorer in _SCORERS:
        hook = getattr(scorer, "prepare", None)
        if hook is not None and scorer.weight(prefs) > 0:
            hook(routes, prefs)


def rank(routes: list[Route], prefs: Preferences) -> list[Route]:
    prepare(routes, prefs)
    for r in routes:
        score_route(r, prefs)
    return sorted(routes, key=lambda r: r.score or 0.0, reverse=True)


def summarize(route: Route) -> str:
    """One readable line, e.g. '10.3 km, +180 m, 62% trail, 71% green, score 84'."""
    m = route.metrics or compute_metrics(route)
    parts = [f"{m['distance_km']:.1f} km", f"+{m['ascent_m']} m"]
    for key, label in (("trail_pct", "trail"), ("green_pct", "green"), ("quiet_pct", "quiet"),
                       ("repeat_pct", "repeat")):
        if m.get(key) is not None:
            parts.append(f"{m[key]}% {label}")
    if route.score is not None:
        parts.append(f"score {route.score:.0f}")
    return ", ".join(parts)
