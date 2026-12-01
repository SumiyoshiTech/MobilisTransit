"""System liveness (`/health`) and server clock synchronization (`/time`) endpoints."""

from __future__ import annotations

import time
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from backend.app.db.base import utc_now
from backend.app.db.session import session_scope
from backend.app.schemas.contracts import SIMULATION_DOMAIN_NOTICE
from backend.app.simulation.sumo_env import SumoNotFoundError, resolve_sumo_binary

router = APIRouter(tags=["system"])


class HealthResponse(BaseModel):
    """Liveness and runtime readiness report (`GET /health`)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "degraded"]
    db_available: bool
    sumo_available: bool
    route_id: str
    network_version: str
    model_version: str
    llm_provider: str
    server_wall_time_ms: int = Field(ge=0)
    simulation_domain_notice: str = SIMULATION_DOMAIN_NOTICE


class TimeResponse(BaseModel):
    """Lightweight server wall-clock payload for client clock-offset compensation (`GET /time`)."""

    model_config = ConfigDict(extra="forbid")

    server_wall_time_ms: int = Field(ge=0)
    server_time_iso: str


@router.get("/health", response_model=HealthResponse)
def get_health(request: Request) -> HealthResponse:
    """Report DB/SUMO availability, active model version, LLM provider, and server wall clock."""
    db_available = False
    try:
        with session_scope(request.app.state.session_factory) as session:
            session.execute(text("SELECT 1"))
        db_available = True
    except (SQLAlchemyError, OSError):
        db_available = False

    sumo_available = False
    try:
        resolve_sumo_binary(gui=False)
        sumo_available = True
    except SumoNotFoundError:
        sumo_available = False

    manifest = request.app.state.manifest
    prediction_service = request.app.state.prediction_service
    settings = request.app.state.settings

    return HealthResponse(
        status="ok" if (db_available and sumo_available) else "degraded",
        db_available=db_available,
        sumo_available=sumo_available,
        route_id=manifest.route_id,
        network_version=manifest.network_version,
        model_version=prediction_service.model_version,
        llm_provider=settings.llm_provider,
        server_wall_time_ms=int(time.time() * 1000),
    )


@router.get("/time", response_model=TimeResponse)
def get_time() -> TimeResponse:
    """Return current server UTC wall-clock epoch milliseconds for clock-offset compensation."""
    return TimeResponse(
        server_wall_time_ms=int(time.time() * 1000),
        server_time_iso=utc_now().isoformat(),
    )
