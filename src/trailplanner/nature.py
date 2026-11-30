"""Green and quiet shares from OpenStreetMap via the Overpass API.

The public ORS API does not return ``green`` / ``noise`` extras, so we measure
them ourselves: one Overpass bbox query per planning call (covering all
candidates), cached on disk, then per route:

* green_pct: share of route length within GREEN_BUFFER_M of woods, parks,
  meadows, nature reserves or water
* quiet_pct: share of route length farther than BUSY_BUFFER_M from
  motorway / trunk / primary / secondary roads (tunnels ignored)

Overpass is a shared, donation-run service: keep queries few, cached and with
an honest User-Agent. If it's unreachable, nature is left out of the score.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from shapely import LineString, MultiLineString, Polygon, unary_union
from shapely.ops import polygonize

from . import __version__
from .models import Preferences, Route
from .scoring import Scorer, register_scorer

log = logging.getLogger(__name__)

ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
USER_AGENT = f"trailplanner/{__version__} (open-source running route planner)"
CACHE_TTL_S = 30 * 24 * 3600
GREEN_BUFFER_M = 30.0
BUSY_BUFFER_M = 100.0
ROADSIDE_M = 25.0  # "running right next to the cars": this close to a busy road's centre line
# per-segment surroundings, stored as runs in route.extras["context"]
CONTEXT_PLAIN, CONTEXT_ROADSIDE, CONTEXT_GREEN = 0, 1, 2
BBOX_MARGIN_DEG = 0.005  # ~500 m; also the grid the bbox is snapped to, for cache hits
MAX_BBOX_DEG = 0.6  # refuse absurd areas (~50 km)

QUERY_TEMPLATE = """[out:json][timeout:25];
(
  way["landuse"~"^(forest|meadow|grass|recreation_ground|village_green|orchard)$"]({bbox});
  relation["landuse"~"^(forest|meadow|grass|recreation_ground)$"]({bbox});
  way["natural"~"^(wood|water|grassland|heath|scrub|wetland)$"]({bbox});
  relation["natural"~"^(wood|water|grassland|wetland)$"]({bbox});
  way["leisure"~"^(park|nature_reserve|garden)$"]({bbox});
  relation["leisure"~"^(park|nature_reserve)$"]({bbox});
  way["waterway"~"^(river|stream|canal)$"]({bbox});
  way["highway"~"^(motorway|trunk|primary|secondary)(_link)?$"]["tunnel"!~"^(yes|building_passage)$"]({bbox});
);
out geom qt;"""


class OverpassError(RuntimeError):
    pass


# --------------------------------------------------------------------------- projection
@dataclass(frozen=True)
class LocalProjection:
    """Equirectangular projection to metres around a reference point.
    Plenty accurate over the ~20 km a running loop spans."""

    lat0: float
    lon0: float

    def __call__(self, lat: float, lon: float) -> tuple[float, float]:
        x = (lon - self.lon0) * 111_320.0 * math.cos(math.radians(self.lat0))
        y = (lat - self.lat0) * 110_540.0
        return x, y


# --------------------------------------------------------------------------- features
@dataclass
class NatureFeatures:
    green: Any  # shapely geometry in projected metres, already buffered
    busy: Any
    projection: LocalProjection
    n_green: int
    n_busy: int
    roadside: Any = None  # busy roads buffered by ROADSIDE_M only


def _bbox_for(routes: list[Route]) -> tuple[float, float, float, float]:
    lats = [c[0] for r in routes for c in r.coords]
    lons = [c[1] for r in routes for c in r.coords]
    g = BBOX_MARGIN_DEG
    south = math.floor((min(lats) - g) / g) * g
    west = math.floor((min(lons) - g) / g) * g
    north = math.ceil((max(lats) + g) / g) * g
    east = math.ceil((max(lons) + g) / g) * g
    if north - south > MAX_BBOX_DEG or east - west > MAX_BBOX_DEG:
        raise OverpassError("route area too large for an Overpass query")
    return round(south, 4), round(west, 4), round(north, 4), round(east, 4)


def build_query(bbox: tuple[float, float, float, float]) -> str:
    return QUERY_TEMPLATE.format(bbox=",".join(f"{v:.4f}" for v in bbox))


def _line(points: list[dict[str, float]], proj: LocalProjection) -> list[tuple[float, float]]:
    return [proj(p["lat"], p["lon"]) for p in points if p]


def _route_lines(routes: list[Route] | None, proj: LocalProjection) -> list[Any] | None:
    """The routes as lines in projected metres, or None (= keep every feature)."""
    if not routes:
        return None
    lines = [LineString([proj(c[0], c[1]) for c in r.coords]) for r in routes if len(r.coords) >= 2]
    return lines or None


def _near(geoms: list[Any], lines: list[Any] | None, dist_m: float) -> list[Any]:
    """Only the geometries within ``dist_m`` of one of ``lines``.

    Buffering and merging every wood and meadow in the bbox is the slow part of nature
    scoring (seconds for a 20 km loop). A feature farther than its buffer distance from
    every route can't touch any of them, so leaving it out gives exactly the same
    measurements. The 1 m margin covers the buffer's polygon approximation.
    """
    if lines is None or not geoms:
        return geoms
    import shapely

    hits = shapely.STRtree(geoms).query(lines, predicate="dwithin", distance=dist_m + 1.0)
    return [geoms[i] for i in sorted(set(hits[1].tolist()))]


def parse_features(data: dict[str, Any], proj: LocalProjection, near: list[Route] | None = None) -> NatureFeatures:
    """``near``: the routes these features will measure; others' far-away features are skipped."""
    green_polys: list[Any] = []
    green_lines: list[Any] = []
    busy_lines: list[Any] = []
    for el in data.get("elements", []):
        tags = el.get("tags", {})
        if el["type"] == "way":
            coords = _line(el.get("geometry", []), proj)
            if len(coords) < 2:
                continue
            if "highway" in tags:
                busy_lines.append(LineString(coords))
            elif "waterway" in tags:
                green_lines.append(LineString(coords))
            elif len(coords) >= 4 and coords[0] == coords[-1]:
                poly = Polygon(coords)
                green_polys.append(poly if poly.is_valid else poly.buffer(0))
            else:
                green_lines.append(LineString(coords))  # unclosed area edge: still "next to green"
        elif el["type"] == "relation":
            outers = [
                LineString(_line(m["geometry"], proj))
                for m in el.get("members", [])
                if m.get("type") == "way" and m.get("role", "outer") in ("outer", "") and len(m.get("geometry") or []) >= 2
            ]
            if outers:
                polys = list(polygonize(unary_union(outers)))
                green_polys.extend(polys if polys else [MultiLineString([o.coords for o in outers])])

    lines = _route_lines(near, proj)
    green_near = _near(green_polys + green_lines, lines, GREEN_BUFFER_M)
    busy_near = _near(busy_lines, lines, BUSY_BUFFER_M)
    green_parts = [g.buffer(GREEN_BUFFER_M) for g in green_near]
    busy_parts = [b.buffer(BUSY_BUFFER_M) for b in busy_near]
    return NatureFeatures(
        green=unary_union(green_parts) if green_parts else None,
        busy=unary_union(busy_parts) if busy_parts else None,
        projection=proj,
        n_green=len(green_polys) + len(green_lines),
        n_busy=len(busy_lines),
        roadside=unary_union([b.buffer(ROADSIDE_M) for b in busy_near]) if busy_near else None,
    )


