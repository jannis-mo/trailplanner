"""Export routes as GPX track and Garmin FIT course files."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import gpxpy
import gpxpy.gpx

from .models import Route, segment_lengths

DEFAULT_PACE_S_PER_KM = 360  # 6:00 min/km, only used for the course's virtual timestamps
FORMATS = ("gpx", "fit")


def _slug(route: Route) -> str:
    label = route.start_label or "loop"
    label = re.sub(r"[^A-Za-z0-9]+", "-", label.split(",")[0]).strip("-").lower()[:30] or "loop"
    return f"{label}-{route.distance_m / 1000:.1f}km-{route.id}"


def _place_label(label: str | None) -> str | None:
    """Short place name from a geocoder label: "Uster West, Uster, ZH, Switzerland" -> "Uster"."""
    if not label:
        return None
    parts = [p.strip() for p in label.split(",") if p.strip()]
    if not parts:
        return None
    # Pelias labels are "name, locality, region, country"; the locality is the better course
    # name when the first part is a station or a quarter. A town itself is labelled
    # "locality, region, country": there the first part is the name ("Stein am Rhein, SH,
    # Switzerland" must not become "SH").
    region_code = len(parts) == 3 and len(parts[1]) <= 3 and parts[1].isupper()
    return (parts[1] if len(parts) >= 3 and not region_code else parts[0])[:16]


def _place(route: Route) -> str:
    return _place_label(route.start_label) or ("Route" if route.waypoints else "Loop")


def auto_name(route: Route) -> str:
    """Descriptive course name, e.g. "Uster 8.0k flat trail" (fits Garmin's list view)."""
    m = route.metrics or {}
    place = _place(route)
    if route.waypoints and not route.loop:
        end = _place_label(route.waypoints[-1].get("label"))
        if end and end != place:
            place = f"{place[:12]}-{end[:12]}"
    words = [place, f"{route.distance_m / 1000:.1f}k"]
    gain = m.get("gain_per_km")
    if gain is not None:
        words.append("flat" if gain < 10 else "hilly" if gain > 25 else "")
    trail = m.get("trail_pct")
    if trail is not None:
        words.append("trail" if trail >= 60 else "road" if trail <= 25 else "")
    green = m.get("green_pct")
    if green is not None and green >= 60:
        words.append("green")
    return " ".join(w for w in words if w)


def course_name(route: Route) -> str:
    """Name used in GPX/FIT and Garmin Connect: the user's title or the auto name."""
    return (route.title or auto_name(route))[:40]


# --------------------------------------------------------------------------- GPX
def to_gpx(route: Route) -> str:
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "trailplanner"
    track = gpxpy.gpx.GPXTrack(name=course_name(route))
    track.type = {"bike": "cycling", "hike": "hiking"}.get(route.sport, "running")
    gpx.tracks.append(track)
    seg = gpxpy.gpx.GPXTrackSegment()
    track.segments.append(seg)
    for lat, lon, ele in route.coords:
        seg.points.append(gpxpy.gpx.GPXTrackPoint(lat, lon, elevation=ele))
    return gpx.to_xml(version="1.1")


def write_gpx(route: Route, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{_slug(route)}.gpx"
    path.write_text(to_gpx(route), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- FIT course
def to_fit_bytes(route: Route, *, pace_s_per_km: float = DEFAULT_PACE_S_PER_KM,
                 now: dt.datetime | None = None) -> bytes:
    """Build a FIT *course* file (file_id, course, lap, event, records, event).

    This follows the message layout of Garmin's course examples; Edge and
    Forerunner/Fenix watches accept it via USB (GARMIN/NewFiles) or Connect.
    """
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.course_message import CourseMessage
    from fit_tool.profile.messages.event_message import EventMessage
    from fit_tool.profile.messages.file_id_message import FileIdMessage
    from fit_tool.profile.messages.lap_message import LapMessage
    from fit_tool.profile.messages.record_message import RecordMessage
    from fit_tool.profile.profile_type import (
        Event,
        EventType,
        FileType,
        Manufacturer,
        Sport,
    )

    if len(route.coords) < 2:
        raise ValueError("Route needs at least two points for a FIT course")

    now = now or dt.datetime.now(dt.timezone.utc)
    start_ms = round(now.timestamp() * 1000)

    lengths = segment_lengths(route.coords)
    cumulative = [0.0]
    for length in lengths:
        cumulative.append(cumulative[-1] + length)
    total_m = cumulative[-1]
    ms_per_m = pace_s_per_km  # s/km == ms/m
    end_ms = start_ms + round(total_m * ms_per_m)

    builder = FitFileBuilder(auto_define=True, min_string_size=50)

    file_id = FileIdMessage()
    file_id.type = FileType.COURSE
    file_id.manufacturer = Manufacturer.DEVELOPMENT.value
    file_id.product = 0
    file_id.time_created = start_ms
    file_id.serial_number = int(route.id, 16) if re.fullmatch(r"[0-9a-f]{1,8}", route.id) else 1
    builder.add(file_id)

    course = CourseMessage()
    course.course_name = course_name(route)
    course.sport = {"bike": Sport.CYCLING, "hike": Sport.HIKING}.get(route.sport, Sport.RUNNING)
    builder.add(course)

    first, last = route.coords[0], route.coords[-1]
    lap = LapMessage()
    lap.timestamp = start_ms
    lap.start_time = start_ms
    lap.total_elapsed_time = (end_ms - start_ms) / 1000
    lap.total_timer_time = (end_ms - start_ms) / 1000
    lap.start_position_lat = first[0]
    lap.start_position_long = first[1]
    lap.end_position_lat = last[0]
    lap.end_position_long = last[1]
    lap.total_distance = total_m
    lap.total_ascent = round(route.ascent_m)
    lap.total_descent = round(route.descent_m)
    builder.add(lap)

    start_event = EventMessage()
    start_event.event = Event.TIMER
    start_event.event_type = EventType.START
    start_event.timestamp = start_ms
    builder.add(start_event)

    records = []
    for (lat, lon, ele), dist in zip(route.coords, cumulative):
        rec = RecordMessage()
        rec.timestamp = start_ms + round(dist * ms_per_m)
        rec.position_lat = lat
        rec.position_long = lon
        rec.distance = dist
        if ele is not None:
            rec.altitude = ele
        records.append(rec)
    builder.add_all(records)

    stop_event = EventMessage()
    stop_event.event = Event.TIMER
    stop_event.event_type = EventType.STOP_ALL
    stop_event.timestamp = end_ms
    builder.add(stop_event)

    return builder.build().to_bytes()


def write_fit(route: Route, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{_slug(route)}.fit"
    path.write_bytes(to_fit_bytes(route))
    return path


def export(route: Route, fmt: str, out_dir: Path) -> list[Path]:
    """Export as "gpx", "fit" or "both". Records paths on route.files."""
    fmt = fmt.lower().strip()
    wanted = FORMATS if fmt == "both" else (fmt,)
    if any(f not in FORMATS for f in wanted):
        raise ValueError(f"format must be one of: gpx, fit, both (got {fmt!r})")
    paths = []
    for f in wanted:
        path = write_gpx(route, out_dir) if f == "gpx" else write_fit(route, out_dir)
        route.files[f] = str(path)
        paths.append(path)
    return paths
