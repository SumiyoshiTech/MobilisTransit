"""Paired SUMO delay-comparison experiment endpoints (`BR-005`–`BR-008`, `DEC-002`).

Route ordering note:
`GET /experiments/compare` MUST stay registered BEFORE `GET /experiments/{experiment_id}` so
FastAPI never routes `"compare"` into the single-experiment lookup handler.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response, status

from backend.app.db.repositories import (
    DomainValidationError,
    compare_experiment_runs,
    get_experiment_detail,
    list_experiments,
)
from backend.app.db.session import session_scope
from backend.app.jobs.experiment_manager import ExperimentJobManager
from backend.app.schemas.contracts import (
    DemandProfile,
    ExperimentComparisonDto,
    ExperimentCreateRequest,
    ExperimentDetailDto,
    ExperimentJobCreatedDto,
    ExperimentJobStatus,
)

router = APIRouter(prefix="/experiments", tags=["experiments"])


@router.post("", response_model=ExperimentJobCreatedDto, status_code=status.HTTP_202_ACCEPTED)
def create_experiment(
    payload: ExperimentCreateRequest,
    request: Request,
    response: Response,
) -> ExperimentJobCreatedDto:
    """Validate and enqueue a paired baseline-vs-perturbed SUMO experiment job."""
    manager: ExperimentJobManager = request.app.state.experiment_manager
    created, deduplicated = manager.submit_experiment(payload)
    response.status_code = status.HTTP_200_OK if deduplicated else status.HTTP_202_ACCEPTED
    return created


@router.get("", response_model=list[ExperimentDetailDto])
def get_experiments(
    request: Request,
    route_id: str | None = None,
    demand_profile: DemandProfile | None = None,
    min_hold_s: Annotated[int | None, Query(ge=0, le=900)] = None,
    max_hold_s: Annotated[int | None, Query(ge=0, le=900)] = None,
    min_traffic_multiplier: Annotated[float | None, Query(ge=0.5, le=2.5)] = None,
    max_traffic_multiplier: Annotated[float | None, Query(ge=0.5, le=2.5)] = None,
    job_status: Annotated[ExperimentJobStatus | None, Query(alias="status")] = None,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
) -> list[ExperimentDetailDto]:
    """List stored paired experiment jobs with optional period and intervention filters."""
    if min_hold_s is not None and max_hold_s is not None and min_hold_s > max_hold_s:
        raise DomainValidationError(
            f"min_hold_s ({min_hold_s}) must be <= max_hold_s ({max_hold_s})."
        )
    if (
        min_traffic_multiplier is not None
        and max_traffic_multiplier is not None
        and min_traffic_multiplier > max_traffic_multiplier
    ):
        raise DomainValidationError(
            f"min_traffic_multiplier ({min_traffic_multiplier}) must be <= "
            f"max_traffic_multiplier ({max_traffic_multiplier})."
        )
    if from_time is not None and to_time is not None and from_time > to_time:
        raise DomainValidationError("from_time must be <= to_time.")

    with session_scope(request.app.state.session_factory) as session:
        return list_experiments(
            session,
            route_id=route_id,
            demand_profile=demand_profile,
            min_hold_s=min_hold_s,
            max_hold_s=max_hold_s,
            min_traffic_multiplier=min_traffic_multiplier,
            max_traffic_multiplier=max_traffic_multiplier,
            status=job_status,
            from_time=from_time,
            to_time=to_time,
        )


@router.get("/compare", response_model=ExperimentComparisonDto)
def compare_experiments(
    request: Request,
    baseline_id: Annotated[str, Query(min_length=1)],
    perturbed_id: Annotated[str, Query(min_length=1)],
) -> ExperimentComparisonDto:
    """Compare two completed experiment runs (`EXP-xxx`) stop-by-stop using observed arrivals."""
    baseline = baseline_id.strip()
    perturbed = perturbed_id.strip()
    if not baseline or not perturbed:
        raise DomainValidationError("baseline_id and perturbed_id must not be blank.")

    with session_scope(request.app.state.session_factory) as session:
        return compare_experiment_runs(session, baseline, perturbed)


@router.get("/{experiment_id}", response_model=ExperimentDetailDto)
def get_experiment(experiment_id: str, request: Request) -> ExperimentDetailDto:
    """Resolve an experiment by `job_id` or `EXP-xxx` ID with lifecycle status and comparison."""
    with session_scope(request.app.state.session_factory) as session:
        return get_experiment_detail(session, experiment_id)
