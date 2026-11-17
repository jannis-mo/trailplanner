import gpxpy
import pytest
from fit_tool.fit_file import FitFile
from fit_tool.profile.messages.course_message import CourseMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.profile_type import FileType, Sport

from trailplanner.export import export, to_gpx
from trailplanner.models import Route


def test_gpx_roundtrip(route):
    gpx = gpxpy.parse(to_gpx(route))
    points = gpx.tracks[0].segments[0].points
    assert len(points) == len(route.coords)
    assert points[0].latitude == pytest.approx(route.coords[0][0])
    assert points[10].elevation == pytest.approx(720)
    assert gpx.tracks[0].type == "running"


def test_fit_course_is_decodable(route, tmp_path):
    (path,) = export(route, "fit", tmp_path)
    assert path.suffix == ".fit" and route.files["fit"] == str(path)
    fit = FitFile.from_file(str(path))
    messages = [r.message for r in fit.records]
    file_id = next(m for m in messages if isinstance(m, FileIdMessage))
    assert file_id.type == FileType.COURSE.value
    course = next(m for m in messages if isinstance(m, CourseMessage))
    assert course.sport == Sport.RUNNING.value
    assert course.course_name.startswith("Zürich 5.0k")  # "Uetliberg, Zürich, Switzerland" -> locality
    records = [m for m in messages if isinstance(m, RecordMessage)]
    assert len(records) == len(route.coords)
    assert records[0].position_lat == pytest.approx(route.coords[0][0], abs=1e-5)
    assert records[-1].distance == pytest.approx(5000, rel=0.02)
    assert records[10].altitude == pytest.approx(720, abs=1)


def test_export_both(route, tmp_path):
    paths = export(route, "both", tmp_path)
    assert sorted(p.suffix for p in paths) == [".fit", ".gpx"]


def test_export_rejects_unknown_format(route, tmp_path):
    with pytest.raises(ValueError):
        export(route, "kml", tmp_path)


def test_route_json_roundtrip(route, tmp_path):
    path = route.save(tmp_path)
    again = Route.load(path)
    assert again.coords == route.coords
    assert again.start == route.start


def test_course_name_uses_the_town_not_the_canton():
    from trailplanner.export import _place_label

    assert _place_label("Stein am Rhein, SH, Switzerland") == "Stein am Rhein"
    assert _place_label("Uster West, Uster, ZH, Switzerland") == "Uster"
    assert _place_label("Konstanz, BW, Germany") == "Konstanz"
    assert _place_label("Chamonix, France") == "Chamonix"
    assert _place_label(None) is None
