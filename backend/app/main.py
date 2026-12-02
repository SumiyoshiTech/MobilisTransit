"""Central FastAPI application factory, lifespan bootstrap, and global `ErrorEnvelope` handlers."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.app.api import (
    ApiError,
    SnapshotBus,
    experiments_router,
    journeys_router,
    routes_router,
    system_router,
    telemetry_router,
)
from backend.app.db.repositories import (
    DomainValidationError,
    EntityNotFoundError,
    get_journey,
    list_journeys,
    save_completed_journey,
    seed_route_from_manifest,
)
from backend.app.db.session import (
    create_db_engine,
    create_session_factory,
    init_db,
    session_scope,
)
from backend.app.jobs.experiment_manager import ExperimentJobManager
from backend.app.prediction.service import PredictionService
from backend.app.schemas.contracts import ErrorEnvelope
from backend.app.settings import Settings, get_settings
from backend.app.simulation.manifest_loader import (
    NetworkManifest,
    load_and_validate_manifest,
    resolve_active_network_dir,
)
from backend.app.simulation.sumo_env import SumoNotFoundError
from backend.app.simulation.traci_runner import (
    SimulationError,
    SimulationRunConfig,
    SimulationValidationError,
    run_sumo_simulation,
)
from backend.app.web.router import STATIC_DIR
from backend.app.web.router import router as web_router

logger = logging.getLogger(__name__)

DEMO_JOURNEY_ID = "J-DEMO-001"
DEMO_SCENARIO_ID = "SCEN-DEMO-BASELINE"
DEMO_EXECUTION_ID = "exec-demo-001"

_HTTP_STATUS_ERROR_CODES: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
    429: "TOO_MANY_REQUESTS",
    500: "INTERNAL_SERVER_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


def _detect_default_departure_time_s(network_dir: Path, manifest: NetworkManifest) -> int:
    """Inspect manifest route/additional XML for the target bus's natural `depart` time."""
    candidate_rel_paths: list[str] = []
    if manifest.route_file is not None:
        candidate_rel_paths.append(manifest.route_file)
    candidate_rel_paths.extend(manifest.additional_files)

    for rel_path in candidate_rel_paths:
        xml_path = (network_dir / rel_path).resolve()
        try:
            root = ET.parse(xml_path).getroot()
        except (OSError, ET.ParseError):
            continue
        for veh in root.findall("vehicle"):
            if veh.attrib.get("id") == manifest.bus_vehicle_id:
                raw_depart = veh.attrib.get("depart")
                if raw_depart is not None:
                    try:
                        parsed = round(float(raw_depart))
                        if parsed >= 0:
                            return parsed
                    except ValueError:
                        continue

    return 30 if len(manifest.stops) <= 6 else 25790


def _seed_demo_journey_if_empty(
    *,
    session_factory: Any,
    network_dir: Path,
    manifest: NetworkManifest,
    settings: Settings,
) -> None:
    """Seed `J-DEMO-001` by running one baseline trip if the database has no journeys yet."""
    with session_scope(session_factory) as session:
        if list_journeys(session):
            return

    is_small_fixture = len(manifest.stops) <= 6
    default_depart_s = _detect_default_departure_time_s(network_dir, manifest)
    config = SimulationRunConfig(
        network_dir=network_dir,
        journey_id=DEMO_JOURNEY_ID,
        scenario_id=DEMO_SCENARIO_ID,
        execution_id=DEMO_EXECUTION_ID,
        demand_profile="campus_rush" if is_small_fixture else "off_peak",
        departure_time_s=default_depart_s,
        random_seed=42,
        intervention_stop_id=None,
        stop_hold_s=0,
        traffic_multiplier=1.0,
        snapshot_interval_s=1 if is_small_fixture else 5,
        timeout_s=settings.sumo_run_timeout_s,
    )

    try:
        result = run_sumo_simulation(config)
    except (SumoNotFoundError, SimulationError, SimulationValidationError) as exc:
        logger.warning(
            "Unable to seed initial demo journey %s during startup (%s); "
            "server will continue without a pre-seeded journey.",
            DEMO_JOURNEY_ID,
            exc,
        )
        return

    with session_scope(session_factory) as session:
        if get_journey(session, DEMO_JOURNEY_ID) is None:
            save_completed_journey(
                session,
                result,
                route_id=manifest.route_id,
                source="RECORDED_REPLAY",
                status="ACTIVE",
                playback_state="PAUSED",
            )


def _sanitize_validation_errors(raw_errors: Any) -> list[dict[str, Any]]:
    """Convert Pydantic validation errors into strictly JSON-serializable dictionaries."""
    sanitized: list[dict[str, Any]] = []
    for err in raw_errors:
        entry: dict[str, Any] = {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": str(err.get("msg", "Validation error")),
            "type": str(err.get("type", "value_error")),
        }
        ctx = err.get("ctx")
        if isinstance(ctx, dict) and ctx:
            entry["ctx"] = {str(k): str(v) for k, v in ctx.items()}
        sanitized.append(entry)
    return sanitized


