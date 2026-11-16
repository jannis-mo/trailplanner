"""Regenerate tests/fixtures/ors_round_trip.json: a synthetic ORS /geojson
round-trip response (about 5 km square loop near Uetliberg) shaped exactly like
the real API output, so tests run without network or API key."""

import json
from pathlib import Path

lat0, lon0 = 47.3500, 8.4900
side_lat = 0.01125  # ~1.25 km
side_lon = 0.01655  # ~1.25 km at this latitude
corners = [(lat0, lon0), (lat0 + side_lat, lon0), (lat0 + side_lat, lon0 + side_lon), (lat0, lon0 + side_lon), (lat0, lon0)]

coords = []
steps = 10
for (a_lat, a_lon), (b_lat, b_lon) in zip(corners, corners[1:]):
    for i in range(steps):
        t = i / steps
        coords.append([a_lon + (b_lon - a_lon) * t, a_lat + (b_lat - a_lat) * t])
coords.append([lon0, lat0])
# 41 points; elevation climbs on side 1, flat on top, descends on side 3
for i, c in enumerate(coords):
    if i <= 10:
        ele = 600 + 12 * i
    elif i <= 20:
        ele = 720
    elif i <= 30:
        ele = 720 - 12 * (i - 20)
    else:
        ele = 600
    c.append(float(ele))

n = len(coords) - 1  # 40 segments
data = {
    "type": "FeatureCollection",
    "features": [{
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {
            "ascent": 120.0,
            "descent": 120.0,
            "summary": {"distance": 5010.3, "duration": 4500.0},
            "way_points": [0, n],
            "extras": {
                # side 1 asphalt, sides 2-3 gravel/ground, side 4 unknown surface on a path
                "surface": {"values": [[0, 10, 3], [10, 20, 10], [20, 30, 12], [30, 40, 0]], "summary": []},
                "waytype": {"values": [[0, 10, 3], [10, 30, 5], [30, 40, 4]], "summary": []},
                "steepness": {"values": [[0, 10, 2], [10, 20, 0], [20, 30, -2], [30, 40, 0]], "summary": []},
                "green": {"values": [[0, 10, 2], [10, 40, 8]], "summary": []},
                "noise": {"values": [[0, 10, 7], [10, 40, 1]], "summary": []},
            },
        },
    }],
}

out = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "ors_round_trip.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(data, indent=1), encoding="utf-8")
print(f"wrote {out}")
