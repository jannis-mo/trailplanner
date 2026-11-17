"""Optional map layers: sights and nice places, toilets / drinking water, huts and food, lit ways.

One entry point, :meth:`MapData.layer`, returns GeoJSON for a bounding box:

* inside a region with an offline places index (``scripts/build_poi_index.py``) the
  answer is instant and needs no network;
* elsewhere (holidays) it asks Overpass, cached on disk for 30 days. Public Overpass
  is often slow or down; the web UI then fills the ``sights`` layer from Wikipedia's
  geosearch, called from the browser (Wikimedia turns away anonymous server scripts).
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

import httpx

from .nature import USER_AGENT, OverpassClient, OverpassError
from .poi_index import (
    AMENITY_KINDS,
    HUT_KINDS,
    SIGHT_KINDS,
    PoiIndex,
    available_indexes,
    classify,
    is_lit_way,
    kept_tags,
)

log = logging.getLogger(__name__)

LAYERS = ("sights", "amenities", "huts", "lit")
MAX_SPAN_DEG = {"sights": 0.6, "amenities": 0.35, "huts": 0.6, "lit": 0.16}
LABELS = {"sights": SIGHT_KINDS, "amenities": AMENITY_KINDS, "huts": HUT_KINDS}
BORDER_BUDGET_S = 8.0      # empty offline answer: only a quick look online, no long wait
GRID_DEG = 0.02            # Overpass boxes are snapped outwards to this grid, so panning reuses the cache

SIGHTS_QUERY = """[out:json][timeout:25];
(
  nwr["tourism"~"^(viewpoint|attraction)$"]({b});
  nwr["historic"~"^(castle|ruins|fort|fortress|monastery|archaeological_site|city_gate|palace|manor)$"]({b});
  nwr["historic"]["wikidata"]({b});
  node["natural"="peak"]["name"]({b});
  nwr["natural"~"^(waterfall|beach|cave_entrance)$"]({b});
  node["waterway"="waterfall"]({b});
  wr["natural"="water"]["name"]["water"~"^(lake|reservoir|pond)$"]({b});
  wr["leisure"~"^(park|nature_reserve)$"]["name"]({b});
  nwr["leisure"~"^(bathing_place|swimming_area)$"]({b});
  node["man_made"="tower"]["tower:type"="observation"]({b});
);
out center tags 700;"""
AMENITIES_QUERY = """[out:json][timeout:25];
(
  nwr["amenity"~"^(toilets|drinking_water)$"]({b});
  node["amenity"="fountain"]["drinking_water"="yes"]({b});
  node["man_made"="water_tap"]["drinking_water"="yes"]({b});
  node["natural"="spring"]["drinking_water"="yes"]({b});
);
out center tags 900;"""
HUTS_QUERY = """[out:json][timeout:25];
(
  nwr["tourism"~"^(alpine_hut|hostel|guest_house|hotel|chalet)$"]["name"]({b});
  nwr["amenity"~"^(restaurant|cafe|biergarten)$"]["name"]({b});
);
out center tags 900;"""
LIT_QUERY = """[out:json][timeout:25];
way["highway"]["lit"~"^(yes|24/7|automatic|limited)$"]({b});
out geom qt;"""

class MapDataError(RuntimeError):
    """The layer cannot be delivered right now (area too large, data source down)."""


def _snap(west: float, south: float, east: float, north: float, grid: float = GRID_DEG) -> tuple[float, ...]:
    return (round(math.floor(west / grid) * grid, 4), round(math.floor(south / grid) * grid, 4),
            round(math.ceil(east / grid) * grid, 4), round(math.ceil(north / grid) * grid, 4))


def _poi_feature(p: dict[str, Any], labels: dict[str, str]) -> dict[str, Any]:
    props = {k: v for k, v in p.items() if k not in ("lat", "lon") and v not in (None, "")}
    props["label"] = labels.get(p["kind"], p["kind"])
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(p["lon"], 6), round(p["lat"], 6)]},
            "properties": props}


def _collection(features: list[dict[str, Any]], source: str, note: str | None = None) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": features,
            "properties": {"source": source, "note": note, "count": len(features)}}


class MapData:
    def __init__(self, home: Path, cache_dir: Path, *, overpass: OverpassClient | None = None,
                 http: httpx.Client | None = None):
        self.home = home
        self.cache_dir = cache_dir
        self._overpass_client = overpass
        self._http_client = http
        self._indexes: list[PoiIndex] | None = None
        # an injected client (tests) also serves the quick look; otherwise one with a short budget
        self._quick_client: OverpassClient | None = overpass

    # network clients are created on first use: with an offline index they are never needed
    @property
    def _http(self) -> httpx.Client:
        if self._http_client is None:
            self._http_client = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=12)
        return self._http_client

    @property
    def overpass(self) -> OverpassClient:
        if self._overpass_client is None:
            # a short budget: this is an interactive map layer, not a planning step
            self._overpass_client = OverpassClient(self.cache_dir / "overpass", http=self._http, timeout_s=25.0,
                                            budget_s=28.0)
        return self._overpass_client

    @property
    def quick_overpass(self) -> OverpassClient:
        """Same cache, short budget: for the look past what the offline index has."""
        if self._quick_client is None:
            self._quick_client = OverpassClient(self.cache_dir / "overpass", http=self._http,
                                                timeout_s=BORDER_BUDGET_S, budget_s=BORDER_BUDGET_S)
        return self._quick_client

    # ------------------------------------------------------------------ public
    def regions(self) -> list[str]:
        return [i.region for i in self.indexes()]

    def indexes(self) -> list[PoiIndex]:
        if self._indexes is None:
            self._indexes = available_indexes(self.home)
        return self._indexes

    def layer(self, layer: str, west: float, south: float, east: float, north: float, *,
              lang: str = "en") -> dict[str, Any]:
        if layer not in LAYERS:
            raise ValueError(f"Unknown layer {layer!r}. Use one of: {', '.join(LAYERS)}.")
        if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
            raise ValueError("bbox must be west,south,east,north in degrees")
        if max(east - west, north - south) > MAX_SPAN_DEG[layer]:
            raise MapDataError("Zoom in to load this layer.")
        hits = self._covering(west, south, east, north)
        if not hits:
            return self._online(layer, west, south, east, north)
        parts = [self._offline(i, layer, west, south, east, north) for i in hits]
        found = _collection([f for part in parts for f in part["features"]],
                            "+".join(part["properties"]["source"] for part in parts))
        if found["features"]:
            return found
        # An index covers a rectangle, its data a country: an empty answer may just mean "across
        # the border" (or, for lit ways, the mountains). Ask online briefly; if that fails too,
        # empty is the honest answer.
        try:
            return self._online(layer, west, south, east, north, quick=True)
        except MapDataError:
            return found

    def places_to_sleep(self, west: float, south: float, east: float, north: float) -> list[dict[str, Any]]:
        """Mountain huts and youth hostels in a box as plain dicts (name, kind, lat, lon, ...), for
        splitting a hike into days. A whole multi-day route may be larger than a map view: the
        offline index answers any size, Overpass is asked in pieces of the usual size."""
        hits = self._covering(west, south, east, north)
        found = [p for i in hits for p in i.pois("huts", south, west, north, east, limit=5000) if p["kind"] != "food"]
        if found:
            return found
        span = MAX_SPAN_DEG["huts"]
        out: list[dict[str, Any]] = []
        lon = west
        while lon < east:
            lat = south
            while lat < north:
                fc = self._online("huts", lon, lat, min(lon + span, east), min(lat + span, north),
                                  quick=bool(hits))
                out += [{**f["properties"], "lon": f["geometry"]["coordinates"][0], "lat": f["geometry"]["coordinates"][1]}
                        for f in fc["features"] if f["properties"]["kind"] != "food"]
                lat += span
            lon += span
        return out

    # ------------------------------------------------------------------ offline
    def _covering(self, west: float, south: float, east: float, north: float) -> list[PoiIndex]:
        """The indexes to ask: when one covers the box, every index that overlaps it. Index boxes
        are rectangles around countries, so near a border the box of one country (Austria's
        reaches far into eastern Switzerland) may claim a place whose data is in another."""
        if not any(i.covers(south, west, north, east) for i in self.indexes()):
            return []
        return [i for i in self.indexes()
                if i.bbox[0] <= east and i.bbox[2] >= west and i.bbox[1] <= north and i.bbox[3] >= south]

    def _offline(self, index: PoiIndex, layer: str, west: float, south: float, east: float,
                 north: float) -> dict[str, Any]:
        source = f"osm-offline:{index.region}"
        if layer == "lit":
            return _collection([_line_feature(g) for g in index.lit(south, west, north, east)], source)
        limit = 1200 if layer == "huts" else 400   # restaurants are many; huts come first (rank)
        return _collection([_poi_feature(p, LABELS[layer]) for p in index.pois(layer, south, west, north, east, limit)],
                           source)

    # ------------------------------------------------------------------ online
    def _online(self, layer: str, west: float, south: float, east: float, north: float, *,
                quick: bool = False) -> dict[str, Any]:
        w, s, e, n = _snap(west, south, east, north)
        box = f"{s:.4f},{w:.4f},{n:.4f},{e:.4f}"
        client = self.quick_overpass if quick else self.overpass
        if layer == "lit":
            data = self._overpass(LIT_QUERY.format(b=box), client)
            feats = []
            for el in data.get("elements", []):
                pts = [[p["lon"], p["lat"]] for p in el.get("geometry") or [] if p]
                if el.get("type") == "way" and len(pts) >= 2 and is_lit_way(el.get("tags", {})):
                    feats.append({"type": "Feature", "properties": {},
                                  "geometry": {"type": "LineString", "coordinates": pts}})
            return _collection(feats, "osm-overpass")
        if layer in ("amenities", "huts"):
            query = AMENITIES_QUERY if layer == "amenities" else HUTS_QUERY
            pois = self._parse_pois(self._overpass(query.format(b=box), client), layer)
            return _collection([_poi_feature(p, LABELS[layer]) for p in pois], "osm-overpass")

        pois = self._parse_pois(self._overpass(SIGHTS_QUERY.format(b=box), client), "sights")
        return _collection([_poi_feature(p, SIGHT_KINDS) for p in pois], "osm-overpass")

    @staticmethod
    def _overpass(query: str, client: OverpassClient) -> dict[str, Any]:
        try:
            return client.query(query)
        except OverpassError as exc:
            raise MapDataError(f"Overpass did not answer: {exc}") from exc

    @staticmethod
    def _parse_pois(data: dict[str, Any], layer: str) -> list[dict[str, Any]]:
        out = []
        for el in data.get("elements", []):
            tags = el.get("tags") or {}
            lat = el.get("lat", (el.get("center") or {}).get("lat"))
            lon = el.get("lon", (el.get("center") or {}).get("lon"))
            found = classify(tags)
            if lat is None or lon is None or not found or found[0] != layer:
                continue
            out.append({"kind": found[1], "name": tags.get("name"), "lat": lat, "lon": lon, "rank": found[2],
                        **kept_tags(tags)})
        out.sort(key=lambda p: -p["rank"])
        return out


def _line_feature(geom: Any) -> dict[str, Any]:
    return {"type": "Feature", "properties": {},
            "geometry": {"type": "LineString", "coordinates": [[round(x, 6), round(y, 6)] for x, y in geom.coords]}}
