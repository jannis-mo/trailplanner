"""OpenRouteService client: geocoding, round-trip (loop) and waypoint routing.

API reference (checked 2026-11):
https://giscience.github.io/openrouteservice/api-reference/endpoints/directions/routing-options

* ``options["round_trip"]`` (underscore; ORS rejects ``round-trip``) with
  ``length`` (m), ``points`` and ``seed``.
* ``options.profile_params.weightings.green`` / ``quiet`` take ``{"factor": 0..1}``
  for ``foot-*`` profiles.
* ``extra_info`` values used here: surface, waytype, steepness, and green /
  noise when enabled.
* Every request avoids ferries (``avoid_features``): foot-hiking otherwise uses
  boat lines such as the Rhine ships, which is no use for a run.
* Waypoint routes use the same foot-hiking profile with ``preference:
  "recommended"`` (prefers footpaths and tracks, nothing is avoided) and
  ``radiuses`` per waypoint so a stop placed on a park path snaps to that path,
  not to a road further away. ORS error 2010 (no way within the radius) falls
  back to unlimited radiuses.
* The public ORS API rejects both the green/noise extras and
  the green/quiet weightings with HTTP 400 (verified 2026-11-16), so they are
  off by default; ``green_quiet=True`` (env ``ORS_GREEN_QUIET=1``) turns them on
  for a self-hosted ORS. Nature comes from OSM via Overpass instead (nature.py).
* Host: ORS moved to api.heigit.org (directions under /openrouteservice/v2,
  geocoding under /pelias/v1). Keys created since the move get no quota on the
  old api.openrouteservice.org, which answers 403 "Quota exceeded" (verified
  2026-11-17).
* The new host is often slow or overloaded: long round trips (cycling, 50 km+)
  regularly fail with 500 "problem proxying the request" after ~10 s, 502/504,
  or hang. So candidates run in parallel, failures of one candidate don't sink
  the plan, and 502/503 (instant failures) are retried once.
* Round trips are capped at 100 km by the public server (HTTP 400 above that).
"""

from __future__ import annotations

import logging
import random
import re
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from .models import Preferences, Route
from .sports import MAX_KM, PROFILES, SPORT_LABELS

log = logging.getLogger(__name__)

ORS_BASE = "https://api.heigit.org"
DIRECTIONS_PATH = "/openrouteservice/v2/directions"
GEOCODE_PATH = "/pelias/v1"
PROFILE = "foot-hiking"
BASE_EXTRAS = ["surface", "waytype", "steepness"]
HIKE_EXTRAS = ["traildifficulty"]  # SAC scale of the paths, for hikes
OPTIONAL_EXTRAS = ["green", "noise"]
AVOID = ["ferries"]  # foot-hiking happily takes the Rhine boat otherwise
WAYPOINT_RADIUS_M = 150  # snap a waypoint to a way at most this far away
MAX_WAYPOINTS = 25
MAX_ROUND_TRIP_M = 100_000  # public ORS limit for options.round_trip.length
TIMEOUT_S = 45              # the proxy gives up after ~10 s (500) or 60 s (504) anyway
RETRY_STATUS = {502, 503}   # answered instantly by the proxy; worth one retry
RETRY_PAUSE_S = 1.5

# https://giscience.github.io/openrouteservice/api-reference/endpoints/directions/extra-info/
SURFACE_NAMES = {0: "Unknown", 1: "Paved", 2: "Unpaved", 3: "Asphalt", 4: "Concrete", 5: "Cobblestone",
                 6: "Metal", 7: "Wood", 8: "Compacted Gravel", 9: "Fine Gravel", 10: "Gravel", 11: "Dirt",
                 12: "Ground", 13: "Ice", 14: "Paving Stones", 15: "Sand", 16: "Woodchips", 17: "Grass",
                 18: "Grass Paver"}
WAYTYPE_NAMES = {0: "Unknown", 1: "State Road", 2: "Road", 3: "Street", 4: "Path", 5: "Track", 6: "Cycleway",
                 7: "Footway", 8: "Steps", 9: "Ferry", 10: "Construction"}

