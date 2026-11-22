"""Local web app (FastAPI): the map UI at ``/`` and the JSON API under ``/api``.

Mirrors the MCP tools on top of the same :class:`~trailplanner.service.TrailService`.
Binds to 127.0.0.1 by default. Set a password and allowed hosts before you
expose the app through an HTTPS reverse proxy.

    trailplanner-web                 # http://127.0.0.1:8000, docs at /docs
    trailplanner-web --port 8080
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import get_settings
from .nature_index import available_indexes
from .security import LOOPBACK_HOSTS, Guard, is_loopback
from .service import NotFoundError, ServiceError, TrailService, UnavailableError

log = logging.getLogger(__name__)


class PlanRequest(BaseModel):
    start: str = Field(..., max_length=200, description='Address or "lat,lon"', examples=["Uster Bahnhof"])
    distance_km: float | None = Field(None, ge=1, le=250)
    sport: Literal["run", "bike", "hike"] = "run"
    duration_h: float | None = Field(None, ge=0.25, le=24, description="Hikes: plan by time instead of distance (multi-day: the total)")
    flatness: float = Field(0.5, ge=0, le=1)
    trail_preference: float = Field(0.5, ge=0, le=1)
    nature_preference: float = Field(0.5, ge=0, le=1)
    candidates: int = Field(3, ge=1, le=5)
    avoid_repeats: bool = False
    region: str | None = Field(None, max_length=80)
    tags: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=20)
    start_label: str | None = Field(None, max_length=200,
                                    description="Display name for a 'lat,lon' start, e.g. a picked place")
    shapes: list[Literal["loop", "out-and-back", "lollipop"]] = Field(
        default_factory=lambda: ["loop", "out-and-back", "lollipop"],
        description="Route shapes to plan; out-and-back and lollipop need the offline trail index")


class Waypoint(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)
    label: str | None = Field(None, max_length=200)
    turn: bool = Field(False, description="return_mode=mirror: the outbound stem ends here (lollipop)")


class CustomRouteRequest(BaseModel):
    waypoints: list[Waypoint] = Field(..., min_length=2, max_length=25,
                                      description="Stops in order; for a loop do not repeat the start")
    loop: bool = True
    return_mode: Literal["loop", "none", "mirror"] | None = Field(
        None, description="loop: back to the first stop; none: end at the last; mirror: same way back. "
                          "Default from `loop`.")
    flatness: float = Field(0.5, ge=0, le=1)
    trail_preference: float = Field(0.5, ge=0, le=1)
    nature_preference: float = Field(0.5, ge=0, le=1)
    avoid_repeats: bool = False
    replace_id: str | None = Field(None, max_length=32, description="Library route to update in place (an edit)")
    snap_to_trails: bool = Field(False, description="Move stops (not the start) onto trails within 60 m first")
    sport: Literal["run", "bike", "hike"] = "run"
    region: str | None = Field(None, max_length=80)
    tags: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=20)


class RouteUpdate(BaseModel):
    status: Literal["favorite", "one-off", "unmarked"] | None = None
    name: str | None = Field(None, max_length=80)
    tags: list[Annotated[str, Field(max_length=40)]] | None = Field(None, max_length=20)
    region: str | None = Field(None, max_length=80)


class GarminRequest(BaseModel):
    force: bool = False


class ChatRequest(BaseModel):
    messages: list[dict[str, Any]] = Field(..., max_length=60,
                                           description="Conversation so far: [{role, content}, ...]")


STATIC_DIR = Path(__file__).parent / "static"


def create_app(service: TrailService | None = None, *, chat: Any = None,
               allowed_hosts: Sequence[str] | None = LOOPBACK_HOSTS, password: str | None = None,
               user: str = "trailplanner") -> FastAPI:
    """``allowed_hosts``: Host names the app answers to (None = any; the default is this
    computer only). ``password``: require HTTP Basic sign-in (use it whenever the app is
    reachable from other machines, and only over HTTPS)."""
    app = FastAPI(title="trailplanner", version=__version__,
                  description="Plan running loops, keep a route library, export GPX/FIT, send to Garmin.")
    app.add_middleware(Guard, allowed_hosts=allowed_hosts, password=password, user=user)
    state: dict[str, Any] = {"service": service, "chat": chat}

    def svc() -> TrailService:
        if state["service"] is None:
            state["service"] = TrailService()
        return state["service"]

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except NotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except UnavailableError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ServiceError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.exception_handler(Exception)
    async def unexpected(request, exc):  # a bug or an upstream surprise: say so in JSON, keep serving
        log.exception("Unhandled error in %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={
            "detail": f"Something went wrong on the server ({type(exc).__name__}). The server log has the details."})

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def revalidate_static(request, call_next):
        # the UI is small: always revalidate (ETag) so a phone never runs a stale app.js
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/api/health/live", include_in_schema=False)
    def live() -> dict[str, bool]:
        """For uptime checks and the reverse proxy: says nothing about the setup, needs no sign-in."""
        return {"ok": True}

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        s = svc().settings
        return {
            "ok": True,
            "version": __version__,
            "ors_key": bool(s.ors_api_key),
            "garmin_credentials": bool(s.garmin_email and s.garmin_password) or s.garmin_token_dir.is_dir(),
            "nature_indexes": [{"region": i.region, "bbox": i.bbox} for i in available_indexes(s.home)],
            "places_indexes": svc().mapdata.regions(),
            "library_routes": svc().library.count(),
            "chat": state["chat"] is not None,
        }

    @app.get("/api/geocode")
    def geocode(q: str = Query(..., min_length=2)) -> dict[str, Any]:
        return call(svc().geocode, q)

    @app.get("/api/places")
    def places(q: str = Query(..., min_length=2), limit: int = Query(5, ge=1, le=10),
               near: str | None = None) -> dict[str, Any]:
        return {"results": call(svc().places, q, limit=limit, near=near)}

    @app.get("/api/reverse")
    def reverse(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)) -> dict[str, Any]:
        return call(svc().reverse, lat, lon)

    @app.get("/api/mapdata/{layer}")
    def mapdata(layer: Literal["sights", "amenities", "huts", "lit"],
                bbox: str = Query(..., description="west,south,east,north", examples=["8.82,47.64,8.90,47.68"]),
                lang: str = Query("en", min_length=2, max_length=5)) -> dict[str, Any]:
        """Optional map layers: sights and nice places, toilets / drinking water, huts and food, lit ways."""
        return call(svc().map_layer, layer, bbox, lang=lang.split("-")[0].lower())

    @app.get("/api/snow")
    def snow(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)) -> dict[str, Any]:
        """Snow depth measured near a place (MeteoSwiss, Switzerland) and the estimated snow line."""
        return call(svc().snow_near, lat, lon)

    @app.post("/api/plan")
    def plan(req: PlanRequest) -> dict[str, Any]:
        return call(svc().plan, req.start, req.distance_km, flatness=req.flatness,
                    trail_preference=req.trail_preference, nature_preference=req.nature_preference,
                    candidates=req.candidates, avoid_repeats=req.avoid_repeats, region=req.region, tags=req.tags,
                    start_label=req.start_label, shapes=req.shapes, sport=req.sport, duration_h=req.duration_h)

    @app.post("/api/route")
    def custom_route(req: CustomRouteRequest) -> dict[str, Any]:
        return call(svc().route, [w.model_dump() for w in req.waypoints], loop=req.loop, flatness=req.flatness,
                    trail_preference=req.trail_preference, nature_preference=req.nature_preference,
                    avoid_repeats=req.avoid_repeats, replace_id=req.replace_id, region=req.region, tags=req.tags,
                    return_mode=req.return_mode, snap_to_trails=req.snap_to_trails, sport=req.sport)

    @app.get("/api/routes")
    def routes(query: str | None = None, status: Literal["favorite", "one-off", "unmarked"] | None = None,
               tag: str | None = None, region: str | None = None, near: str | None = None,
               radius_km: float = Query(10.0, gt=0, le=200), limit: int = Query(20, ge=1, le=200),
               garmin: bool | None = None) -> list[dict[str, Any]]:
        return call(svc().search, text=query, status=status, tag=tag, region=region, near=near,
                    radius_km=radius_km, limit=limit, garmin=garmin)

    @app.get("/api/routes/{route_id}")
    def route(route_id: str) -> dict[str, Any]:
        return call(svc().get, route_id)

    @app.get("/api/routes/{route_id}/geojson")
    def route_geojson(route_id: str) -> dict[str, Any]:
        return call(svc().geojson, route_id)

    @app.get("/api/routes/{route_id}/stages")
    def route_stages(route_id: str, days: int = Query(2, ge=2, le=14)) -> dict[str, Any]:
        """A multi-day hike: day stages that end at mountain huts or youth hostels."""
        return call(svc().stages, route_id, days)

    @app.patch("/api/routes/{route_id}")
    def update_route(route_id: str, req: RouteUpdate) -> dict[str, Any]:
        return call(svc().update, route_id, status=req.status, name=req.name, tags=req.tags, region=req.region)

    @app.delete("/api/routes/{route_id}")
    def delete_route(route_id: str) -> dict[str, Any]:
        call(svc().delete, route_id)
        return {"deleted": route_id}

    @app.get("/api/routes/{route_id}/export/{fmt}")
    def export(route_id: str, fmt: Literal["gpx", "fit"]) -> FileResponse:
        (path,) = call(svc().export, route_id, fmt)
        media = "application/gpx+xml" if fmt == "gpx" else "application/vnd.ant.fit"
        return FileResponse(path, media_type=media, filename=Path(path).name)

    @app.post("/api/routes/{route_id}/garmin")
    def garmin(route_id: str, req: GarminRequest | None = None) -> dict[str, Any]:
        return call(svc().send_to_garmin, route_id, force=bool(req and req.force))

    @app.post("/api/chat")
    def chat_endpoint(req: ChatRequest) -> dict[str, Any]:
        if state["chat"] is None:
            raise HTTPException(404, "Chat add-on is disabled. See README: Experimental chat via Codex login.")
        try:
            return state["chat"].run(req.messages)
        except ServiceError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:  # backend / auth problems: report, don't crash the server
            log.warning("chat failed: %s", type(exc).__name__)
            raise HTTPException(502, f"The chat backend failed ({type(exc).__name__}).") from exc

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="trailplanner web app")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default: this computer only)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--chat", action="store_true",
                        help="enable the EXPERIMENTAL chat add-on that reuses your Codex/ChatGPT login")
    parser.add_argument("--no-password", action="store_true",
                        help="allow other machines to use the app without signing in (trusted home network only)")
    parser.add_argument("--proxy-headers", action="store_true",
                        help="trust X-Forwarded-* from a reverse proxy on this machine (Caddy, nginx)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    settings = get_settings()
    password = os.getenv("TRAILPLANNER_PASSWORD") or None
    user = os.getenv("TRAILPLANNER_USER") or "trailplanner"
    hosts_env = [h.strip() for h in os.getenv("TRAILPLANNER_ALLOWED_HOSTS", "").split(",") if h.strip()]
    local_only = is_loopback(args.host) and all(is_loopback(host) for host in hosts_env)
    if password and len(password) < 12:
        parser.error("TRAILPLANNER_PASSWORD is too short: use at least 12 characters.")
    if not local_only and not password and not args.no_password:
        parser.error(
            "Refusing to serve non-local clients without a password: anyone who can reach this machine could "
            "plan routes with your ORS key and upload to your Garmin account.\n"
            "Set TRAILPLANNER_PASSWORD in .env (12+ characters), or pass --no-password on a trusted home network.")
    if args.chat and not local_only:
        parser.error("--chat uses your personal ChatGPT login and only runs on this computer (127.0.0.1).")
    # behind a reverse proxy the app listens on 127.0.0.1 but is addressed by its public name
    allowed = [*LOOPBACK_HOSTS, *hosts_env] if (is_loopback(args.host) or hosts_env) else None
    if not local_only and not password:
        log.warning("Listening on %s WITHOUT a password. Use this on a trusted home network only.", args.host)

    service = TrailService(settings)
    chat = None
    if args.chat:
        from .chat import CodexChat

        chat = CodexChat(service)
    app = create_app(service, chat=chat, allowed_hosts=allowed, password=password, user=user)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=args.proxy_headers,
                forwarded_allow_ips="127.0.0.1" if args.proxy_headers else None, server_header=False)


if __name__ == "__main__":
    main()
