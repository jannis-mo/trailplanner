"""Sports: routing profile, time estimates, hiking by duration, road-bike colours."""

from fastapi.testclient import TestClient
from shapely import LineString

from trailplanner import sports
from trailplanner.road_index import classify_road, segment_roads
from trailplanner.sports import ROAD_FAST, ROAD_LANE, ROAD_MAIN, ROAD_NONE, bike_class
from trailplanner.web import create_app


def test_time_estimates():
    # Swiss hiking rule: 8 km flat = 2 h; 4 km with 600 m up = 2 h climbing + half of 1 h walking
    assert sports.minutes("hike", 8000, 0, 0) == 120
    assert sports.minutes("hike", 4000, 600, 0) == 150
    assert sports.minutes("bike", 52_000, 0, 0) == 120
    assert sports.minutes("bike", 26_000, 900, 0) == 120
    assert sports.normalise("Rennrad") == "bike" and sports.normalise(None) == "run"


def test_road_classification():
    assert classify_road({"highway": "primary"}) == ROAD_FAST
    assert classify_road({"highway": "primary", "maxspeed": "50"}) == ROAD_MAIN
    assert classify_road({"highway": "secondary", "maxspeed": "80"}) == ROAD_FAST
    assert classify_road({"highway": "secondary", "maxspeed": "80", "cycleway:right": "lane"}) == ROAD_LANE
    assert classify_road({"highway": "tertiary", "maxspeed": "30"}) == ROAD_NONE
    assert classify_road({"highway": "residential"}) == ROAD_NONE
    assert classify_road({"highway": "primary", "tunnel": "yes"}) == ROAD_NONE
    assert classify_road({"highway": "trunk", "maxspeed": "50 mph"}) == ROAD_FAST


def test_bike_classes():
    assert bike_class("paved", 1, ROAD_FAST, False) == "fast"
    assert bike_class("paved", 2, ROAD_MAIN, False) == "main"
    assert bike_class("paved", 2, ROAD_LANE, False) == "lane"
    assert bike_class("paved", 3, ROAD_NONE, False) == "quiet"
    assert bike_class("paved", 6, ROAD_FAST, False) == "cycleway"        # a separate path beside the road
    assert bike_class("paved", 6, ROAD_NONE, True) == "cycleway_green"
    assert bike_class("gravel", 5, ROAD_NONE, True) == "unpaved"
    assert bike_class("paved", 1, None, False) == "fast"                 # no road index: ORS way type decides
    assert bike_class("paved", 3, None, False) == "quiet"


def test_segment_roads_matches_the_road_under_the_route():
    # route runs east along lat 47.0; first half on a fast road, second half on a road with a lane
    coords = [(47.0, 8.000 + i * 0.001) for i in range(9)]
    roads = [(ROAD_FAST, LineString([(8.000, 47.0), (8.004, 47.0)])),
             (ROAD_LANE, LineString([(8.004, 47.0), (8.008, 47.0)])),
             (ROAD_MAIN, LineString([(8.0, 47.01), (8.008, 47.01)]))]   # a kilometre away: no match
    runs = segment_roads(coords, roads)
    assert [r[2] for r in runs] == [ROAD_FAST, ROAD_LANE]
    assert runs[0][:2] == [0, 4] and runs[1][:2] == [4, 8]


def test_plan_for_bike_and_hike(svc):
    api = TestClient(create_app(svc))
    bike = api.post("/api/plan", json={"start": "Uster", "distance_km": 5, "candidates": 1, "sport": "bike"})
    assert bike.status_code == 200, bike.text
    route = bike.json()["routes"][0]
    assert route["sport"] == "bike" and route["metrics"]["time_min"] > 0
    gj = api.get(f"/api/routes/{route['id']}/geojson").json()
    assert [x["class"] for x in gj["properties"]["surface_legend"]] == list(sports.BIKE_CLASSES)

    hike = api.post("/api/plan", json={"start": "Uster", "duration_h": 1.5, "candidates": 1, "sport": "hike",
                                       "shapes": ["loop"]})
    assert hike.status_code == 200, hike.text
    body = hike.json()
    guess = 1.5 * sports.HIKE_PLAN_KMH   # then fitted to the terrain with one probe loop
    assert body["sport"] == "hike" and 0.6 * guess <= body["target_km"] <= 1.6 * guess
    assert body["routes"][0]["metrics"]["time_min"] > 0
    # time is for hikes only, and a plan needs a size
    assert api.post("/api/plan", json={"start": "Uster", "duration_h": 2, "sport": "run"}).status_code == 400
    assert api.post("/api/plan", json={"start": "Uster", "sport": "run"}).status_code == 400