def features_from_wgs84(green: list[Any], water_lines: list[Any], busy: list[Any],
                        proj: LocalProjection, near: list[Route] | None = None) -> NatureFeatures:
    """Build NatureFeatures from WGS84 shapely geometries (offline index).
    ``near``: the routes these features will measure (see ``_near``)."""
    import numpy as np
    import shapely

    kx = 111_320.0 * math.cos(math.radians(proj.lat0))

    def to_m(geoms: list[Any]) -> list[Any]:
        def fn(xy: Any) -> Any:  # shapely passes (lon, lat) arrays
            return np.column_stack(((xy[:, 0] - proj.lon0) * kx, (xy[:, 1] - proj.lat0) * 110_540.0))
        return [shapely.transform(g, fn) for g in geoms]

    lines = _route_lines(near, proj)
    busy_m = _near(to_m(busy), lines, BUSY_BUFFER_M)
    green_m = _near(to_m(green) + to_m(water_lines), lines, GREEN_BUFFER_M)
    green_parts = [g.buffer(GREEN_BUFFER_M) for g in green_m]
    busy_parts = [b.buffer(BUSY_BUFFER_M) for b in busy_m]
    return NatureFeatures(
        green=unary_union(green_parts) if green_parts else None,
        busy=unary_union(busy_parts) if busy_parts else None,
        projection=proj,
        n_green=len(green) + len(water_lines),
        n_busy=len(busy),
        roadside=unary_union([b.buffer(ROADSIDE_M) for b in busy_m]) if busy_m else None,
    )


