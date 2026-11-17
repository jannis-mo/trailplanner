"""Custom routes through user-placed waypoints (POST /api/route)."""

import json

import pytest
from fastapi.testclient import TestClient

from trailplanner.export import auto_name
from trailplanner.web import create_app

STOPS = [{"lat": 47.35, "lon": 8.49, "label": "Uetliberg, Zürich, ZH, Switzerland"},
         {"lat": 47.355, "lon": 8.495}]


@pytest.fixture
def api(svc):
    return TestClient(create_app(svc))


def directions_bodies(svc):
    return [json.loads(r.content) for r in svc.calls if r.url.path.startswith("/openrouteservice/v2/directions")]


def test_loop_through_waypoints(api, svc):
    r = api.post("/api/route", json={"waypoints": STOPS, "loop": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ors_directions_requests"] == 1
    route = out["route"]
    assert route["kind"] == "custom" and route["loop"] is True
    assert [w["lat"] for w in route["waypoints"]] == [47.35, 47.355]
    assert route["waypoints"][1]["label"] is None
    assert route["metrics"]["distance_km"] == pytest.approx(5.0, abs=0.1)
    assert route["metrics"]["distance_error_pct"] == 0  # nothing to aim for
    assert route["score"] is not None and route["start"]["label"].startswith("Uetliberg")

    (body,) = directions_bodies(svc)
    # loop: back to the start; foot-hiking, recommended, nothing avoided, tight snapping
    assert body["coordinates"] == [[8.49, 47.35], [8.495, 47.355], [8.49, 47.35]]
    assert body["preference"] == "recommended" and body["options"] == {"avoid_features": ["ferries"]}
    assert body["radiuses"] == [150, 150, 150]
    assert svc.calls[-1].url.path == "/openrouteservice/v2/directions/foot-hiking/geojson"

    # saved to the library like a loop, and the geometry endpoint knows the stops
    assert api.get(f"/api/routes/{route['id']}").json()["kind"] == "custom"
    gj = api.get(f"/api/routes/{route['id']}/geojson").json()
    assert gj["properties"]["waypoint_indices"] == [0, 40]
    assert gj["properties"]["km_markers"]


def test_point_to_point_and_name(api, svc):
    stops = STOPS[:1] + [{"lat": 47.36, "lon": 8.52, "label": "Bahnhof Uster, Uster, ZH, Switzerland"}]
    route = api.post("/api/route", json={"waypoints": stops, "loop": False}).json()["route"]
    assert route["loop"] is False
    assert directions_bodies(svc)[-1]["coordinates"] == [[8.49, 47.35], [8.52, 47.36]]
    assert route["name"].startswith("Zürich-Uster 5.0k")
    entry = svc.entry(route["id"])
    assert auto_name(entry.route) == route["name"]


def test_snapping_falls_back_when_no_path_is_near(api, svc):
    svc.fake_ors.snap_fails = True
    r = api.post("/api/route", json={"waypoints": STOPS})
    assert r.status_code == 200, r.text
    first, second = directions_bodies(svc)
    assert first["radiuses"] == [150] * 3 and second["radiuses"] == [-1] * 3
    assert r.json()["ors_directions_requests"] == 2


def test_edit_replaces_in_place_unless_on_garmin(api, svc):
    rid = api.post("/api/route", json={"waypoints": STOPS}).json()["route"]["id"]
    api.patch(f"/api/routes/{rid}", json={"status": "favorite", "name": "Hausrunde"})
    moved = [STOPS[0], {"lat": 47.358, "lon": 8.5}]
    edited = api.post("/api/route", json={"waypoints": moved, "replace_id": rid}).json()
    assert edited["route"]["id"] == rid and not any("Garmin" in n for n in edited["notes"])
    assert edited["route"]["status"] == "favorite" and edited["route"]["name"] == "Hausrunde"
    assert edited["route"]["waypoints"][1]["lat"] == 47.358
    assert len(api.get("/api/routes", params={"limit": 50}).json()) == 1

    svc.library.set_garmin(rid, 5, "https://connect.garmin.com/modern/course/5")
    fork = api.post("/api/route", json={"waypoints": STOPS, "replace_id": rid}).json()
    assert fork["route"]["id"] != rid and any("Garmin" in n for n in fork["notes"])
    assert svc.entry(rid).route.waypoints[1]["lat"] == 47.358  # the synced one is untouched

    assert api.post("/api/route", json={"waypoints": STOPS, "replace_id": "nope"}).status_code == 404


def test_validation(api, svc):
    assert api.post("/api/route", json={"waypoints": STOPS[:1]}).status_code == 422
    assert api.post("/api/route", json={"waypoints": [{"lat": 99, "lon": 8}, STOPS[1]]}).status_code == 422
    assert api.post("/api/route", json={"waypoints": [STOPS[0]] * 26}).status_code == 422
    # 24 stops + the return to the start = 25 points: still fine
    assert api.post("/api/route", json={"waypoints": [STOPS[0]] * 24}).status_code == 200
    r = api.post("/api/route", json={"waypoints": [STOPS[0]] * 25})
    assert r.status_code == 400 and "at most 24" in r.json()["detail"]
    with pytest.raises(Exception, match="at least two"):
        svc.route(STOPS[:1])


def test_loops_are_marked_as_loops(api, svc):
    r = api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 5, "candidates": 1}).json()
    assert r["routes"][0]["kind"] == "loop" and r["routes"][0]["waypoints"] == []


