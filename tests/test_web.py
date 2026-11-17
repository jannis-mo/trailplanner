"""Web API through FastAPI's TestClient, on the faked service."""

import gpxpy
import pytest
from fastapi.testclient import TestClient

from trailplanner.security import is_loopback as _is_loopback
from trailplanner.web import create_app


@pytest.fixture
def api(svc):
    return TestClient(create_app(svc))


@pytest.fixture
def planned(api):
    r = api.post("/api/plan", json={"start": "Uetliberg", "distance_km": 5, "candidates": 2, "region": "Zürich"})
    assert r.status_code == 200, r.text
    return r.json()


def test_index_and_health(api):
    assert "trailplanner" in api.get("/").text
    h = api.get("/api/health").json()
    assert h["ok"] and h["ors_key"] and h["chat"] is False and h["library_routes"] == 0


def test_geocode(api):
    assert api.get("/api/geocode", params={"q": "Uetliberg"}).json()["label"].startswith("Uetliberg")
    assert api.get("/api/geocode", params={"q": "47.1,8.2"}).json() == {"lat": 47.1, "lon": 8.2, "label": None}


def test_plan(planned):
    assert planned["start"]["label"].startswith("Uetliberg")
    assert len(planned["routes"]) == 2
    best = planned["routes"][0]
    assert best["region"] == "Zürich" and best["metrics"]["distance_km"] == pytest.approx(5.0, abs=0.1)
    assert "coords" not in best  # summaries stay small
    assert planned["ors_directions_requests"] == 2


def test_plan_validation(api):
    assert api.post("/api/plan", json={"start": "x", "distance_km": 500}).status_code == 422
    assert api.post("/api/plan", json={"start": "47.35,8.49", "distance_km": 5, "flatness": 3}).status_code == 422


def test_geojson_segments_and_profile(api, planned):
    rid = planned["routes"][0]["id"]
    gj = api.get(f"/api/routes/{rid}/geojson").json()
    assert gj["type"] == "FeatureCollection"
    surfaces = [f["properties"]["surface"] for f in gj["features"]]
    # fixture: asphalt side, gravel side, ground side, unknown-surface side
    assert surfaces == ["Asphalt", "Gravel", "Ground", "Unknown"]
    assert [f["properties"]["waytype"] for f in gj["features"]] == ["Street", "Track", "Track", "Path"]
    assert all(len(f["geometry"]["coordinates"][0]) == 3 for f in gj["features"])  # lon, lat, ele
    # segments join up: last point of one = first point of the next
    assert gj["features"][0]["geometry"]["coordinates"][-1] == gj["features"][1]["geometry"]["coordinates"][0]
    profile = gj["properties"]["elevation_profile"]
    assert profile[0] == [0.0, 600.0] and max(e for _, e in profile) == 720.0
    assert profile[-1][0] == pytest.approx(5.0, abs=0.05)


def test_library_crud(api, planned):
    rid = planned["routes"][0]["id"]
    assert api.get(f"/api/routes/{rid}").json()["id"] == rid
    r = api.patch(f"/api/routes/{rid}", json={"status": "favorite", "name": "Waldrunde", "tags": ["test"]})
    assert r.status_code == 200 and r.json()["status"] == "favorite" and r.json()["name"] == "Waldrunde"
    assert [x["id"] for x in api.get("/api/routes", params={"status": "favorite"}).json()] == [rid]
    assert api.patch(f"/api/routes/{rid}", json={"status": "best"}).status_code == 422
    assert api.get("/api/routes", params={"near": "47.35,8.49", "radius_km": 2}).json()
    assert api.delete(f"/api/routes/{rid}").json() == {"deleted": rid}
    assert api.get(f"/api/routes/{rid}").status_code == 404
    assert api.delete(f"/api/routes/{rid}").status_code == 404


def test_export_downloads(api, planned):
    rid = planned["routes"][0]["id"]
    r = api.get(f"/api/routes/{rid}/export/gpx")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert len(gpxpy.parse(r.text).tracks[0].segments[0].points) == 41
    fit = api.get(f"/api/routes/{rid}/export/fit")
    assert fit.status_code == 200 and fit.content[8:12] == b".FIT"
    assert api.get(f"/api/routes/{rid}/export/kml").status_code == 422


def test_garmin_falls_back_without_credentials(api, planned):
    rid = planned["routes"][0]["id"]
    r = api.post(f"/api/routes/{rid}/garmin").json()
    assert r["ok"] is False and "GARMIN/NewFiles" in r["manual_steps"]
    assert any(f.endswith(".fit") for f in r["files"])