def offline_features_for(home: Path, routes: list[Route]) -> tuple[NatureFeatures, str] | None:
    """Features from a local nature index covering the routes, or None."""
    from .nature_index import find_index

    south, west, north, east = _bbox_for(routes)
    index = find_index(home, south, west, north, east)
    if index is None:
        return None
    found = index.query(south, west, north, east)
    proj = LocalProjection((south + north) / 2, (west + east) / 2)
    return features_from_wgs84(found["green"], found["water_line"], found["busy"], proj, near=routes), index.region


def measure(route: Route, features: NatureFeatures) -> dict[str, int]:
    line = LineString([features.projection(c[0], c[1]) for c in route.coords])
    length = line.length
    if length <= 0:
        return {"green_pct": 0, "quiet_pct": 100}
    green = line.intersection(features.green).length / length if features.green is not None else 0.0
    busy = line.intersection(features.busy).length / length if features.busy is not None else 0.0
    return {"green_pct": round(100 * green), "quiet_pct": round(100 * (1 - busy))}


def segment_context(route: Route, features: NatureFeatures) -> list[list[int]]:
    """Surroundings of every route segment as runs ``[start, end, code]`` (like ORS extras).

    CONTEXT_ROADSIDE: the segment's midpoint is within ROADSIDE_M of a busy road
    (motorway / trunk / primary / secondary). CONTEXT_GREEN: not roadside and within
    GREEN_BUFFER_M of woods, parks, meadows or water. CONTEXT_PLAIN: everything else.
    """
    import numpy as np
    import shapely

    n = len(route.coords) - 1
    if n < 1:
        return []
    xy = np.array([features.projection(c[0], c[1]) for c in route.coords])
    mid = (xy[:-1] + xy[1:]) / 2
    codes = np.full(n, CONTEXT_PLAIN, dtype=int)
    if features.green is not None:
        codes[shapely.contains_xy(features.green, mid[:, 0], mid[:, 1])] = CONTEXT_GREEN
    if features.roadside is not None:
        codes[shapely.contains_xy(features.roadside, mid[:, 0], mid[:, 1])] = CONTEXT_ROADSIDE
    runs: list[list[int]] = []
    start = 0
    for i in range(1, n + 1):
        if i == n or codes[i] != codes[start]:
            runs.append([start, i, int(codes[start])])
            start = i
    return runs


def context_for(home: Path | None, route: Route) -> list[list[int]] | None:
    """Context runs from the offline nature index, or None when no index covers the route."""
    if home is None or len(route.coords) < 2:
        return None
    try:
        offline = offline_features_for(home, [route])
    except Exception as exc:  # noqa: BLE001 - a display extra must never break showing a route
        log.warning("Route surroundings unavailable: %s", exc)
        return None
    return segment_context(route, offline[0]) if offline else None


