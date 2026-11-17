"""Distance correction and candidate steering against a fake ORS."""

import json
import random

import httpx
import pytest

from trailplanner.models import Preferences
from trailplanner.routing import ORSClient, candidate_count, plan_candidates


def fake_ors(ors_response, ratio_for_seed, log):
    """ORS stand-in whose loops come back at requested * ratio(seed)."""
    def handler(request):
        body = json.loads(request.content)
        rt = body["options"]["round_trip"]
        log.append(rt)
        data = json.loads(json.dumps(ors_response))
        data["features"][0]["properties"]["summary"]["distance"] = rt["length"] * ratio_for_seed(rt["seed"])
        return httpx.Response(200, json=data)
    return ORSClient("k", http=httpx.Client(base_url="https://x", transport=httpx.MockTransport(handler)))


def test_undershoot_is_corrected_within_5_percent(ors_response):
    log = []
    client = fake_ors(ors_response, lambda seed: 0.86, log)  # like 8 km -> 6.9 km
    routes = plan_candidates(client, (47.35, 8.72), 8, Preferences(nature_preference=0.5), candidates=3,
                             rng=random.Random(0))
    for r in routes:
        assert abs(r.distance_m - 8000) / 8000 <= 0.05
    # first candidate needs one correction, later ones start from the learned ratio
    assert len(log) == 4
    assert log[1]["length"] == pytest.approx(8000 / 0.86, abs=1)
    assert log[1]["seed"] == log[0]["seed"]


def test_correction_capped_at_two_retries(ors_response):
    log = []
    # Pathological server: the ratio jumps around with every request
    ratios = iter([0.6, 1.5, 0.7, 1.4, 0.65, 1.45, 0.7, 1.3, 0.6])
    client = fake_ors(ors_response, lambda seed: next(ratios), log)
    routes = plan_candidates(client, (47.35, 8.72), 8, Preferences(), candidates=3, rng=random.Random(0))
    assert len(log) == 9  # 3 candidates x (1 + 2 corrections), never more
    assert len(routes) == 3


def test_good_first_try_costs_one_request(ors_response):
    log = []
    client = fake_ors(ors_response, lambda seed: 1.02, log)
    plan_candidates(client, (47.35, 8.72), 8, Preferences(), candidates=3, rng=random.Random(0))
    assert len(log) == 3


def test_strong_nature_preference_widens_and_rounds_candidates(ors_response):
    assert candidate_count(3, Preferences(nature_preference=0.9)) == 5
    assert candidate_count(3, Preferences(nature_preference=0.5)) == 3
    assert candidate_count(5, Preferences(nature_preference=1.0)) == 5
    log = []
    client = fake_ors(ors_response, lambda seed: 1.0, log)
    routes = plan_candidates(client, (47.35, 8.72), 8, Preferences(nature_preference=0.9), candidates=3,
                             rng=random.Random(0))
    assert len(routes) == 5
    assert len({r["seed"] for r in log}) == 5
    assert min(r["points"] for r in log) >= 4


def test_green_quiet_off_by_default(ors_response):
    log = []
    client = fake_ors(ors_response, lambda seed: 1.0, log)
    calls = []
    orig = client._post
    client._post = lambda body, *a: (calls.append(body), orig(body, *a))[1]
    client.round_trip((47.35, 8.72), 8000, prefs=Preferences(nature_preference=1.0))
    assert "green" not in calls[0]["extra_info"]
    assert "profile_params" not in calls[0]["options"]


@pytest.mark.parametrize("status, payload, expected", [
    (403, {"error": "Quota exceeded"}, "daily quota used up"),
    (403, {"error": "Access to this API has been disallowed"}, "API key rejected"),
    (401, {"error": "Unauthorized"}, "API key rejected"),
])
def test_quota_403_is_not_reported_as_bad_key(status, payload, expected):
    from trailplanner.routing import ORSError

    http = httpx.Client(base_url="https://x",
                        transport=httpx.MockTransport(lambda r: httpx.Response(status, json=payload)))
    with pytest.raises(ORSError, match=expected):
        ORSClient("k", http=http).round_trip((47.35, 8.72), 8000)


def test_place_search_retries_with_doubled_letters_collapsed():
    import httpx

    from trailplanner.routing import ORSClient

    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        text = request.url.params["text"]
        asked.append((text, request.url.params.get("boundary.country")))
        feats = [] if text == "Ermattingen" else [{
            "geometry": {"coordinates": [9.086, 47.67]},
            "properties": {"label": "Ermatingen, TG, Switzerland", "name": "Ermatingen", "layer": "locality"}}]
        return httpx.Response(200, json={"features": feats})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://ors.test")
    client = ORSClient("k", http=http, geocode_country="CH,DE,AT")
    out = client.places("Ermattingen")
    assert [t for t, _ in asked] == ["Ermattingen", "Ermatingen"]
    assert asked[0][1] == "CH,DE,AT"
    assert out[0]["name"] == "Ermatingen"


def test_geocode_countries_default_and_override(monkeypatch):
    from trailplanner import config

    monkeypatch.delenv("TRAILPLANNER_GEOCODE_COUNTRY", raising=False)
    assert config._geocode_country() == config.DEFAULT_GEOCODE_COUNTRIES
    assert "DE" in config.DEFAULT_GEOCODE_COUNTRIES and "AT" in config.DEFAULT_GEOCODE_COUNTRIES
    monkeypatch.setenv("TRAILPLANNER_GEOCODE_COUNTRY", "ch, li")
    assert config._geocode_country() == "ch,li"
    monkeypatch.setenv("TRAILPLANNER_GEOCODE_COUNTRY", "*")
    assert config._geocode_country() is None
