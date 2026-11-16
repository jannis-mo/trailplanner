"""Live smoke test: plan one real loop with OpenRouteService and export it.

Usage (needs ORS_API_KEY in .env):
    python scripts/smoke.py
    python scripts/smoke.py "Uster Bahnhof" 8
Uses 1-3 ORS directions requests, one geocoding request and one (cached) Overpass query.
"""

import sys

from trailplanner import export, nature
from trailplanner.config import get_settings
from trailplanner.models import Preferences
from trailplanner.routing import ORSClient, plan_candidates
from trailplanner.scoring import rank, summarize


def main() -> int:
    settings = get_settings()
    if not settings.ors_api_key:
        print(f"ORS_API_KEY not set. Add it to {settings.home / '.env'} (see .env.example). Skipping.")
        return 0
    start = sys.argv[1] if len(sys.argv) > 1 else "47.3500,8.4900"  # near Uetliberg, Zurich
    km = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0

    client = ORSClient(settings.ors_api_key, geocode_country=settings.geocode_country,
                       green_quiet=settings.ors_green_quiet)
    lat, lon, label = client.resolve_start(start)
    print(f"Start: {label or start} ({lat:.5f}, {lon:.5f})")
    prefs = Preferences(flatness=0.5, trail_preference=0.7, nature_preference=0.7)
    nature.install(settings.output_dir / "cache" / "overpass")
    routes = rank(plan_candidates(client, (lat, lon), km, prefs, candidates=1, start_label=label), prefs)
    route = routes[0]
    print("Route:", summarize(route))
    print("Score parts:", route.metrics["score_breakdown"])
    print("Extras returned by ORS:", sorted(route.extras))
    print("Nature source:", route.metrics["nature_source"], route.metrics["nature_note"] or "")
    for path in export.export(route, "both", settings.output_dir):
        print("Wrote", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
