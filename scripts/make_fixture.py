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


# --------------------------------------------------------------------------- Overpass
# Synthetic Overpass `out geom` response around the loop above:
# * forest way (closed polygon) over the north side of the square
# * multipolygon relation (two open outer ways + an inner) over the south side
# * a primary road ~75 m west of the west side (makes that side "busy")
# * a stream far outside the loop
def ring(s, w, n, e):
    return [{"lat": s, "lon": w}, {"lat": s, "lon": e}, {"lat": n, "lon": e}, {"lat": n, "lon": w}, {"lat": s, "lon": w}]


south_ring = ring(47.3440, 8.485, 47.3510, 8.512)
overpass = {
    "version": 0.6,
    "generator": "Overpass API (fixture)",
    "osm3s": {"copyright": "The data included in this document is from www.openstreetmap.org. "
                           "The data is made available under ODbL."},
    "elements": [
        {"type": "way", "id": 1, "tags": {"landuse": "forest"}, "geometry": ring(47.3595, 8.485, 47.3650, 8.512)},
        {"type": "relation", "id": 2, "tags": {"type": "multipolygon", "natural": "wood"}, "members": [
            {"type": "way", "ref": 21, "role": "outer", "geometry": south_ring[:3]},
            {"type": "way", "ref": 22, "role": "outer", "geometry": south_ring[2:]},
            {"type": "way", "ref": 23, "role": "inner", "geometry": ring(47.3450, 8.490, 47.3460, 8.495)},
        ]},
        {"type": "way", "id": 3, "tags": {"highway": "primary", "name": "Fixture-Strasse"},
         "geometry": [{"lat": 47.34, "lon": 8.4890}, {"lat": 47.37, "lon": 8.4890}]},
        {"type": "way", "id": 4, "tags": {"waterway": "stream"},
         "geometry": [{"lat": 47.38, "lon": 8.48}, {"lat": 47.385, "lon": 8.52}]},
    ],
}
out = out.parent / "overpass_nature.json"
out.write_text(json.dumps(overpass, indent=1), encoding="utf-8")
print(f"wrote {out}")