def _error_response(
    status_code: int,
    error_code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    envelope = ErrorEnvelope(
        error_code=error_code,
        message=message,
        details=details or {},
    )
    return JSONResponse(status_code=status_code, content=envelope.model_dump())


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return _error_response(exc.status_code, exc.error_code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        errors = _sanitize_validation_errors(exc.errors())
        if errors:
            first = errors[0]
            loc_parts = [p for p in first["loc"] if p not in ("body", "query", "path")]
            field_label = ".".join(loc_parts) if loc_parts else "request"
            message = f"{field_label}: {first['msg']}"
            details: dict[str, Any] = {"field": field_label, "errors": errors}
        else:
            message = "Request validation failed."
            details = {"errors": []}
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDATION_ERROR",
            message,
            details,
        )

    @app.exception_handler(DomainValidationError)
    async def _handle_domain_validation_error(
        _request: Request,
        exc: DomainValidationError,
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDATION_ERROR",
            str(exc),
        )

    @app.exception_handler(SimulationValidationError)
    async def _handle_simulation_validation_error(
        _request: Request,
        exc: SimulationValidationError,
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "VALIDATION_ERROR",
            str(exc),
        )

    @app.exception_handler(EntityNotFoundError)
    async def _handle_not_found_error(
        _request: Request,
        exc: EntityNotFoundError,
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            str(exc),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        _request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        if isinstance(exc.detail, dict) and "error_code" in exc.detail and "message" in exc.detail:
            return _error_response(
                exc.status_code,
                str(exc.detail["error_code"]),
                str(exc.detail["message"]),
                exc.detail.get("details") if isinstance(exc.detail.get("details"), dict) else {},
            )
        error_code = _HTTP_STATUS_ERROR_CODES.get(exc.status_code, f"HTTP_{exc.status_code}")
        message = str(exc.detail) if exc.detail else error_code
        return _error_response(exc.status_code, error_code, message)

    @app.exception_handler(Exception)
    async def _handle_unexpected_exception(
        _request: Request,
        exc: Exception,
    ) -> JSONResponse:
        logger.exception("Unhandled server exception.", exc_info=exc)
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "INTERNAL_SERVER_ERROR",
            "An unexpected server error occurred.",
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the central MobilisTransit FastAPI application."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        active_settings = settings if settings is not None else get_settings()
        engine = create_db_engine(active_settings.database_url)
        snapshot_bus: SnapshotBus | None = None
        experiment_manager: ExperimentJobManager | None = None

        try:
            init_db(engine)
            session_factory = create_session_factory(engine)

            network_dir = resolve_active_network_dir(active_settings.sumo_network_dir)
            manifest = load_and_validate_manifest(network_dir)

            with session_scope(session_factory) as session:
                seed_route_from_manifest(session, manifest)

            prediction_service = PredictionService(
                active_model_pointer=active_settings.active_model_pointer,
            )
            snapshot_bus = SnapshotBus(
                session_factory=session_factory,
                prediction_service=prediction_service,
            )

            _seed_demo_journey_if_empty(
                session_factory=session_factory,
                network_dir=network_dir,
                manifest=manifest,
                settings=active_settings,
            )

            with session_scope(session_factory) as session:
                has_demo = get_journey(session, DEMO_JOURNEY_ID) is not None
            if has_demo:
                snapshot_bus.ensure_journey_loaded(DEMO_JOURNEY_ID)

            await snapshot_bus.start()

            experiment_manager = ExperimentJobManager(
                session_factory=session_factory,
                network_dir=network_dir,
                manifest=manifest,
                settings=active_settings,
            )

            application.state.settings = active_settings
            application.state.engine = engine
            application.state.session_factory = session_factory
            application.state.network_dir = network_dir
            application.state.manifest = manifest
            application.state.prediction_service = prediction_service
            application.state.snapshot_bus = snapshot_bus
            application.state.experiment_manager = experiment_manager

            yield
        finally:
            if snapshot_bus is not None:
                await snapshot_bus.close()
            if experiment_manager is not None:
                experiment_manager.shutdown(wait=True)
            engine.dispose()

    app = FastAPI(
        title="MobilisTransit Central API",
        version="0.1.0",
        description=(
            "Central REST/JSON and SSE backend for Mobilis Line 9 traffic simulation, "
            "versioned arrival-time predictions, paired delay experiments, and telemetry."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    _register_exception_handlers(app)

    app.include_router(system_router)
    app.include_router(routes_router)
    app.include_router(journeys_router)
    app.include_router(experiments_router)
    app.include_router(telemetry_router)
    app.include_router(web_router)


    return app


app = create_app()
