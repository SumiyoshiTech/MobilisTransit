"""Central REST/JSON and SSE API routers for MobilisTransit (ARCHITECTURE.md §4.2)."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """Structured API domain error rendered as `ErrorEnvelope`."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.details = details or {}


from backend.app.api.experiments import router as experiments_router
from backend.app.api.journeys import SnapshotBus
from backend.app.api.journeys import router as journeys_router
from backend.app.api.routes import router as routes_router
from backend.app.api.system import router as system_router
from backend.app.api.telemetry import router as telemetry_router

__all__ = [
    "ApiError",
    "SnapshotBus",
    "experiments_router",
    "journeys_router",
    "routes_router",
    "system_router",
    "telemetry_router",
]
