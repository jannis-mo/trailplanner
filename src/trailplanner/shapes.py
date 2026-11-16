"""Route shapes beyond ORS round trips, steered by the offline trail index.

* **trail loop**: a loop whose vias sit on trails in the most trail-rich direction
  (used instead of one round-trip candidate when the trail preference is high)
* **out-and-back**: out along a trail corridor to a turnaround point, back the same way
* **lollipop**: out along a trail, a small loop at the far end, back along the stem

Directions are scored by "corridors": straight lines from the start, sampled every
~150 m, each sample scored by the best trail point (quality-weighted, see
``TrailPoint.quality``) within ``CORRIDOR_HALF_WIDTH_M``. The same-way-back parts are
mirrored locally (``reverse_route``), so they cost no ORS request and really are the
same path.

ORS requests: trail loop <= 2, out-and-back <= 2, lollipop <= 3.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from .models import Preferences, Route
from .trail_index import TrailIndex, TrailPoint

log = logging.getLogger(__name__)

ROUTING_FACTOR = 1.3          # walked distance / straight-line distance, typical for paths
CORRIDOR_HALF_WIDTH_M = 90.0
CORRIDOR_STEP_M = 150.0
SNAP_RADIUS_M = 250.0
MIN_CORRIDOR_SCORE = 0.35     # below this a direction is not trail-rich enough for a shape
LENGTH_TOLERANCE = 0.12
BEARINGS = 16
SHAPES = ("loop", "out-and-back", "lollipop")


# --------------------------------------------------------------------------- geometry
class Local:
    """Equirectangular metres around a reference point (fine for < 30 km)."""

    def __init__(self, lat0: float, lon0: float):
        self.lat0, self.lon0 = lat0, lon0
        self.kx = 111_320 * math.cos(math.radians(lat0))

    def xy(self, lat: float, lon: float) -> tuple[float, float]:
        return ((lon - self.lon0) * self.kx, (lat - self.lat0) * 111_320)

    def ll(self, x: float, y: float) -> tuple[float, float]:
        return (self.lat0 + y / 111_320, self.lon0 + x / self.kx)


class PointGrid:
    """Trail points hashed into 100 m buckets for nearest-good-point lookups."""

    def __init__(self, points: list[TrailPoint], local: Local, cell: float = 100.0):
        self.local, self.cell = local, cell
        self.buckets: dict[tuple[int, int], list[tuple[float, float, TrailPoint]]] = {}
        for p in points:
            x, y = local.xy(p.lat, p.lon)
            self.buckets.setdefault((int(x // cell), int(y // cell)), []).append((x, y, p))

    def near(self, x: float, y: float, radius: float) -> list[tuple[float, TrailPoint]]:
        r = int(radius // self.cell) + 1
        cx, cy = int(x // self.cell), int(y // self.cell)
        out = []
        for i in range(cx - r, cx + r + 1):
            for j in range(cy - r, cy + r + 1):
                for px, py, p in self.buckets.get((i, j), ()):
                    d = math.hypot(px - x, py - y)
                    if d <= radius:
                        out.append((d, p))
        return out

    def best(self, x: float, y: float, radius: float) -> TrailPoint | None:
        """Best trail point near (x, y): quality first, distance as a tie-breaker."""
        cands = self.near(x, y, radius)
        if not cands:
            return None
        return max(cands, key=lambda dp: dp[1].quality - 0.4 * dp[0] / radius)[1]

    def score_at(self, x: float, y: float) -> float:
        cands = self.near(x, y, CORRIDOR_HALF_WIDTH_M)
        return min(1.0, max((p.quality for _, p in cands), default=0.0))


@dataclass
class Corridor:
    bearing: float      # degrees, 0 = north, clockwise
    reach_m: float
    score: float        # 0..1, mean trail quality along the corridor


def corridors(grid: PointGrid, reach_m: float, n: int = BEARINGS) -> list[Corridor]:
    """Score ``n`` straight directions from the start (the grid's origin), best first."""
    out = []
    steps = max(3, int(reach_m // CORRIDOR_STEP_M))
    for k in range(n):
        b = 360.0 * k / n
        dx, dy = math.sin(math.radians(b)), math.cos(math.radians(b))
        scores = [grid.score_at(dx * reach_m * t / steps, dy * reach_m * t / steps) for t in range(1, steps + 1)]
        out.append(Corridor(b, reach_m, sum(scores) / len(scores)))
    return sorted(out, key=lambda c: c.score, reverse=True)


def point_on(grid: PointGrid, bearing: float, dist_m: float, radius: float = SNAP_RADIUS_M) -> tuple[float, float] | None:
    """A trail point near the spot ``dist_m`` along ``bearing`` from the start, as (lat, lon)."""
    x = math.sin(math.radians(bearing)) * dist_m
    y = math.cos(math.radians(bearing)) * dist_m
    p = grid.best(x, y, radius)
    return (p.lat, p.lon) if p else None


def snap_to_trail(index: TrailIndex, lat: float, lon: float, radius_m: float = 60.0) -> tuple[float, float] | None:
    """Move a point onto the best nearby trail (quality first, then distance), if any."""
    d = radius_m / 111_320
    dx = d / max(math.cos(math.radians(lat)), 0.2)
    local = Local(lat, lon)
    grid = PointGrid(index.points(lat - d, lon - dx, lat + d, lon + dx), local, cell=radius_m)
    p = grid.best(0.0, 0.0, radius_m)
    return (p.lat, p.lon) if p else None


# --------------------------------------------------------------------------- route surgery
def reverse_route(route: Route) -> Route:
    """The same path walked the other way (for 'same way back')."""
    n = len(route.coords)
    extras = {k: [[n - 1 - e, n - 1 - s, v] for s, e, v in reversed(vals)] for k, vals in route.extras.items()}
    return Route(coords=list(reversed(route.coords)), distance_m=route.distance_m, ascent_m=route.descent_m,
                 descent_m=route.ascent_m, target_m=route.target_m, start=(route.coords[-1][0], route.coords[-1][1]),
                 duration_s=route.duration_s, extras=extras,
                 waypoint_indices=[n - 1 - i for i in reversed(route.waypoint_indices)])


def concat_routes(parts: list[Route], *, start: tuple[float, float], target_m: float,
                  start_label: str | None = None, shape: str = "loop") -> Route:
    """Join routes end to start; the shared junction point is kept once."""
    coords: list = []
    extras: dict[str, list[list[int]]] = {}
    wp: list[int] = []
    for part in parts:
        offset = max(0, len(coords) - 1)
        coords.extend(part.coords if not coords else part.coords[1:])
        for key, vals in part.extras.items():
            extras.setdefault(key, []).extend([[s + offset, e + offset, v] for s, e, v in vals])
        wp.extend(i + offset for i in part.waypoint_indices if not wp or i + offset != wp[-1])
    return Route(coords=coords, distance_m=sum(p.distance_m for p in parts),
                 ascent_m=sum(p.ascent_m for p in parts), descent_m=sum(p.descent_m for p in parts),
                 target_m=target_m, start=start, start_label=start_label,
                 duration_s=sum(p.duration_s or 0 for p in parts) or None, extras=extras,
                 waypoint_indices=wp, shape=shape)


def mirrored(route: Route, *, stem_end: int | None = None, shape: str = "out-and-back") -> Route:
    """``route`` followed by the way back along its first part (up to coordinate index
    ``stem_end``; the whole route if None). Out-and-back or lollipop."""
    stem = route if stem_end is None else _slice(route, 0, stem_end)
    return concat_routes([route, reverse_route(stem)], start=route.start, target_m=route.target_m,
                         start_label=route.start_label, shape=shape)


def _slice(route: Route, i: int, j: int) -> Route:
    """Coordinates i..j of a route as a Route (distance and climbing recomputed)."""
    from .models import segment_lengths

    coords = route.coords[i:j + 1]
    lengths = segment_lengths(coords)
    up = down = 0.0
    for a, b in zip(coords, coords[1:]):
        if a[2] is not None and b[2] is not None:
            d = b[2] - a[2]
            up, down = up + max(d, 0), down + max(-d, 0)
    extras = {k: [[max(s, i) - i, min(e, j) - i, v] for s, e, v in vals if e > i and s < j]
              for k, vals in route.extras.items()}
    return Route(coords=coords, distance_m=sum(lengths), ascent_m=up, descent_m=down, target_m=route.target_m,
                 start=(coords[0][0], coords[0][1]), extras=extras,
                 waypoint_indices=[k - i for k in route.waypoint_indices if i <= k <= j])


# --------------------------------------------------------------------------- planning
@dataclass
class ShapePlan:
    routes: list[Route]
    notes: list[str]


def plan_shapes(client, index: TrailIndex | None, start: tuple[float, float], distance_km: float,
                prefs: Preferences, *, shapes: tuple[str, ...] = SHAPES, trail_loop: bool = False,
                budget: int = 7, start_label: str | None = None) -> ShapePlan:
    """Trail-steered candidates; ``client`` is an ORSClient (``through`` / ``round_trip``)."""
    from .routing import ORSError

    notes: list[str] = []
    wanted = [s for s in ("out-and-back", "lollipop") if s in shapes]
    if not (wanted or trail_loop):
        return ShapePlan([], notes)
    if index is None:
        notes.append("Out-and-back, lollipop and trail-guided loops need the offline trail index "
                     "(scripts/build_trail_index.py).")
        return ShapePlan([], notes)
    target = distance_km * 1000
    local = Local(*start)
    reach_out = target / 2 / ROUTING_FACTOR
    pad = (reach_out + 2 * SNAP_RADIUS_M) / 111_320
    padx = pad / max(math.cos(math.radians(start[0])), 0.2)
    points = index.points(start[0] - pad, start[1] - padx, start[0] + pad, start[1] + padx)
    if len(points) < 20:
        notes.append("Few mapped trails around the start, so only round loops were planned.")
        return ShapePlan([], notes)
    grid = PointGrid(points, local)
    used = client.requests_made
    left = lambda: budget - (client.requests_made - used)  # noqa: E731
    routes: list[Route] = []

    def attempt(fn, name: str) -> None:
        if left() <= 0:
            notes.append(f"Skipped the {name} to stay within the request budget.")
            return
        try:
            r = fn()
        except ORSError as exc:
            log.info("%s failed: %s", name, exc)
            return
        if r is not None:
            routes.append(r)

    if trail_loop:
        attempt(lambda: _trail_loop(client, grid, start, target, start_label, left), "trail loop")
    best_out = corridors(grid, reach_out)
    if "out-and-back" in wanted:
        if best_out[0].score >= MIN_CORRIDOR_SCORE:
            attempt(lambda: _out_and_back(client, grid, start, target, best_out[0], start_label, left), "out-and-back")
        else:
            notes.append("No trail-rich direction for an out-and-back here.")
    if "lollipop" in wanted:
        stem = corridors(grid, 0.3 * target / ROUTING_FACTOR)
        # prefer a different direction from the out-and-back when it is nearly as good
        pick = next((c for c in stem if abs((c.bearing - best_out[0].bearing + 180) % 360 - 180) >= 45
                     and c.score >= 0.85 * stem[0].score), stem[0])
        if pick.score >= MIN_CORRIDOR_SCORE:
            attempt(lambda: _lollipop(client, grid, start, target, pick, start_label, prefs, left), "lollipop")
        else:
            notes.append("No trail-rich direction for a lollipop here.")
    return ShapePlan(routes, notes)


def _vias_along(grid: PointGrid, bearing: float, reach: float, fractions: tuple[float, ...]) -> list[tuple[float, float]]:
    pts = [point_on(grid, bearing, reach * f) for f in fractions]
    return [p for p in pts if p is not None]


def _out_and_back(client, grid, start, target, corridor: Corridor, label, left) -> Route | None:
    reach = corridor.reach_m
    best: Route | None = None
    for _ in range(2):
        vias = _vias_along(grid, corridor.bearing, reach, (0.5, 1.0))
        if len(vias) < 1 or left() <= 0:
            break
        out = client.through([start, *vias], start_label=label)
        route = mirrored(out, shape="out-and-back")
        if best is None or abs(route.distance_m - target) < abs(best.distance_m - target):
            best = route
        if abs(route.distance_m - target) / target <= LENGTH_TOLERANCE:
            break
        reach *= target / max(route.distance_m, 1.0)
    if best is not None:
        best.target_m, best.start_label, best.start = target, label, start
    return best


def _lollipop(client, grid, start, target, corridor: Corridor, label, prefs, left) -> Route | None:
    vias = _vias_along(grid, corridor.bearing, corridor.reach_m, (0.5, 1.0))
    if not vias or left() <= 0:
        return None
    stem = client.through([start, *vias], start_label=label)
    loop_m = target - 2 * stem.distance_m
    if loop_m < 0.2 * target:  # stem came out long: shorten the loop target, keep it a real loop
        loop_m = 0.25 * target
    head = vias[-1]
    loop: Route | None = None
    requested = loop_m
    for attempt in range(2):
        if left() <= 0:
            break
        r = client.round_trip(head, requested, seed=17 + attempt, points=3, prefs=prefs, target_m=loop_m)
        if loop is None or abs(r.distance_m - loop_m) < abs(loop.distance_m - loop_m):
            loop = r
        if abs(r.distance_m - loop_m) / loop_m <= 0.15 or r.distance_m <= 0:
            break
        requested *= loop_m / r.distance_m
    if loop is None:
        return None
    route = concat_routes([stem, loop, reverse_route(stem)], start=start, target_m=target,
                          start_label=label, shape="lollipop")
    return route


def _trail_loop(client, grid, start, target, label, left) -> Route | None:
    """Triangle loop start -> A -> B -> start with A and B on trails in the best direction."""
    best: Route | None = None
    spread = 32.0  # degrees either side of the best bearing
    side = target / (2 + 2 * math.sin(math.radians(spread))) / ROUTING_FACTOR
    for _ in range(2):
        cs = corridors(grid, side)
        b = cs[0].bearing
        # A: on the trail in the best direction; B: the best trail near the other corner
        # (a wider search; without one, the raw corner, which ORS snaps to the nearest way)
        a_pt = point_on(grid, b, side)
        corner = math.radians(b + 2 * spread)
        bx, by = math.sin(corner) * side, math.cos(corner) * side
        bp = grid.best(bx, by, 0.4 * side)
        b_pt = (bp.lat, bp.lon) if bp else grid.local.ll(bx, by)
        if a_pt is None or left() <= 0:
            break
        r = client.through([start, a_pt, b_pt, start], start_label=label)
        r.shape = "loop"
        if best is None or abs(r.distance_m - target) < abs(best.distance_m - target):
            best = r
        if abs(r.distance_m - target) / target <= LENGTH_TOLERANCE:
            break
        side *= target / max(r.distance_m, 1.0)
    if best is not None:
        best.target_m, best.start_label, best.start = target, label, start
    return best
