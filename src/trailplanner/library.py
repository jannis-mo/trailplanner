"""Route library: every planned route in one local SQLite file.

Lives at ``TRAILPLANNER_HOME/data/library.sqlite3`` (gitignored). Each row
keeps the full route (geometry, extras, metrics, prefs) as JSON plus the
columns we search on: status (favorite | one-off | unmarked), name, tags,
region, start point, bbox and Garmin sync state.

"No repeats": :func:`repeat_share` measures how much of a route lies within
~25 m of routes already in the library around the same area. By default only
*known* routes count (favorite, one-off, or sent to Garmin): unmarked rows are
mostly candidates that were planned but never run.
"""

from __future__ import annotations

import functools
import json
import math
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shapely import LineString, unary_union

from .models import Route

STATUSES = ("favorite", "one-off", "")  # "" = unmarked
REPEAT_TOLERANCE_M = 25.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS routes (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    name TEXT,
    status TEXT NOT NULL DEFAULT '' CHECK (status IN ('favorite', 'one-off', '')),
    tags TEXT NOT NULL DEFAULT '[]',
    region TEXT,
    start_lat REAL NOT NULL,
    start_lon REAL NOT NULL,
    start_label TEXT,
    distance_m REAL NOT NULL,
    ascent_m REAL NOT NULL,
    score REAL,
    min_lat REAL, min_lon REAL, max_lat REAL, max_lon REAL,
    garmin_course_id INTEGER,
    garmin_url TEXT,
    garmin_uploaded_at TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS routes_start ON routes(start_lat, start_lon);
CREATE INDEX IF NOT EXISTS routes_created ON routes(created_at);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass
class Entry:
    """A library row: the route plus library-only fields."""

    route: Route
    status: str = ""
    tags: list[str] | None = None
    region: str | None = None
    garmin_course_id: int | None = None
    garmin_url: str | None = None
    garmin_uploaded_at: str | None = None

    @property
    def known(self) -> bool:
        """Counts for 'no repeats': marked by the user or sent to the watch."""
        return bool(self.status) or self.garmin_course_id is not None

    def summary(self) -> dict[str, Any]:
        from .export import course_name

        r = self.route
        return {
            "id": r.id,
            "name": course_name(r),
            "created_at": r.created_at,
            "status": self.status or None,
            "tags": self.tags or [],
            "region": self.region,
            "start": {"lat": r.start[0], "lon": r.start[1], "label": r.start_label},
            "score": r.score,
            "kind": r.kind,
            "sport": r.sport,
            "shape": r.shape,
            "loop": r.loop if r.waypoints else True,
            "return_mode": (r.return_mode if r.loop else "none") if r.waypoints else "loop",
            "waypoints": r.waypoints,
            "metrics": {k: v for k, v in (r.metrics or {}).items() if v is not None},
            "garmin": {"course_id": self.garmin_course_id, "url": self.garmin_url,
                       "uploaded_at": self.garmin_uploaded_at} if self.garmin_course_id else None,
        }


def _locked(method):
    """Serialise access: one connection is shared by the web server's worker threads."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class Library:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # ------------------------------------------------------------------ write
    @_locked
    def add(self, route: Route, *, region: str | None = None, tags: Iterable[str] = ()) -> Entry:
        route.created_at = route.created_at or now_iso()
        lats = [c[0] for c in route.coords] or [route.start[0]]
        lons = [c[1] for c in route.coords] or [route.start[1]]
        self._db.execute(
            """INSERT INTO routes (id, created_at, name, status, tags, region, start_lat, start_lon, start_label,
                   distance_m, ascent_m, score, min_lat, min_lon, max_lat, max_lon, data)
               VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET name=excluded.name, score=excluded.score, data=excluded.data,
                 start_lat=excluded.start_lat, start_lon=excluded.start_lon, start_label=excluded.start_label,
                 distance_m=excluded.distance_m, ascent_m=excluded.ascent_m, min_lat=excluded.min_lat,
                 min_lon=excluded.min_lon, max_lat=excluded.max_lat, max_lon=excluded.max_lon""",
            (route.id, route.created_at, route.title, json.dumps(sorted(set(tags))), region,
             route.start[0], route.start[1], route.start_label, route.distance_m, route.ascent_m, route.score,
             min(lats), min(lons), max(lats), max(lons), json.dumps(route.to_json())),
        )
        self._db.commit()
        return self.get(route.id)

    @_locked
    def save(self, route: Route) -> None:
        """Persist changes to the route itself (files, metrics, title)."""
        self._db.execute("UPDATE routes SET name=?, score=?, data=? WHERE id=?",
                         (route.title, route.score, json.dumps(route.to_json()), route.id))
        self._db.commit()

    @_locked
    def update(self, route_id: str, *, status: str | None = None, name: str | None = None,
               tags: Iterable[str] | None = None, region: str | None = None) -> Entry:
        entry = self.get(route_id)
        if status is not None:
            status = {"unmarked": "", "none": "", "oneoff": "one-off", "one_off": "one-off",
                      "favourite": "favorite"}.get(status.strip().lower(), status.strip().lower())
            if status not in STATUSES:
                raise ValueError("status must be 'favorite', 'one-off' or 'unmarked'")
            self._db.execute("UPDATE routes SET status=? WHERE id=?", (status, route_id))
        if name is not None:
            entry.route.title = name.strip() or None
            self.save(entry.route)
        if tags is not None:
            self._db.execute("UPDATE routes SET tags=? WHERE id=?",
                             (json.dumps(sorted({t.strip() for t in tags if t.strip()})), route_id))
        if region is not None:
            self._db.execute("UPDATE routes SET region=? WHERE id=?", (region.strip() or None, route_id))
        self._db.commit()
        return self.get(route_id)

    @_locked
    def set_garmin(self, route_id: str, course_id: int, url: str | None) -> Entry:
        self._db.execute("UPDATE routes SET garmin_course_id=?, garmin_url=?, garmin_uploaded_at=? WHERE id=?",
                         (course_id, url, now_iso(), route_id))
        self._db.commit()
        return self.get(route_id)

    @_locked
    def delete(self, route_id: str) -> bool:
        cur = self._db.execute("DELETE FROM routes WHERE id=?", (route_id.strip(),))
        self._db.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ read
    @staticmethod
    def _entry(row: sqlite3.Row) -> Entry:
        route = Route.from_json(json.loads(row["data"]))
        route.title = row["name"]
        route.created_at = row["created_at"]
        return Entry(route=route, status=row["status"], tags=json.loads(row["tags"]), region=row["region"],
                     garmin_course_id=row["garmin_course_id"], garmin_url=row["garmin_url"],
                     garmin_uploaded_at=row["garmin_uploaded_at"])

    @_locked
    def get(self, route_id: str) -> Entry:
        row = self._db.execute("SELECT * FROM routes WHERE id=?", (route_id.strip(),)).fetchone()
        if row is None:
            raise KeyError(f"Unknown route id {route_id!r}. Use list_routes to see available ids.")
        return self._entry(row)

    @_locked
    def search(self, *, text: str | None = None, status: str | None = None, tag: str | None = None,
               region: str | None = None, near: tuple[float, float] | None = None, radius_km: float = 10.0,
               limit: int = 20, garmin: bool | None = None) -> list[Entry]:
        sql, args = ["SELECT * FROM routes WHERE 1=1"], []
        if garmin is not None:
            sql.append("AND garmin_course_id IS NOT NULL" if garmin else "AND garmin_course_id IS NULL")
        if text:
            sql.append("AND (name LIKE ? OR start_label LIKE ? OR tags LIKE ? OR region LIKE ? OR id = ?)")
            like = f"%{text.strip()}%"
            args += [like, like, like, like, text.strip()]
        if status is not None:
            s = {"unmarked": "", "favourite": "favorite"}.get(status, status)
            sql.append("AND status = ?")
            args.append(s)
        if tag:
            sql.append("AND tags LIKE ?")
            args.append(f'%"{tag.strip()}"%')
        if region:
            sql.append("AND region LIKE ?")
            args.append(f"%{region.strip()}%")
        if near:
            dlat = radius_km / 111.0
            dlon = radius_km / (111.0 * max(math.cos(math.radians(near[0])), 0.1))
            sql.append("AND start_lat BETWEEN ? AND ? AND start_lon BETWEEN ? AND ?")
            args += [near[0] - dlat, near[0] + dlat, near[1] - dlon, near[1] + dlon]
        sql.append("ORDER BY created_at DESC, rowid DESC LIMIT ?")
        args.append(max(1, min(limit, 500)))
        return [self._entry(r) for r in self._db.execute(" ".join(sql), args)]

    @_locked
    def overlapping(self, south: float, west: float, north: float, east: float, *,
                    exclude: Iterable[str] = (), known_only: bool = True) -> list[Entry]:
        """Routes whose bbox intersects the given bbox."""
        rows = self._db.execute(
            "SELECT * FROM routes WHERE max_lat >= ? AND min_lat <= ? AND max_lon >= ? AND min_lon <= ?"
            + (" AND (status != '' OR garmin_course_id IS NOT NULL)" if known_only else ""),
            (south, north, west, east),
        )
        skip = set(exclude)
        return [e for e in map(self._entry, rows) if e.route.id not in skip]

    @_locked
    def count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM routes").fetchone()[0]

    # ------------------------------------------------------------------ migration
    @_locked
    def migrate_json_store(self, routes_dir: Path) -> int:
        """Import routes from the old output/routes/*.json store, once."""
        done = self._db.execute("SELECT value FROM meta WHERE key='migrated_json_store'").fetchone()
        if done or not routes_dir.is_dir():
            return 0
        imported = 0
        for path in sorted(routes_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
            try:
                route = Route.load(path)
            except Exception:
                continue
            route.created_at = route.created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                 time.gmtime(path.stat().st_mtime))
            self.add(route)
            imported += 1
        self._db.execute("INSERT OR REPLACE INTO meta VALUES ('migrated_json_store', ?)", (now_iso(),))
        self._db.commit()
        return imported


# --------------------------------------------------------------------------- similarity
def _project(lat0: float, lon0: float):
    kx = 111_320.0 * math.cos(math.radians(lat0))
    return lambda lat, lon: ((lon - lon0) * kx, (lat - lat0) * 110_540.0)


def repeat_share(route: Route, others: Iterable[Route], tolerance_m: float = REPEAT_TOLERANCE_M) -> float:
    """Share (0..1) of ``route``'s length within ``tolerance_m`` of any of ``others``."""
    others = [o for o in others if len(o.coords) >= 2]
    if len(route.coords) < 2 or not others:
        return 0.0
    proj = _project(route.start[0], route.start[1])
    line = LineString([proj(c[0], c[1]) for c in route.coords])
    if line.length <= 0:
        return 0.0
    known = unary_union([LineString([proj(c[0], c[1]) for c in o.coords]).buffer(tolerance_m) for o in others])
    return line.intersection(known).length / line.length


def annotate_repeats(library: Library, routes: list[Route], *, known_only: bool = True) -> None:
    """Set ``route.repeat_pct`` for each candidate against nearby library routes."""
    if not routes:
        return
    margin = 0.002  # ~200 m
    lats = [c[0] for r in routes for c in r.coords]
    lons = [c[1] for r in routes for c in r.coords]
    nearby = library.overlapping(min(lats) - margin, min(lons) - margin, max(lats) + margin, max(lons) + margin,
                                 exclude=[r.id for r in routes], known_only=known_only)
    others = [e.route for e in nearby]
    for r in routes:
        r.repeat_pct = round(100 * repeat_share(r, others)) if others else 0
