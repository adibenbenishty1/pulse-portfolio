"""Application factory for the Pulse API."""

from importlib.metadata import version

from fastapi import FastAPI

from api.api.documents import router as documents_router
from api.api.health import router as health_router
from api.api.jobs import router as jobs_router
from api.api.requests import router as requests_router


def create_app() -> FastAPI:
    """Create a new application with its HTTP routers registered."""
    app = FastAPI(title="Pulse API", version=version("pulse-api"))
    app.include_router(health_router)
    app.include_router(documents_router)
    app.include_router(jobs_router)
    app.include_router(requests_router)
    return app


app = create_app()
