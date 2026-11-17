"""Snow line from MeteoSwiss station measurements."""

import httpx
import pytest
from fastapi.testclient import TestClient

from trailplanner.snow import SnowData, km_above, lv95_to_wgs84, parse, snow_line
from trailplanner.web import create_app


def station(name, alt, cm, lat=47.0, lon=9.4):
    return {"name": name, "altitude": alt, "cm": cm, "lat": lat, "lon": lon}


def test_lv95_conversion_matches_bern():
    lat, lon = lv95_to_wgs84(2_600_000, 1_200_000)
    assert lat == pytest.approx(46.95108, abs=1e-4) and lon == pytest.approx(7.43864, abs=1e-4)


def test_snow_line_sits_between_bare_and_snowy_stations():
    st = [station("a", 600, 0), station("b", 1100, 0), station("c", 1400, 2), station("d", 1600, 12),
          station("e", 1900, 40), station("f", 2300, 80)]
    out = snow_line(st, 47.0, 9.4)
    assert out["status"] == "estimated" and out["altitude"] == 1500


def test_no_snow_anywhere_says_above_the_highest_station():
    out = snow_line([station(str(a), a, 0) for a in (500, 900, 1300, 1700, 2100, 2500)], 47.0, 9.4)
    assert out["status"] == "above" and out["altitude"] is None and out["above_m"] == 2500


def test_far_stations_do_not_count():
    out = snow_line([station("far", 1500, 50, lat=46.0, lon=7.0)], 47.4, 9.4)
    assert out["status"] == "no-data"


def test_parse_skips_missing_values():
    data = {"features": [
        {"id": "ARO", "geometry": {"coordinates": [2771330.81, 1184799.69]},
         "properties": {"station_name": "Arosa", "value": 23, "altitude": "1845.00", "reference_ts": "2026-11-17T06:00:00Z"}},
        {"id": "HLL", "geometry": {"coordinates": [2676001.15, 1283659.75]},
         "properties": {"station_name": "Hallau", "value": 99999, "altitude": "439.00", "reference_ts": "-"}},
    ]}
    (aro,) = parse(data, "manual")
    assert aro["name"] == "Arosa" and aro["cm"] == 23 and aro["altitude"] == 1845
    assert aro["lat"] == pytest.approx(46.78, abs=0.02) and aro["lon"] == pytest.approx(9.68, abs=0.02)


def test_km_above():
    track = [[0, 1000], [1, 1500], [2, 1700], [3, 1500], [4, 1000]]
    assert km_above(track, 1550) == 2.0


def test_snow_endpoint(svc):
    feats = [{"id": str(i), "geometry": {"coordinates": [2750000 + i * 100, 1210000]},
              "properties": {"station_name": f"S{i}", "value": cm, "altitude": str(alt), "reference_ts": "t"}}
             for i, (alt, cm) in enumerate([(500, 0), (900, 0), (1300, 0), (1700, 20), (2100, 60), (2500, 90)])]
    svc.snow = SnowData(http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"features": feats if "gesamtschnee" in str(r.url) else []}))))
    api = TestClient(create_app(svc))
    r = api.get("/api/snow", params={"lat": 47.02, "lon": 9.6})
    assert r.status_code == 200, r.text
    assert r.json()["altitude"] == 1500 and len(r.json()["stations"]) == 6
    svc.snow = SnowData(http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    assert api.get("/api/snow", params={"lat": 47.02, "lon": 9.6}).status_code == 503
