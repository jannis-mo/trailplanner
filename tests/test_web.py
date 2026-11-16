"""Web API through FastAPI's TestClient, on the faked service."""

import gpxpy
import pytest
from fastapi.testclient import TestClient

from trailplanner.web import _is_loopback, create_app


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
