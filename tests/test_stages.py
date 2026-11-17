"""Multi-day hikes: day stages that end at huts, and the places that count as huts."""

import pytest

from trailplanner.poi_index import classify
from trailplanner.stages import plan_stages


def straight(km: float, step_m: float = 100.0, climb_per_km: float = 0.0):
    """A route heading east along 47 N: (lat, lon, ele) every ``step_m``."""
    n = int(km * 1000 / step_m)
    deg = step_m / (111_320.0 * 0.6820)   # metres per degree of longitude at 47 N
    return [(47.0, 8.0 + i * deg, 500.0 + climb_per_km * i * step_m / 1000) for i in range(n + 1)]


def hut(name, km, off_m=0.0, kind="hut"):
    return {"name": name, "kind": kind, "lat": 47.0 + off_m / 110_540.0, "lon": 8.0 + km * 1000 / (111_320.0 * 0.6820)}


def test_two_days_end_at_the_hut_near_halfway():
    route = straight(24)
    out = plan_stages(route, [hut("Early Hut", 4), hut("Halfway Hut", 11.5, off_m=300), hut("Late Hut", 21)], 2)
    first, second = out["stages"]
    assert first["end"]["name"] == "Halfway Hut" and first["end"]["off_route_m"] == pytest.approx(300, abs=5)
    assert first["to_km"] == pytest.approx(11.5, abs=0.2)
    assert second["last"] and second["end"] is None
    assert first["km"] + second["km"] == pytest.approx(24, abs=0.2)
    assert out["places_considered"] == 3


def test_three_days_pick_two_huts_in_order():
    route = straight(36, climb_per_km=20)
    huts = [hut("A", 11), hut("B", 13), hut("C", 25), hut("D", 30, kind="hostel")]
    names = [s["end"]["name"] for s in plan_stages(route, huts, 3)["stages"][:-1]]
    assert names == ["B", "C"]


def test_no_hut_in_reach_ends_the_day_on_the_trail():
    out = plan_stages(straight(20), [hut("Far away", 10, off_m=5000)], 2)
    assert out["places_considered"] == 0
    assert out["stages"][0]["on_trail"] and out["stages"][0]["end"] is None
    assert out["stages"][0]["to_km"] == pytest.approx(10, abs=0.5)


def test_too_short_for_that_many_days():
    with pytest.raises(ValueError):
        plan_stages([(47.0, 8.0, 500.0), (47.0, 8.001, 500.0)], [], 5)


@pytest.mark.parametrize("tags, expected", [
    ({"tourism": "alpine_hut", "name": "Pizolhütte"}, ("huts", "hut")),
    ({"tourism": "hostel", "name": "Jugendherberge Zürich"}, ("huts", "hostel")),
    ({"tourism": "wilderness_hut", "name": "Biwak"}, None),            # unstaffed: no
    ({"amenity": "shelter", "name": "Unterstand"}, None),
    ({"amenity": "restaurant", "name": "Bergrestaurant Gaffia"}, ("huts", "food")),
    ({"amenity": "cafe", "name": "Café Sprüngli"}, ("huts", "food")),
    ({"amenity": "restaurant", "name": "Pizolhütte", "ele": "2222"}, ("huts", "hut_unconfirmed")),
    ({"tourism": "guest_house", "name": "Berggasthaus Seealp"}, ("huts", "inn")),
    ({"tourism": "hotel", "name": "Hotel Central"}, None),                # a town hotel
])
def test_huts_hostels_and_food_are_told_apart(tags, expected):
    found = classify(tags)
    assert (found[:2] if found else None) == expected


def test_huts_rank_above_any_restaurant():
    hut_rank = classify({"tourism": "alpine_hut", "name": "X"})[2]
    food_rank = max(classify({"amenity": "restaurant", "name": "Bergbeizli", "ele": "1800"})[2],
                    classify({"amenity": "restaurant", "name": "Town"})[2])
    assert hut_rank > food_rank
