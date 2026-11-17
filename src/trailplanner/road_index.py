"""Offline road index for the road bike: which roads are fast, which have a cycle lane.

Built once per region (``python scripts/build_road_index.py switzerland``) into
``data/roads/<region>.sqlite3``:

* ``roads(id, kind, wkb)`` + ``roads_rtree``: car roads (trunk ... tertiary) as lines.
  ``kind`` is ROAD_LANE (the road has a cycle lane or track), ROAD_FAST (no lane and
  faster than 60 km/h, or a trunk / primary road without a speed limit tagged) or
  ROAD_MAIN (other main roads without a lane). Quiet streets are not stored.
* ``meta``: region, source, build time, bbox, counts.

:func:`segment_roads` then says, for every segment of a route, which kind of road it
runs on (within MATCH_M of the road's centre line).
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

from .sports import ROAD_FAST, ROAD_LANE, ROAD_MAIN, ROAD_NONE

log = logging.getLogger(__name__)

ROADS = ("trunk", "primary", "secondary", "tertiary")
HIGHWAYS = tuple(v for base in ROADS for v in (base, f"{base}_link"))
LANE_VALUES = {"lane", "track", "opposite_lane", "opposite_track", "exclusive", "separate", "share_busway"}
LANE_KEYS = ("cycleway", "cycleway:both", "cycleway:right", "cycleway:left")
FAST_KMH = 60
MATCH_M = 14.0


def index_dir(home: Path) -> Path:
    return home / "data" / "roads"


def _speed(value: str | None) -> int | None:
    if not value:
        return None
    digits = "".join(ch for ch in value.split(";")[0] if ch.isdigit())
    if not digits:
        return None
    kmh = int(digits)
    return round(kmh * 1.609) if "mph" in value else kmh


def classify_road(tags: Mapping[str, str]) -> int:
    """ROAD_* for a way, ROAD_NONE when it is not a road we colour."""
    highway = tags.get("highway", "")
    base = highway.removesuffix("_link")
    if base not in ROADS or tags.get("tunnel") == "yes" or tags.get("bicycle") == "no":
        return ROAD_NONE
    if any(tags.get(k) in LANE_VALUES for k in LANE_KEYS) or tags.get("bicycle") == "designated":
        return ROAD_LANE
    speed = _speed(tags.get("maxspeed"))
    if speed is None:
        return ROAD_FAST if base in ("trunk", "primary") else ROAD_MAIN
    if speed > FAST_KMH:
        return ROAD_FAST
    return ROAD_NONE if base == "tertiary" and speed <= 30 else ROAD_MAIN


def iter_roads(osm_file: Path, node_store: str = "flex_mem") -> Iterator[tuple[int, bytes]]:
    import osmium

    fab = osmium.geom.WKBFactory()
    processor = (
        osmium.FileProcessor(str(osm_file))
        .with_locations(node_store)
        .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
        .with_filter(osmium.filter.TagFilter(*[("highway", v) for v in HIGHWAYS]))
    )
    for way in processor:
        kind = classify_road(way.tags)
        if kind == ROAD_NONE:
            continue
        try:
            yield kind, bytes.fromhex(fab.create_linestring(way))
        except Exception:  # noqa: BLE001 - a way with missing nodes: skip it
            continue


def build_index(osm_file: Path, out_file: Path, *, region: str, source_url: str | None = None,
                node_store: str = "flex_mem") -> dict[str, Any]:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE roads(id INTEGER PRIMARY KEY, kind INTEGER NOT NULL, wkb BLOB NOT NULL);
        CREATE VIRTUAL TABLE roads_rtree USING rtree(id, minx, maxx, miny, maxy);
    """)
    counts = {"fast": 0, "main": 0, "lane": 0}
    names = {ROAD_FAST: "fast", ROAD_MAIN: "main", ROAD_LANE: "lane"}
    bounds = [180.0, 90.0, -180.0, -90.0]
    started = time.time()
    rid = 0
    for kind, wkb in iter_roads(osm_file, node_store):
        geom = shapely.simplify(shapely.from_wkb(wkb), 0.00003, preserve_topology=False)
        if geom.is_empty:
            continue
        rid += 1
        b = geom.bounds
        db.execute("INSERT INTO roads VALUES (?, ?, ?)", (rid, kind, shapely.to_wkb(geom)))
        db.execute("INSERT INTO roads_rtree VALUES (?, ?, ?, ?, ?)", (rid, b[0], b[2], b[1], b[3]))
        counts[names[kind]] += 1
        bounds = [min(bounds[0], b[0]), min(bounds[1], b[1]), max(bounds[2], b[2]), max(bounds[3], b[3])]
    meta = {"region": region, "source": source_url or osm_file.name,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "bbox": json.dumps(bounds), "counts": json.dumps(counts), "format": "1"}
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.commit()
    db.close()
    tmp.replace(out_file)
    return {"file": str(out_file), "counts": counts, "bbox": bounds, "seconds": round(time.time() - started)}


