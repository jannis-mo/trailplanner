"""Host, origin, password and header guards of the web app."""

import base64

import pytest
from fastapi.testclient import TestClient

from trailplanner.web import create_app


def basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def open_api(svc):
    return TestClient(create_app(svc))


def test_security_headers_on_every_response(open_api):
    r = open_api.get("/")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert open_api.get("/api/health").headers["referrer-policy"] == "no-referrer"
    assert "content-security-policy" not in open_api.get("/docs").headers  # Swagger needs its own scripts


def test_unknown_host_is_refused(svc):
    api = TestClient(create_app(svc))
    assert api.get("/api/health", headers={"Host": "evil.example"}).status_code == 400   # DNS rebinding
    assert api.get("/api/health", headers={"Host": "localhost:8000"}).status_code == 200
    public = TestClient(create_app(svc, allowed_hosts=["run.example.org"]))
    assert public.get("/api/health", headers={"Host": "run.example.org"}).status_code == 200
    assert public.get("/api/health", headers={"Host": "testserver"}).status_code == 400


def test_cross_site_writes_are_refused(open_api):
    body = {"status": "favorite"}
    # same origin, or no browser at all: allowed (404 = reached the handler)
    assert open_api.patch("/api/routes/nope", json=body).status_code == 404
    assert open_api.patch("/api/routes/nope", json=body, headers={"Origin": "http://testserver"}).status_code == 404
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
        assert open_api.patch("/api/routes/nope", json=body, headers=headers).status_code == 403
        assert open_api.delete("/api/routes/nope", headers=headers).status_code == 403
    # reading stays possible (the browser's same-origin policy protects the answer)
    assert open_api.get("/api/health", headers={"Origin": "https://evil.example"}).status_code == 200


def test_password_protects_everything_but_the_liveness_probe(svc):
    api = TestClient(create_app(svc, password="correct horse battery"))
    r = api.get("/")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert api.get("/api/health").status_code == 401
    assert api.get("/static/app.js").status_code == 401
    assert api.get("/api/health/live").json() == {"ok": True}
    assert api.get("/api/health", headers=basic("trailplanner", "wrong")).status_code == 401
    assert api.get("/api/health", headers=basic("someone", "correct horse battery")).status_code == 401
    assert api.get("/api/health", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert api.get("/api/health", headers=basic("trailplanner", "correct horse battery")).status_code == 200


def test_repeated_wrong_passwords_lock_the_client_out(svc):
    api = TestClient(create_app(svc, password="correct horse battery"))
    for _ in range(10):
        assert api.get("/api/health", headers=basic("trailplanner", "guess")).status_code == 401
    assert api.get("/api/health", headers=basic("trailplanner", "guess")).status_code == 429
    # even the right password has to wait
    assert api.get("/api/health", headers=basic("trailplanner", "correct horse battery")).status_code == 429


def test_oversized_inputs_are_rejected(open_api):
    assert open_api.patch("/api/routes/x", json={"name": "n" * 500}).status_code == 422
    assert open_api.post("/api/plan", json={"start": "s" * 5000, "distance_km": 5}).status_code == 422
    assert open_api.post("/api/plan", json={"start": "Uster", "distance_km": 5, "sport": "boat"}).status_code == 422