_LATLON = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)\s*$")


class ORSError(RuntimeError):
    pass


def parse_latlon(text: str) -> tuple[float, float] | None:
    """Parse "47.37,8.54" (lat,lon). Returns None if it isn't a coordinate pair."""
    m = _LATLON.match(text)
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"Coordinates out of range: {text!r} (expected 'lat,lon')")
    return lat, lon


class ORSClient:
    def __init__(self, api_key: str, *, http: httpx.Client | None = None, geocode_country: str | None = None,
                 green_quiet: bool = False):
        if not api_key:
            raise ORSError(
                "ORS_API_KEY is not set. Get a free key at https://openrouteservice.org/dev/#/signup "
                "and put ORS_API_KEY=... into the .env file in the trailplanner folder."
            )
        self._key = api_key
        self._http = http or httpx.Client(base_url=ORS_BASE, timeout=TIMEOUT_S)
        self._country = geocode_country
        # Only ask for green/noise when enabled; if the server still rejects
        # them, remember that so we don't waste a request every time.
        self._optional_supported = green_quiet
        self.requests_made = 0
        self._count_lock = threading.Lock()

    # ------------------------------------------------------------------ geocoding
    def geocode(self, text: str) -> tuple[float, float, str]:
        params: dict[str, Any] = {"api_key": self._key, "text": text, "size": 1}
        if self._country:
            params["boundary.country"] = self._country
        resp = self._http.get(f"{GEOCODE_PATH}/search", params=params)
        self._raise_for(resp, "geocoding")
        features = resp.json().get("features") or []
        if not features:
            raise ORSError(f"No place found for {text!r}. Try a more specific address or 'lat,lon'.")
        lon, lat = features[0]["geometry"]["coordinates"][:2]
        label = features[0].get("properties", {}).get("label") or text
        return lat, lon, label

    def places(self, text: str, *, limit: int = 5, focus: tuple[float, float] | None = None) -> list[dict[str, Any]]:
        """Several matches for a search box (ORS autocomplete), best first.

        The geocoder does not forgive typos. If nothing matches, one retry with doubled
        letters collapsed ("Ermattingen" -> "Ermatingen") catches the most common slip.
        """
        out = self._places(text, limit, focus)
        if not out:
            alt = re.sub(r"([^\W\d_])\1+", r"\1", text, flags=re.IGNORECASE)
            if alt != text:
                out = self._places(alt, limit, focus)
        return out

    def _places(self, text: str, limit: int, focus: tuple[float, float] | None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"api_key": self._key, "text": text, "size": max(1, min(limit, 10))}
        if self._country:
            params["boundary.country"] = self._country
        if focus:
            params["focus.point.lat"], params["focus.point.lon"] = focus
        resp = self._http.get(f"{GEOCODE_PATH}/autocomplete", params=params)
        self._raise_for(resp, "geocoding")
        out = []
        for f in resp.json().get("features") or []:
            lon, lat = f["geometry"]["coordinates"][:2]
            props = f.get("properties", {})
            out.append({"lat": lat, "lon": lon, "label": props.get("label") or props.get("name") or text,
                        "name": props.get("name"), "layer": props.get("layer")})
        return out

    def reverse(self, lat: float, lon: float) -> dict[str, Any] | None:
        """Nearest named place for a point (for labelling a dropped pin), or None."""
        params = {"api_key": self._key, "point.lat": lat, "point.lon": lon, "size": 1}
        resp = self._http.get(f"{GEOCODE_PATH}/reverse", params=params)
        self._raise_for(resp, "geocoding")
        features = resp.json().get("features") or []
        if not features:
            return None
        props = features[0].get("properties", {})
        return {"lat": lat, "lon": lon, "label": props.get("label") or props.get("name"),
                "name": props.get("name"), "layer": props.get("layer")}

    def resolve_start(self, start: str) -> tuple[float, float, str | None]:
        parsed = parse_latlon(start)
        if parsed:
            return parsed[0], parsed[1], None
        return self.geocode(start)

    # ------------------------------------------------------------------ routing
    def _body(self, start: tuple[float, float], length_m: float, seed: int, points: int,
              prefs: Preferences, with_optional: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "coordinates": [[start[1], start[0]]],  # ORS wants lon,lat
            "elevation": True,
            "instructions": False,
            "extra_info": _extras(prefs.sport) + (OPTIONAL_EXTRAS if with_optional else []),
            "options": {
                "round_trip": {"length": round(length_m), "points": points, "seed": seed},
                "avoid_features": AVOID,
            },
        }
        if with_optional and prefs.nature_preference > 0:
            factor = round(min(1.0, prefs.nature_preference), 2)
            body["options"]["profile_params"] = {
                "weightings": {"green": {"factor": factor}, "quiet": {"factor": factor}}
            }
        return body

    def round_trip(self, start: tuple[float, float], length_m: float, *, seed: int = 0, points: int = 3,
                   prefs: Preferences | None = None, start_label: str | None = None,
                   target_m: float | None = None) -> Route:
        prefs = prefs or Preferences()
        profile = PROFILES[prefs.sport]
        with_optional = self._optional_supported and profile.startswith("foot")
        resp = self._post(self._body(start, length_m, seed, points, prefs, with_optional), profile)
        if with_optional and resp.status_code == 400:
            log.info("ORS rejected green/noise options (%s); retrying without them", _short(resp))
            self._optional_supported = False
            resp = self._post(self._body(start, length_m, seed, points, prefs, False), profile)
        self._raise_for(resp, "routing")
        route = parse_geojson_route(resp.json(), start=start, target_m=target_m or length_m,
                                    seed=seed, start_label=start_label)
        route.sport = prefs.sport
        return route

    def through(self, waypoints: list[tuple[float, float]], *, start_label: str | None = None,
                radius_m: float = WAYPOINT_RADIUS_M, sport: str = "run") -> Route:
        """Route that visits ``waypoints`` (lat, lon) in order. For a loop, pass the
        start again as the last point."""
        if not 2 <= len(waypoints) <= MAX_WAYPOINTS:
            raise ValueError(f"A route needs 2 to {MAX_WAYPOINTS} points")
        body: dict[str, Any] = {
            "coordinates": [[lon, lat] for lat, lon in waypoints],
            "elevation": True,
            "instructions": False,
            "preference": "recommended",
            "extra_info": _extras(sport),
            "radiuses": [radius_m] * len(waypoints),
            "options": {"avoid_features": AVOID},
        }
        profile = PROFILES[sport]
        resp = self._post(body, profile)
        if resp.status_code == 404 and _error_code(resp) == 2010:
            log.info("A waypoint has no path within %s m; retrying with unlimited snapping", radius_m)
            body["radiuses"] = [-1] * len(waypoints)
            resp = self._post(body, profile)
        self._raise_for(resp, "routing")
        route = parse_geojson_route(resp.json(), start=waypoints[0], target_m=0.0, start_label=start_label)
        route.target_m = route.distance_m  # nothing to aim for: the user drew it
        route.sport = sport
        return route

    def _post(self, body: dict[str, Any], profile: str = PROFILE) -> httpx.Response:
        with self._count_lock:  # candidates are planned in parallel threads
            self.requests_made += 1
        for attempt in range(2):
            try:
                resp = self._http.post(
                    f"{DIRECTIONS_PATH}/{profile}/geojson",
                    json=body,
                    headers={"Authorization": self._key, "Content-Type": "application/json"},
                )
            except httpx.TimeoutException as exc:
                raise ORSError(f"OpenRouteService did not answer within {TIMEOUT_S} s (server busy). "
                               "Try again, or plan a shorter loop.") from exc
            except httpx.TransportError as exc:
                raise ORSError(f"OpenRouteService could not be reached ({type(exc).__name__}).") from exc
            if resp.status_code not in RETRY_STATUS or attempt:
                return resp
            log.info("ORS answered %s; retrying once", resp.status_code)
            time.sleep(RETRY_PAUSE_S)
        return resp

    @staticmethod
    def _raise_for(resp: httpx.Response, what: str) -> None:
        if resp.status_code < 400:
            return
        if resp.status_code == 403 and "quota" in _short(resp).lower():
            # ORS answers a used-up daily quota with 403 (429 is only the per-minute limit).
            raise ORSError(f"ORS {what} failed: daily quota used up (free plan: 2000 routes/day). "
                           "It resets 24 h after the first request; see your openrouteservice.org dashboard.")
        if resp.status_code in (401, 403):
            raise ORSError(f"ORS {what} failed: API key rejected ({resp.status_code}). Check ORS_API_KEY in .env.")
        if resp.status_code >= 500:
            raise ORSError(f"OpenRouteService is overloaded right now (HTTP {resp.status_code}: {_short(resp)[:80]}). "
                           "Try again in a minute; long loops fail first.")
        if resp.status_code == 429:
            raise ORSError(f"ORS {what} failed: rate limit reached (free plan: 40 routes/min, 2000/day). Wait a bit.")
        raise ORSError(f"ORS {what} failed ({resp.status_code}): {_short(resp)}")


