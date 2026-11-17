"""Map layers (sights, toilets / water, lit ways) and the route's run classes. No network."""

import json
import sqlite3

import httpx
import pytest
import shapely
from fastapi.testclient import TestClient
from shapely import LineString, Polygon

from trailplanner import nature
from trailplanner.mapdata import MapData, MapDataError
from trailplanner.models import Route
from trailplanner.poi_index import classify, is_lit_way
from trailplanner.service import run_class
from trailplanner.web import create_app


def test_classify_sights_and_amenities():
    assert classify({"tourism": "viewpoint", "name": "Hohenklingen"}) == ("sights", "viewpoint", 1)
    assert classify({"tourism": "viewpoint"}) == ("sights", "viewpoint", 0)
    assert classify({"historic": "castle", "name": "Burg", "wikidata": "Q1"}) == ("sights", "historic", 2)
    assert classify({"historic": "chapel", "name": "Kapelle"}) is None          # only notable chapels
    assert classify({"natural": "peak"}) is None                                 # unnamed bumps
    assert classify({"natural": "water", "name": "Weiher"}, area_m2=500) is None  # garden ponds
    assert classify({"natural": "water", "name": "Untersee", "water": "lake"}, area_m2=5e6)[1] == "water"
    assert classify({"leisure": "park", "name": "Stadtgarten"}, area_m2=20_000) == ("sights", "park", 1)
    assert classify({"amenity": "toilets"}) == ("amenities", "toilets", 1)
    assert classify({"amenity": "toilets", "access": "customers"}) is None
    assert classify({"amenity": "fountain", "drinking_water": "yes"}) == ("amenities", "water", 1)
    assert classify({"amenity": "fountain"}) is None
    assert classify({"amenity": "bench"}) is None


def test_lit_ways():
    assert is_lit_way({"highway": "footway", "lit": "yes"})
    assert not is_lit_way({"highway": "footway", "lit": "no"})
    assert not is_lit_way({"highway": "motorway", "lit": "yes"})
    assert not is_lit_way({"highway": "path", "lit": "yes", "access": "private"})


