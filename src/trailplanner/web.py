"""Local web app (FastAPI): the map UI at ``/`` and the JSON API under ``/api``.

Mirrors the MCP tools on top of the same :class:`~trailplanner.service.TrailService`.
Binds to 127.0.0.1 by default: there is no authentication, and the API can
spend your ORS quota and upload to your Garmin account.

    trailplanner-web                 # http://127.0.0.1:8000, docs at /docs
    trailplanner-web --port 8080
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .nature_index import available_indexes
from .service import NotFoundError, ServiceError, TrailService, UnavailableError

log = logging.getLogger(__name__)


class PlanRequest(BaseModel):
    start: str = Field(..., description='Address or "lat,lon"', examples=["Uster Bahnhof"])
    distance_km: float = Field(..., ge=1, le=100)
    flatness: float = Field(0.5, ge=0, le=1)
    trail_preference: float = Field(0.5, ge=0, le=1)
    nature_preference: float = Field(0.5, ge=0, le=1)
    candidates: int = Field(3, ge=1, le=5)
    avoid_repeats: bool = False
    region: str | None = None
    tags: list[str] = Field(default_factory=list)
    start_label: str | None = Field(None, description="Display name for a 'lat,lon' start, e.g. a picked place")
    shapes: list[Literal["loop", "out-and-back", "lollipop"]] = Field(
        default_factory=lambda: ["loop", "out-and-back", "lollipop"],
        description="Route shapes to plan; out-and-back and lollipop need the offline trail index")


class Waypoint(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)
    label: str | None = None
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
    replace_id: str | None = Field(None, description="Library route to update in place (an edit)")
    snap_to_trails: bool = Field(False, description="Move stops (not the start) onto trails within 60 m first")
    region: str | None = None
    tags: list[str] = Field(default_factory=list)


class RouteUpdate(BaseModel):
    status: Literal["favorite", "one-off", "unmarked"] | None = None
    name: str | None = None
    tags: list[str] | None = None
    region: str | None = None


class GarminRequest(BaseModel):
    force: bool = False


class ChatRequest(BaseModel):
    messages: list[dict[str, Any]] = Field(..., description="Conversation so far: [{role, content}, ...]")


STATIC_DIR = Path(__file__).parent / "static"


def create_app(service: TrailService | None = None, *, chat: Any = None) -> FastAPI:
    app = FastAPI(title="trailplanner", version=__version__,
                  description="Plan running loops, keep a route library, export GPX/FIT, send to Garmin.")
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
    def mapdata(layer: Literal["sights", "amenities", "lit"],
                bbox: str = Query(..., description="west,south,east,north", examples=["8.82,47.64,8.90,47.68"]),
                lang: str = Query("en", min_length=2, max_length=5)) -> dict[str, Any]:
        """Optional map layers: sights and nice places, toilets / drinking water, lit ways."""
        return call(svc().map_layer, layer, bbox, lang=lang.split("-")[0].lower())

    @app.post("/api/plan")
    def plan(req: PlanRequest) -> dict[str, Any]:
        return call(svc().plan, req.start, req.distance_km, flatness=req.flatness,
                    trail_preference=req.trail_preference, nature_preference=req.nature_preference,
                    candidates=req.candidates, avoid_repeats=req.avoid_repeats, region=req.region, tags=req.tags,
                    start_label=req.start_label, shapes=req.shapes)

    @app.post("/api/route")
    def custom_route(req: CustomRouteRequest) -> dict[str, Any]:
        return call(svc().route, [w.model_dump() for w in req.waypoints], loop=req.loop, flatness=req.flatness,
                    trail_preference=req.trail_preference, nature_preference=req.nature_preference,
                    avoid_repeats=req.avoid_repeats, replace_id=req.replace_id, region=req.region, tags=req.tags,
                    return_mode=req.return_mode, snap_to_trails=req.snap_to_trails)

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
            raise HTTPException(502, str(exc)) from exc

    return app


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="trailplanner web API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--chat", action="store_true",
                        help="enable the EXPERIMENTAL chat add-on that reuses your Codex/ChatGPT login")
    args = parser.parse_args()
    if not _is_loopback(args.host):
        log.warning("Binding to %s: the API has no authentication. Anyone who can reach it can plan routes "
                    "with your ORS key and upload to your Garmin account.", args.host)
    service = TrailService()
    chat = None
    if args.chat:
        from .chat import CodexChat

        chat = CodexChat(service)
    uvicorn.run(create_app(service, chat=chat), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
