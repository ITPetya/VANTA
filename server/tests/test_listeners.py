"""The public listener must not contain internal paths; the internal one no public paths."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.api.main import create_internal_app, create_public_app


def _paths(app: FastAPI) -> list[str]:
    # openapi() still works with the public openapi_url disabled and is independent of how
    # FastAPI stores included routers internally.
    return list(app.openapi()["paths"])


def test_public_app_has_no_internal_routes() -> None:
    paths = _paths(create_public_app(allow_registration=False))
    assert paths
    assert not [p for p in paths if p.startswith("/internal")]
    assert all(p.startswith("/v1/") for p in paths)


def test_internal_app_has_no_public_routes() -> None:
    paths = _paths(create_internal_app())
    assert paths
    assert all(p.startswith("/internal/") for p in paths)


def test_internal_paths_not_reachable_on_public_app() -> None:
    client = TestClient(create_public_app(allow_registration=False))
    assert client.get("/internal/health").status_code == 404
    assert client.get("/internal/status").status_code == 404
    assert client.post("/internal/devices/register", json={}).status_code == 404
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_public_paths_not_reachable_on_internal_app() -> None:
    client = TestClient(create_internal_app())
    assert client.get("/v1/ping").status_code == 404
    assert client.get("/v1/status").status_code == 404


def test_registration_on_public_app_only_when_allowed() -> None:
    paths = _paths(create_public_app(allow_registration=True))
    assert "/internal/devices/register" in paths
    # Nothing else from the internal side is added.
    internal = [p for p in paths if p.startswith("/internal")]
    assert internal == ["/internal/devices/register"]
    client = TestClient(create_public_app(allow_registration=True))
    assert client.get("/internal/health").status_code == 404
    assert client.get("/internal/status").status_code == 404
