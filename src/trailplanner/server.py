"""MCP server (stdio by default) exposing the planner as tools.

All logic lives in :mod:`trailplanner.service`; this module only turns its
dicts into short text (summary and metrics, never raw coordinates).
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from .garmin import MANUAL_STEPS
from .service import ServiceError, TrailService

# stdout belongs to the MCP protocol; log to stderr only.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

mcp = MCPServer(
    "trailplanner",
    instructions=(
        "Plans running loops from a start point and keeps a local route library. Call plan_loop first; "
        "it returns ranked candidates with ids. Preferences are 0..1 (0.5 = neutral). Use list_routes to "
        "find earlier routes, mark_route/rename_route/tag_route to organise them, export_route or "
        "send_to_garmin with an id."
    ),
)

_service: TrailService | None = None


def service() -> TrailService:
    global _service
    if _service is None:
        _service = TrailService()
    return _service


def metrics_text(m: dict[str, Any], score: float | None) -> str:
    parts = [f"{m.get('distance_km', 0):.1f} km", f"+{m.get('ascent_m', 0)} m"]
    for key, label in (("trail_pct", "trail"), ("green_pct", "green"), ("quiet_pct", "quiet"),
                       ("repeat_pct", "repeat")):
        if m.get(key) is not None:
            parts.append(f"{m[key]}% {label}")
    if score is not None:
        parts.append(f"score {score:.0f}")
    return ", ".join(parts)


def route_line(s: dict[str, Any], rank_no: int | None = None) -> str:
    prefix = f"{rank_no}. " if rank_no else ""
    flags = []
    if s.get("status"):
        flags.append(s["status"])
    if s.get("garmin"):
        flags.append("on Garmin")
    if s.get("tags"):
        flags.append("#" + " #".join(s["tags"]))
    if s.get("region"):
        flags.append(s["region"])
    extra = f" ({', '.join(flags)})" if flags else ""
    return f"{prefix}[{s['id']}] {s['name']}: {metrics_text(s['metrics'], s.get('score'))}{extra}"


def _error(exc: Exception) -> str:
    return f"Error: {exc}"


@mcp.tool()
def plan_loop(
    start: str,
    distance_km: float,
    flatness: float = 0.5,
    trail_preference: float = 0.5,
    nature_preference: float = 0.5,
    candidates: int = 3,
    avoid_repeats: bool = False,
    region: str | None = None,
    sport: str = "run",
    duration_h: float | None = None,
) -> str:
    """Plan loops that start and end at `start`, rank them and save them to the library.

    Args:
        start: Address or place ("Uster Bahnhof") or "lat,lon" ("47.35,8.72").
        distance_km: Target loop length in km (running 1-100, road bike up to 100: the ORS round-trip limit). For a hike
            planned by time pass 0 here and set duration_h.
        sport: "run" (default), "bike" (road bike: tarmac only) or "hike".
        duration_h: Hikes only: target walking time in hours instead of a distance.
        flatness: 1 = as flat as possible, 0 = seek hills, 0.5 = neutral.
        trail_preference: Target share of unpaved/trail surface (1 = all trail, 0 = all asphalt).
        nature_preference: How much forest/park/water and quiet away from busy roads matters (0-1).
        candidates: How many alternative loops to generate (1-5).
        avoid_repeats: Prefer loops that overlap little with favourite / one-off / Garmin routes nearby.
        region: Optional label to group routes, e.g. "Holidays Engadin".
    """
    try:
        result = service().plan(start, distance_km or None, flatness=flatness, trail_preference=trail_preference,
                                nature_preference=nature_preference, candidates=candidates,
                                avoid_repeats=avoid_repeats, region=region, sport=sport, duration_h=duration_h)
    except ServiceError as exc:
        return _error(exc)
    st = result["start"]
    where = st["label"] or f"{st['lat']:.5f},{st['lon']:.5f}"
    lines = [f"Start: {where}. {len(result['routes'])} loop(s), best first:"]
    lines += [route_line(s, i) for i, s in enumerate(result["routes"], 1)]
    lines.append(f"Score parts for best: {result['best_breakdown']} (0-100 each).")
    lines += result["notes"]
    lines.append("Next: export_route(id), send_to_garmin(id), mark_route(id, 'favorite'|'one-off').")
    return "\n".join(lines)


@mcp.tool()
def list_routes(query: str | None = None, status: str | None = None, tag: str | None = None,
                region: str | None = None, near: str | None = None, limit: int = 10) -> str:
    """List or search the route library, newest first.

    Args:
        query: Text in name, start, tags or region (or an exact id).
        status: "favorite", "one-off" or "unmarked".
        tag: Only routes with this tag.
        region: Only routes whose region contains this text.
        near: Address or "lat,lon"; only routes starting within 10 km.
        limit: Max rows (1-50).
    """
    try:
        rows = service().search(text=query, status=status, tag=tag, region=region, near=near,
                                limit=max(1, min(limit, 50)))
    except ServiceError as exc:
        return _error(exc)
    if not rows:
        return "No matching routes. Use plan_loop to create some."
    return "\n".join(route_line(s) for s in rows)


@mcp.tool()
def mark_route(route_id: str, status: str) -> str:
    """Mark a route as "favorite", "one-off" (ran it once, e.g. on holiday) or "unmarked".
    Marked routes count as known for avoid_repeats."""
    try:
        return "Updated: " + route_line(service().update(route_id, status=status))
    except ServiceError as exc:
        return _error(exc)


@mcp.tool()
def rename_route(route_id: str, name: str) -> str:
    """Give a route your own name (also used as the Garmin course name). Empty name = auto name."""
    try:
        return "Updated: " + route_line(service().update(route_id, name=name))
    except ServiceError as exc:
        return _error(exc)


@mcp.tool()
def tag_route(route_id: str, tags: list[str] | None = None, region: str | None = None) -> str:
    """Set a route's tags (replaces existing ones) and/or region label, e.g. tags=["holidays"]."""
    try:
        return "Updated: " + route_line(service().update(route_id, tags=tags, region=region))
    except ServiceError as exc:
        return _error(exc)


@mcp.tool()
def delete_route(route_id: str) -> str:
    """Delete a route from the library (exported files stay on disk). Cannot be undone."""
    try:
        service().delete(route_id)
    except ServiceError as exc:
        return _error(exc)
    return f"Deleted {route_id}."


@mcp.tool()
def export_route(route_id: str, format: str = "both") -> str:
    """Write a route to the output folder as GPX, FIT course, or both.

    Args:
        route_id: Id from plan_loop / list_routes.
        format: "gpx", "fit" or "both".
    """
    try:
        paths = service().export(route_id, format)
        summary = service().get(route_id)
    except ServiceError as exc:
        return _error(exc)
    files = "\n".join(str(p) for p in paths)
    return f"Exported {route_line(summary)}:\n{files}\n{MANUAL_STEPS}"


@mcp.tool()
def send_to_garmin(route_id: str, force: bool = False) -> str:
    """Create the route as a course in Garmin Connect (unofficial API, optional).

    Already-synced routes are not uploaded again unless force=True. Falls back to
    the exported files plus manual import steps if anything fails.
    """
    try:
        result = service().send_to_garmin(route_id, force=force)
    except ServiceError as exc:
        return _error(exc)
    if result["ok"]:
        return result["message"]
    fit = next((f for f in result["files"] if f.endswith(".fit")), "")
    return f"{result['message']}\nFIT file: {fit}"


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
