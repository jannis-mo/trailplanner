"""Offline nature index built from a tiny .osm fixture (needs pyosmium)."""

import json

import pytest

pytest.importorskip("osmium")

from conftest import FIXTURES, FakeOverpass  # noqa: E402

from trailplanner import nature  # noqa: E402
from trailplanner.models import Preferences  # noqa: E402
from trailplanner.nature_index import (  # noqa: E402
    NatureIndex,
    build_index,
    download_url,
    find_index,
    index_dir,
    region_slug,
)
from trailplanner.scoring import rank  # noqa: E402


@pytest.fixture
def home(tmp_path):
    build_index(FIXTURES / "nature_mini.osm", index_dir(tmp_path) / "mini.sqlite3", region="mini")
    return tmp_path


def _ors_only(route):
    route.extras.pop("green", None)
    route.extras.pop("noise", None)
    return route


def test_build_keeps_only_relevant_features(home):
    idx = NatureIndex.open(index_dir(home) / "mini.sqlite3")
    found = idx.query(47.30, 8.40, 47.40, 8.60)
    assert len(found["green"]) == 2  # forest way + wood multipolygon (assembled from 2 outer ways)
    assert len(found["water_line"]) == 1
    assert len(found["busy"]) == 1  # tunnel and residential street skipped
    assert all(g.geom_type in ("Polygon", "MultiPolygon") for g in found["green"])


def test_offline_matches_overpass_result(home, route, restore_scorers):
    _ors_only(route)
    scorer = nature.OSMNatureScorer(None, home=home)
    nature.register_scorer(scorer)
    r = rank([route], Preferences(nature_preference=1.0))[0]
    assert r.metrics["nature_source"] == "osm-offline:mini"
    assert 60 <= r.metrics["green_pct"] <= 70
    assert 70 <= r.metrics["quiet_pct"] <= 78
    assert "nature" in r.metrics["score_breakdown"]


def test_overpass_used_outside_index_coverage(home, ors_response, restore_scorers):
    from trailplanner.routing import parse_geojson_route

    data = json.loads(json.dumps(ors_response))
    for c in data["features"][0]["geometry"]["coordinates"]:
        c[1] += 1.0  # move the loop one degree north, outside the mini index
    route = _ors_only(parse_geojson_route(data, start=(48.35, 8.49), target_m=5000))
    overpass = FakeOverpass()
    overpass.status, overpass.json = 200, {"elements": []}
    scorer = nature.OSMNatureScorer(nature.OverpassClient(None, http=overpass.client()), home=home)
    nature.register_scorer(scorer)
    r = rank([route], Preferences(nature_preference=1.0))[0]
    assert len(overpass.requests) == 1
    assert r.metrics["nature_source"] == "osm-overpass"


def test_no_index_and_no_overpass_leaves_nature_out(tmp_path, route, restore_scorers):
    nature.register_scorer(nature.OSMNatureScorer(None, home=tmp_path))
    r = rank([_ors_only(route)], Preferences(nature_preference=1.0))[0]
    assert r.metrics["green_pct"] is None and "unavailable" in r.metrics["nature_note"]


def test_find_index_requires_full_coverage(home):
    assert find_index(home, 47.35, 8.49, 47.36, 8.50) is not None
    assert find_index(home, 47.35, 8.49, 47.50, 8.50) is None


def test_region_names():
    assert download_url("switzerland") == "https://download.geofabrik.de/europe/switzerland-latest.osm.pbf"
    assert download_url("europe/italy/nord-ovest").endswith("/europe/italy/nord-ovest-latest.osm.pbf")
    assert region_slug("switzerland") == "switzerland"
    assert region_slug("europe/italy/nord-ovest") == "italy-nord-ovest"
