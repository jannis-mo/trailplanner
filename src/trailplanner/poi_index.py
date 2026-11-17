"""Offline places index: sights, toilets / drinking water, huts and food, lit ways from a Geofabrik extract.

Built once per region (``python scripts/build_poi_index.py switzerland``), it feeds the
optional map layers without waiting for the (often overloaded) public Overpass servers.
Each region is one SQLite file ``data/pois/<region>.sqlite3``:

* ``pois(id, layer, kind, name, lat, lon, rank, tags)`` + ``pois_rtree``: points.
  ``layer`` is ``sights``, ``amenities`` or ``huts``; ``kind`` see :data:`SIGHT_KINDS`,
  :data:`AMENITY_KINDS` and :data:`HUT_KINDS`; ``rank`` 2 = notable (has a Wikipedia / Wikidata entry),
  1 = normal, 0 = minor (e.g. an unnamed viewpoint); ``tags`` is a small JSON object
  (wikipedia, wikidata, website, ele, fee, wheelchair, opening_hours).
* ``lit(id, wkb)`` + ``lit_rtree``: ways tagged ``lit=yes`` people can run on.
* ``meta``: region, source, build time, bbox, counts.

:func:`classify` is shared with the Overpass fallback (``mapdata.py``), so both
sources produce the same kinds.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import shapely

log = logging.getLogger(__name__)

SIGHT_KINDS = {
    "viewpoint": "Viewpoint",
    "peak": "Summit",
    "water": "Lake or waterfall",
    "swim": "Beach or bathing spot",
    "park": "Park or nature reserve",
    "historic": "Castle, ruin or monument",
    "attraction": "Attraction",
}
AMENITY_KINDS = {"toilets": "Public toilet", "water": "Drinking water"}
# places to sleep on a multi-day hike, and places that only serve food and drink.
# Unstaffed shelters (tourism=wilderness_hut, amenity=shelter) are left out on purpose.
HUT_KINDS = {"hut": "Mountain hut", "hostel": "Youth hostel", "inn": "Mountain inn",
             "hut_unconfirmed": "Hut (beds not confirmed)", "food": "Restaurant or café"}
SLEEP_KINDS = ("hut", "hostel", "inn", "hut_unconfirmed")
# Many Swiss huts are only tagged as a restaurant in OpenStreetMap (Pizolhütte, for one): a
# restaurant with one of these in its name is offered as a hut whose beds need checking.
HUT_NAMES = ("hütte", "huette", "hutte", "cabane", "capanna", "rifugio", "refuge", "berghaus", "berggasthaus",
             "berghotel", "alpenhaus")
FOOD_AMENITIES = {"restaurant", "cafe", "biergarten"}
# a restaurant with one of these in its name is a mountain inn: worth showing from further out
MOUNTAIN_FOOD = ("berg", "alp", "hütte", "huette", "beizli", "stübli", "gipfel", "panorama", "kulm", "rifugio",
                 "cabane", "refuge", "baita", "malga", "alm")

HISTORIC = {"castle", "ruins", "fort", "fortress", "monastery", "archaeological_site", "city_gate", "tower",
            "monument", "aqueduct", "bridge", "church", "chapel", "manor", "palace", "citywalls"}
LIT_HIGHWAYS = {"footway", "path", "cycleway", "pedestrian", "living_street", "residential", "track", "service",
                "unclassified", "tertiary", "secondary", "primary", "steps", "bridleway"}
KEPT_TAGS = ("wikipedia", "wikidata", "website", "ele", "fee", "wheelchair", "opening_hours", "description",
             "operator", "beds", "capacity")
# keys worth looking at; everything else is skipped before Python sees it
KEYS = ("tourism", "historic", "natural", "leisure", "amenity", "man_made", "waterway", "water")
# closed ways / multipolygons that become a point at their centre
AREA_TAGS = [("leisure", "park"), ("leisure", "nature_reserve"), ("leisure", "garden"), ("leisure", "bathing_place"),
             ("leisure", "swimming_area"), ("natural", "water"), ("natural", "beach"), ("tourism", "attraction"),
             ("tourism", "viewpoint"), ("amenity", "toilets"), ("amenity", "drinking_water"),
             ("tourism", "alpine_hut"), ("tourism", "hostel"), ("tourism", "guest_house"), ("tourism", "hotel"), *[("amenity", v) for v in sorted(FOOD_AMENITIES)],
             *[("historic", v) for v in sorted(HISTORIC)]]
MIN_PARK_M2 = 4_000.0
MIN_LAKE_M2 = 8_000.0


def index_dir(home: Path) -> Path:
    return home / "data" / "pois"


def classify(tags: Mapping[str, str], *, area_m2: float | None = None) -> tuple[str, str, int] | None:
    """(layer, kind, rank) for an OSM object, or None when it is not a place we show."""
    get = tags.get
    name = get("name")
    notable = bool(get("wikipedia") or get("wikidata"))
    if get("access") in ("private", "no"):
        return None

    amenity = get("amenity")
    if amenity == "toilets":
        return None if get("access") == "customers" else ("amenities", "toilets", 1)
    if amenity == "drinking_water":
        return "amenities", "water", 1
    drinkable = get("drinking_water") == "yes"
    if drinkable and (amenity == "fountain" or get("man_made") == "water_tap" or get("natural") == "spring"):
        return "amenities", "water", 1

    rank = 2 if notable else 1
    tourism, natural, leisure, historic = get("tourism"), get("natural"), get("leisure"), get("historic")
    lname = (name or "").lower()
    mountain = bool(get("ele")) or any(w in lname for w in MOUNTAIN_FOOD)
    # places to sleep rank above every restaurant, so a capped answer never drops one
    if tourism in ("alpine_hut", "hostel"):
        return ("huts", "hut" if tourism == "alpine_hut" else "hostel", rank + 1) if name else None
    if tourism in ("guest_house", "hotel", "chalet") and name and (mountain or any(w in lname for w in HUT_NAMES)):
        return "huts", "inn", rank + 1          # a Berggasthaus, not a town hotel
    if amenity in FOOD_AMENITIES:
        if not name:
            return None
        if any(w in lname for w in HUT_NAMES):
            return "huts", "hut_unconfirmed", 2
        return "huts", "food", 1 if mountain else 0
    if tourism == "viewpoint" or (get("man_made") == "tower" and get("tower:type") == "observation"):
        return "sights", "viewpoint", rank if name or notable else 0
    if natural == "peak":
        return ("sights", "peak", rank if notable else 0) if name else None
    if natural == "waterfall" or get("waterway") == "waterfall":
        return "sights", "water", max(rank, 1) if name else 0
    if natural == "water":
        if not name or get("water", "lake") not in ("lake", "reservoir", "pond", "lagoon", "oxbow"):
            return None  # rivers, canals, harbours, basins: not a place to run to
        if area_m2 is not None and area_m2 < MIN_LAKE_M2:
            return None
        return "sights", "water", rank
    if natural == "beach" or leisure in ("bathing_place", "swimming_area"):
        return ("sights", "swim", rank) if name or notable else None
    if natural == "cave_entrance":
        return ("sights", "attraction", rank) if name else None
    if historic in HISTORIC:
        if historic in ("church", "chapel", "bridge", "tower", "monument") and not notable:
            return None  # only the ones worth a detour
        return ("sights", "historic", rank) if name or notable else None
    if leisure in ("park", "nature_reserve") or (leisure == "garden" and get("garden:type") != "residential"
                                                 and get("access") not in ("private", "no")):
        if not name:
            return None
        if area_m2 is not None and area_m2 < MIN_PARK_M2:
            return None
        return "sights", "park", rank
    if tourism == "attraction":
        return ("sights", "attraction", rank) if name else None
    return None


def is_lit_way(tags: Mapping[str, str]) -> bool:
    return (tags.get("highway") in LIT_HIGHWAYS and tags.get("lit") in ("yes", "24/7", "automatic", "limited")
            and tags.get("tunnel") != "yes" and tags.get("access") not in ("private", "no")
            and tags.get("foot") not in ("no", "private"))


def kept_tags(tags: Mapping[str, str]) -> dict[str, str]:
    return {k: tags[k] for k in KEPT_TAGS if tags.get(k)}


# --------------------------------------------------------------------------- build
def _area_m2(geom: Any) -> float:
    lat = geom.centroid.y
    return geom.area * 111_320.0 * 110_540.0 * math.cos(math.radians(lat))


def iter_objects(osm_file: Path, node_store: str = "flex_mem") -> Iterator[tuple[str, Any]]:
    """Yield ("poi", (layer, kind, name, lat, lon, rank, tags)) and ("lit", wkb).

    ``node_store`` is the osmium node location index: "flex_mem" (RAM, fast) or
    "sparse_file_array,<file>" for countries too big for the available memory."""
    import osmium

    fab = osmium.geom.WKBFactory()
    processor = (
        osmium.FileProcessor(str(osm_file))
        .with_locations(node_store)
        .with_areas(osmium.filter.TagFilter(*AREA_TAGS))
        .with_filter(osmium.filter.KeyFilter(*KEYS, "lit"))
    )
    for obj in processor:
        tags = obj.tags
        try:
            if obj.is_node():
                found = classify(tags)
                if found:
                    yield "poi", (*found[:2], tags.get("name"), obj.lat, obj.lon, found[2], kept_tags(tags))
            elif obj.is_area():
                geom = shapely.from_wkb(bytes.fromhex(fab.create_multipolygon(obj)))
                if geom.is_empty:
                    continue
                found = classify(tags, area_m2=_area_m2(geom))
                if found:
                    p = geom.representative_point()
                    extra = kept_tags(tags)
                    if found[1] in ("park", "water"):
                        extra["area_ha"] = str(round(_area_m2(geom) / 10_000, 1))
                    yield "poi", (*found[:2], tags.get("name"), p.y, p.x, found[2], extra)
            elif obj.is_way() and is_lit_way(tags):
                yield "lit", bytes.fromhex(fab.create_linestring(obj))
        except Exception:  # noqa: BLE001 - broken geometry in OSM (missing nodes, invalid rings): skip it
            continue


def build_index(osm_file: Path, out_file: Path, *, region: str, source_url: str | None = None,
                node_store: str = "flex_mem") -> dict[str, Any]:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE pois(id INTEGER PRIMARY KEY, layer TEXT NOT NULL, kind TEXT NOT NULL, name TEXT,
                          lat REAL NOT NULL, lon REAL NOT NULL, rank INTEGER NOT NULL, tags TEXT NOT NULL);
        CREATE VIRTUAL TABLE pois_rtree USING rtree(id, minx, maxx, miny, maxy);
        CREATE TABLE lit(id INTEGER PRIMARY KEY, wkb BLOB NOT NULL);
        CREATE VIRTUAL TABLE lit_rtree USING rtree(id, minx, maxx, miny, maxy);
    """)
    counts: dict[str, int] = {"sights": 0, "amenities": 0, "huts": 0, "lit": 0}
    bounds = [180.0, 90.0, -180.0, -90.0]
    started = time.time()
    pid = lid = 0
    for what, item in iter_objects(osm_file, node_store):
        if what == "poi":
            layer, kind, name, lat, lon, rank, tags = item
            pid += 1
            db.execute("INSERT INTO pois VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (pid, layer, kind, name, lat, lon, rank, json.dumps(tags, ensure_ascii=False)))
            db.execute("INSERT INTO pois_rtree VALUES (?, ?, ?, ?, ?)", (pid, lon, lon, lat, lat))
            counts[layer] += 1
            bounds = [min(bounds[0], lon), min(bounds[1], lat), max(bounds[2], lon), max(bounds[3], lat)]
        else:
            geom = shapely.simplify(shapely.from_wkb(item), 0.00003, preserve_topology=False)
            if geom.is_empty:
                continue
            lid += 1
            b = geom.bounds
            db.execute("INSERT INTO lit VALUES (?, ?)", (lid, shapely.to_wkb(geom)))
            db.execute("INSERT INTO lit_rtree VALUES (?, ?, ?, ?, ?)", (lid, b[0], b[2], b[1], b[3]))
            counts["lit"] += 1
        if (pid + lid) % 50_000 == 0:
            log.info("%d places, %d lit ways (%.0f s)", pid, lid, time.time() - started)
    meta = {"region": region, "source": source_url or osm_file.name,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "bbox": json.dumps(bounds), "counts": json.dumps(counts), "format": "1"}
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.commit()
    db.close()
    tmp.replace(out_file)
    return {"file": str(out_file), "counts": counts, "bbox": bounds, "seconds": round(time.time() - started)}


# --------------------------------------------------------------------------- query
@dataclass
class PoiIndex:
    path: Path
    region: str
    bbox: tuple[float, float, float, float]  # west, south, east, north

    @classmethod
    def open(cls, path: Path) -> PoiIndex:
        # closing(): sqlite3's own context manager only commits, it leaves the file open
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            meta = dict(db.execute("SELECT key, value FROM meta"))
        return cls(path, meta.get("region", path.stem), tuple(json.loads(meta["bbox"])))

    def covers(self, south: float, west: float, north: float, east: float) -> bool:
        """True when the centre of the box lies inside the indexed region."""
        w, s, e, n = self.bbox
        return w <= (west + east) / 2 <= e and s <= (south + north) / 2 <= n

    def pois(self, layer: str, south: float, west: float, north: float, east: float,
             limit: int = 400) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT p.kind, p.name, p.lat, p.lon, p.rank, p.tags FROM pois_rtree r JOIN pois p ON p.id = r.id "
                "WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ? AND p.layer = ? "
                "ORDER BY p.rank DESC LIMIT ?", (east, west, north, south, layer, limit)).fetchall()
        return [{"kind": k, "name": name, "lat": lat, "lon": lon, "rank": rank, **json.loads(tags)}
                for k, name, lat, lon, rank, tags in rows]

    def lit(self, south: float, west: float, north: float, east: float, limit: int = 6000) -> list[Any]:
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT l.wkb FROM lit_rtree r JOIN lit l ON l.id = r.id "
                "WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ? LIMIT ?",
                (east, west, north, south, limit)).fetchall()
        return [shapely.from_wkb(w) for (w,) in rows]


def available_indexes(home: Path) -> list[PoiIndex]:
    d = index_dir(home)
    if not d.is_dir():
        return []
    found = []
    for path in sorted(d.glob("*.sqlite3")):
        try:
            found.append(PoiIndex.open(path))
        except (sqlite3.Error, KeyError, ValueError) as exc:
            log.warning("Ignoring broken places index %s: %s", path.name, exc)
    return found
