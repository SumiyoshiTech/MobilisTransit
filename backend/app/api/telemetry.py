"""Wall-clock synchronization telemetry ingestion and summary endpoints (`REQ-016`, `EVAL-004`)."""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict, Field

from backend.app.db.repositories import (
    DomainValidationError,
    save_telemetry_events,
    summarize_telemetry,
)
from backend.app.db.session import session_scope
from backend.app.schemas.contracts import (
    TelemetryEventIn,
    TelemetrySummaryDto,
    TransportMode,
)

router = APIRouter(prefix="/telemetry", tags=["telemetry"])

MAX_TELEMETRY_BATCH_SIZE = 1000


class TelemetryBatchRequest(BaseModel):
    """Wrapper payload `{ "events": [...] }` accepted by `POST /telemetry/events`."""

    model_config = ConfigDict(extra="forbid")

    events: list[TelemetryEventIn] = Field(min_length=1, max_length=MAX_TELEMETRY_BATCH_SIZE)


class TelemetryIngestResponse(BaseModel):
    """Response payload for `POST /telemetry/events`."""

    model_config = ConfigDict(extra="forbid")

    accepted: int = Field(ge=0)


TelemetryIngestPayload = TelemetryBatchRequest | list[TelemetryEventIn] | TelemetryEventIn


@router.post("/events", response_model=TelemetryIngestResponse, status_code=status.HTTP_201_CREATED)
def post_telemetry_events(
    payload: TelemetryIngestPayload,
    request: Request,
) -> TelemetryIngestResponse:
    """Ingest one or more client/server wall-clock latency telemetry events."""
    if isinstance(payload, TelemetryBatchRequest):
        events = payload.events
    elif isinstance(payload, list):
        if not payload:
            raise DomainValidationError("Telemetry event batch must contain at least one event.")
        if len(payload) > MAX_TELEMETRY_BATCH_SIZE:
            raise DomainValidationError(
                f"Telemetry event batch exceeds maximum size of {MAX_TELEMETRY_BATCH_SIZE}."
            )
        events = payload
    else:
        events = [payload]

    with session_scope(request.app.state.session_factory) as session:
        accepted = save_telemetry_events(session, events)

    return TelemetryIngestResponse(accepted=accepted)


@router.get("/summary", response_model=TelemetrySummaryDto)
def get_telemetry_summary(
    request: Request,
    transport_mode: TransportMode | None = None,
) -> TelemetrySummaryDto:
    """Return decomposed median, P95, and failure-rate metrics per transport and interval."""
    with session_scope(request.app.state.session_factory) as session:
        return summarize_telemetry(session, transport_mode=transport_mode)
