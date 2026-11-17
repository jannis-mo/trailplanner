import pytest

from trailplanner.models import Preferences
from trailplanner.scoring import (
    _SCORERS,
    FunctionScorer,
    compute_metrics,
    rank,
    register_scorer,
    score_route,
    summarize,
)


def test_metrics_are_readable(route):
    m = compute_metrics(route)
    assert m["distance_km"] == pytest.approx(5.01, abs=0.01)
    assert m["ascent_m"] == 120
    assert m["gain_per_km"] == pytest.approx(24.0, abs=0.1)
    # sides 2+3 unpaved, side 4 unknown surface on a path -> trail, side 1 asphalt
    assert m["trail_pct"] == 75
    assert m["green_pct"] == 75
    assert m["quiet_pct"] == 75
    assert m["distance_error_pct"] == pytest.approx(0.2, abs=0.05)


def test_trail_lover_scores_higher_than_road_runner(route):
    trail = score_route(route, Preferences(trail_preference=1.0)).score
    road = score_route(route, Preferences(trail_preference=0.0)).score
    assert trail > road


def test_flatness_preference(route):
    hilly = score_route(route, Preferences(flatness=0.0)).score
    flat = score_route(route, Preferences(flatness=1.0)).score
    # 24 m/km is moderately hilly, so a "hilly" runner likes it more than a "flat" one
    assert hilly > flat


def test_missing_green_data_is_ignored(route):
    route.extras.pop("green")
    route.extras.pop("noise")
    score_route(route, Preferences(nature_preference=1.0))
    assert route.metrics["green_pct"] is None
    assert "nature" not in route.metrics["score_breakdown"]
    assert 0 <= route.score <= 100


def test_distance_error_penalised(route, ors_response):
    from trailplanner.routing import parse_geojson_route

    off = parse_geojson_route(ors_response, start=route.start, target_m=8000)
    ranked = rank([off, route], Preferences())
    assert ranked[0] is route


def test_summary_line(route):
    score_route(route, Preferences())
    line = summarize(route)
    assert line.startswith("5.0 km, +120 m, 75% trail, 75% green, 75% quiet, score ")


def test_practical_scorer_hook(route):
    before = list(_SCORERS)
    try:
        register_scorer(FunctionScorer("lit", lambda p: p.practical.get("lit", 0.0), lambda r, m, p: 0.0))
        unused = score_route(route, Preferences()).score
        assert "lit" not in route.metrics["score_breakdown"]
        used = score_route(route, Preferences(practical={"lit": 5.0})).score
        assert route.metrics["score_breakdown"]["lit"] == 0
        assert used < unused
    finally:
        _SCORERS[:] = before


def test_preferences_validated():
    with pytest.raises(ValueError):
        Preferences(flatness=1.5)


def test_road_bike_prefers_loops_off_busy_roads(route):
    import copy

    from trailplanner.sports import ROAD_LANE, ROAD_MAIN, ROAD_NONE

    n = len(route.coords) - 1
    quiet, busy = copy.deepcopy(route), copy.deepcopy(route)
    for r, kind in ((quiet, ROAD_NONE), (busy, ROAD_MAIN)):
        r.sport = "bike"
        r.extras["waytype"] = [[0, n, 3]]  # street everywhere
        r.extras["bike"] = [[0, n, kind]]
    m = compute_metrics(busy)
    assert m["busy_road_pct"] == 100 and m["cycle_path_pct"] == 0
    assert compute_metrics(quiet)["busy_road_pct"] == 0
    ranked = rank([busy, quiet], Preferences(sport="bike"))
    assert ranked[0] is quiet
    assert ranked[0].metrics["score_breakdown"]["traffic"] == 100
    lane = copy.deepcopy(busy)
    lane.extras["bike"] = [[0, n, ROAD_LANE]]
    assert compute_metrics(lane)["cycle_path_pct"] == 100


def test_traffic_scorer_off_for_running(route):
    score_route(route, Preferences())
    assert "traffic" not in route.metrics["score_breakdown"]
