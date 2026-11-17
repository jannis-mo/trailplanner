"""Offline nature index: green areas and busy roads from a Geofabrik extract.

Build once per region (``python scripts/build_nature_index.py switzerland``),
then nature scoring works without Overpass. Each region becomes one SQLite
file in ``data/nature/<region>.sqlite3``:

* ``features(id, kind, wkb)``: kind is ``green`` (forest/wood, park, meadow,
  grass, nature reserve, water, riverbank ...), ``water_line`` (rivers, streams)
  or ``busy`` (motorway/trunk/primary/secondary, tunnels excluded); geometry
  as WKB in WGS84, simplified to ~3 m
* ``features_rtree``: SQLite R-tree over the feature bounding boxes
* ``meta``: region, source URL, build time, coverage bbox, counts

Plain SQLite + WKB keeps the index portable and safe to load (no pickles).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import shapely

log = logging.getLogger(__name__)

GEOFABRIK = "https://download.geofabrik.de"
# Short names -> Geofabrik paths. Any "continent/country[/sub-region]" path works too,
# e.g. "europe/italy/nord-ovest" or "europe/france/provence-alpes-cote-d-azur".
REGIONS = {
    "switzerland": "europe/switzerland",
    "liechtenstein": "europe/liechtenstein",
    "austria": "europe/austria",
    "germany": "europe/germany",
    "baden-wuerttemberg": "europe/germany/baden-wuerttemberg",
    "bayern": "europe/germany/bayern",
    "france": "europe/france",
    "italy": "europe/italy",
    "nord-ovest": "europe/italy/nord-ovest",
    "nord-est": "europe/italy/nord-est",
    "spain": "europe/spain",
    "portugal": "europe/portugal",
    "netherlands": "europe/netherlands",
    "norway": "europe/norway",
    "great-britain": "europe/great-britain",
}

GREEN_TAGS: dict[str, tuple[str, ...]] = {
    "landuse": ("forest", "meadow", "grass", "recreation_ground", "village_green", "orchard"),
    "natural": ("wood", "water", "grassland", "heath", "scrub", "wetland"),
    "leisure": ("park", "nature_reserve", "garden"),
    "waterway": ("riverbank",),
    "water": ("river", "lake", "pond", "reservoir"),
}
WATER_LINES = ("river", "stream", "canal")
BUSY_HIGHWAYS = tuple(v for base in ("motorway", "trunk", "primary", "secondary") for v in (base, f"{base}_link"))
SIMPLIFY_DEG = 0.00003  # ~3 m


def geofabrik_path(region: str) -> str:
    region = region.strip().strip("/").lower()
    return REGIONS.get(region, region)


def region_slug(region: str) -> str:
    return geofabrik_path(region).replace("/", "-").removeprefix("europe-")


def download_url(region: str) -> str:
    return f"{GEOFABRIK}/{geofabrik_path(region)}-latest.osm.pbf"


def index_dir(home: Path) -> Path:
    return home / "data" / "nature"


# --------------------------------------------------------------------------- build
def _is_green(tags: Any) -> bool:
    return any(tags.get(k) in values for k, values in GREEN_TAGS.items())


def iter_features(osm_file: Path) -> Iterator[tuple[str, bytes]]:
    """Yield (kind, wkb) for every relevant object in an .osm/.osm.pbf file."""
    import osmium

    pairs = [(k, v) for k, values in GREEN_TAGS.items() for v in values]
    pairs += [("waterway", v) for v in WATER_LINES] + [("highway", v) for v in BUSY_HIGHWAYS]
    fab = osmium.geom.WKBFactory()
    processor = (
        osmium.FileProcessor(str(osm_file))
        .with_locations()
        .with_areas(osmium.filter.TagFilter(*[(k, v) for k, values in GREEN_TAGS.items() for v in values]))
        .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY | osmium.osm.AREA))
        .with_filter(osmium.filter.TagFilter(*pairs))
    )
    for obj in processor:
        tags = obj.tags
        try:
            if obj.is_area():
                if _is_green(tags):
                    yield "green", bytes.fromhex(fab.create_multipolygon(obj))
            elif obj.is_way():
                hw = tags.get("highway")
                if hw in BUSY_HIGHWAYS:
                    if tags.get("tunnel") not in ("yes", "building_passage"):
                        yield "busy", bytes.fromhex(fab.create_linestring(obj))
                elif tags.get("waterway") in WATER_LINES and tags.get("tunnel") not in ("yes", "culvert"):
                    yield "water_line", bytes.fromhex(fab.create_linestring(obj))
        except Exception:  # broken geometry in OSM (missing nodes, invalid rings): skip it
            continue


def build_index(osm_file: Path, out_file: Path, *, region: str, source_url: str | None = None,
                progress_every: int = 50_000) -> dict[str, Any]:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE features(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, wkb BLOB NOT NULL);
        CREATE VIRTUAL TABLE features_rtree USING rtree(id, minx, maxx, miny, maxy);
    """)
    counts = {"green": 0, "water_line": 0, "busy": 0}
    bounds = [180.0, 90.0, -180.0, -90.0]
    started = time.time()
    batch: list[tuple[int, str, bytes, tuple[float, float, float, float]]] = []
    next_id = 1

    def flush() -> None:
        db.executemany("INSERT INTO features(id, kind, wkb) VALUES (?, ?, ?)", [(i, k, w) for i, k, w, _ in batch])
        db.executemany("INSERT INTO features_rtree VALUES (?, ?, ?, ?, ?)",
                       [(i, b[0], b[2], b[1], b[3]) for i, _, _, b in batch])
        batch.clear()

    for kind, wkb in iter_features(osm_file):
        geom = shapely.from_wkb(wkb)
        geom = shapely.simplify(geom, SIMPLIFY_DEG, preserve_topology=True)
        if geom.is_empty:
            continue
        b = geom.bounds
        bounds = [min(bounds[0], b[0]), min(bounds[1], b[1]), max(bounds[2], b[2]), max(bounds[3], b[3])]
        batch.append((next_id, kind, shapely.to_wkb(geom), b))
        next_id += 1
        counts[kind] += 1
        if len(batch) >= 5000:
            flush()
        if progress_every and next_id % progress_every == 0:
            log.info("%d features (%.0f s)", next_id, time.time() - started)
    flush()
    meta = {
        "region": region,
        "source": source_url or str(osm_file.name),
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "bbox": json.dumps(bounds),
        "counts": json.dumps(counts),
        "format": "1",
    }
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.commit()
    db.close()
    tmp.replace(out_file)
    return {"file": str(out_file), "counts": counts, "bbox": bounds, "seconds": round(time.time() - started)}