def _tiny_index(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE pois(id INTEGER PRIMARY KEY, layer TEXT, kind TEXT, name TEXT, lat REAL, lon REAL,
                          rank INTEGER, tags TEXT);
        CREATE VIRTUAL TABLE pois_rtree USING rtree(id, minx, maxx, miny, maxy);
        CREATE TABLE lit(id INTEGER PRIMARY KEY, wkb BLOB);
        CREATE VIRTUAL TABLE lit_rtree USING rtree(id, minx, maxx, miny, maxy);
    """)
    rows = [(1, "sights", "historic", "Burg Hohenklingen", 47.665, 8.862, 2, {"wikipedia": "de:Burg Hohenklingen"}),
            (2, "sights", "viewpoint", None, 47.70, 8.90, 0, {}),
            (3, "amenities", "water", None, 47.66, 8.86, 1, {}),
            (4, "amenities", "toilets", "WC Schifflände", 47.659, 8.858, 1, {"fee": "no"})]
    for i, layer, kind, name, lat, lon, rank, tags in rows:
        db.execute("INSERT INTO pois VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (i, layer, kind, name, lat, lon, rank, json.dumps(tags)))
        db.execute("INSERT INTO pois_rtree VALUES (?, ?, ?, ?, ?)", (i, lon, lon, lat, lat))
    line = LineString([(8.85, 47.66), (8.86, 47.661)])
    db.execute("INSERT INTO lit VALUES (1, ?)", (shapely.to_wkb(line),))
    db.execute("INSERT INTO lit_rtree VALUES (1, 8.85, 8.86, 47.66, 47.661)")
    db.executemany("INSERT INTO meta VALUES (?, ?)",
                   {"region": "tiny", "bbox": json.dumps([8.8, 47.6, 8.95, 47.75])}.items())
    db.commit()
    db.close()


@pytest.fixture
def offline_mapdata(tmp_path):
    (tmp_path / "data" / "pois").mkdir(parents=True)
    _tiny_index(tmp_path / "data" / "pois" / "tiny.sqlite3")

    def no_network(request):
        raise AssertionError(f"unexpected request to {request.url}")

    http = httpx.Client(transport=httpx.MockTransport(no_network))
    overpass = nature.OverpassClient(None, http=http, endpoints=("https://op.example/api",))
    return MapData(tmp_path, tmp_path / "cache", overpass=overpass, http=http)


def test_offline_layers_need_no_network(offline_mapdata):
    md = offline_mapdata
    assert md.regions() == ["tiny"]
    sights = md.layer("sights", 8.84, 47.65, 8.88, 47.68)
    assert sights["properties"]["source"] == "osm-offline:tiny"
    (castle,) = sights["features"]
    assert castle["properties"]["name"] == "Burg Hohenklingen" and castle["properties"]["rank"] == 2
    assert castle["properties"]["label"] == "Castle, ruin or monument"
    assert castle["geometry"]["coordinates"] == [8.862, 47.665]
    kinds = sorted(f["properties"]["kind"] for f in md.layer("amenities", 8.84, 47.65, 8.88, 47.68)["features"])
    assert kinds == ["toilets", "water"]
    lit = md.layer("lit", 8.84, 47.65, 8.88, 47.68)
    assert lit["features"][0]["geometry"]["type"] == "LineString"


def test_layer_rejects_huge_areas_and_unknown_layers(offline_mapdata):
    with pytest.raises(MapDataError):
        offline_mapdata.layer("lit", 8.0, 47.0, 9.0, 48.0)
    with pytest.raises(ValueError):
        offline_mapdata.layer("pubs", 8.84, 47.65, 8.88, 47.68)


def test_online_layers_use_overpass_and_report_when_it_is_down(tmp_path):
    answers = {"up": True}

    def handler(request):
        if not answers["up"]:
            return httpx.Response(504)
        return httpx.Response(200, json={"elements": [
            {"type": "node", "lat": 46.414, "lon": 6.927,
             "tags": {"historic": "castle", "name": "Château de Chillon", "wikipedia": "fr:Château de Chillon"}},
            {"type": "way", "center": {"lat": 46.42, "lon": 6.93}, "tags": {"leisure": "park", "name": "Parc"}},
            {"type": "node", "lat": 46.41, "lon": 6.92, "tags": {"amenity": "bench"}}]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    overpass = nature.OverpassClient(None, http=http, endpoints=("https://op.example/api",))
    md = MapData(tmp_path, tmp_path / "cache", overpass=overpass, http=http)
    out = md.layer("sights", 6.90, 46.40, 6.95, 46.43)
    assert out["properties"]["source"] == "osm-overpass"
    assert [f["properties"]["name"] for f in out["features"]] == ["Château de Chillon", "Parc"]  # notable first
    answers["up"] = False
    with pytest.raises(MapDataError):   # the caller gets a clear error (the UI falls back to Wikipedia)
        md.layer("amenities", 6.90, 46.40, 6.95, 46.43)


def test_mapdata_endpoint(svc, tmp_path):
    api = TestClient(create_app(svc))
    (tmp_path / "data" / "pois").mkdir(parents=True)
    _tiny_index(tmp_path / "data" / "pois" / "tiny.sqlite3")
    svc.mapdata._indexes = None
    r = api.get("/api/mapdata/amenities", params={"bbox": "8.84,47.65,8.88,47.68"})
    assert r.status_code == 200 and r.json()["properties"]["count"] == 2
    assert api.get("/api/mapdata/lit", params={"bbox": "8,47,9,48"}).status_code == 503
    assert api.get("/api/mapdata/sights", params={"bbox": "nonsense"}).status_code == 400
    assert api.get("/api/mapdata/pubs", params={"bbox": "8.84,47.65,8.88,47.68"}).status_code == 422


def test_run_class_splits_paved_by_surroundings():
    asphalt, gravel, ground = 3, 10, 12
    assert run_class(asphalt, 3, nature.CONTEXT_ROADSIDE) == "roadside"
    assert run_class(ground, 4, nature.CONTEXT_ROADSIDE) == "roadside"       # the cars matter more than the surface
    assert run_class(asphalt, 3, nature.CONTEXT_PLAIN) == "paved"
    assert run_class(asphalt, 6, nature.CONTEXT_GREEN) == "paved_green"
    assert run_class(gravel, 5, nature.CONTEXT_GREEN) == "gravel"
    assert run_class(ground, 4, nature.CONTEXT_GREEN) == "trail"
    assert run_class(asphalt, 1, None) == "roadside"                         # no OSM data: ORS way type decides
    assert run_class(None, 7, None) == "paved" and run_class(None, None, None) == "unknown"


def test_segment_context_marks_roadside_and_green():
    proj = nature.LocalProjection(47.0, 8.0)
    # a road along y = 0 and a wood from x = 400 m on, 200 m north of it
    features = nature.NatureFeatures(
        green=Polygon([(400, 150), (1000, 150), (1000, 600), (400, 600)]).buffer(nature.GREEN_BUFFER_M),
        busy=LineString([(-100, 0), (1000, 0)]).buffer(nature.BUSY_BUFFER_M),
        projection=proj, n_green=1, n_busy=1,
        roadside=LineString([(-100, 0), (1000, 0)]).buffer(nature.ROADSIDE_M))

    def at(x, y):
        return (47.0 + y / 110_540.0, 8.0 + x / (111_320.0 * 0.6819983600624985))

    # along the road, then away from it through housing, then into the wood
    route = Route(id="t", coords=[(*at(0, 5), None), (*at(200, 5), None), (*at(200, 200), None),
                                  (*at(300, 300), None), (*at(700, 300), None)],
                  distance_m=900, ascent_m=0, descent_m=0, target_m=900, start=at(0, 5))
    runs = nature.segment_context(route, features)
    assert [r[2] for r in runs] == [nature.CONTEXT_ROADSIDE, nature.CONTEXT_PLAIN, nature.CONTEXT_GREEN]
    assert runs[0][:2] == [0, 1] and runs[-1][1] == 4


def test_empty_offline_answer_only_takes_a_quick_look_online(tmp_path):
    """No lit ways in the index here (mountains): ask Overpass with a short budget, then give up quietly."""
    import trailplanner.mapdata as mapdata

    (tmp_path / "data" / "pois").mkdir(parents=True)
    _tiny_index(tmp_path / "data" / "pois" / "tiny.sqlite3")
    asked = []

    def handler(request):
        asked.append(request.url)
        return httpx.Response(504)

    md = MapData(tmp_path, tmp_path / "cache", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert md.quick_overpass.budget_s == mapdata.BORDER_BUDGET_S < md.overpass.budget_s
    out = md.layer("lit", 8.90, 47.70, 8.92, 47.72)   # inside the index box, no lit ways there
    assert out["features"] == [] and out["properties"]["source"] == "osm-offline:tiny"
    assert asked