def _extras(sport: str) -> list[str]:
    return BASE_EXTRAS + (HIKE_EXTRAS if sport == "hike" else [])


def _error_code(resp: httpx.Response) -> int | None:
    try:
        err = resp.json().get("error")
        return int(err.get("code")) if isinstance(err, dict) and err.get("code") is not None else None
    except Exception:
        return None


def _short(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
        if isinstance(err, dict):
            return str(err.get("message", err))
        if err:
            return str(err)
    except Exception:
        pass
    if resp.text.lstrip().startswith("<"):  # an nginx error page
        return resp.reason_phrase or "server error"
    return resp.text[:300]


def parse_geojson_route(data: dict[str, Any], *, start: tuple[float, float], target_m: float,
                        seed: int = 0, start_label: str | None = None) -> Route:
    """Turn an ORS /geojson directions response into a Route."""
    features = data.get("features") or []
    if not features:
        raise ORSError("ORS returned no route.")
    feat = features[0]
    props = feat.get("properties", {})
    coords = [
        (c[1], c[0], c[2] if len(c) > 2 else None) for c in feat["geometry"]["coordinates"]
    ]
    summary = props.get("summary", {})
    extras = {k: v.get("values", []) for k, v in (props.get("extras") or {}).items()}
    way_points = [int(i) for i in props.get("way_points") or []]
    return Route(
        coords=coords,
        distance_m=float(summary.get("distance", 0.0)),
        duration_s=summary.get("duration"),
        ascent_m=float(props.get("ascent", 0.0)),
        descent_m=float(props.get("descent", 0.0)),
        target_m=target_m,
        start=start,
        seed=seed,
        start_label=start_label,
        extras=extras,
        waypoint_indices=way_points,
    )


NATURE_STEERING_THRESHOLD = 0.7
MAX_CANDIDATES = 5
DISTANCE_TOLERANCE = 0.05  # aim for +-5 %
MAX_CORRECTIONS = 2  # extra ORS requests per candidate, at most
FAR_OFF = 0.3  # a loop this far off the distance only survives when nothing closer came back


def candidate_count(candidates: int, prefs: Preferences) -> int:
    """More candidates when nature matters a lot: ORS can't steer towards
    green on the public API, so we widen the pool and let the OSM nature
    scorer pick. Capped at MAX_CANDIDATES to protect the free quota."""
    extra = 2 if prefs.nature_preference >= NATURE_STEERING_THRESHOLD else 0
    if prefs.avoid_repeats:
        extra += 1  # more chances that one candidate goes somewhere new
    return min(MAX_CANDIDATES, candidates + extra) if extra else candidates


def candidate_params(i: int, base_seed: int, prefs: Preferences) -> tuple[int, int]:
    """(seed, points) for candidate i. Seeds spread the loop direction; points
    vary the shape (more points -> rounder loop). With a strong nature
    preference, use rounder loops (4-6 points): they leave town faster
    instead of doubling back along the same streets."""
    seed = base_seed + i * 37
    points = (4 + i % 3) if prefs.nature_preference >= NATURE_STEERING_THRESHOLD else (3 + i % 3)
    return seed, points


def plan_candidates(client: ORSClient, start: tuple[float, float], distance_km: float, prefs: Preferences,
                    *, candidates: int = 3, start_label: str | None = None,
                    tolerance: float = DISTANCE_TOLERANCE, max_corrections: int = MAX_CORRECTIONS,
                    rng: random.Random | None = None, max_requests: int | None = None,
                    workers: int = 1, errors: list[str] | None = None) -> list[Route]:
    """Generate loops with different seeds / point counts.

    ORS treats ``length`` as a hint and usually comes back shorter or longer.
    For each candidate we rescale the requested length by target/actual up to
    ``max_corrections`` times until it is within ``tolerance``, and keep the
    closest one. The actual/requested ratio seen on earlier candidates seeds the
    first request of the next, which often makes corrections unnecessary.
    Worst case: candidates * (1 + max_corrections) directions requests, or
    ``max_requests`` if that is smaller (later candidates are then skipped).

    ``workers`` > 1 plans that many candidates at the same time (each one's
    corrections stay sequential); a slow ORS then costs one candidate's time,
    not all of them. A candidate that fails is skipped; its error goes to
    ``errors``. Loops far off the distance are dropped when a closer one exists.
    """
    if not 1 <= candidates <= MAX_CANDIDATES:
        raise ValueError(f"candidates must be between 1 and {MAX_CANDIDATES}")
    limit = MAX_KM[prefs.sport]
    if not 1 <= distance_km <= limit:
        raise ValueError(f"distance_km must be between 1 and {limit:.0f} for {SPORT_LABELS[prefs.sport].lower()}")
    rng = rng or random.Random()
    target_m = distance_km * 1000
    base = rng.randint(0, 10_000)
    ratios: list[float] = []  # actual / requested, from every response so far
    errors = errors if errors is not None else []
    lock = threading.Lock()
    stop = threading.Event()  # key / quota / rate problems: the other candidates would fail too

    def err(r: Route) -> float:
        return abs(r.distance_m - target_m) / target_m

    def clamp(length: float) -> float:
        return min(max(length, 0.4 * target_m), 2.5 * target_m, MAX_ROUND_TRIP_M)

    first = client.requests_made

    def budget_left() -> bool:
        return max_requests is None or client.requests_made - first < max_requests

    def one(i: int) -> Route | None:
        with lock:
            if stop.is_set() or not budget_left():
                return None
            requested = clamp(target_m / (statistics.median(ratios) if ratios else 1.0))
        seed, points = candidate_params(i, base, prefs)
        best: Route | None = None
        try:
            for _attempt in range(1 + max_corrections):
                if best is not None and (not budget_left() or stop.is_set()):
                    break
                route = client.round_trip(start, requested, seed=seed, points=points, prefs=prefs,
                                          start_label=start_label, target_m=target_m)
                if route.distance_m > 0:
                    with lock:
                        ratios.append(route.distance_m / requested)
                if best is None or err(route) < err(best):
                    best = route
                if err(best) <= tolerance or route.distance_m <= 0:
                    break
                nxt = clamp(requested * target_m / route.distance_m)
                if nxt == requested:  # pinned at a limit: asking again gives the same loop
                    break
                requested = nxt
        except ORSError as exc:
            with lock:
                errors.append(str(exc))
            text = str(exc)
            if "API key" in text or "rate limit" in text or "quota" in text:
                stop.set()
        return best

    count = candidate_count(candidates, prefs)
    if workers <= 1:
        found = [one(i) for i in range(count)]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, count)) as pool:
            found = list(pool.map(one, range(count)))
    routes = [r for r in found if r is not None]
    if not routes:
        raise ORSError(errors[0] if errors else "No route could be generated.")
    close = [r for r in routes if err(r) <= FAR_OFF]
    return close or routes
