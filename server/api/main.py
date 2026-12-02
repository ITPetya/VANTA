"""FastAPI application entry points.

There are two separate apps, served by two separate listeners (see docs/SERVER-SETUP.md):

* ``internal_app`` only contains ``/internal/...`` and is bound to 127.0.0.1 on the host.
* ``public_app`` only contains the signed ``/v1/...`` endpoints (plus the one unsigned route
  ``/whoop/callback``, protected by a signed one-time state, see docs/QUELLEN.md) and is bound
  to the Tailscale address. Internal paths do not exist there at all, so they cannot be
  reached by mistake.
  Single exception: while ``VANTA_ALLOW_REGISTRATION`` is true, the device registration
  (protected by a one-time code) is offered there too, because the iPhone cannot reach the
  internal listener on 127.0.0.1.
"""

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from server.api.app_status import router as app_status_router
from server.api.assistant import router as assistant_router
from server.api.briefings import router as briefings_router
from server.api.calendar import router as calendar_router
from server.api.devices import router as devices_router
from server.api.feed import router as feed_router
from server.api.health import router as health_router
from server.api.important import router as important_router
from server.api.insights import router as insights_router
from server.api.interests import router as interests_router
from server.api.knowledge import router as knowledge_router
from server.api.lab import router as lab_router
from server.api.mail_cleanup import router as mail_cleanup_router
from server.api.mail_sort import router as mail_sort_router
from server.api.news import router as news_router
from server.api.public import router as public_router
from server.api.push import router as push_router
from server.api.search import router as search_router
from server.api.sources import router as sources_router
from server.api.status import router as status_router
from server.api.topics import router as topics_router
from server.api.uploads import router as uploads_router
from server.api.whoop_callback import router as whoop_callback_router
from server.config import get_settings

INTERNAL_ROUTERS: tuple[APIRouter, ...] = (health_router, status_router, devices_router)
PUBLIC_ROUTERS: tuple[APIRouter, ...] = (
    public_router,
    uploads_router,
    app_status_router,
    lab_router,
    insights_router,
    interests_router,
    important_router,
    push_router,
    knowledge_router,
    search_router,
    topics_router,
    mail_sort_router,
    mail_cleanup_router,
    briefings_router,
    assistant_router,
    feed_router,
    news_router,
    calendar_router,
    sources_router,
    whoop_callback_router,
)


async def _validation_error(_request: Request, exc: Exception) -> JSONResponse:
    """422 with locations and error types only. The default answer repeats the input, which
    would echo a secret sent to the source endpoints."""
    assert isinstance(exc, RequestValidationError)  # noqa: S101 - registered for this type
    detail = [{"loc": list(err["loc"]), "type": err["type"]} for err in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})


def _build(routers: tuple[APIRouter, ...]) -> FastAPI:
    # Interactive docs and OpenAPI are disabled: no debug endpoints.
    app = FastAPI(title="VANTA", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_exception_handler(RequestValidationError, _validation_error)
    for router in routers:
        app.include_router(router)
    return app


def create_internal_app() -> FastAPI:
    """App with internal endpoints only (never exposed beyond the host)."""
    return _build(INTERNAL_ROUTERS)


def create_public_app(*, allow_registration: bool | None = None) -> FastAPI:
    """App with the signed public endpoints, plus registration only if explicitly allowed."""
    if allow_registration is None:
        try:
            allow_registration = get_settings().vanta_allow_registration
        except ValueError:
            # Incomplete configuration (e.g. no database password): stay closed.
            allow_registration = False
    routers = PUBLIC_ROUTERS + ((devices_router,) if allow_registration else ())
    return _build(routers)


def create_app() -> FastAPI:
    """Both router sets in one app. Only for tests, never served."""
    return _build(INTERNAL_ROUTERS + PUBLIC_ROUTERS)


app = create_internal_app()
public_app = create_public_app()
