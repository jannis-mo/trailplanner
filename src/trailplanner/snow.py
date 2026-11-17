"""Snow on the ground in Switzerland and an estimated snow line, from MeteoSwiss measurements.

MeteoSwiss publishes the current snow depth of its stations as open data on
data.geo.admin.ch: about 250 manual stations (read at 7:00 every morning) and about 75
automatic ones (every 10 minutes), each with its altitude. :func:`snow_line` turns the
stations near a place into the altitude above which there is snow: the level that best
separates stations with snow from stations without.

Only Switzerland is covered. Above the highest stations (about 2500 m) the snow line is
an extrapolation, and the answer says so.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import httpx

from .models import haversine_m

log = logging.getLogger(__name__)

SOURCES = {
    "manual": "https://data.geo.admin.ch/ch.meteoschweiz.messwerte-gesamtschnee-1d/"
              "ch.meteoschweiz.messwerte-gesamtschnee-1d_en.json",
    "automatic": "https://data.geo.admin.ch/ch.meteoschweiz.messwerte-schneehoehe-automatisch-10min/"
                 "ch.meteoschweiz.messwerte-schneehoehe-automatisch-10min_en.json",
}
CACHE_S = 30 * 60
SNOW_CM = 5                 # less than this counts as "no snow" (patches, measurement noise)
NEAR_KM = (35, 60, 90)      # look this far for stations, widening until there are enough
MIN_STATIONS = 6
NO_DATA = 99999


class SnowError(RuntimeError):
    """MeteoSwiss data could not be fetched."""


def lv95_to_wgs84(e: float, n: float) -> tuple[float, float]:
    """Swiss LV95 (east, north) to (lat, lon), swisstopo's approximate formulas (about 1 m)."""
    y, x = (e - 2_600_000) / 1e6, (n - 1_200_000) / 1e6
    lon = 2.6779094 + 4.728982 * y + 0.791484 * y * x + 0.1306 * y * x * x - 0.0436 * y ** 3
    lat = 16.9023892 + 3.238272 * x - 0.270978 * y * y - 0.002528 * x * x - 0.0447 * y * y * x - 0.0140 * x ** 3
    return lat * 100 / 36, lon * 100 / 36


def parse(data: dict[str, Any], source: str) -> list[dict[str, Any]]:
    out = []
    for f in data.get("features") or []:
        p = f.get("properties") or {}
        try:
            cm = float(p.get("value"))
            alt = float(p.get("altitude"))
            e, n = f["geometry"]["coordinates"][:2]
        except (TypeError, ValueError, KeyError):
            continue
        if cm >= NO_DATA or cm < 0 or p.get("reference_ts") in (None, "", "-"):
            continue
        lat, lon = lv95_to_wgs84(float(e), float(n))
        out.append({"id": f.get("id"), "name": p.get("station_name"), "lat": round(lat, 5), "lon": round(lon, 5),
                    "altitude": round(alt), "cm": round(cm), "time": p.get("reference_ts"), "source": source})
    return out


def snow_line(stations: list[dict[str, Any]], lat: float, lon: float) -> dict[str, Any]:
    """Estimated snow line near (lat, lon) from the stations around it."""
    near: list[dict[str, Any]] = []
    radius = NEAR_KM[-1]
    for radius in NEAR_KM:
        near = [s for s in stations if haversine_m((lat, lon), (s["lat"], s["lon"])) <= radius * 1000]
        if len(near) >= MIN_STATIONS:
            break
    if not near:
        return {"altitude": None, "status": "no-data", "stations": [], "radius_km": radius}
    snowy = [s for s in near if s["cm"] >= SNOW_CM]
    bare = [s for s in near if s["cm"] < SNOW_CM]
    top = max(s["altitude"] for s in near)
    if not snowy:
        return {"altitude": None, "status": "above", "above_m": top, "stations": near, "radius_km": radius}
    if not bare:
        return {"altitude": min(s["altitude"] for s in near), "status": "below", "stations": near, "radius_km": radius}
    # the level with the fewest stations on the wrong side (snow below it, or bare above it);
    # among equally good levels the middle of the gap
    levels = sorted({s["altitude"] for s in near})
    cuts = [levels[0] - 1] + [(a + b) / 2 for a, b in zip(levels, levels[1:])] + [levels[-1] + 1]
    wrong = [sum(1 for s in snowy if s["altitude"] < c) + sum(1 for s in bare if s["altitude"] > c) for c in cuts]
    best = min(wrong)
    good = [c for c, w in zip(cuts, wrong) if w == best]
    alt = good[len(good) // 2]
    return {"altitude": int(round(alt / 50) * 50), "status": "estimated", "stations": near, "radius_km": radius,
            "mismatched": best}


class SnowData:
    def __init__(self, http: httpx.Client | None = None):
        self._http = http
        self._lock = threading.Lock()
        self._cache: tuple[float, list[dict[str, Any]]] | None = None

    def stations(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._cache and time.time() - self._cache[0] < CACHE_S:
                return self._cache[1]
            http = self._http or httpx.Client(timeout=15, headers={"User-Agent": "trailplanner"})
            out: list[dict[str, Any]] = []
            errors = []
            for source, url in SOURCES.items():
                try:
                    r = http.get(url)
                    r.raise_for_status()
                    out += parse(r.json(), source)
                except (httpx.HTTPError, ValueError) as exc:
                    errors.append(f"{source}: {exc}")
            if not out:
                raise SnowError("MeteoSwiss snow data is not available right now. " + "; ".join(errors))
            if errors:
                log.warning("snow data partly missing: %s", errors)
            self._cache = (time.time(), out)
            return out

    def near(self, lat: float, lon: float) -> dict[str, Any]:
        line = snow_line(self.stations(), lat, lon)
        line["stations"] = sorted(line["stations"], key=lambda s: s["altitude"])
        line["snow_cm"] = SNOW_CM
        line["source"] = "MeteoSwiss"
        return line


def km_above(track: list[list[Any]], altitude: float) -> float:
    """Kilometres of a profile track ([km, ele, ...] rows) above an altitude."""
    total = 0.0
    for a, b in zip(track, track[1:]):
        if a[1] is not None and b[1] is not None and (a[1] + b[1]) / 2 >= altitude:
            total += b[0] - a[0]
    return round(total, 1)

