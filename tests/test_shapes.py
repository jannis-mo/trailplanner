"""Route shapes (out-and-back, lollipop, trail-guided loop) and the trail index."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from trailplanner.models import Preferences, Route
from trailplanner.scoring import score_route
from trailplanner.service import MAX_REQUESTS_PER_PLAN
from trailplanner.shapes import (
    Local,
    PointGrid,
    concat_routes,
    corridors,
    mirrored,
    reverse_route,
)
from trailplanner.trail_index import (
    FLAG_HIKING,
    FLAG_PAVED,
    TrailIndex,
    TrailPoint,
    cell_key,
    sample_line,
    trail_flags,
)
from trailplanner.web import create_app

START = (47.35, 8.49)


def write_index(path, points, region="test"):
    """A tiny trail index: points = [(lat, lon, kind, flags)]."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE points (cell INTEGER, lat INTEGER, lon INTEGER, kind INTEGER, flags INTEGER);"
                     "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);")
    db.executemany("INSERT INTO points VALUES (?, ?, ?, ?, ?)",
                   [(cell_key(la, lo), round(la * 1e6), round(lo * 1e6), k, f) for la, lo, k, f in points])
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    db.executemany("INSERT INTO meta VALUES (?, ?)", [("region", region),
                   ("bbox", json.dumps([min(lats) - 0.05, min(lons) - 0.05, max(lats) + 0.05, max(lons) + 0.05]))])
    db.commit()
    db.close()


def east_trail(n=200, step_m=40):
    """An unpaved path heading due east from the start (a riverside trail, say)."""
    local = Local(*START)
    return [(*local.ll(i * step_m, 20.0), 1, FLAG_HIKING) for i in range(n)]


# ---------------------------------------------------------------- route surgery
def small_route():
    coords = [(47.0, 8.0, 400.0), (47.001, 8.0, 410.0), (47.002, 8.0, 430.0), (47.003, 8.0, 425.0)]
    return Route(coords=coords, distance_m=333.0, ascent_m=30.0, descent_m=5.0, target_m=333.0, start=(47.0, 8.0),
                 extras={"surface": [[0, 1, 3], [1, 3, 10]]}, waypoint_indices=[0, 3])


def test_reverse_route():
    r = reverse_route(small_route())
    assert [c[2] for c in r.coords] == [425.0, 430.0, 410.0, 400.0]
    assert r.ascent_m == 5.0 and r.descent_m == 30.0 and r.distance_m == 333.0
    # the gravel part (indices 1..3) is now at the start (0..2), asphalt (0..1) at the end (2..3)
    assert r.extras["surface"] == [[0, 2, 10], [2, 3, 3]]
    assert r.waypoint_indices == [0, 3] and r.start == (47.003, 8.0)


def test_mirrored_out_and_back_and_concat():
    oab = mirrored(small_route())
    assert oab.shape == "out-and-back" and len(oab.coords) == 7
    assert oab.coords[0] == oab.coords[-1] and oab.coords[3] == (47.003, 8.0, 425.0)
    assert oab.distance_m == 666.0 and oab.ascent_m == oab.descent_m == 35.0
    assert oab.extras["surface"] == [[0, 1, 3], [1, 3, 10], [3, 5, 10], [5, 6, 3]]
    assert oab.waypoint_indices == [0, 3, 6]
    # lollipop-style: only the first two segments come back
    part = mirrored(small_route(), stem_end=2, shape="lollipop")
    assert len(part.coords) == 6 and part.coords[-1] == part.coords[0] and part.shape == "lollipop"
    both = concat_routes([small_route(), small_route()], start=(47.0, 8.0), target_m=1000)
    assert len(both.coords) == 7 and both.extras["surface"][-1] == [4, 6, 10]


# ---------------------------------------------------------------- trail index + corridors
def test_sample_line_and_flags():
    pts = list(sample_line([(47.0, 8.0), (47.0, 8.0 + 200 / 75_900)], 40))
    assert len(pts) == 6  # 0, 40 .. 200 m
    assert trail_flags({"highway": "path", "surface": "asphalt"}, True) == (1, FLAG_PAVED | FLAG_HIKING)
    assert trail_flags({"highway": "track", "access": "private"}, False) is None
    assert trail_flags({"highway": "residential"}, False) is None
    assert TrailPoint(0, 0, 1, 0).quality > TrailPoint(0, 0, 2, FLAG_PAVED).quality


def test_index_query_and_corridors(tmp_path):
    path = tmp_path / "data" / "trails" / "t.sqlite3"
    write_index(path, east_trail())
    idx = TrailIndex.open(path)
    assert idx.covers(*START)
    pts = idx.points(START[0] - 0.01, START[1] - 0.01, START[0] + 0.01, START[1] + 0.2)
    assert len(pts) == 200
    best = corridors(PointGrid(pts, Local(*START)), 3000)
    assert best[0].bearing == 90.0 and best[0].score > 0.9
    assert best[-1].score == 0.0


