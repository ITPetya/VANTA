"""FastAPI application entry points.

There are two separate apps, served by two separate listeners (see docs/SERVER-SETUP.md):

* ``internal_app`` only contains ``/internal/...`` and is bound to 127.0.0.1 on the host.
* ``public_app`` only contains the signed ``/v1/...`` endpoints and is bound to the Tailscale
  address. Internal paths do not exist there at all, so they cannot be reached by mistake.
"""

from fastapi import APIRouter, FastAPI

from server.api.app_status import router as app_status_router
from server.api.devices import router as devices_router
from server.api.health import router as health_router
from server.api.public import router as public_router
from server.api.status import router as status_router
from server.api.uploads import router as uploads_router

INTERNAL_ROUTERS: tuple[APIRouter, ...] = (health_router, status_router, devices_router)
PUBLIC_ROUTERS: tuple[APIRouter, ...] = (public_router, uploads_router, app_status_router)


def _build(routers: tuple[APIRouter, ...]) -> FastAPI:
    # Interactive docs and OpenAPI are disabled: no debug endpoints.
    app = FastAPI(title="VANTA", docs_url=None, redoc_url=None, openapi_url=None)
    for router in routers:
        app.include_router(router)
    return app


def create_internal_app() -> FastAPI:
    """App with internal endpoints only (never exposed beyond the host)."""
    return _build(INTERNAL_ROUTERS)


def create_public_app() -> FastAPI:
    """App with the signed public endpoints only."""
    return _build(PUBLIC_ROUTERS)


def create_app() -> FastAPI:
    """Both router sets in one app. Only for tests, never served."""
    return _build(INTERNAL_ROUTERS + PUBLIC_ROUTERS)


app = create_internal_app()
public_app = create_public_app()