def test_garmin_already_synced_is_not_reuploaded(api, svc, planned):
    rid = planned["routes"][0]["id"]
    svc.library.set_garmin(rid, 99, "https://connect.garmin.com/modern/course/99")
    r = api.post(f"/api/routes/{rid}/garmin").json()
    assert r["already_synced"] and r["course_id"] == 99


def test_chat_disabled_by_default(api):
    assert api.post("/api/chat", json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 404


def test_loopback_detection():
    assert _is_loopback("127.0.0.1") and _is_loopback("::1") and _is_loopback("localhost")
    assert not _is_loopback("0.0.0.0") and not _is_loopback("192.168.1.5")


def test_places_returns_several_matches(api, svc):
    r = api.get("/api/places", params={"q": "Uster Bahnhof", "near": "47.35,8.71"})
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert [p["name"] for p in results] == ["Uster", "Bahnhof Uster"]
    assert results[1]["lat"] == pytest.approx(47.3486) and results[1]["layer"] == "venue"
    sent = svc.calls[-1].url.params
    assert sent["focus.point.lat"] == "47.35" and sent["focus.point.lon"] == "8.71"
    assert len(api.get("/api/places", params={"q": "Uster", "limit": 1}).json()["results"]) == 1
    coords = api.get("/api/places", params={"q": "47.1,8.2"}).json()["results"]
    assert coords[0]["lat"] == 47.1 and coords[0]["layer"] == "coordinates"
    assert api.get("/api/places", params={"q": "x"}).status_code == 422


def test_plan_with_picked_place_keeps_its_label(api):
    r = api.post("/api/plan", json={"start": "47.3486,8.7128", "distance_km": 5, "candidates": 1,
                                    "start_label": "Bahnhof Uster, Uster, ZH, Switzerland"})
    assert r.status_code == 200, r.text
    route = r.json()["routes"][0]
    assert route["start"]["label"].startswith("Bahnhof Uster")
    assert route["name"].startswith("Uster")  # course names use the place, not the venue


def test_geojson_surface_classes_markers_and_track(api, planned):
    rid = planned["routes"][0]["id"]
    gj = api.get(f"/api/routes/{rid}/geojson").json()
    assert [f["properties"]["surface_class"] for f in gj["features"]] == ["paved", "gravel", "trail", "unknown"]
    props = gj["properties"]
    # the legend is by "run class": the surface, split by surroundings (no OSM data in this test)
    legend = {x["class"]: x for x in props["surface_legend"]}
    assert list(legend) == ["roadside", "paved", "paved_green", "gravel", "trail", "unknown"]
    assert sum(x["pct"] for x in legend.values()) in (99, 100, 101)
    assert {f["properties"]["run_class"] for f in gj["features"]} <= set(legend)
    # 5 km loop: markers at 1..4 km (none on the finish), each a [km, lon, lat] on the route's bbox
    assert [m[0] for m in props["km_markers"]] == [1, 2, 3, 4]
    w, s, e, n = props["bbox"]
    assert all(w <= m[1] <= e and s <= m[2] <= n for m in props["km_markers"])
    track = props["profile_track"]
    assert len(track) == len(props["elevation_profile"])
    assert track[0][:2] == props["elevation_profile"][0]
    assert {t[4] for t in track} <= set(legend) and len({t[4] for t in track}) >= 3


def test_library_filter_on_garmin(api, svc, planned):
    a, b = (r["id"] for r in planned["routes"])
    svc.library.set_garmin(a, 7, "https://connect.garmin.com/modern/course/7")
    assert [x["id"] for x in api.get("/api/routes", params={"garmin": True}).json()] == [a]
    assert [x["id"] for x in api.get("/api/routes", params={"garmin": False}).json()] == [b]


def test_reverse_labels_a_dropped_pin(api):
    r = api.get("/api/reverse", params={"lat": 47.35, "lon": 8.71}).json()
    assert r["label"].startswith("Seestrasse 1, Uster") and r["lat"] == 47.35
    assert api.get("/api/reverse", params={"lat": -10, "lon": 8.71}).json()["label"] is None
    assert api.get("/api/reverse", params={"lat": 95, "lon": 8.71}).status_code == 422


def test_ui_and_static_assets_are_served(api):
    page = api.get("/")
    assert page.status_code == 200 and 'id="map"' in page.text and "/static/app.js" in page.text
    for path, kind in (("/static/app.js", "javascript"), ("/static/profile.js", "javascript"),
                       ("/static/places.js", "javascript"), ("/static/custom.js", "javascript"),
                       ("/static/draw.js", "javascript"),
                       ("/static/app.css", "css"), ("/static/icon.svg", "svg")):
        r = api.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"], path
        assert r.headers["cache-control"] == "no-cache"
    assert api.get("/static/nope.js").status_code == 404
