"""Optional upload of a course to Garmin Connect.

Uses the unofficial ``garminconnect`` library (``pip install -e .[garmin]``).
Garmin can change its private API at any time, so every failure is turned
into a message that points at the exported file and the manual import steps.
Credentials are read from the environment and never logged or returned.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings

log = logging.getLogger(__name__)

MANUAL_STEPS = (
    "Manual import: Garmin Connect (web) -> Training & Planning -> Courses -> Import, choose the .gpx or .fit file; "
    "then send the course to your device. Or copy the .fit file over USB into the watch's GARMIN/NewFiles folder."
)


@dataclass
class UploadResult:
    ok: bool
    message: str
    course_id: int | None = None
    url: str | None = None


def _fallback(reason: str, file_path: Path) -> UploadResult:
    return UploadResult(False, f"Garmin upload failed: {reason}\nFile: {file_path}\n{MANUAL_STEPS}")


def _scrub(text: str, settings: Settings) -> str:
    for secret in (settings.garmin_password, settings.garmin_email):
        if secret:
            text = text.replace(secret, "***")
    return text[:300]


def _login(settings: Settings) -> Any:
    from garminconnect import Garmin

    settings.garmin_token_dir.mkdir(parents=True, exist_ok=True)
    client = Garmin(email=settings.garmin_email, password=settings.garmin_password)
    # Loads cached tokens if present, otherwise logs in and writes the cache.
    client.login(tokenstore=str(settings.garmin_token_dir))
    return client


def _haversine(a: dict, b: dict) -> float:
    r = 6371000.0
    p1, p2 = math.radians(a["latitude"]), math.radians(b["latitude"])
    dl = math.radians(b["longitude"] - a["longitude"])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _gpx_elevations(file_path: Path) -> list[float | None]:
    if file_path.suffix.lower() != ".gpx":
        return []
    try:
        import gpxpy

        with file_path.open(encoding="utf-8") as fh:
            gpx = gpxpy.parse(fh)
        return [p.elevation for t in gpx.tracks for s in t.segments for p in s.points]
    except Exception:  # elevation is a nice-to-have
        return []


# Garmin Connect activity type ids for courses
ACTIVITY_TYPE = {"run": 1, "bike": 2, "hike": 3}


def _complete_course(course: dict, file_path: Path, sport: str = "run") -> None:
    """Fill the fields Garmin's import leaves empty but course creation requires.

    Verified live (Nov 2026): the import endpoint returns ``activityTypePk``,
    coordinate systems, distance and start point as None, and saving such an
    object fails with HTTP 400. It also drops GPX elevations.
    """
    points = course.get("geoPoints") or []
    elevations = _gpx_elevations(file_path)
    if len(elevations) == len(points):
        for p, ele in zip(points, elevations):
            if p.get("elevation") is None:
                p["elevation"] = ele
    if not course.get("activityTypePk") or sport != "run":
        course["activityTypePk"] = ACTIVITY_TYPE.get(sport, 1)
    for key in ("coordinateSystem", "targetCoordinateSystem", "originalCoordinateSystem"):
        if not course.get(key):
            course[key] = "WGS84"
    if course.get("rulePK") is None:
        course["rulePK"] = 2  # private
    if course.get("sourceTypeId") is None:
        course["sourceTypeId"] = 3  # uploaded file
    if points:
        if not course.get("startPoint"):
            course["startPoint"] = points[0]
        if not course.get("distanceMeter"):
            course["distanceMeter"] = round(sum(_haversine(points[i], points[i + 1])
                                                for i in range(len(points) - 1)), 1)
        els = [p["elevation"] for p in points if p.get("elevation") is not None]
        if len(els) > 1 and course.get("elevationGainMeter") is None:
            course["elevationGainMeter"] = round(sum(max(0.0, b - a) for a, b in zip(els, els[1:])), 1)
            course["elevationLossMeter"] = round(sum(max(0.0, a - b) for a, b in zip(els, els[1:])), 1)


def upload_course(file_path: Path, name: str, settings: Settings, *, client: Any = None,
                  sport: str = "run") -> UploadResult:
    """Import ``file_path`` (GPX preferred) as a running, cycling or hiking course in Garmin Connect."""
    if client is None:
        try:
            import garminconnect  # noqa: F401
        except ImportError:
            return _fallback("the optional 'garminconnect' package is not installed "
                             "(run: pip install -e .[garmin]).", file_path)
        has_tokens = settings.garmin_token_dir.is_dir() and any(settings.garmin_token_dir.iterdir())
        if not has_tokens and not (settings.garmin_email and settings.garmin_password):
            return _fallback("GARMIN_EMAIL / GARMIN_PASSWORD are not set in .env.", file_path)
        try:
            client = _login(settings)
        except Exception as exc:  # library raises several custom types
            log.warning("Garmin login failed: %s", type(exc).__name__)
            return _fallback(f"login failed ({type(exc).__name__}: {_scrub(str(exc), settings)}). "
                             "Accounts with 2FA are not supported.", file_path)

    try:
        imported = client.import_course(str(file_path))
    except Exception as exc:
        return _fallback(f"course import was rejected ({type(exc).__name__}: {_scrub(str(exc), settings)}).", file_path)

    course = imported.json() if hasattr(imported, "json") else imported
    if not isinstance(course, dict):
        return _fallback("unexpected response from the course import endpoint.", file_path)

    course_id = course.get("courseId")
    if not course_id:
        # The import endpoint parses the file; saving is a second call.
        course["courseName"] = name
        _complete_course(course, file_path, sport)
        try:
            saved = client.create_course(course)
            saved = saved.json() if hasattr(saved, "json") else saved
            course_id = saved.get("courseId") if isinstance(saved, dict) else None
        except Exception as exc:
            return _fallback(f"saving the course failed ({type(exc).__name__}: {_scrub(str(exc), settings)}).",
                             file_path)
    if not course_id:
        return _fallback("Garmin did not return a course id.", file_path)

    url = f"https://connect.garmin.com/modern/course/{course_id}"
    return UploadResult(True, f"Course '{name}' created in Garmin Connect: {url}\n"
                              "Open it there and use 'Send to Device' (or sync the watch).", int(course_id), url)
