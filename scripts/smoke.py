"""Live smoke test: plan real loops with OpenRouteService through the service
layer (same path as the MCP tools and the web API), then export the best one.

Usage (needs ORS_API_KEY in .env):
    python scripts/smoke.py
    python scripts/smoke.py "Uster Bahnhof" 8
    python scripts/smoke.py "Uster Bahnhof" 8 3      # 3 candidates
Costs 1 geocoding request plus 1-3 directions requests per candidate. Nature
comes from the offline index (scripts/build_nature_index.py) or Overpass.
Routes are saved to the library (data/library.sqlite3) as unmarked.
"""

import sys

from trailplanner.config import get_settings
from trailplanner.service import ServiceError, TrailService


def main() -> int:
    settings = get_settings()
    if not settings.ors_api_key:
        print(f"ORS_API_KEY not set. Add it to {settings.home / '.env'} (see README, Setup). Skipping.")
        return 0
    start = sys.argv[1] if len(sys.argv) > 1 else "47.3500,8.4900"  # near Uetliberg, Zurich
    km = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 1

    service = TrailService(settings)
    try:
        result = service.plan(start, km, flatness=0.5, trail_preference=0.7, nature_preference=0.7,
                              candidates=n)
    except ServiceError as exc:
        print("Error:", exc)
        return 1
    st = result["start"]
    print(f"Start: {st['label'] or start} ({st['lat']:.5f}, {st['lon']:.5f})")
    for s in result["routes"]:
        m = s["metrics"]
        print(f"  [{s['id']}] {s['name']}: {m['distance_km']} km ({m['distance_error_pct']:+}%), +{m['ascent_m']} m, "
              f"trail {m.get('trail_pct')}%, green {m.get('green_pct')}%, quiet {m.get('quiet_pct')}%, "
              f"score {s['score']} {m.get('score_breakdown')}")
    best = result["routes"][0]
    print("Nature source:", best["metrics"].get("nature_source"), best["metrics"].get("nature_note") or "")
    print("ORS directions requests:", result["ors_directions_requests"], "(+1 geocoding unless lat,lon)")
    for path in service.export(best["id"], "both"):
        print("Wrote", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
