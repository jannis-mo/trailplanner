"""Plain data types shared by routing, scoring, export and the server."""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# (lat, lon, elevation_m or None)
Coord = tuple[float, float, float | None]


@dataclass
class Preferences:
    """User preferences, all 0..1. 0.5 means "don't care much".

    flatness:          1 = as flat as possible, 0 = as hilly as possible
    trail_preference:  target share of unpaved / trail surface (1 = all trail, 0 = all asphalt)
    nature_preference: how much green / quiet surroundings matter (0 = not at all)
    avoid_repeats:     penalise overlap with routes already in the library
    practical:         optional extra weights for future scorers, e.g. {"lit": 0.3}
    """

    flatness: float = 0.5
    trail_preference: float = 0.5
    nature_preference: float = 0.5
    avoid_repeats: bool = False
    practical: dict[str, float] = field(default_factory=dict)
    # "run", "bike" (road bike) or "hike": picks the routing profile (sports.py)
    sport: str = "run"

    def __post_init__(self) -> None:
        for name in ("flatness", "trail_preference", "nature_preference"):
            value = float(getattr(self, name))
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1, got {value}")
            setattr(self, name, value)


@dataclass
class Route:
    coords: list[Coord]
    distance_m: float
    ascent_m: float
    descent_m: float
    target_m: float
    start: tuple[float, float]
    seed: int = 0
    duration_s: float | None = None
    start_label: str | None = None
    # extra_info from ORS: {"surface": [[start_idx, end_idx, value], ...], ...}
    extras: dict[str, list[list[int]]] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:6])
    metrics: dict[str, Any] = field(default_factory=dict)
    score: float | None = None
    files: dict[str, str] = field(default_factory=dict)
    # green/quiet measured from OSM (nature.py): {"source": "osm", "green_pct": .., "quiet_pct": ..} or {"error": ..}
    nature: dict[str, Any] | None = None
    # share (0-100) of this route within ~25 m of known library routes (library.py)
    repeat_pct: int | None = None
    # user-facing name; also used as the Garmin course name. None -> auto name
    title: str | None = None
    created_at: str | None = None
    prefs: dict[str, Any] = field(default_factory=dict)
    # custom routes only: the stops the user placed, [{"lat", "lon", "label"}], in order
    # (for a loop the last stop is not repeated; ``loop`` says the route returns to the start)
    waypoints: list[dict[str, Any]] = field(default_factory=list)
    loop: bool = True
    # index into ``coords`` where each requested waypoint was reached (ORS way_points)
    waypoint_indices: list[int] = field(default_factory=list)
    # "loop", "out-and-back" or "lollipop" (custom routes: "a-to-b" when they end elsewhere)
    shape: str = "loop"
    # custom routes: "loop", "none" (ends at the last stop) or "mirror" (same way back)
    return_mode: str = "loop"
    # "run", "bike" (road bike) or "hike"
    sport: str = "run"

    @property
    def kind(self) -> str:
        return "custom" if self.waypoints else "loop"

    @property
    def name(self) -> str:
        where = self.start_label or f"{self.start[0]:.4f},{self.start[1]:.4f}"
        return f"{self.distance_m / 1000:.1f} km loop from {where}"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Route":
        data = dict(data)
        data["coords"] = [tuple(c) for c in data["coords"]]
        data["start"] = tuple(data["start"])
        return cls(**data)

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.id}.json"
        path.write_text(json.dumps(self.to_json()), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "Route":
        return cls.from_json(json.loads(path.read_text(encoding="utf-8")))


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def segment_lengths(coords: list[Coord]) -> list[float]:
    """Length in metres of each segment i -> i+1."""
    return [haversine_m(coords[i][:2], coords[i + 1][:2]) for i in range(len(coords) - 1)]
