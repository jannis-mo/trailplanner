"""MCP server (stdio by default) exposing the planner as tools.

Tool outputs are short text: summary and metrics, never raw coordinates.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from . import export as export_mod
from .config import get_settings
from . import nature
from .garmin import MANUAL_STEPS, upload_course
from .models import Preferences, Route
from .routing import ORSClient, ORSError, plan_candidates
from .scoring import rank, summarize
from .store import RouteStore


# stdout belongs to the MCP protocol; log to stderr only.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


mcp = MCPServer(
    "trailplanner",
    instructions=(
        "Plans running loops from a start point. Call plan_loop first; it returns ranked candidates "
        "with ids. Preferences are 0..1 (0.5 = neutral). Then export_route or send_to_garmin with an id."
    ),
)


_store: RouteStore | None = None
_client: ORSClient | None = None
_nature_installed = False


def store() -> RouteStore:
    global _store
    if _store is None:
        _store = RouteStore(get_settings().routes_dir)
    return _store


def ors() -> ORSClient:
    global _client
    if _client is None:
        s = get_settings()
        _client = ORSClient(s.ors_api_key or "", geocode_country=s.geocode_country,
                            green_quiet=s.ors_green_quiet)
    return _client


def ensure_nature() -> None:
    """Swap in the OSM/Overpass nature scorer once (cache in output/cache/overpass)."""
    global _nature_installed
    if not _nature_installed:
        nature.install(get_settings().output_dir / "cache" / "overpass")
        _nature_installed = True


def _line(route: Route, rank_no: int | None = None) -> str:
    prefix = f"{rank_no}. " if rank_no else ""
    return f"{prefix}[{route.id}] {summarize(route)}"


@mcp.tool()
def plan_loop(
    start: str,
    distance_km: float,
    flatness: float = 0.5,
    trail_preference: float = 0.5,
    nature_preference: float = 0.5,
    candidates: int = 3,
) -> str:
    """Plan running loops that start and end at `start` and rank them by preference.

    Args:
        start: Address or place ("Uster Bahnhof") or "lat,lon" ("47.35,8.72").
        distance_km: Target loop length in km (1-100).
        flatness: 1 = as flat as possible, 0 = seek hills, 0.5 = neutral.
        trail_preference: Target share of unpaved/trail surface (1 = all trail, 0 = all asphalt).
        nature_preference: How much forest/park/water and quiet away from busy roads matters (0-1).
        candidates: How many alternative loops to generate (1-5). Each costs one ORS request.
    """
    try:
        prefs = Preferences(flatness=flatness, trail_preference=trail_preference,
                            nature_preference=nature_preference)
        client = ors()
        lat, lon, label = client.resolve_start(start)
        routes = plan_candidates(client, (lat, lon), distance_km, prefs, candidates=candidates,
                                 start_label=label)
    except (ORSError, ValueError) as exc:
        return f"Error: {exc}"
    ensure_nature()
    ranked = rank(routes, prefs)
    for r in ranked:
        store().add(r)
    where = label or f"{lat:.5f},{lon:.5f}"
    lines = [f"Start: {where}. {len(ranked)} loop(s), best first:"]
    lines += [_line(r, i) for i, r in enumerate(ranked, 1)]
    best = ranked[0]
    lines.append(f"Score parts for best: {best.metrics['score_breakdown']} (0-100 each).")
    if best.metrics.get("nature_note"):
        lines.append(f"Note: nature was not scored: {best.metrics['nature_note']}.")
    elif str(best.metrics.get("nature_source")).startswith("osm"):
        lines.append("Green/quiet measured from OpenStreetMap (Overpass).")
    lines.append("Next: export_route(route_id, 'gpx'|'fit'|'both') or send_to_garmin(route_id).")
    return "\n".join(lines)


@mcp.tool()
def list_routes(limit: int = 10) -> str:
    """List recently planned routes (id, distance, climb, surface, score)."""
    routes = store().all(limit=max(1, min(limit, 50)))
    if not routes:
        return "No routes yet. Use plan_loop first."
    return "\n".join(_line(r) for r in routes)


@mcp.tool()
def export_route(route_id: str, format: str = "both") -> str:
    """Write a route to the output folder as GPX, FIT course, or both.

    Args:
        route_id: Id from plan_loop / list_routes.
        format: "gpx", "fit" or "both".
    """
    try:
        route = store().get(route_id)
        paths = export_mod.export(route, format, get_settings().output_dir)
    except (KeyError, ValueError) as exc:
        return f"Error: {exc}"
    store().save(route)
    files = "\n".join(str(p) for p in paths)
    return f"Exported {summarize(route)}:\n{files}\n{MANUAL_STEPS}"


@mcp.tool()
def send_to_garmin(route_id: str) -> str:
    """Create the route as a course in Garmin Connect (unofficial API, optional).

    Falls back to exported files plus manual import steps if anything fails.
    """
    try:
        route = store().get(route_id)
    except KeyError as exc:
        return f"Error: {exc}"
    settings = get_settings()
    export_mod.export(route, "both", settings.output_dir)
    store().save(route)
    result = upload_course(Path(route.files["gpx"]), export_mod.course_name(route), settings)
    if result.ok:
        return result.message
    return f"{result.message}\nFIT file: {route.files['fit']}"


def main() -> None:
    parser = argparse.ArgumentParser(description="trailplanner MCP server")
    parser.add_argument("--http", action="store_true",
                        help="serve streamable HTTP instead of stdio (for ChatGPT / remote clients)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.http:
        mcp.run("streamable-http", host=args.host, port=args.port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
