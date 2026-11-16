import json
from pathlib import Path

import pytest

from trailplanner.routing import parse_geojson_route

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def ors_response() -> dict:
    return json.loads((FIXTURES / "ors_round_trip.json").read_text(encoding="utf-8"))


@pytest.fixture
def route(ors_response):
    return parse_geojson_route(ors_response, start=(47.3500, 8.4900), target_m=5000, seed=7,
                               start_label="Uetliberg, Zürich, Switzerland")


# --------------------------------------------------------------------------- shared fakes
import httpx  # noqa: E402

from trailplanner import nature  # noqa: E402
from trailplanner.config import Settings  # noqa: E402
from trailplanner.routing import ORSClient  # noqa: E402
from trailplanner.scoring import _SCORERS  # noqa: E402


def fake_ors_http(ors_response, calls, *, geocode_label="Uetliberg, Zürich, Switzerland"):
    """ORS stand-in: honours extra_info, rejects green/noise like the public API."""
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/geocode/reverse":
            if float(request.url.params["point.lat"]) < 0:  # southern hemisphere: nothing nearby
                return httpx.Response(200, json={"features": []})
            return httpx.Response(200, json={"features": [{"geometry": {"coordinates": [8.71, 47.35]},
                "properties": {"label": "Seestrasse 1, Uster, ZH, Switzerland", "name": "Seestrasse 1",
                               "layer": "address"}}]})
        if request.url.path == "/geocode/autocomplete":
            return httpx.Response(200, json={"features": [
                {"geometry": {"coordinates": [8.7135, 47.3497]},
                 "properties": {"label": "Uster, ZH, Switzerland", "name": "Uster", "layer": "locality"}},
                {"geometry": {"coordinates": [8.7128, 47.3486]},
                 "properties": {"label": "Bahnhof Uster, Uster, ZH, Switzerland", "name": "Bahnhof Uster",
                                "layer": "venue"}},
            ][:int(request.url.params.get("size", 10))]})
        if request.url.path == "/geocode/search":
            return httpx.Response(200, json={"features": [{
                "geometry": {"coordinates": [8.49, 47.35]}, "properties": {"label": geocode_label}}]})
        body = json.loads(request.content)
        if "green" in body["extra_info"] or "profile_params" in body.get("options", {}):
            return httpx.Response(400, json={"error": {"code": 2003, "message": "Parameter 'extra_info' has incorrect value"}})
        if "round_trip" not in body.get("options", {}):  # waypoint route
            if getattr(handler, "snap_fails", False) and body.get("radiuses", [-1])[0] != -1:
                return httpx.Response(404, json={"error": {"code": 2010, "message": "Could not find routable point"}})
        data = json.loads(json.dumps(ors_response))
        props = data["features"][0]["properties"]
        props["extras"] = {k: v for k, v in props["extras"].items() if k in body["extra_info"]}
        return httpx.Response(200, json=data)
    client = httpx.Client(base_url="https://api.openrouteservice.org", transport=httpx.MockTransport(handler))
    client.fake = handler  # tests set client.fake.snap_fails = True
    return client


class FakeOverpass:
    """Mutable Overpass stand-in: unreachable (503) until a test sets a response."""

    def __init__(self):
        self.status, self.json, self.requests = 503, {}, []

    def client(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(self.status, json=self.json)
        return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def restore_scorers():
    before = list(_SCORERS)
    yield
    _SCORERS[:] = before


@pytest.fixture
def svc(ors_response, tmp_path, restore_scorers):
    """A TrailService wired to fakes: ORS mock, Overpass mock, library in tmp_path."""
    from trailplanner.service import TrailService

    calls = []
    settings = Settings(home=tmp_path, ors_api_key="test-key", geocode_country=None,
                        garmin_email=None, garmin_password=None)
    overpass = FakeOverpass()
    scorer = nature.OSMNatureScorer(
        nature.OverpassClient(tmp_path / "cache", http=overpass.client(), endpoints=("https://op.example/api",)),
        home=tmp_path)
    http = fake_ors_http(ors_response, calls)
    service = TrailService(settings, ors=ORSClient("test-key", http=http),
                           nature_scorer=scorer)
    service.calls, service.overpass, service.fake_ors = calls, overpass, http.fake
    yield service
    service.library.close()