@dataclass
class RoadIndex:
    path: Path
    region: str
    bbox: tuple[float, float, float, float]  # west, south, east, north

    @classmethod
    def open(cls, path: Path) -> RoadIndex:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            meta = dict(db.execute("SELECT key, value FROM meta"))
        return cls(path, meta.get("region", path.stem), tuple(json.loads(meta["bbox"])))

    def covers(self, south: float, west: float, north: float, east: float) -> bool:
        w, s, e, n = self.bbox
        return w <= west and s <= south and e >= east and n >= north

    def query(self, south: float, west: float, north: float, east: float) -> list[tuple[int, Any]]:
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT d.kind, d.wkb FROM roads_rtree r JOIN roads d ON d.id = r.id "
                "WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ?",
                (east, west, north, south)).fetchall()
        return [(kind, shapely.from_wkb(wkb)) for kind, wkb in rows]


def available_indexes(home: Path) -> list[RoadIndex]:
    d = index_dir(home)
    if not d.is_dir():
        return []
    found = []
    for path in sorted(d.glob("*.sqlite3")):
        try:
            found.append(RoadIndex.open(path))
        except (sqlite3.Error, KeyError, ValueError) as exc:
            log.warning("Ignoring broken road index %s: %s", path.name, exc)
    return found


def segment_roads(coords: list[tuple[float, ...]], roads: list[tuple[int, Any]]) -> list[list[int]]:
    """Road kind under every route segment as runs ``[start, end, ROAD_*]``.

    ``coords`` are (lat, lon, ...) route points, ``roads`` (kind, WGS84 LineString) pairs.
    A cycle lane wins over "fast" where both match (dual carriageways mapped as two ways).
    """
    import numpy as np

    n = len(coords) - 1
    if n < 1:
        return []
    lat0 = coords[0][0]
    kx, ky = 111_320.0 * math.cos(math.radians(lat0)), 110_540.0
    lon0 = coords[0][1]
    pts = np.array([((c[1] - lon0) * kx, (c[0] - lat0) * ky) for c in coords])
    mid = (pts[:-1] + pts[1:]) / 2
    codes = np.full(n, ROAD_NONE, dtype=int)

    def to_m(xy: Any) -> Any:
        return np.column_stack(((xy[:, 0] - lon0) * kx, (xy[:, 1] - lat0) * ky))

    for kind in (ROAD_MAIN, ROAD_FAST, ROAD_LANE):   # later kinds overwrite earlier ones
        lines = [shapely.transform(g, to_m) for k, g in roads if k == kind]
        if not lines:
            continue
        area = shapely.unary_union([g.buffer(MATCH_M) for g in lines])
        codes[shapely.contains_xy(area, mid[:, 0], mid[:, 1])] = kind
    runs: list[list[int]] = []
    start = 0
    for i in range(1, n + 1):
        if i == n or codes[i] != codes[start]:
            runs.append([start, i, int(codes[start])])
            start = i
    return runs


def roads_for(home: Path | None, coords: list[tuple[float, ...]]) -> list[list[int]] | None:
    """Road runs for a route from an offline road index, or None when none covers it."""
    if home is None or len(coords) < 2:
        return None
    lats, lons = [c[0] for c in coords], [c[1] for c in coords]
    south, west, north, east = min(lats) - 0.001, min(lons) - 0.001, max(lats) + 0.001, max(lons) + 0.001
    for index in available_indexes(home):
        if index.covers(south, west, north, east):
            return segment_roads(coords, index.query(south, west, north, east))
    return None
