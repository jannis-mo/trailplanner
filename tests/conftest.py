import json
from pathlib import Path

import pytest

from trailplanner.routing import parse_geojson_route

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def ors_response() -> dict:
    return json.loads((FIXTURES / "ors_round_trip.json").read_text(encoding="utf-8"))


@pytest.fixture
def route(ors_response):
    return parse_geojson_route(ors_response, start=(47.3500, 8.4900), target_m=5000, seed=7,
                               start_label="Uetliberg, Zürich, Switzerland")