def test_same_way_back_is_mirrored_without_extra_requests(api, svc):
    out = api.post("/api/route", json={"waypoints": STOPS, "return_mode": "mirror"}).json()
    route = out["route"]
    assert out["ors_directions_requests"] == 1
    assert route["shape"] == "out-and-back" and route["return_mode"] == "mirror" and route["loop"] is True
    assert directions_bodies(svc)[-1]["coordinates"] == [[8.49, 47.35], [8.495, 47.355]]  # outbound only
    assert route["metrics"]["distance_km"] == pytest.approx(10.0, abs=0.2)  # fixture 5 km, twice
    gj = api.get(f"/api/routes/{route['id']}/geojson").json()
    coords = [c for f in gj["features"] for c in f["geometry"]["coordinates"]]
    assert coords[0][:2] == coords[-1][:2]
    assert gj["properties"]["elevation_profile"][-1][1] == gj["properties"]["elevation_profile"][0][1]


def test_lollipop_from_a_turn_stop(api, svc):
    stops = [STOPS[0], {"lat": 47.355, "lon": 8.495, "turn": True}, {"lat": 47.36, "lon": 8.5},
             {"lat": 47.358, "lon": 8.505}]
    route = api.post("/api/route", json={"waypoints": stops, "return_mode": "mirror"}).json()["route"]
    assert route["shape"] == "lollipop"
    # the small loop closes at the turn stop, then the stem (start -> turn) is walked back
    assert directions_bodies(svc)[-1]["coordinates"][-1] == [8.495, 47.355]
    assert [w.get("turn", False) for w in route["waypoints"]] == [False, True, False, False]
    gj = api.get(f"/api/routes/{route['id']}/geojson").json()
    coords = [c for f in gj["features"] for c in f["geometry"]["coordinates"]]
    assert coords[0][:2] == coords[-1][:2]


def test_one_way_and_turn_ignored_outside_mirror(api, svc):
    stops = [STOPS[0], {"lat": 47.355, "lon": 8.495, "turn": True}]
    route = api.post("/api/route", json={"waypoints": stops, "return_mode": "none"}).json()["route"]
    assert route["shape"] == "a-to-b" and route["loop"] is False and route["return_mode"] == "none"
    assert "turn" not in route["waypoints"][1]
    assert api.post("/api/route", json={"waypoints": stops, "return_mode": "zigzag"}).status_code == 422


def test_multi_day_stages_end_at_huts(api, svc, monkeypatch):
    route = api.post("/api/route", json={"waypoints": STOPS, "loop": True}).json()["route"]
    coords = svc.entry(route["id"]).route.coords
    mid = coords[len(coords) // 2]
    monkeypatch.setattr(svc.mapdata, "places_to_sleep",
                        lambda *box: [{"name": "Test Hut", "kind": "hut", "lat": mid[0], "lon": mid[1]}])
    r = api.get(f"/api/routes/{route['id']}/stages", params={"days": 2})
    assert r.status_code == 200, r.text
    first, second = r.json()["stages"]
    assert first["end"]["name"] == "Test Hut" and second["last"]
    assert api.get(f"/api/routes/{route['id']}/stages", params={"days": 1}).status_code == 422
    assert api.get("/api/routes/nope00/stages", params={"days": 2}).status_code == 404