# --------------------------------------------------------------------------- client
class OverpassClient:
    def __init__(self, cache_dir: Path | None = None, *, http: httpx.Client | None = None,
                 endpoints: tuple[str, ...] = ENDPOINTS, timeout_s: float = 30.0, budget_s: float = 45.0):
        self.cache_dir = cache_dir
        self.endpoints = endpoints
        self.timeout_s = timeout_s
        self.budget_s = budget_s  # total time for all endpoints, so a dead Overpass can't stall planning
        self._http = http or httpx.Client(headers={"User-Agent": USER_AGENT})
        self.requests_made = 0

    def _cache_path(self, query: str) -> Path | None:
        if not self.cache_dir:
            return None
        return self.cache_dir / f"{hashlib.sha1(query.encode()).hexdigest()[:16]}.json"

    def query(self, query: str) -> dict[str, Any]:
        cache = self._cache_path(query)
        if cache and cache.is_file() and time.time() - cache.stat().st_mtime < CACHE_TTL_S:
            try:
                return json.loads(cache.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        errors = []
        deadline = time.monotonic() + self.budget_s
        for url in self.endpoints:
            remaining = deadline - time.monotonic()
            if remaining < 5:
                errors.append("time budget used up")
                break
            try:
                self.requests_made += 1
                resp = self._http.post(url, data={"data": query}, headers={"User-Agent": USER_AGENT},
                                       timeout=min(self.timeout_s, remaining))
            except httpx.HTTPError as exc:
                errors.append(f"{url.split('/')[2]}: {type(exc).__name__}")
                continue
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError:
                    errors.append(f"{url.split('/')[2]}: invalid JSON")
                    continue
                if data.get("remark") and "runtime error" in data["remark"].lower():
                    errors.append(f"{url.split('/')[2]}: {data['remark'][:80]}")
                    continue
                if cache:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    cache.write_text(json.dumps(data), encoding="utf-8")
                return data
            errors.append(f"{url.split('/')[2]}: HTTP {resp.status_code}")
        raise OverpassError("; ".join(errors) or "no Overpass endpoint configured")

    def features_for(self, routes: list[Route]) -> NatureFeatures:
        bbox = _bbox_for(routes)
        proj = LocalProjection((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
        return parse_features(self.query(build_query(bbox)), proj, near=routes)


# --------------------------------------------------------------------------- scorer
class OSMNatureScorer:
    """Replaces the built-in "nature" scorer. ``prepare`` runs once per
    ``scoring.rank`` call and fetches OSM data for all candidates at once.
    Routes that already carry ORS green/noise extras keep those."""

    name = "nature"

    def __init__(self, client: OverpassClient | None, home: Path | None = None):
        self.client = client
        self.home = home  # where data/nature/*.sqlite3 offline indexes live
        self.last_source: str | None = None

    def weight(self, prefs: Preferences) -> float:
        return 2 * prefs.nature_preference

    def prepare(self, routes: list[Route], prefs: Preferences) -> None:
        todo = [r for r in routes if not (r.extras.get("green") or r.extras.get("noise")) and not r.nature]
        if not todo:
            return
        source = "osm-overpass"
        try:
            offline = offline_features_for(self.home, todo) if self.home else None
            if offline:
                features, region = offline
                source = f"osm-offline:{region}"
            elif self.client is None:
                raise OverpassError("no offline nature index covers this area and Overpass is disabled")
            else:
                features = self.client.features_for(todo)
        except Exception as exc:  # network, parsing, geometry: never break planning
            log.warning("OSM nature data unavailable: %s", exc)
            for r in todo:
                r.nature = {"error": f"OSM nature data unavailable ({exc})"}
            self.last_source = None
            return
        self.last_source = source
        for r in todo:
            r.nature = {"source": source, **measure(r, features)}
            try:
                r.extras["context"] = segment_context(r, features)
            except Exception as exc:  # noqa: BLE001 - only the map colouring depends on this
                log.warning("Route surroundings not classified: %s", exc)

    def score(self, route: Route, metrics: dict[str, Any], prefs: Preferences) -> float | None:
        parts = [metrics[k] / 100 for k in ("green_pct", "quiet_pct") if metrics.get(k) is not None]
        return sum(parts) / len(parts) if parts else None


def install(cache_dir: Path | None, home: Path | None = None) -> OSMNatureScorer:
    """Register the OSM nature scorer: offline index under ``home`` first, then Overpass."""
    scorer: Scorer = OSMNatureScorer(OverpassClient(cache_dir), home=home)
    register_scorer(scorer)
    return scorer  # type: ignore[return-value]
