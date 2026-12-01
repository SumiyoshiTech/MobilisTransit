"""Bounded paired SUMO experiment job manager (`BR-005`–`BR-008`, `CON-010`).

Executes paired BASELINE (`stop_hold_s=0, traffic_multiplier=1.0`) and PERTURBED SUMO runs
serially inside a bounded `ThreadPoolExecutor(max_workers=settings.max_concurrent_sumo_jobs)`
with identical `(network_version, demand_profile, departure_time_s, random_seed)` invariants,
atomic duplicate-job prevention, and fresh short SQLAlchemy sessions per DB write phase.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import cast
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from backend.app.db.repositories import (
    DomainValidationError,
    create_experiment_job,
    save_completed_journey,
    update_experiment_job_status,
)
from backend.app.db.session import session_scope
from backend.app.schemas.contracts import (
    DemandProfile,
    ExperimentCreateRequest,
    ExperimentJobCreatedDto,
    ExperimentJobStatus,
)
from backend.app.settings import Settings
from backend.app.simulation.manifest_loader import NetworkManifest
from backend.app.simulation.traci_runner import (
    SimulationExecutionError,
    SimulationRunConfig,
    SimulationRunResult,
    run_sumo_simulation,
)

logger = logging.getLogger(__name__)

SimulationRunnerFn = Callable[[SimulationRunConfig], SimulationRunResult]
_MAX_ERROR_MESSAGE_LEN = 1000


def _sanitize_error_message(exc: BaseException) -> str:
    detail = str(exc).strip()
    message = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    if len(message) > _MAX_ERROR_MESSAGE_LEN:
        return message[: _MAX_ERROR_MESSAGE_LEN - 3] + "..."
    return message


class ExperimentJobManager:
    """Manages asynchronous paired SUMO delay-comparison experiment jobs."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        network_dir: Path,
        manifest: NetworkManifest,
        settings: Settings,
        simulation_runner: SimulationRunnerFn = run_sumo_simulation,
    ) -> None:
        self._session_factory = session_factory
        self._network_dir = Path(network_dir).resolve()
        self._manifest = manifest
        self._settings = settings
        self._simulation_runner = simulation_runner

        self._lock = threading.Lock()
        self._shutting_down = False
        self._futures: dict[str, Future[None]] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_concurrent_sumo_jobs,
            thread_name_prefix="sumo-exp",
        )

    @property
    def active_job_count(self) -> int:
        with self._lock:
            return sum(1 for fut in self._futures.values() if not fut.done())

    def _validate_settings_bounds(self, request: ExperimentCreateRequest) -> None:
        if not (self._settings.stop_hold_min_s <= request.stop_hold_s <= self._settings.stop_hold_max_s):
            raise DomainValidationError(
                f"stop_hold_s ({request.stop_hold_s}) must be within configured bounds "
                f"[{self._settings.stop_hold_min_s}, {self._settings.stop_hold_max_s}] (BR-007)."
            )
        if not (
            self._settings.traffic_multiplier_min
            <= request.traffic_multiplier
            <= self._settings.traffic_multiplier_max
        ):
            raise DomainValidationError(
                f"traffic_multiplier ({request.traffic_multiplier}) must be within configured "
                f"bounds [{self._settings.traffic_multiplier_min}, "
                f"{self._settings.traffic_multiplier_max}] (BR-007)."
            )

    def submit_experiment(
        self,
        request: ExperimentCreateRequest,
    ) -> tuple[ExperimentJobCreatedDto, bool]:
        """Validate, atomically persist/deduplicate, and enqueue a paired SUMO experiment job."""
        self._validate_settings_bounds(request)

        with self._lock:
            if self._shutting_down:
                raise RuntimeError("ExperimentJobManager is shutting down; cannot accept new jobs.")

        with session_scope(self._session_factory) as session:
            job, deduplicated = create_experiment_job(
                session,
                request,
                network_version=self._manifest.network_version,
            )
            created_dto = ExperimentJobCreatedDto(
                job_id=job.job_id,
                name=job.name,
                status=cast(ExperimentJobStatus, job.status),
                deduplicated=deduplicated,
                baseline_experiment_id=job.baseline_experiment_id,
                perturbed_experiment_id=job.perturbed_experiment_id,
                created_at=job.created_at,
            )

        if deduplicated:
            return created_dto, True

        # Enqueue AFTER DB commit so worker thread always reads committed rows.
        should_mark_failed = False
        with self._lock:
            if self._shutting_down:
                should_mark_failed = True
            else:
                future = self._executor.submit(self._execute_paired_job, created_dto.job_id)
                self._futures[created_dto.job_id] = future
                future.add_done_callback(
                    lambda _fut, jid=created_dto.job_id: self._cleanup_future(jid)
                )

        if should_mark_failed:
            self._mark_job_failed(created_dto.job_id, "Server is shutting down.")
            created_dto = created_dto.model_copy(update={"status": "FAILED"})

        return created_dto, False

    def _cleanup_future(self, job_id: str) -> None:
        with self._lock:
            fut = self._futures.get(job_id)
            if fut is not None and fut.done():
                self._futures.pop(job_id, None)

    def _mark_job_failed(self, job_id: str, error_message: str) -> None:
        try:
            with session_scope(self._session_factory) as session:
                update_experiment_job_status(
                    session,
                    job_id,
                    "FAILED",
                    error_message=error_message,
                )
        except Exception:
            logger.exception("Failed to persist FAILED status for experiment job %s.", job_id)

    def _execute_paired_job(self, job_id: str) -> None:
        """Worker entrypoint executing baseline + perturbed SUMO runs with strict `BR-005` parity."""
        try:
            # Phase A: Mark job RUNNING and snapshot invariant parameters in a short transaction.
            with session_scope(self._session_factory) as session:
                job = update_experiment_job_status(session, job_id, "RUNNING")
                baseline_exp_id = job.baseline_experiment_id
                perturbed_exp_id = job.perturbed_experiment_id
                route_id = job.route_id
                demand_profile = cast(DemandProfile, job.demand_profile)
                departure_time_s = job.departure_time_s
                random_seed = job.random_seed
                intervention_stop_id = job.intervention_stop_id
                stop_hold_s = job.stop_hold_s
                traffic_multiplier = job.traffic_multiplier

            if not baseline_exp_id or not perturbed_exp_id:
                raise SimulationExecutionError(
                    f"Experiment job {job_id} is missing paired experiment run IDs."
                )

            # Phase B: Execute both SUMO runs outside any open DB transaction.
            baseline_journey_id = f"J-{baseline_exp_id}"
            perturbed_journey_id = f"J-{perturbed_exp_id}"

            baseline_config = SimulationRunConfig(
                network_dir=self._network_dir,
                journey_id=baseline_journey_id,
                scenario_id=baseline_exp_id,
                execution_id=f"exec-{uuid4().hex[:12]}",
                demand_profile=demand_profile,
                departure_time_s=departure_time_s,
                random_seed=random_seed,
                intervention_stop_id=None,
                stop_hold_s=0,
                traffic_multiplier=1.0,
                snapshot_interval_s=1,
                timeout_s=self._settings.sumo_run_timeout_s,
            )
            perturbed_config = SimulationRunConfig(
                network_dir=self._network_dir,
                journey_id=perturbed_journey_id,
                scenario_id=perturbed_exp_id,
                execution_id=f"exec-{uuid4().hex[:12]}",
                demand_profile=demand_profile,
                departure_time_s=departure_time_s,
                random_seed=random_seed,
                intervention_stop_id=intervention_stop_id,
                stop_hold_s=stop_hold_s,
                traffic_multiplier=traffic_multiplier,
                snapshot_interval_s=1,
                timeout_s=self._settings.sumo_run_timeout_s,
            )

            logger.info(
                "Starting paired SUMO experiment job %s (%s baseline vs %s perturbed).",
                job_id,
                baseline_exp_id,
                perturbed_exp_id,
            )
            baseline_result = self._simulation_runner(baseline_config)
            if not baseline_result.completed_cleanly:
                raise SimulationExecutionError(
                    f"Baseline simulation run {baseline_exp_id} did not complete cleanly "
                    f"(observed_stops={len(baseline_result.observed_arrivals)})."
                )

            perturbed_result = self._simulation_runner(perturbed_config)
            if not perturbed_result.completed_cleanly:
                raise SimulationExecutionError(
                    f"Perturbed simulation run {perturbed_exp_id} did not complete cleanly "
                    f"(observed_stops={len(perturbed_result.observed_arrivals)})."
                )

            if baseline_result.network_version != perturbed_result.network_version:
                raise SimulationExecutionError(
                    "Paired experiment invariance violated (BR-005): "
                    f"baseline network {baseline_result.network_version!r} != "
                    f"perturbed network {perturbed_result.network_version!r}."
                )

            # Phase C: Persist both journeys and transition job to COMPLETED atomically.
            with session_scope(self._session_factory) as session:
                save_completed_journey(
                    session,
                    baseline_result,
                    route_id=route_id,
                    source="SIMULATION",
                    experiment_family_id=job_id,
                    status="COMPLETED",
                    playback_state="STOPPED",
                )
                save_completed_journey(
                    session,
                    perturbed_result,
                    route_id=route_id,
                    source="SIMULATION",
                    experiment_family_id=job_id,
                    status="COMPLETED",
                    playback_state="STOPPED",
                )
                update_experiment_job_status(
                    session,
                    job_id,
                    "COMPLETED",
                    baseline_journey_id=baseline_journey_id,
                    perturbed_journey_id=perturbed_journey_id,
                )

            logger.info(
                "Completed paired SUMO experiment job %s (%s vs %s).",
                job_id,
                baseline_exp_id,
                perturbed_exp_id,
            )
        except Exception as exc:
            logger.exception("Paired experiment job %s failed.", job_id)
            self._mark_job_failed(job_id, _sanitize_error_message(exc))

    def wait_for_job(self, job_id: str, timeout_s: float | None = None) -> None:
        """Block until the in-flight worker future for `job_id` finishes (if still running)."""
        with self._lock:
            future = self._futures.get(job_id)
        if future is not None:
            future.result(timeout=timeout_s)

    def shutdown(self, *, wait: bool = True) -> None:
        """Stop accepting new jobs and shut down the bounded SUMO worker executor cleanly."""
        with self._lock:
            self._shutting_down = True
        self._executor.shutdown(wait=wait, cancel_futures=not wait)
