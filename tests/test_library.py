"""Route library (SQLite) and the "no repeats" similarity metric."""

import copy

import pytest

from trailplanner.library import Library, annotate_repeats, repeat_share
from trailplanner.models import Preferences, Route
from trailplanner.scoring import score_route


@pytest.fixture
def lib(tmp_path):
    library = Library(tmp_path / "data" / "library.sqlite3")
    yield library
    library.close()


def _clone(route: Route, *, dlat: float = 0.0, new_id: bool = True) -> Route:
    r = copy.deepcopy(route)
    r.coords = [(c[0] + dlat, c[1], c[2]) for c in r.coords]
    r.start = (r.start[0] + dlat, r.start[1])
    if new_id:
        import uuid

        r.id = uuid.uuid4().hex[:6]
    return r


def test_add_get_roundtrip(lib, route):
    route.prefs = {"flatness": 0.2}
    entry = lib.add(route, region="Zürich", tags=["test", "test"])
    assert entry.route.coords == route.coords and entry.route.created_at
    again = lib.get(route.id)
    assert again.region == "Zürich" and again.tags == ["test"]
    assert again.route.prefs == {"flatness": 0.2}
    assert again.status == "" and not again.known
    with pytest.raises(KeyError):
        lib.get("missing")


def test_status_name_tags(lib, route):
    lib.add(route)
    assert lib.update(route.id, status="favourite").status == "favorite"
    assert lib.update(route.id, status="one-off").status == "one-off"
    assert lib.update(route.id, status="unmarked").status == ""
    with pytest.raises(ValueError):
        lib.update(route.id, status="best")
    e = lib.update(route.id, name="Hausrunde", tags=["holidays", " "], region="Engadin")
    assert e.route.title == "Hausrunde" and e.tags == ["holidays"] and e.region == "Engadin"
    assert e.summary()["name"] == "Hausrunde"
    assert lib.update(route.id, name="").route.title is None  # back to auto name


def test_search_filters(lib, route):
    a, b = _clone(route), _clone(route, dlat=1.0)
    lib.add(a, tags=["holidays"])
    lib.add(b, region="Jura")
    lib.update(a.id, status="favorite", name="Waldrunde")
    ids = lambda rows: {e.route.id for e in rows}  # noqa: E731
    assert ids(lib.search()) == {a.id, b.id}
    assert ids(lib.search(status="favorite")) == {a.id}
    assert ids(lib.search(status="unmarked")) == {b.id}
    assert ids(lib.search(text="Wald")) == {a.id}
    assert ids(lib.search(tag="holidays")) == {a.id}
    assert ids(lib.search(region="jura")) == {b.id}
    assert a.id in ids(lib.search(near=(47.35, 8.49), radius_km=5))
    assert b.id not in ids(lib.search(near=(47.35, 8.49), radius_km=5))


def test_garmin_state_and_delete(lib, route):
    lib.add(route)
    e = lib.set_garmin(route.id, 123, "https://connect.garmin.com/modern/course/123")
    assert e.known and e.summary()["garmin"]["course_id"] == 123 and e.garmin_uploaded_at
    assert lib.delete(route.id) and not lib.delete(route.id)


def test_repeat_share_geometry(route):
    assert repeat_share(route, [route]) == pytest.approx(1.0)
    far = _clone(route, dlat=0.01)  # ~1.1 km north: only the north side overlaps nothing
    assert repeat_share(route, [far]) < 0.35
    assert repeat_share(route, [_clone(route, dlat=0.5)]) == 0.0
    near = _clone(route, dlat=0.0001)  # ~11 m shift: still "the same route"
    assert repeat_share(route, [near]) == pytest.approx(1.0)
    assert repeat_share(route, []) == 0.0


def test_annotate_repeats_counts_only_known_routes(lib, route):
    old = _clone(route)
    lib.add(old)  # planned but never marked: ignored
    cand = _clone(route)
    annotate_repeats(lib, [cand])
    assert cand.repeat_pct == 0
    lib.update(old.id, status="one-off")
    annotate_repeats(lib, [cand])
    assert cand.repeat_pct == 100
    lib.add(cand)  # candidates never compare against themselves
    annotate_repeats(lib, [cand])
    assert cand.repeat_pct == 100


def test_novelty_scorer_only_when_asked(route):
    route.repeat_pct = 80
    normal = score_route(route, Preferences())
    assert "novelty" not in normal.metrics["score_breakdown"]
    assert normal.metrics["repeat_pct"] == 80
    s_normal = normal.score
    fresh = score_route(route, Preferences(avoid_repeats=True))
    assert fresh.metrics["score_breakdown"]["novelty"] == 20
    assert fresh.score < s_normal


def test_migrates_old_json_store(lib, route, tmp_path):
    routes_dir = tmp_path / "output" / "routes"
    route.save(routes_dir)
    assert lib.migrate_json_store(routes_dir) == 1
    assert lib.get(route.id).route.distance_m == route.distance_m
    assert lib.migrate_json_store(routes_dir) == 0  # only once
