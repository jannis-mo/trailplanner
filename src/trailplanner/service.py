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
from . import nature
from .config import Settings, get_settings
from .garmin import MANUAL_STEPS, upload_course
from .library import Entry, Library, annotate_repeats
from .models import Preferences, Route, segment_lengths
from .routing import SURFACE_NAMES, WAYTYPE_NAMES, ORSClient, ORSError, parse_latlon, plan_candidates
from .scoring import rank

log = logging.getLogger(__name__)

MAX_PROFILE_POINTS = 400


class ServiceError(ValueError):
    """User-facing error (bad input, unknown id, upstream failure)."""


class NotFoundError(ServiceError):
    """Unknown route id."""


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

    def plan(self, start: str, distance_km: float, *, flatness: float = 0.5, trail_preference: float = 0.5,
             nature_preference: float = 0.5, candidates: int = 3, avoid_repeats: bool = False,
             region: str | None = None, tags: list[str] | None = None) -> dict[str, Any]:
        try:
            prefs = Preferences(flatness=flatness, trail_preference=trail_preference,
                                nature_preference=nature_preference, avoid_repeats=avoid_repeats)
            client = self.ors
            before = client.requests_made
            lat, lon, label = client.resolve_start(start)
            routes = plan_candidates(client, (lat, lon), distance_km, prefs, candidates=candidates,
                                     start_label=label)
        except (ORSError, ValueError) as exc:
            raise ServiceError(str(exc)) from exc
        prefs_dict = {"flatness": prefs.flatness, "trail_preference": prefs.trail_preference,
                      "nature_preference": prefs.nature_preference, "avoid_repeats": avoid_repeats,
                      "distance_km": distance_km}
        for r in routes:
            r.prefs = prefs_dict
        annotate_repeats(self.library, routes)
        ranked = rank(routes, prefs)
        entries = [self.library.add(r, region=region, tags=tags or ()) for r in ranked]
        best = ranked[0].metrics
        notes = []
        if best.get("nature_note"):
            notes.append(f"Nature was not scored: {best['nature_note']}.")
        elif str(best.get("nature_source", "")).startswith("osm-offline"):
            notes.append("Green/quiet measured from the offline OpenStreetMap index.")
        elif best.get("nature_source") == "osm-overpass":
            notes.append("Green/quiet measured from OpenStreetMap (Overpass).")
        return {
            "start": {"lat": lat, "lon": lon, "label": label},
            "target_km": distance_km,
            "routes": [e.summary() for e in entries],
            "best_breakdown": best.get("score_breakdown", {}),
            "notes": notes,
            "ors_directions_requests": client.requests_made - before,
        }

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
               limit: int = 20) -> list[dict[str, Any]]:
        point = None
        if near:
            point = parse_latlon(near)
            if point is None:
                g = self.geocode(near)
                point = (g["lat"], g["lon"])
        return [e.summary() for e in self.library.search(text=text, status=status, tag=tag, region=region,
                                                          near=point, radius_km=radius_km, limit=limit)]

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
        """Route as GeoJSON: one LineString feature per run of equal surface + way type,
        plus an elevation profile ([km, m] pairs) in the collection's properties."""
        entry = self.entry(route_id)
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
        result = upload_course(Path(route.files["gpx"]), name, self.settings)
        if result.ok and result.course_id:
            self.library.set_garmin(route_id, result.course_id, result.url)
        return {"ok": result.ok, "already_synced": False, "course_id": result.course_id, "url": result.url,
                "name": name, "message": result.message, "files": [str(p) for p in paths],
                "manual_steps": None if result.ok else MANUAL_STEPS}


def route_geojson(route: Route, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    n = len(route.coords) - 1
    surface = [None] * n
    waytype = [None] * n
    for key, target in (("surface", surface), ("waytype", waytype)):
        for start, end, value in route.extras.get(key, []):
            for i in range(max(start, 0), min(end, n)):
                target[i] = value
    lengths = segment_lengths(route.coords)

    features = []
    i = 0
    while i < n:
        j = i
        while j + 1 < n and surface[j + 1] == surface[i] and waytype[j + 1] == waytype[i]:
            j += 1
        coords = [[c[1], c[0]] + ([round(c[2], 1)] if c[2] is not None else []) for c in route.coords[i:j + 2]]
        features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coords},
            "properties": {
                "surface_id": surface[i], "surface": SURFACE_NAMES.get(surface[i], "Unknown"),
                "waytype_id": waytype[i], "waytype": WAYTYPE_NAMES.get(waytype[i], "Unknown"),
                "distance_m": round(sum(lengths[i:j + 1]), 1),
            },
        })
        i = j + 1

    profile, dist = [], 0.0
    step = max(1, len(route.coords) // MAX_PROFILE_POINTS)
    for k, c in enumerate(route.coords):
        if k > 0:
            dist += lengths[k - 1]
        if c[2] is not None and (k % step == 0 or k == len(route.coords) - 1):
            profile.append([round(dist / 1000, 3), round(c[2], 1)])

    return {
        "type": "FeatureCollection",
        "features": features,
        "properties": {**(summary or {}), "elevation_profile": profile,
                       "bbox": [min(c[1] for c in route.coords), min(c[0] for c in route.coords),
                                max(c[1] for c in route.coords), max(c[0] for c in route.coords)]},
    }
