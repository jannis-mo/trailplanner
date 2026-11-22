"""MCP tools and the ORS request shape, against mocks (no network, no API key)."""

import json
import random

import pytest
from conftest import FIXTURES, fake_ors_http

from trailplanner import server
from trailplanner.config import Settings
from trailplanner.garmin import upload_course
from trailplanner.models import Preferences
from trailplanner.routing import ORSClient, plan_candidates


@pytest.fixture
def mcp_tools(svc, monkeypatch):
    monkeypatch.setattr(server, "_service", svc)
    return svc


def _first_id(out: str) -> str:
    return out.split("1. [")[1].split("]")[0]


def test_round_trip_request_shape(ors_response):
    calls = []
    client = ORSClient("k", http=fake_ors_http(ors_response, calls), green_quiet=True)
    client.round_trip((47.35, 8.49), 5000, seed=3, points=4, prefs=Preferences(nature_preference=0.8))
    first = json.loads(calls[0].content)
    assert calls[0].url.path == "/openrouteservice/v2/directions/foot-hiking/geojson"
    assert first["coordinates"] == [[8.49, 47.35]]
    assert first["options"]["round_trip"] == {"length": 5000, "points": 4, "seed": 3}
    assert first["options"]["profile_params"]["weightings"]["green"] == {"factor": 0.8}
    assert first["elevation"] is True
    retry = json.loads(calls[1].content)  # fallback without green/noise
    assert "green" not in retry["extra_info"] and "profile_params" not in retry["options"]


def test_plan_candidates_distinct_seeds(ors_response):
    client = ORSClient("k", http=fake_ors_http(ors_response, []))
    routes = plan_candidates(client, (47.35, 8.49), 5, Preferences(), candidates=3, rng=random.Random(1))
    assert len(routes) == 3
    assert len({r.seed for r in routes}) == 3


def test_plan_list_export_tools(mcp_tools):
    out = server.plan_loop("Uetliberg", 5, flatness=0.3, trail_preference=0.8, candidates=2)
    assert "Start: Uetliberg" in out and "1. [" in out
    assert "Nature was not scored: OSM nature data unavailable" in out
    assert len(out) < 1500  # compact, no coordinates
    route_id = _first_id(out)

    assert route_id in server.list_routes()
    exported = server.export_route(route_id, "both")
    assert ".gpx" in exported and ".fit" in exported
    assert "Unknown route id" in server.export_route("nope", "gpx")


def test_library_tools(mcp_tools):
    route_id = _first_id(server.plan_loop("47.35,8.49", 5, candidates=2))
    assert "favorite" in server.mark_route(route_id, "favourite")
    assert "Hausrunde" in server.rename_route(route_id, "Hausrunde")
    assert "#holidays" in server.tag_route(route_id, tags=["holidays"], region="Engadin")
    assert route_id in server.list_routes(status="favorite")
    assert route_id in server.list_routes(query="Hausrunde")
    assert route_id in server.list_routes(tag="holidays")
    assert route_id in server.list_routes(near="47.35,8.49")
    assert "No matching" in server.list_routes(near="46.0,7.0")
    assert server.mark_route(route_id, "best").startswith("Error:")
    assert server.delete_route(route_id) == f"Deleted {route_id}."
    assert route_id not in server.list_routes()


def test_avoid_repeats_shows_repeat_metric(mcp_tools):
    first = _first_id(server.plan_loop("47.35,8.49", 5, candidates=1))
    server.mark_route(first, "favorite")
    out = server.plan_loop("47.35,8.49", 5, candidates=1, avoid_repeats=True)
    # the fake ORS always returns the same loop: 100 % repeat, novelty 0
    assert "100% repeat" in out and "'novelty': 0" in out


def test_plan_loop_with_osm_nature(mcp_tools):
    mcp_tools.overpass.status = 200
    mcp_tools.overpass.json = json.loads((FIXTURES / "overpass_nature.json").read_text(encoding="utf-8"))
    out = server.plan_loop("47.35,8.49", 5, nature_preference=0.9, candidates=3)
    assert "Green/quiet measured from OpenStreetMap (Overpass)" in out
    assert "% green" in out and "% quiet" in out and "'nature':" in out
    assert out.count("[") >= 5  # strong nature preference -> 5 candidates
    assert not any(c.url.path == "/pelias/v1/search" for c in mcp_tools.calls)  # lat,lon needs no geocoding


def test_bad_input_returns_error(mcp_tools):
    assert server.plan_loop("47.35,8.49", 500).startswith("Error:")
    assert server.plan_loop("47.35,8.49", 5, flatness=2).startswith("Error:")


def test_garmin_without_credentials_falls_back(mcp_tools):
    route_id = _first_id(server.plan_loop("47.35,8.49", 5, candidates=1))
    msg = server.send_to_garmin(route_id)
    assert "Garmin upload failed" in msg
    assert "GARMIN/NewFiles" in msg and ".fit" in msg


class _FakeGarmin:
    def __init__(self, fail=False):
        self.fail = fail
        self.created = None

    def import_course(self, path):
        if self.fail:
            raise RuntimeError("HTTP 500 for user secret@example.com with token sensitive-upstream-token")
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
    assert "sensitive-upstream-token" not in res.message
    assert str(f) in res.message and "Courses -> Import" in res.message
