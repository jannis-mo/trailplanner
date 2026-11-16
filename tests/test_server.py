"""Server tools against a mocked ORS (no network, no API key)."""

import json
import random

import httpx
import pytest

from trailplanner import nature, server
from trailplanner.config import Settings
from trailplanner.garmin import upload_course
from trailplanner.routing import ORSClient, plan_candidates
from trailplanner.models import Preferences
from trailplanner.scoring import _SCORERS
from trailplanner.store import RouteStore


def _mock_ors(ors_response, calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/geocode/search":
            return httpx.Response(200, json={"features": [{
                "geometry": {"coordinates": [8.49, 47.35]},
                "properties": {"label": "Uetliberg, Zürich, Switzerland"}}]})
        body = json.loads(request.content)
        if "green" in body["extra_info"]:
            # Simulate an ORS instance without green/noise support.
            return httpx.Response(400, json={"error": {"code": 2003, "message": "Parameter 'extra_info' has incorrect value"}})
        data = json.loads(json.dumps(ors_response))
        props = data["features"][0]["properties"]
        props["extras"] = {k: v for k, v in props["extras"].items() if k in body["extra_info"]}
        return httpx.Response(200, json=data)
    return httpx.Client(base_url="https://api.openrouteservice.org", transport=httpx.MockTransport(handler))


@pytest.fixture
def mocked_server(ors_response, tmp_path, monkeypatch):
    calls = []
    client = ORSClient("test-key", http=_mock_ors(ors_response, calls))
    settings = Settings(home=tmp_path, ors_api_key="test-key", geocode_country=None,
                        garmin_email=None, garmin_password=None)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_store", RouteStore(settings.routes_dir))
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    # Overpass stand-in: unreachable by default; tests can swap the response.
    overpass = {"status": 503, "json": {}}

    def handler(request):
        return httpx.Response(overpass["status"], json=overpass["json"])

    before = list(_SCORERS)
    nature.register_scorer(nature.OSMNatureScorer(nature.OverpassClient(
        tmp_path / "cache", http=httpx.Client(transport=httpx.MockTransport(handler)), endpoints=("https://op.example/api",))))
    monkeypatch.setattr(server, "_nature_installed", True)
    yield calls, settings, overpass
    _SCORERS[:] = before


def test_round_trip_request_shape(ors_response):
    calls = []
    client = ORSClient("k", http=_mock_ors(ors_response, calls), green_quiet=True)
    client.round_trip((47.35, 8.49), 5000, seed=3, points=4, prefs=Preferences(nature_preference=0.8))
    first = json.loads(calls[0].content)
    assert calls[0].url.path == "/v2/directions/foot-hiking/geojson"
    assert first["coordinates"] == [[8.49, 47.35]]
    assert first["options"]["round_trip"] == {"length": 5000, "points": 4, "seed": 3}
    assert first["options"]["profile_params"]["weightings"]["green"] == {"factor": 0.8}
    assert first["elevation"] is True
    retry = json.loads(calls[1].content)  # fallback without green/noise
    assert "green" not in retry["extra_info"] and "profile_params" not in retry["options"]


def test_plan_candidates_distinct_seeds(ors_response):
    calls = []
    client = ORSClient("k", http=_mock_ors(ors_response, calls))
    routes = plan_candidates(client, (47.35, 8.49), 5, Preferences(), candidates=3, rng=random.Random(1))
    assert len(routes) == 3
    assert len({r.seed for r in routes}) == 3


def test_plan_list_export_tools(mocked_server):
    calls, settings, _ = mocked_server
    out = server.plan_loop("Uetliberg", 5, flatness=0.3, trail_preference=0.8, candidates=2)
    assert "Start: Uetliberg" in out and "1. [" in out
    assert "nature was not scored: OSM nature data unavailable" in out
    assert len(out) < 1200  # compact, no coordinates
    route_id = out.split("1. [")[1].split("]")[0]

    listed = server.list_routes()
    assert route_id in listed

    exported = server.export_route(route_id, "both")
    assert ".gpx" in exported and ".fit" in exported
    assert (settings.output_dir).is_dir()

    assert "Unknown route id" in server.export_route("nope", "gpx")


def test_plan_loop_with_osm_nature(mocked_server):
    from conftest import FIXTURES

    calls, _, overpass = mocked_server
    overpass.update(status=200, json=json.loads((FIXTURES / "overpass_nature.json").read_text(encoding="utf-8")))
    out = server.plan_loop("47.35,8.49", 5, nature_preference=0.9, candidates=3)
    assert "Green/quiet measured from OpenStreetMap" in out
    assert "% green" in out and "% quiet" in out and "'nature':" in out
    assert out.count("[") >= 5  # strong nature preference -> 5 candidates
    assert not any(c.url.path == "/geocode/search" for c in calls)  # lat,lon needs no geocoding


def test_bad_input_returns_error(mocked_server):
    assert server.plan_loop("47.35,8.49", 500).startswith("Error:")
    assert server.plan_loop("47.35,8.49", 5, flatness=2).startswith("Error:")


def test_garmin_without_credentials_falls_back(mocked_server):
    _, settings, _ = mocked_server
    out = server.plan_loop("47.35,8.49", 5, candidates=1)
    route_id = out.split("1. [")[1].split("]")[0]
    msg = server.send_to_garmin(route_id)
    assert "Garmin upload failed" in msg
    assert "GARMIN/NewFiles" in msg and ".fit" in msg


class _FakeGarmin:
    def __init__(self, fail=False):
        self.fail = fail
        self.created = None

    def import_course(self, path):
        if self.fail:
            raise RuntimeError("HTTP 500 for user secret@example.com")
        return {"courseName": "x", "geoPoints": []}

    def create_course(self, course):
        self.created = course
        return {"courseId": 42}


def test_garmin_upload_success(tmp_path):
    settings = Settings(tmp_path, None, None, "secret@example.com", "pw")
    f = tmp_path / "a.gpx"
    f.write_text("<gpx/>")
    fake = _FakeGarmin()
    res = upload_course(f, "Loop 5k", settings, client=fake)
    assert res.ok and res.course_id == 42
    assert fake.created["courseName"] == "Loop 5k"


def test_garmin_upload_failure_scrubs_credentials(tmp_path):
    settings = Settings(tmp_path, None, None, "secret@example.com", "pw")
    f = tmp_path / "a.gpx"
    f.write_text("<gpx/>")
    res = upload_course(f, "Loop", settings, client=_FakeGarmin(fail=True))
    assert not res.ok
    assert "secret@example.com" not in res.message
    assert str(f) in res.message and "Courses -> Import" in res.message
