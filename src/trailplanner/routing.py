"""OpenRouteService client: geocoding and round-trip (loop) routing.

API reference (checked 2026-11):
https://giscience.github.io/openrouteservice/api-reference/endpoints/directions/routing-options

* ``options["round_trip"]`` (underscore; ORS rejects ``round-trip``) with
  ``length`` (m), ``points`` and ``seed``.
* ``options.profile_params.weightings.green`` / ``quiet`` take ``{"factor": 0..1}``
  for ``foot-*`` profiles.
* ``extra_info`` values used here: surface, waytype, steepness, green, noise.
  green and noise are not available on every ORS instance, so we retry
  without them (and without the weightings) if the server rejects them.
"""

from __future__ import annotations

import logging
import random
import re
from typing import Any

import httpx

from .models import Preferences, Route

log = logging.getLogger(__name__)

ORS_BASE = "https://api.openrouteservice.org"
PROFILE = "foot-hiking"
BASE_EXTRAS = ["surface", "waytype", "steepness"]
OPTIONAL_EXTRAS = ["green", "noise"]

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
    def __init__(self, api_key: str, *, http: httpx.Client | None = None, geocode_country: str | None = None):
        if not api_key:
            raise ORSError(
                "ORS_API_KEY is not set. Get a free key at https://openrouteservice.org/dev/#/signup "
                "and put ORS_API_KEY=... into the .env file in the trailplanner folder."
            )
        self._key = api_key
        self._http = http or httpx.Client(base_url=ORS_BASE, timeout=60)
        self._country = geocode_country
        # Remember if this ORS instance rejects green/noise so we don't retry every time.
        self._optional_supported = True

    # ------------------------------------------------------------------ geocoding
    def geocode(self, text: str) -> tuple[float, float, str]:
        params: dict[str, Any] = {"api_key": self._key, "text": text, "size": 1}
        if self._country:
            params["boundary.country"] = self._country
        resp = self._http.get("/geocode/search", params=params)
        self._raise_for(resp, "geocoding")
        features = resp.json().get("features") or []
        if not features:
            raise ORSError(f"No place found for {text!r}. Try a more specific address or 'lat,lon'.")
        lon, lat = features[0]["geometry"]["coordinates"][:2]
        label = features[0].get("properties", {}).get("label") or text
        return lat, lon, label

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
            "extra_info": BASE_EXTRAS + (OPTIONAL_EXTRAS if with_optional else []),
            "options": {
                "round_trip": {"length": round(length_m), "points": points, "seed": seed},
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
        with_optional = self._optional_supported
        resp = self._post(self._body(start, length_m, seed, points, prefs, with_optional))
        if with_optional and resp.status_code == 400:
            log.info("ORS rejected green/noise options (%s); retrying without them", _short(resp))
            self._optional_supported = False
            resp = self._post(self._body(start, length_m, seed, points, prefs, False))
        self._raise_for(resp, "routing")
        return parse_geojson_route(resp.json(), start=start, target_m=target_m or length_m,
                                   seed=seed, start_label=start_label)

    def _post(self, body: dict[str, Any]) -> httpx.Response:
        return self._http.post(
            f"/v2/directions/{PROFILE}/geojson",
            json=body,
            headers={"Authorization": self._key, "Content-Type": "application/json"},
        )

    @staticmethod
    def _raise_for(resp: httpx.Response, what: str) -> None:
        if resp.status_code < 400:
            return
        if resp.status_code in (401, 403):
            raise ORSError(f"ORS {what} failed: API key rejected ({resp.status_code}). Check ORS_API_KEY in .env.")
        if resp.status_code == 429:
            raise ORSError(f"ORS {what} failed: rate limit reached (free plan: 40 routes/min, 2000/day). Wait a bit.")
        raise ORSError(f"ORS {what} failed ({resp.status_code}): {_short(resp)}")


def _short(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
        if isinstance(err, dict):
            return str(err.get("message", err))
        if err:
            return str(err)
    except Exception:
        pass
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
    )


def plan_candidates(client: ORSClient, start: tuple[float, float], distance_km: float, prefs: Preferences,
                    *, candidates: int = 3, start_label: str | None = None, refine_tolerance: float = 0.15,
                    rng: random.Random | None = None) -> list[Route]:
    """Generate ``candidates`` loops with different seeds / point counts.

    ORS treats ``length`` as a hint, so a loop that misses the target by more
    than ``refine_tolerance`` is requested once more with a rescaled length.
    """
    if not 1 <= candidates <= 5:
        raise ValueError("candidates must be between 1 and 5")
    if not 1 <= distance_km <= 100:
        raise ValueError("distance_km must be between 1 and 100")
    rng = rng or random.Random()
    target_m = distance_km * 1000
    base = rng.randint(0, 10_000)
    routes: list[Route] = []
    errors: list[str] = []
    for i in range(candidates):
        seed = base + i * 37
        points = 3 + (i % 3)  # 3, 4, 5: more points -> rounder loop
        try:
            route = client.round_trip(start, target_m, seed=seed, points=points, prefs=prefs,
                                      start_label=start_label, target_m=target_m)
            err = abs(route.distance_m - target_m) / target_m
            if err > refine_tolerance and route.distance_m > 0:
                retry_len = target_m * target_m / route.distance_m
                retry = client.round_trip(start, retry_len, seed=seed, points=points, prefs=prefs,
                                          start_label=start_label, target_m=target_m)
                if abs(retry.distance_m - target_m) < abs(route.distance_m - target_m):
                    route = retry
            routes.append(route)
        except ORSError as exc:
            errors.append(str(exc))
            if "API key" in str(exc) or "rate limit" in str(exc):
                break
    if not routes:
        raise ORSError(errors[0] if errors else "No route could be generated.")
    return routes
