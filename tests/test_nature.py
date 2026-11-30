"""OSM nature scoring against a fixture Overpass response (no network)."""

import json

import httpx
import pytest
from conftest import FIXTURES

from trailplanner import nature
from trailplanner.models import Preferences
from trailplanner.scoring import rank, score_route


@pytest.fixture
def overpass_data():
    return json.loads((FIXTURES / "overpass_nature.json").read_text(encoding="utf-8"))


@pytest.fixture
def ors_only_route(route):
    """The public ORS API returns no green/noise extras."""
    route.extras.pop("green")
    route.extras.pop("noise")
    return route


class Recorder:
    def __init__(self, response=None, status=200, exc=None):
        self.requests = []
        self.response, self.status, self.exc = response, status, exc

    def client(self):
        def handler(request):
            self.requests.append(request)
            if self.exc:
                raise self.exc
            return httpx.Response(self.status, json=self.response)
        return httpx.Client(transport=httpx.MockTransport(handler))


def test_measure_green_and_quiet(route, overpass_data):
    bbox = nature._bbox_for([route])
    proj = nature.LocalProjection((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
    feats = nature.parse_features(overpass_data, proj)
    assert feats.n_busy == 1
    m = nature.measure(route, feats)
    # north side (forest way) + south side (multipolygon relation) + ~360 m of the
    # east/west sides near them -> ~64 %; stream is far away.
    assert 60 <= m["green_pct"] <= 70
    # primary road 75 m west of the west side: that side + corners are busy -> ~74 % quiet
    assert 70 <= m["quiet_pct"] <= 78


def test_features_near_routes_measure_the_same(route, overpass_data):
    """Skipping features far from the routes (for speed) must not change any measurement."""
    bbox = nature._bbox_for([route])
    proj = nature.LocalProjection((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
    every = nature.parse_features(overpass_data, proj)
    near = nature.parse_features(overpass_data, proj, near=[route])
    assert nature.measure(route, near) == nature.measure(route, every)
    assert nature.segment_context(route, near) == nature.segment_context(route, every)
    assert near.green.area < every.green.area  # the far-away stream was left out


def test_query_shape_and_bbox(route):
    bbox = nature._bbox_for([route])
    s, w, n, e = bbox
    assert s < 47.35 and n > 47.36125 and w < 8.49 and e > 8.50655
    assert all(round(v / nature.BBOX_MARGIN_DEG, 6).is_integer() for v in bbox)  # snapped for cache hits
    q = nature.build_query(bbox)
    assert q.startswith("[out:json][timeout:25];")
    assert '"highway"~"^(motorway|trunk|primary|secondary)(_link)?$"' in q
    assert "out geom" in q


def test_one_query_for_all_candidates_and_cache(route, ors_response, overpass_data, tmp_path, restore_scorers):
    from trailplanner.routing import parse_geojson_route

    rec = Recorder(overpass_data)
    scorer = nature.OSMNatureScorer(nature.OverpassClient(tmp_path, http=rec.client()))
    nature.register_scorer(scorer)
    routes = []
    for _ in range(3):
        r = parse_geojson_route(ors_response, start=route.start, target_m=5000)
        r.extras.pop("green"), r.extras.pop("noise")
        routes.append(r)
    rank(routes, Preferences(nature_preference=0.8))
    assert len(rec.requests) == 1
    req = rec.requests[0]
    assert req.headers["User-Agent"].startswith("trailplanner/")
    assert b"out+geom" in req.content or b"out%20geom" in req.content
    for r in routes:
        assert r.metrics["nature_source"] == "osm-overpass"
        assert 60 <= r.metrics["green_pct"] <= 70
        assert "nature" in r.metrics["score_breakdown"]

    # Second planning call over the same area: served from the disk cache.
    again = parse_geojson_route(ors_response, start=route.start, target_m=5000)
    again.extras.pop("green"), again.extras.pop("noise")
    rank([again], Preferences(nature_preference=0.8))
    assert len(rec.requests) == 1
    assert again.metrics["green_pct"] == routes[0].metrics["green_pct"]


def test_nature_changes_ranking(ors_only_route, overpass_data, tmp_path, restore_scorers):
    nature.register_scorer(nature.OSMNatureScorer(nature.OverpassClient(tmp_path, http=Recorder(overpass_data).client())))
    prefs = Preferences(nature_preference=1.0)
    with_nature = rank([ors_only_route], prefs)[0]
    assert with_nature.metrics["score_breakdown"]["nature"] == pytest.approx(
        (with_nature.metrics["green_pct"] + with_nature.metrics["quiet_pct"]) / 2, abs=1)


@pytest.mark.parametrize("rec", [
    Recorder(status=504),
    Recorder(exc=httpx.ReadTimeout("slow")),
    Recorder({"elements": [], "remark": "runtime error: Query timed out"}),
])
def test_overpass_down_leaves_nature_out(ors_only_route, tmp_path, restore_scorers, rec):
    client = nature.OverpassClient(tmp_path, http=rec.client(), endpoints=("https://a.example/api", "https://b.example/api"))
    nature.register_scorer(nature.OSMNatureScorer(client))
    r = rank([ors_only_route], Preferences(nature_preference=1.0))[0]
    assert len(rec.requests) == 2  # tried both endpoints
    assert r.metrics["green_pct"] is None
    assert "unavailable" in r.metrics["nature_note"]
    assert "nature" not in r.metrics["score_breakdown"]
    assert not list(tmp_path.glob("*.json"))  # failures are not cached


def test_ors_extras_take_precedence(route, tmp_path, restore_scorers):
    rec = Recorder({"elements": []})
    nature.register_scorer(nature.OSMNatureScorer(nature.OverpassClient(tmp_path, http=rec.client())))
    r = rank([route], Preferences(nature_preference=1.0))[0]
    assert rec.requests == []
    assert r.metrics["nature_source"] == "ors"


def test_no_overpass_call_when_nature_irrelevant(ors_only_route, tmp_path, restore_scorers):
    rec = Recorder({"elements": []})
    nature.register_scorer(nature.OSMNatureScorer(nature.OverpassClient(tmp_path, http=rec.client())))
    rank([ors_only_route], Preferences(nature_preference=0.0))
    assert rec.requests == []


def test_route_nature_persists(ors_only_route, tmp_path):
    from trailplanner.models import Route

    ors_only_route.nature = {"source": "osm", "green_pct": 50, "quiet_pct": 80}
    again = Route.load(ors_only_route.save(tmp_path))
    assert score_route(again, Preferences()).metrics["green_pct"] == 50