# --------------------------------------------------------------------------- query
@dataclass
class NatureIndex:
    path: Path
    region: str
    bbox: tuple[float, float, float, float]  # west, south, east, north

    @classmethod
    def open(cls, path: Path) -> "NatureIndex":
        # closing(): sqlite3's own context manager only commits, it leaves the file open
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            meta = dict(db.execute("SELECT key, value FROM meta"))
        return cls(path, meta.get("region", path.stem), tuple(json.loads(meta["bbox"])))

    def covers(self, south: float, west: float, north: float, east: float) -> bool:
        w, s, e, n = self.bbox
        return w <= west and s <= south and e >= east and n >= north

    def query(self, south: float, west: float, north: float, east: float) -> dict[str, list[Any]]:
        """Geometries (WGS84 shapely) intersecting the bbox, grouped by kind."""
        out: dict[str, list[Any]] = {"green": [], "water_line": [], "busy": []}
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT f.kind, f.wkb FROM features_rtree r JOIN features f ON f.id = r.id "
                "WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ?",
                (east, west, north, south),
            )
            for kind, wkb in rows:
                out[kind].append(shapely.from_wkb(wkb))
        return out


def available_indexes(home: Path) -> list[NatureIndex]:
    d = index_dir(home)
    if not d.is_dir():
        return []
    found = []
    for path in sorted(d.glob("*.sqlite3")):
        try:
            found.append(NatureIndex.open(path))
        except (sqlite3.Error, KeyError, ValueError) as exc:
            log.warning("Ignoring broken nature index %s: %s", path.name, exc)
    return found


def find_index(home: Path, south: float, west: float, north: float, east: float) -> NatureIndex | None:
    for idx in available_indexes(home):
        if idx.covers(south, west, north, east):
            return idx
    return None