# ---------------------------------------------------------------- planning
@pytest.fixture
def api(svc):
    return TestClient(create_app(svc))


def directions(svc):
    return [json.loads(r.content) for r in svc.calls if r.url.path.startswith("/openrouteservice/v2/directions")]


def test_plan_without_trail_index_explains(api):
    r = api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 10, "candidates": 1}).json()
    assert [x["shape"] for x in r["routes"]] == ["loop"]
    assert any("trail index" in n for n in r["notes"])


def test_plan_with_shapes(api, svc):
    write_index(svc.settings.home / "data" / "trails" / "t.sqlite3", east_trail())
    r = api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 10, "candidates": 2,
                                    "trail_preference": 0.9}).json()
    shapes = sorted(x["shape"] for x in r["routes"])
    assert "out-and-back" in shapes and "lollipop" in shapes and shapes.count("loop") >= 2
    assert r["ors_directions_requests"] <= MAX_REQUESTS_PER_PLAN
    bodies = directions(svc)
    # trail steering: a waypoint route (no round_trip) heading east along the trail
    steered = [b for b in bodies if "round_trip" not in b.get("options", {})]
    assert steered and all(c[0] >= START[1] - 1e-6 for b in steered for c in b["coordinates"])
    oab = next(x for x in r["routes"] if x["shape"] == "out-and-back")
    gj = api.get(f"/api/routes/{oab['id']}/geojson").json()
    first, last = gj["features"][0]["geometry"]["coordinates"][0], gj["features"][-1]["geometry"]["coordinates"][-1]
    assert first[:2] == last[:2]  # back where it started
    assert oab["metrics"]["distance_km"] == pytest.approx(10.0, abs=0.2)  # fixture route 5 km, twice


def test_plan_only_out_and_back_respects_budget(api, svc):
    write_index(svc.settings.home / "data" / "trails" / "t.sqlite3", east_trail())
    r = api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 30, "candidates": 3,
                                    "shapes": ["out-and-back"]}).json()
    assert [x["shape"] for x in r["routes"]] == ["out-and-back"]
    assert r["ors_directions_requests"] <= 2
    assert api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 5, "shapes": ["zigzag"]}).status_code == 422


def test_no_trails_nearby_falls_back_to_loops(api, svc):
    far = [(48.5, 9.5 + i * 0.001, 1, 0) for i in range(50)]
    write_index(svc.settings.home / "data" / "trails" / "t.sqlite3", far + [(47.0, 8.0, 1, 0)])
    r = api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 10, "candidates": 1}).json()
    assert [x["shape"] for x in r["routes"]] == ["loop"]
    assert any("Few mapped trails" in n for n in r["notes"])


def test_surface_score_is_one_sided(route):
    route.extras["surface"] = [[0, len(route.coords) - 1, 11]]   # all dirt
    route.extras["waytype"] = [[0, len(route.coords) - 1, 4]]    # all path
    trail_lover = score_route(route, Preferences(trail_preference=0.7)).metrics["score_breakdown"]["surface"]
    assert trail_lover == 100  # more trail than asked is not a penalty
    road_runner = score_route(route, Preferences(trail_preference=0.2)).metrics["score_breakdown"]["surface"]
    assert road_runner == 0


def test_drawn_stops_snap_onto_trails(api, svc):
    write_index(svc.settings.home / "data" / "trails" / "t.sqlite3", east_trail())
    local = Local(*START)
    near = local.ll(400, 60)    # 40 m north of the trail (which runs at y = 20 m)
    far = local.ll(400, 400)    # nothing within 60 m
    stops = [{"lat": START[0], "lon": START[1]}, {"lat": near[0], "lon": near[1]}, {"lat": far[0], "lon": far[1]}]
    out = api.post("/api/route", json={"waypoints": stops, "return_mode": "mirror", "snap_to_trails": True}).json()
    w = out["route"]["waypoints"]
    assert (w[0]["lat"], w[0]["lon"]) == START                         # the start stays where it was put
    assert local.xy(w[1]["lat"], w[1]["lon"])[1] == pytest.approx(20, abs=2)   # now on the trail
    assert (w[2]["lat"], w[2]["lon"]) == (round(far[0], 6), round(far[1], 6))  # too far: unchanged
    plain = api.post("/api/route", json={"waypoints": stops, "return_mode": "mirror"}).json()["route"]["waypoints"]
    assert plain[1]["lat"] == round(near[0], 6)
