"""Offline trail index: footpaths, tracks and hiking routes from a Geofabrik extract.

Built once per region (``python scripts/build_trail_index.py switzerland``), it lets
the planner *steer* towards trails instead of only ranking what ORS returns: it finds
trail-rich directions around the start and places vias on real paths.

Each region is one SQLite file ``data/trails/<region>.sqlite3``:

* ``points(cell, lat, lon, kind, flags)``: a point every ~40 m along each way with
  ``highway`` in path / footway / track / bridleway (no ``access``/``foot`` = no or
  private). ``lat``/``lon`` are integers (1e-6 degrees), ``cell`` is a 0.005 degree
  grid key for fast bbox queries, ``kind`` see ``KINDS``, ``flags`` bit 1 = paved
  surface, bit 2 = part of a hiking/foot route relation.
* ``meta``: region, source, build time, bbox, counts.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KINDS = {"path": 1, "footway": 2, "track": 3, "bridleway": 4}
PAVED = {"asphalt", "concrete", "paved", "paving_stones", "sett", "cobblestone", "concrete:plates",
         "concrete:lanes", "metal", "wood"}
FLAG_PAVED, FLAG_HIKING = 1, 2
STEP_M = 40.0
CELL_DEG = 0.005


def index_dir(home: Path) -> Path:
    return home / "data" / "trails"


def cell_key(lat: float, lon: float) -> int:
    return int(math.floor((lat + 90) / CELL_DEG)) * 100_000 + int(math.floor((lon + 180) / CELL_DEG))


def _metres(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat = math.radians((a[0] + b[0]) / 2)
    return math.hypot((b[0] - a[0]) * 111_320, (b[1] - a[1]) * 111_320 * math.cos(lat))


def sample_line(coords: list[tuple[float, float]], step_m: float = STEP_M) -> Iterator[tuple[float, float]]:
    """Points every ``step_m`` along a (lat, lon) polyline, first point included."""
    if not coords:
        return
    yield coords[0]
    carry = 0.0
    for a, b in zip(coords, coords[1:]):
        seg = _metres(a, b)
        if seg <= 0:
            continue
        d = step_m - carry
        while d <= seg:
            t = d / seg
            yield (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
            d += step_m
        carry = (carry + seg) % step_m


def trail_flags(tags: Any, hiking: bool) -> tuple[int, int] | None:
    """(kind, flags) for a way's tags, or None if it is not a usable trail."""
    kind = KINDS.get(tags.get("highway"))
    if kind is None:
        return None
    if tags.get("access") in ("no", "private") or tags.get("foot") in ("no", "private"):
        return None
    flags = (FLAG_PAVED if tags.get("surface") in PAVED else 0) | (FLAG_HIKING if hiking else 0)
    return kind, flags


def build_index(osm_file: Path, out_file: Path, *, region: str, source_url: str | None = None) -> dict[str, Any]:
    """Two passes over the extract: hiking-route members first, then the ways."""
    import osmium  # optional dependency (pip install -e ".[offline]")

    class Routes(osmium.SimpleHandler):
        def __init__(self) -> None:
            super().__init__()
            self.ways: set[int] = set()

        def relation(self, r: Any) -> None:
            if r.tags.get("type") == "route" and r.tags.get("route") in ("hiking", "foot", "running"):
                self.ways.update(m.ref for m in r.members if m.type == "w")

    routes = Routes()
    routes.apply_file(str(osm_file))
    log.info("%d ways are part of hiking/foot routes", len(routes.ways))

    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_file.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript("""
        CREATE TABLE points (cell INTEGER NOT NULL, lat INTEGER NOT NULL, lon INTEGER NOT NULL,
                             kind INTEGER NOT NULL, flags INTEGER NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    """)
    rows: list[tuple[int, int, int, int, int]] = []
    counts = {"ways": 0, "points": 0}
    bbox = [90.0, 180.0, -90.0, -180.0]

    def flush() -> None:
        db.executemany("INSERT INTO points VALUES (?, ?, ?, ?, ?)", rows)
        counts["points"] += len(rows)
        rows.clear()

    class Ways(osmium.SimpleHandler):
        def way(self, w: Any) -> None:
            kf = trail_flags(w.tags, w.id in routes.ways)
            if kf is None:
                return
            try:
                coords = [(n.lat, n.lon) for n in w.nodes]
            except osmium.InvalidLocationError:
                return
            counts["ways"] += 1
            for lat, lon in sample_line(coords):
                rows.append((cell_key(lat, lon), round(lat * 1e6), round(lon * 1e6), *kf))
                bbox[0], bbox[1] = min(bbox[0], lat), min(bbox[1], lon)
                bbox[2], bbox[3] = max(bbox[2], lat), max(bbox[3], lon)
            if len(rows) > 200_000:
                flush()

    Ways().apply_file(str(osm_file), locations=True, idx="flex_mem")
    flush()
    db.execute("CREATE INDEX points_cell ON points(cell)")
    meta = {"region": region, "source": source_url or str(osm_file), "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "bbox": json.dumps(bbox), **{k: str(v) for k, v in counts.items()}}
    db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    db.commit()
    db.close()
    tmp.replace(out_file)
    return {"region": region, "bbox": bbox, **counts}


@dataclass
class TrailPoint:
    lat: float
    lon: float
    kind: int
    flags: int

    @property
    def quality(self) -> float:
        """How good this is for a trail run: unpaved paths best, paved footways least."""
        q = {1: 1.0, 3: 0.8, 4: 0.8, 2: 0.55}.get(self.kind, 0.5)
        if self.flags & FLAG_PAVED:
            q *= 0.45
        if self.flags & FLAG_HIKING:
            q += 0.25
        return q


class TrailIndex:
    def __init__(self, path: Path, db: sqlite3.Connection, region: str, bbox: list[float]):
        self.path, self.db, self.region, self.bbox = path, db, region, bbox

    @classmethod
    def open(cls, path: Path) -> "TrailIndex":
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        meta = dict(db.execute("SELECT key, value FROM meta"))
        return cls(path, db, meta.get("region", path.stem), json.loads(meta.get("bbox", "[0,0,0,0]")))

    def covers(self, lat: float, lon: float) -> bool:
        s, w, n, e = self.bbox
        return s <= lat <= n and w <= lon <= e

    def points(self, south: float, west: float, north: float, east: float) -> list[TrailPoint]:
        cells = [cell_key(la, lo)
                 for la in _frange(south, north, CELL_DEG) for lo in _frange(west, east, CELL_DEG)]
        out: list[TrailPoint] = []
        for chunk in _chunks(sorted(set(cells)), 500):
            q = f"SELECT lat, lon, kind, flags FROM points WHERE cell IN ({','.join('?' * len(chunk))})"
            for lat, lon, kind, flags in self.db.execute(q, chunk):
                lat, lon = lat / 1e6, lon / 1e6
                if south <= lat <= north and west <= lon <= east:
                    out.append(TrailPoint(lat, lon, kind, flags))
        return out


def _frange(a: float, b: float, step: float) -> Iterator[float]:
    x = a
    while x <= b + step:
        yield x
        x += step


def _chunks(seq: list[int], n: int) -> Iterable[list[int]]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def find_index(home: Path, lat: float, lon: float) -> TrailIndex | None:
    folder = index_dir(home)
    if not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.sqlite3")):
        try:
            idx = TrailIndex.open(path)
        except sqlite3.Error as exc:
            log.warning("Skipping trail index %s: %s", path.name, exc)
            continue
        if idx.covers(lat, lon):
            return idx
        idx.db.close()
    return None
