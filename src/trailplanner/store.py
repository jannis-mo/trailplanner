"""Tiny route store: in memory plus JSON files in output/routes/ so routes
survive a server restart (Claude Desktop restarts servers often)."""

from __future__ import annotations

from pathlib import Path

from .models import Route


class RouteStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self._routes: dict[str, Route] = {}

    def add(self, route: Route) -> Route:
        self._routes[route.id] = route
        route.save(self.directory)
        return route

    def save(self, route: Route) -> None:
        route.save(self.directory)

    def get(self, route_id: str) -> Route:
        route_id = route_id.strip()
        if route_id in self._routes:
            return self._routes[route_id]
        path = self.directory / f"{route_id}.json"
        if path.is_file():
            route = Route.load(path)
            self._routes[route_id] = route
            return route
        raise KeyError(f"Unknown route id {route_id!r}. Use list_routes to see available ids.")

    def all(self, limit: int = 20) -> list[Route]:
        if self.directory.is_dir():
            files = sorted(self.directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for path in files[:limit]:
                if path.stem not in self._routes:
                    try:
                        self._routes[path.stem] = Route.load(path)
                    except Exception:
                        continue
            ordered = [self._routes[p.stem] for p in files[:limit] if p.stem in self._routes]
            return ordered
        return list(self._routes.values())[:limit]
