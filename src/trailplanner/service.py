"""Service layer shared by the MCP server, the web API and the chat add-on.

Every operation returns plain JSON-ready dicts, so each front end only
formats: the MCP server turns them into short text, FastAPI returns them as
JSON, the chat module hands them to the model as tool results.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import export as export_mod
from . import nature, road_index, sports, stages
from .snow import SnowData, SnowError
from .config import Settings, get_settings
from .garmin import MANUAL_STEPS, upload_course
from .library import Entry, Library, annotate_repeats
from .mapdata import MapData, MapDataError
from .models import Preferences, Route, segment_lengths
from .routing import (
    MAX_CANDIDATES,
    MAX_WAYPOINTS,
    SURFACE_NAMES,
    WAYTYPE_NAMES,
    ORSClient,
    ORSError,
    parse_latlon,
    plan_candidates,
)
from .scoring import PAVED_SURFACES, UNPAVED_SURFACES, rank
from .shapes import SHAPES, mirrored, plan_shapes, snap_to_trail
from .trail_index import TrailIndex, find_index

log = logging.getLogger(__name__)

MAX_PROFILE_POINTS = 400
# ORS directions requests per auto plan, all shapes together (free plan: 2000/day, 40/min)
MAX_REQUESTS_PER_PLAN = 16
SHAPE_BUDGET = 7          # of those, at most this many for trail loop / out-and-back / lollipop
TRAIL_STEERING_FROM = 0.6
PARALLEL_CANDIDATES = 4    # loops planned at the same time (ORS free plan: 40 requests/min)
BIKE_EXTRA_CANDIDATES = 1  # one more bike loop, so the quiet-road ranking has a choice  # trail preference at which one loop becomes trail-guided
GRAVEL_SURFACES = {8, 9, 10}  # compacted gravel, fine gravel, gravel

# Map/legend classes for the surface colouring, consistent with the scoring's paved/unpaved split.
SURFACE_CLASSES = {"paved": "Asphalt / paved", "gravel": "Gravel", "trail": "Trail / dirt", "unknown": "Unknown"}
# What a stretch is like to run on: the surface, split by surroundings where that changes the
# experience. "roadside" (right next to a busy road) wins over the surface.
RUN_CLASSES = {
    "roadside": "Next to a busy road",
    "paved": "Quiet street or paved path",
    "paved_green": "Paved, in nature",
    "gravel": "Gravel",
    "trail": "Trail / dirt",
    "unknown": "Unknown",
}
BUSY_WAYTYPES = {1, 2}  # ORS "State Road" and "Road": the fallback where no OSM nature data exists


def surface_class(surface_id: int | None) -> str:
    if surface_id in PAVED_SURFACES:
        return "paved"
    if surface_id in GRAVEL_SURFACES:
        return "gravel"
    if surface_id in UNPAVED_SURFACES:
        return "trail"
    return "unknown"


def run_class(surface_id: int | None, waytype_id: int | None, context: int | None) -> str:
    """Map/legend class of one segment; see RUN_CLASSES."""
    if context == nature.CONTEXT_ROADSIDE or (context is None and waytype_id in BUSY_WAYTYPES):
        return "roadside"
    base = surface_class(surface_id)
    if base == "unknown" and waytype_id in (3, 6, 7):  # street, cycleway, footway: almost always paved
        base = "paved"
    if base == "paved" and context == nature.CONTEXT_GREEN:
        return "paved_green"
    return base


class ServiceError(ValueError):
    """User-facing error (bad input, unknown id, upstream failure)."""


class NotFoundError(ServiceError):
    """Unknown route id."""


class UnavailableError(ServiceError):
    """A data source is down or the request is too large right now; trying again later may work."""


class TrailService:
    def __init__(self, settings: Settings | None = None, *, ors: ORSClient | None = None,
                 library: Library | None = None, nature_scorer: Any = None):
        self.settings = settings or get_settings()
        self._ors = ors
        self.library = library or Library(self.settings.library_path)
        self.library.migrate_json_store(self.settings.routes_dir)
        if nature_scorer is None:
            nature_scorer = nature.OSMNatureScorer(
                nature.OverpassClient(self.settings.output_dir / "cache" / "overpass"), home=self.settings.home)
        self.nature_scorer = nature_scorer
        nature.register_scorer(nature_scorer)
        self._trail_indexes: dict[str, TrailIndex] = {}
        self.mapdata = MapData(self.settings.home, self.settings.output_dir / "cache")
        self.snow = SnowData()

    def trail_index(self, lat: float, lon: float) -> TrailIndex | None:
        for idx in self._trail_indexes.values():
            if idx.covers(lat, lon):
                return idx
        idx = find_index(self.settings.home, lat, lon)
        if idx is not None:
            self._trail_indexes[idx.region] = idx
        return idx

    @property
    def ors(self) -> ORSClient:
        if self._ors is None:
            s = self.settings
            self._ors = ORSClient(s.ors_api_key or "", geocode_country=s.geocode_country,
                                  green_quiet=s.ors_green_quiet)
        return self._ors

    # ------------------------------------------------------------------ planning
    def geocode(self, text: str) -> dict[str, Any]:
        try:
            lat, lon, label = self.ors.resolve_start(text)
        except (ORSError, ValueError) as exc:
            raise ServiceError(str(exc)) from exc
        return {"lat": lat, "lon": lon, "label": label}

    def places(self, text: str, *, limit: int = 5, near: str | None = None) -> list[dict[str, Any]]:
        """Several place matches for a search box. ``near`` ("lat,lon") ranks nearby places first."""
        try:
            parsed = parse_latlon(text)
            if parsed:
                return [{"lat": parsed[0], "lon": parsed[1], "label": f"{parsed[0]:.5f}, {parsed[1]:.5f}",
                         "name": None, "layer": "coordinates"}]
            focus = parse_latlon(near) if near else None
            return self.ors.places(text, limit=limit, focus=focus)
        except (ORSError, ValueError) as exc:
            raise ServiceError(str(exc)) from exc

    def reverse(self, lat: float, lon: float) -> dict[str, Any]:
        """Label for a point; falls back to the coordinates when nothing is found."""
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ServiceError(f"Coordinates out of range: {lat},{lon}")
        try:
            place = self.ors.reverse(lat, lon)
        except ORSError as exc:
            raise ServiceError(str(exc)) from exc
        return place or {"lat": lat, "lon": lon, "label": None, "name": None, "layer": None}

    def plan(self, start: str, distance_km: float | None = None, *, flatness: float = 0.5,
             trail_preference: float = 0.5,
             nature_preference: float = 0.5, candidates: int = 3, avoid_repeats: bool = False,
             region: str | None = None, tags: list[str] | None = None,
             start_label: str | None = None, shapes: list[str] | None = None,
             sport: str = "run", duration_h: float | None = None) -> dict[str, Any]:
        """Auto routes from ``start``: round loops (ORS round trips) plus, with the offline
        trail index, a trail-guided loop, an out-and-back and a lollipop. At most
        MAX_REQUESTS_PER_PLAN ORS directions requests."""
        shapes = [s for s in (shapes if shapes is not None else SHAPES) if s in SHAPES] or ["loop"]
        shape_notes: list[str] = []
        try:
            sport = sports.normalise(sport)
            if sport == "bike":
                # a road bike wants tarmac, and the trail-following shapes make no sense for it
                trail_preference, shapes = 0.0, ["loop"]
            if duration_h is not None:
                if not 0.25 <= duration_h <= 24:   # up to 24: a multi-day hike gives its total time
                    raise ValueError("duration_h must be between 0.25 and 24 hours")
                if sport != "hike":
                    raise ValueError("duration_h is for hikes; give distance_km for running and cycling")
                distance_km = min(duration_h * sports.HIKE_PLAN_KMH, sports.MAX_KM["hike"])
            if distance_km is None:
                raise ValueError("Give distance_km" + (" or duration_h" if sport == "hike" else ""))
            prefs = Preferences(flatness=flatness, trail_preference=trail_preference,
                                nature_preference=nature_preference, avoid_repeats=avoid_repeats, sport=sport)
            client = self.ors
            before = client.requests_made
            lat, lon, label = client.resolve_start(start)
            label = (start_label or "").strip() or label
            index = self.trail_index(lat, lon) if sport != "bike" else None
            trail_loop = "loop" in shapes and index is not None and prefs.trail_preference >= TRAIL_STEERING_FROM
            extra_shapes = [s for s in shapes if s != "loop"]
            routes: list[Route] = []
            failures: list[str] = []
            if "loop" in shapes:
                loops = max(1, candidates - (1 if trail_loop else 0))
                if sport == "bike":
                    loops = min(MAX_CANDIDATES, loops + BIKE_EXTRA_CANDIDATES)
                reserve = SHAPE_BUDGET if (extra_shapes or trail_loop) else 0
                if duration_h:
                    # The first guess assumed an average pace. One short loop shows what the terrain
                    # here really costs; the rest are then planned for the distance that fits the time.
                    probe = plan_candidates(client, (lat, lon), distance_km, prefs, candidates=1,
                                            start_label=label, max_requests=2, errors=failures)
                    routes += probe
                    took = sports.hike_minutes(probe[0].distance_m, probe[0].ascent_m, probe[0].descent_m)
                    if took > 0:
                        fitted = probe[0].distance_m / 1000 * (duration_h * 60) / took
                        distance_km = min(max(fitted, 0.6 * distance_km), 1.6 * distance_km, sports.MAX_KM["hike"])
                    loops -= 1
                if loops > 0:
                    routes += plan_candidates(client, (lat, lon), distance_km, prefs, candidates=loops,
                                              start_label=label, workers=PARALLEL_CANDIDATES, errors=failures,
                                              max_requests=MAX_REQUESTS_PER_PLAN - reserve - (client.requests_made - before))
            if extra_shapes or trail_loop:
                left = MAX_REQUESTS_PER_PLAN - (client.requests_made - before)
                planned = plan_shapes(client, index, (lat, lon), distance_km, prefs, shapes=tuple(extra_shapes),
                                      trail_loop=trail_loop, budget=max(0, left), start_label=label)
                routes += planned.routes
                shape_notes = planned.notes
            if not routes:
                raise ORSError("No route could be generated here. Try another start or the round loop shape.")
        except (ORSError, ValueError) as exc:
            raise ServiceError(str(exc)) from exc
        prefs_dict = {"flatness": prefs.flatness, "trail_preference": prefs.trail_preference,
                      "nature_preference": prefs.nature_preference, "avoid_repeats": avoid_repeats,
                      "distance_km": distance_km, "sport": sport, "duration_h": duration_h}
        for r in routes:
            r.prefs = prefs_dict
            r.sport = sport
            if duration_h:
                # Rank by time: aim each route at the distance that would take the wanted time,
                # so "how far off" in the score is how far off the clock, not the kilometres.
                took = sports.hike_minutes(r.distance_m, r.ascent_m, r.descent_m)
                if took > 0:
                    r.target_m = r.distance_m * (duration_h * 60) / took
        if sport == "bike":
            # main roads without a cycle lane, from the offline road index: ranks the loops and colours them
            for r in routes:
                roads = road_index.roads_for(self.settings.home, r.coords)
                if roads is not None:
                    r.extras["bike"] = roads
        annotate_repeats(self.library, routes)
        ranked = rank(routes, prefs)
        entries = [self.library.add(r, region=region, tags=tags or ()) for r in ranked]
        best = ranked[0].metrics
        notes = list(shape_notes)
        if failures:
            notes.append(f"{len(failures)} loop{'s' if len(failures) > 1 else ''} could not be planned, "
                         f"so there are fewer to choose from: {failures[0]}")
        if best.get("nature_note"):
            notes.append(f"Nature was not scored: {best['nature_note']}.")
        elif str(best.get("nature_source", "")).startswith("osm-offline"):
            notes.append("Green/quiet measured from the offline OpenStreetMap index.")
        elif best.get("nature_source") == "osm-overpass":
            notes.append("Green/quiet measured from OpenStreetMap (Overpass).")
        if duration_h:
            notes.append("Times follow the Swiss hiking rule (4 km/h, 300 m up and 500 m down per hour), "
                         "without breaks.")
        return {
            "start": {"lat": lat, "lon": lon, "label": label},
            "sport": sport,
            "target_km": distance_km,
            "routes": [e.summary() for e in entries],
            "best_breakdown": best.get("score_breakdown", {}),
            "notes": notes,
            "ors_directions_requests": client.requests_made - before,
        }

    def route(self, waypoints: list[dict[str, Any]], *, loop: bool = True, flatness: float = 0.5,
              trail_preference: float = 0.5, nature_preference: float = 0.5, avoid_repeats: bool = False,
              replace_id: str | None = None, region: str | None = None,
              tags: list[str] | None = None, return_mode: str | None = None,
              snap_to_trails: bool = False, sport: str = "run") -> dict[str, Any]:
        """Custom route through the user's stops ({"lat", "lon", "label"?, "turn"?} in order).

        ``return_mode``: "loop" back to the first stop (default; also ``loop=True``),
        "none" ends at the last stop, "mirror" comes back the same way. With "mirror",
        a stop marked ``turn`` ends the outbound stem: the stops after it form a small
        loop that closes at the turn stop, then the stem is walked back (a lollipop);
        without one the whole route is mirrored (out-and-back). The way back is the
        mirrored geometry, so it costs no extra ORS request.

        ``snap_to_trails`` (used for freehand drawings) moves every stop but the start
        onto the best trail within 60 m, using the offline trail index when there is one.

        The result is scored like a loop candidate and saved to the library;
        ``replace_id`` updates that library route in place (an edit), unless it is
        already on Garmin, then the edit becomes a new route.
        """
        mode = return_mode or ("loop" if loop else "none")
        if mode not in ("loop", "none", "mirror"):
            raise ServiceError("return_mode must be 'loop', 'none' or 'mirror'")
        try:
            sport = sports.normalise(sport)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        if sport == "bike":
            trail_preference, snap_to_trails = 0.0, False
        stops = []
        for w in waypoints:
            try:
                lat, lon = float(w["lat"]), float(w["lon"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ServiceError("Each waypoint needs lat and lon") from exc
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ServiceError(f"Coordinates out of range: {lat},{lon}")
            stop = {"lat": round(lat, 6), "lon": round(lon, 6), "label": (w.get("label") or None)}
            if mode == "mirror" and w.get("turn"):
                stop["turn"] = True
            stops.append(stop)
        if len(stops) < 2:
            raise ServiceError("Add at least two points: a start and a via or an end.")
        if snap_to_trails:
            index = self.trail_index(stops[0]["lat"], stops[0]["lon"])
            for s in stops[1:] if index else ():
                p = snap_to_trail(index, s["lat"], s["lon"])
                if p:
                    s["lat"], s["lon"] = round(p[0], 6), round(p[1], 6)
        turn = next((i for i, s in enumerate(stops) if s.get("turn")), None)
        if turn is not None and turn >= len(stops) - 1:
            turn = None  # turning at the last stop is a plain out-and-back
        points = [(s["lat"], s["lon"]) for s in stops]
        if mode == "loop":
            points.append(points[0])
        elif turn is not None:
            points.append(points[turn])  # the small loop closes where the stem ended
        if len(points) > MAX_WAYPOINTS:
            raise ServiceError(f"Too many points: at most {MAX_WAYPOINTS - (len(points) - len(stops))} stops.")
        previous = None
        if replace_id:
            previous = self.entry(replace_id)
        try:
            prefs = Preferences(flatness=flatness, trail_preference=trail_preference,
                                nature_preference=nature_preference, avoid_repeats=avoid_repeats, sport=sport)
            client = self.ors
            before = client.requests_made
            route = client.through(points, start_label=stops[0]["label"], sport=sport)
        except (ORSError, ValueError) as exc:
            raise ServiceError(str(exc)) from exc
        if mode == "mirror":
            stem_end = route.waypoint_indices[turn] if turn is not None and len(route.waypoint_indices) > turn else None
            route = mirrored(route, stem_end=stem_end, shape="lollipop" if stem_end is not None else "out-and-back")
        else:
            route.shape = "loop" if mode == "loop" else "a-to-b"
        route.target_m = route.distance_m
        route.sport = sport
        route.waypoints, route.loop, route.return_mode = stops, mode != "none", mode
        route.prefs = {"flatness": prefs.flatness, "trail_preference": prefs.trail_preference,
                       "nature_preference": prefs.nature_preference, "avoid_repeats": avoid_repeats,
                       "sport": sport}
        if previous is not None and previous.garmin_course_id is None:
            route.id, route.created_at, route.title = previous.route.id, previous.route.created_at, previous.route.title
        annotate_repeats(self.library, [route])
        (route,) = rank([route], prefs)
        entry = self.library.add(route, region=region, tags=tags or ())
        best = route.metrics
        notes = []
        if previous is not None and previous.garmin_course_id is not None:
            notes.append("The original is on your Garmin, so the edit was saved as a new route.")
        if best.get("nature_note"):
            notes.append(f"Nature was not scored: {best['nature_note']}.")
        return {"route": entry.summary(), "notes": notes,
                "ors_directions_requests": client.requests_made - before}

    # ------------------------------------------------------------------ map layers
    def map_layer(self, layer: str, bbox: str, *, lang: str = "en") -> dict[str, Any]:
        """GeoJSON for an optional map layer ("sights", "amenities", "lit") in ``west,south,east,north``."""
        try:
            west, south, east, north = (float(v) for v in bbox.split(","))
        except ValueError as exc:
            raise ServiceError("bbox must be 'west,south,east,north'") from exc
        try:
            return self.mapdata.layer(layer, west, south, east, north, lang=lang)
        except MapDataError as exc:
            raise UnavailableError(str(exc)) from exc
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc

    def snow_near(self, lat: float, lon: float) -> dict[str, Any]:
        """Measured snow depth at MeteoSwiss stations near a place and the snow line they suggest."""
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ServiceError("lat/lon out of range")
        try:
            return self.snow.near(lat, lon)
        except SnowError as exc:
            raise UnavailableError(str(exc)) from exc

    def stages(self, route_id: str, days: int) -> dict[str, Any]:
        """Split a saved hike into ``days`` day stages, each ending at a mountain hut or youth hostel."""
        if not 2 <= days <= 14:
            raise ServiceError("days must be between 2 and 14")
        route = self.entry(route_id).route
        lats = [c[0] for c in route.coords]
        lons = [c[1] for c in route.coords]
        pad = 0.02   # about 1.5 km: huts just off the route
        try:
            places = self.mapdata.places_to_sleep(min(lons) - pad, min(lats) - pad, max(lons) + pad, max(lats) + pad)
            note = None
        except MapDataError:
            places, note = [], "Huts could not be loaded right now, so the days end on the trail."
        try:
            out = stages.plan_stages(route.coords, places, days, ascent_m=route.ascent_m, descent_m=route.descent_m)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        out["note"] = note
        return out

    # ------------------------------------------------------------------ library
    def entry(self, route_id: str) -> Entry:
        try:
            return self.library.get(route_id)
        except KeyError as exc:
            raise NotFoundError(str(exc).strip("'\"")) from exc

    def get(self, route_id: str) -> dict[str, Any]:
        return self.entry(route_id).summary()

    def search(self, *, text: str | None = None, status: str | None = None, tag: str | None = None,
               region: str | None = None, near: str | None = None, radius_km: float = 10.0,
               limit: int = 20, garmin: bool | None = None) -> list[dict[str, Any]]:
        point = None
        if near:
            try:
                point = parse_latlon(near)
            except ValueError as exc:
                raise ServiceError(str(exc)) from exc
            if point is None:
                g = self.geocode(near)
                point = (g["lat"], g["lon"])
        return [e.summary() for e in self.library.search(text=text, status=status, tag=tag, region=region,
                                                          near=point, radius_km=radius_km, limit=limit,
                                                          garmin=garmin)]

    def update(self, route_id: str, *, status: str | None = None, name: str | None = None,
               tags: list[str] | None = None, region: str | None = None) -> dict[str, Any]:
        self.entry(route_id)
        try:
            return self.library.update(route_id, status=status, name=name, tags=tags, region=region).summary()
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc

    def delete(self, route_id: str) -> bool:
        self.entry(route_id)
        return self.library.delete(route_id)

    # ------------------------------------------------------------------ geometry
    def geojson(self, route_id: str) -> dict[str, Any]:
        """Route as GeoJSON: one LineString feature per run of equal surface + way type.

        Collection properties: ``elevation_profile`` ([km, m] pairs), ``profile_track``
        ([km, m, lon, lat, surface_class], same sampling, for charts that point at the map),
        ``km_markers`` ([km, lon, lat]) and ``surface_legend`` (share per surface class)."""
        entry = self.entry(route_id)
        if "context" not in entry.route.extras:
            # routes planned before the surroundings were recorded: classify once and keep it
            runs = nature.context_for(self.settings.home, entry.route)
            if runs is not None:
                entry.route.extras["context"] = runs
                self.library.save(entry.route)
        if entry.route.sport == "bike" and "bike" not in entry.route.extras:
            roads = road_index.roads_for(self.settings.home, entry.route.coords)
            if roads is not None:
                entry.route.extras["bike"] = roads
                self.library.save(entry.route)
        return route_geojson(entry.route, entry.summary())

    # ------------------------------------------------------------------ export / garmin
    def export(self, route_id: str, fmt: str = "both") -> list[Path]:
        entry = self.entry(route_id)
        try:
            paths = export_mod.export(entry.route, fmt, self.settings.output_dir)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        self.library.save(entry.route)
        return paths

    def send_to_garmin(self, route_id: str, *, force: bool = False) -> dict[str, Any]:
        entry = self.entry(route_id)
        if entry.garmin_course_id and not force:
            return {"ok": True, "already_synced": True, "course_id": entry.garmin_course_id,
                    "url": entry.garmin_url, "message": f"Already in Garmin Connect: {entry.garmin_url}"}
        paths = self.export(route_id, "both")
        route = self.entry(route_id).route
        name = export_mod.course_name(route)
        result = upload_course(Path(route.files["gpx"]), name, self.settings, sport=route.sport)
        if result.ok and result.course_id:
            self.library.set_garmin(route_id, result.course_id, result.url)
        return {"ok": result.ok, "already_synced": False, "course_id": result.course_id, "url": result.url,
                "name": name, "message": result.message, "files": [str(p) for p in paths],
                "manual_steps": None if result.ok else MANUAL_STEPS}


def route_geojson(route: Route, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    n = len(route.coords) - 1
    surface = [None] * n
    waytype = [None] * n
    context = [None] * n
    for key, target in (("surface", surface), ("waytype", waytype), ("context", context)):
        for start, end, value in route.extras.get(key, []):
            for i in range(max(start, 0), min(end, n)):
                target[i] = value
    if route.sport == "bike":
        road: list[int | None] = [None] * n
        has_roads = "bike" in route.extras
        for start, end, value in route.extras.get("bike", []):
            for i in range(max(start, 0), min(end, n)):
                road[i] = value
        classes = [sports.bike_class(surface_class(surface[i]) if surface[i] is not None or waytype[i] not in (1, 2, 3, 6)
                                     else "paved", waytype[i],
                                     (road[i] if road[i] is not None else sports.ROAD_NONE) if has_roads else None,
                                     context[i] == nature.CONTEXT_GREEN) for i in range(n)]
        legend_classes = sports.BIKE_CLASSES
    else:
        classes = [run_class(surface[i], waytype[i], context[i]) for i in range(n)]
        legend_classes = RUN_CLASSES
    lengths = segment_lengths(route.coords)

    features = []
    i = 0
    while i < n:
        j = i
        while (j + 1 < n and surface[j + 1] == surface[i] and waytype[j + 1] == waytype[i]
               and classes[j + 1] == classes[i]):
            j += 1
        coords = [[c[1], c[0]] + ([round(c[2], 1)] if c[2] is not None else []) for c in route.coords[i:j + 2]]
        features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coords},
            "properties": {
                "surface_id": surface[i], "surface": SURFACE_NAMES.get(surface[i], "Unknown"),
                "surface_class": surface_class(surface[i]),
                "run_class": classes[i],
                "waytype_id": waytype[i], "waytype": WAYTYPE_NAMES.get(waytype[i], "Unknown"),
                "distance_m": round(sum(lengths[i:j + 1]), 1),
            },
        })
        i = j + 1

    profile, track, markers, dist = [], [], [], 0.0
    step = max(1, len(route.coords) // MAX_PROFILE_POINTS)
    next_km = 1
    for k, c in enumerate(route.coords):
        if k > 0:
            seg = lengths[k - 1]
            # whole-km markers, interpolated on the segment that crosses them
            while seg > 0 and dist + seg >= next_km * 1000:
                t = (next_km * 1000 - dist) / seg
                a = route.coords[k - 1]
                markers.append([next_km, round(a[1] + t * (c[1] - a[1]), 6), round(a[0] + t * (c[0] - a[0]), 6)])
                next_km += 1
            dist += seg
        if k % step == 0 or k == len(route.coords) - 1:
            cls = classes[min(k, n - 1)] if n > 0 else "unknown"
            ele = round(c[2], 1) if c[2] is not None else None
            track.append([round(dist / 1000, 3), ele, round(c[1], 6), round(c[0], 6), cls])
            if ele is not None:
                profile.append([round(dist / 1000, 3), ele])
    if markers and dist - markers[-1][0] * 1000 < 50:  # no marker on top of the finish
        markers.pop()

    totals = dict.fromkeys(legend_classes, 0.0)
    for f in features:
        totals[f["properties"]["run_class"]] += f["properties"]["distance_m"]
    total = sum(totals.values()) or 1.0
    legend = [{"class": key, "label": label, "km": round(totals[key] / 1000, 2),
               "pct": round(100 * totals[key] / total)} for key, label in legend_classes.items()]

    return {
        "type": "FeatureCollection",
        "features": features,
        "properties": {**(summary or {}), "elevation_profile": profile, "profile_track": track,
                       "waypoint_indices": route.waypoint_indices,
                       "km_markers": markers, "surface_legend": legend,
                       "bbox": [min(c[1] for c in route.coords), min(c[0] for c in route.coords),
                                max(c[1] for c in route.coords), max(c[0] for c in route.coords)]},
    }
