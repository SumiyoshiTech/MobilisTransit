"""Centralized versioned arrival prediction service with heuristic fallback (`REQ-005`).

Enforces:
- `REQ-005`: Server-side arrival predictions tagged with the active `model_version`.
- `BR-001`: `predicted_delay_s == predicted_arrival_s - reference_timetable_s` when a reference
  timetable exists, and `None` whenever `reference_timetable_s` is `None`.
- `BR-002`: Unavailable or failed stop predictions return `prediction_available=False` with all
  predicted time/delay fields set to `None` (never fabricated).
- Security: Active model pointers load strictly JSON / native XGBoost artifacts contained inside
  the artifacts directory — never `pickle` or `joblib`.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from backend.app.adapter.source_adapter import CanonicalVehicleState
from backend.app.schemas.contracts import (
    JourneySnapshotDto,
    RouteStopDto,
    StopPredictionDto,
    VehicleStateDto,
)

logger = logging.getLogger(__name__)

DEFAULT_FALLBACK_MODEL_VERSION = "heuristic-baseline-v0.1.0"
DEFAULT_STOP_DWELL_S = 10.0
HISTORY_MAX_SNAPSHOTS = 120
HISTORY_MAX_KEYS = 64

_DEMAND_NOMINAL_SPEED_MPS: dict[str, float] = {
    "off_peak": 9.5,
    "campus_rush": 7.5,
    "heavy_congestion": 5.5,
}
_DEMAND_TIME_FACTOR: dict[str, float] = {
    "off_peak": 0.90,
    "campus_rush": 1.00,
    "heavy_congestion": 1.25,
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def format_simulation_time_iso(seconds: int) -> str:
    """Format simulation seconds since midnight as `HH:MM:SS`."""
    total = max(0, int(seconds))
    hours = (total // 3600) % 24
    minutes = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _resolve_last_visited_index(
    state: CanonicalVehicleState,
    ordered_stops: Sequence[RouteStopDto],
) -> int:
    """Resolve the highest already-visited `sequence_index` (-1 before first stop)."""
    stop_id_to_index = {stop.stop_id: stop.sequence_index for stop in ordered_stops}

    if state.last_visited_stop_id is not None and state.last_visited_stop_id in stop_id_to_index:
        return stop_id_to_index[state.last_visited_stop_id]

    if state.status == "COMPLETED":
        return len(ordered_stops) - 1

    if state.next_stop_id is not None and state.next_stop_id in stop_id_to_index:
        return stop_id_to_index[state.next_stop_id] - 1

    return -1


class StopPredictor(Protocol):
    """Interface for pluggable online stop arrival-time predictors."""

    model_version: str

    def predict_remaining_time_s(
        self,
        state: CanonicalVehicleState,
        target_stop: RouteStopDto,
        ordered_stops: Sequence[RouteStopDto],
        last_visited_index: int,
        history: Sequence[CanonicalVehicleState],
    ) -> float | None:
        """Predict strictly causal remaining travel time in seconds, or `None` if unavailable."""
        ...


class HeuristicBaselinePredictor:
    """Built-in segment-proportional fallback predictor (`heuristic-baseline-v0.1.0`).

    Uses only strictly causal vehicle telemetry (`<= state.simulation_clock_s`), route stop
    distances, and optional published segment timetable deltas so the M1 vertical slice works
    end-to-end before trained AAP model artifacts are exported in `T006`.
    """

    def __init__(self, model_version: str = DEFAULT_FALLBACK_MODEL_VERSION) -> None:
        self.model_version = model_version

    def _effective_speed_mps(
        self,
        state: CanonicalVehicleState,
        history: Sequence[CanonicalVehicleState],
    ) -> float:
        nominal = _DEMAND_NOMINAL_SPEED_MPS.get(state.demand_profile, 7.5)
        recent_speeds = [
            snap.speed_mps
            for snap in history
            if (
                snap.simulation_clock_s <= state.simulation_clock_s
                and (state.simulation_clock_s - snap.simulation_clock_s) <= 60
                and snap.speed_mps > 0.5
            )
        ]
        if state.speed_mps > 0.5:
            recent_speeds.append(state.speed_mps)

        if not recent_speeds:
            return nominal

        rolling_avg = sum(recent_speeds) / len(recent_speeds)
        return max(2.0, min(16.0, 0.35 * rolling_avg + 0.65 * nominal))

    def predict_remaining_time_s(
        self,
        state: CanonicalVehicleState,
        target_stop: RouteStopDto,
        ordered_stops: Sequence[RouteStopDto],
        last_visited_index: int,
        history: Sequence[CanonicalVehicleState],
    ) -> float | None:
        first_upcoming_idx = last_visited_index + 1
        if first_upcoming_idx >= len(ordered_stops) or target_stop.sequence_index < first_upcoming_idx:
            return None

        effective_speed = self._effective_speed_mps(state, history)
        demand_factor = _DEMAND_TIME_FACTOR.get(state.demand_profile, 1.0)
        remaining_s = 0.0

        # If currently dwelling at a stop, add only remaining expected baseline dwell (never oracle).
        if state.status == "AT_STOP" and state.ongoing_stop_elapsed_s < DEFAULT_STOP_DWELL_S:
            remaining_s += DEFAULT_STOP_DWELL_S - float(state.ongoing_stop_elapsed_s)

        first_stop = ordered_stops[first_upcoming_idx]
        prev_stop = ordered_stops[last_visited_index] if last_visited_index >= 0 else None
        prev_dist = prev_stop.distance_from_start_m if prev_stop is not None else 0.0
        seg_dist = max(0.0, first_stop.distance_from_start_m - prev_dist)
        rem_in_seg = max(0.0, first_stop.distance_from_start_m - state.distance_travelled_m)

        if seg_dist > 1.0:
            fraction = min(1.0, rem_in_seg / seg_dist)
            if (
                prev_stop is not None
                and prev_stop.reference_offset_s is not None
                and first_stop.reference_offset_s is not None
                and (first_stop.reference_offset_s - prev_stop.reference_offset_s) > 0
            ):
                base_seg_s = float(first_stop.reference_offset_s - prev_stop.reference_offset_s)
                remaining_s += fraction * base_seg_s * demand_factor
            else:
                remaining_s += rem_in_seg / effective_speed
        else:
            remaining_s += rem_in_seg / effective_speed

        # Add full downstream segments up to `target_stop`.
        for idx in range(first_upcoming_idx, target_stop.sequence_index):
            seg_from = ordered_stops[idx]
            seg_to = ordered_stops[idx + 1]
            if (
                seg_from.reference_offset_s is not None
                and seg_to.reference_offset_s is not None
                and (seg_to.reference_offset_s - seg_from.reference_offset_s) > 0
            ):
                base_seg_s = float(seg_to.reference_offset_s - seg_from.reference_offset_s)
                remaining_s += base_seg_s * demand_factor
            else:
                seg_len = max(0.0, seg_to.distance_from_start_m - seg_from.distance_from_start_m)
                remaining_s += (seg_len / effective_speed) + DEFAULT_STOP_DWELL_S

        return max(0.0, remaining_s)


def _resolve_contained_bundle_dir(pointer_path: Path, raw_bundle_ref: str) -> Path | None:
    """Resolve an artifact bundle directory strictly contained within `pointer_path.parent`."""
    if not isinstance(raw_bundle_ref, str) or not raw_bundle_ref.strip():
        return None
    if "\x00" in raw_bundle_ref:
        return None

    artifacts_root = pointer_path.parent.resolve()
    candidate = Path(raw_bundle_ref)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (artifacts_root / candidate).resolve()

    if not resolved.is_relative_to(artifacts_root):
        logger.warning(
            "Rejecting model artifact path %r outside artifacts root %s.",
            raw_bundle_ref,
            artifacts_root,
        )
        return None
    if not resolved.is_dir():
        return None
    return resolved


class PredictionService:
    """Server-side arrival prediction service with versioned artifact hook and causal buffer."""

    def __init__(
        self,
        *,
        active_model_pointer: Path | None = None,
        predictor: StopPredictor | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._active_model_pointer = active_model_pointer
        self._history: OrderedDict[tuple[str, str], deque[CanonicalVehicleState]] = OrderedDict()
        self._using_fallback = False

        if predictor is not None:
            self._predictor: StopPredictor = predictor
            self._using_fallback = isinstance(predictor, HeuristicBaselinePredictor)
        else:
            self._predictor = HeuristicBaselinePredictor()
            self._using_fallback = True
            self.load_active_model()

    @property
    def model_version(self) -> str:
        with self._lock:
            return self._predictor.model_version

    @property
    def using_fallback(self) -> bool:
        with self._lock:
            return self._using_fallback

    def _try_load_portable_artifact(
        self,
        bundle_dir: Path,
        pointer_data: dict[str, Any],
    ) -> StopPredictor | None:
        """Extension hook populated in `T006` (`ml.serialization.load_portable_model_bundle`)."""
        # Safe JSON-only hook; `T006` will bind portable JSON/XGBoost artifacts here.
        _ = (bundle_dir, pointer_data)
        return None

    def load_active_model(self) -> str:
        """Load versioned artifact from `active_model_pointer` or activate heuristic fallback."""
        with self._lock:
            if self._active_model_pointer is not None and self._active_model_pointer.is_file():
                try:
                    pointer_data = json.loads(
                        self._active_model_pointer.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning(
                        "Failed to read active model pointer %s (%s); using %s.",
                        self._active_model_pointer,
                        exc,
                        DEFAULT_FALLBACK_MODEL_VERSION,
                    )
                else:
                    if isinstance(pointer_data, dict):
                        raw_ref = (
                            pointer_data.get("artifact_dir")
                            or pointer_data.get("bundle_dir")
                            or pointer_data.get("model_version")
                        )
                        bundle_dir = (
                            _resolve_contained_bundle_dir(self._active_model_pointer, str(raw_ref))
                            if raw_ref
                            else None
                        )
                        if bundle_dir is not None:
                            loaded = self._try_load_portable_artifact(bundle_dir, pointer_data)
                            if loaded is not None:
                                self._predictor = loaded
                                self._using_fallback = False
                                logger.info(
                                    "Loaded versioned prediction artifact %s from %s.",
                                    self._predictor.model_version,
                                    bundle_dir,
                                )
                                return self._predictor.model_version

            self._predictor = HeuristicBaselinePredictor()
            self._using_fallback = True
            logger.info(
                "Using built-in fallback predictor %s (no trained portable artifact loaded).",
                self._predictor.model_version,
            )
            return self._predictor.model_version

    def record_state(self, state: CanonicalVehicleState) -> tuple[CanonicalVehicleState, ...]:
        """Append a snapshot into the bounded causal history ring buffer for its execution."""
        key = (state.journey_id, state.execution_id)
        with self._lock:
            buf = self._history.get(key)
            if buf is None:
                buf = deque(maxlen=HISTORY_MAX_SNAPSHOTS)
                self._history[key] = buf
                while len(self._history) > HISTORY_MAX_KEYS:
                    self._history.popitem(last=False)
            else:
                self._history.move_to_end(key)

            if not buf or state.sequence_number > buf[-1].sequence_number:
                buf.append(state)
            return tuple(snap for snap in buf if snap.simulation_clock_s <= state.simulation_clock_s)

    def predict_for_snapshot(
        self,
        state: CanonicalVehicleState,
        stops: Sequence[RouteStopDto],
        *,
        departure_time_s: int,
        history: Sequence[CanonicalVehicleState] | None = None,
    ) -> tuple[list[StopPredictionDto], int]:
        """Compute `StopPredictionDto` entries for every ordered stop on the route."""
        ordered_stops = sorted(stops, key=lambda stop: stop.sequence_index)
        causal_history = (
            tuple(snap for snap in history if snap.simulation_clock_s <= state.simulation_clock_s)
            if history is not None
            else self.record_state(state)
        )
        last_visited_idx = _resolve_last_visited_index(state, ordered_stops)

        with self._lock:
            predictor = self._predictor

        predictions: list[StopPredictionDto] = []
        for stop in ordered_stops:
            reference_timetable_s = (
                departure_time_s + stop.reference_offset_s
                if stop.reference_offset_s is not None
                else None
            )
            visited = stop.sequence_index <= last_visited_idx

            if visited:
                predictions.append(
                    StopPredictionDto(
                        stop_id=stop.stop_id,
                        stop_name=stop.name,
                        sequence_index=stop.sequence_index,
                        visited=True,
                        prediction_available=False,
                        remaining_time_s=None,
                        predicted_arrival_s=None,
                        predicted_arrival_iso=None,
                        reference_timetable_s=reference_timetable_s,
                        predicted_delay_s=None,
                        unavailable_reason="STOP_ALREADY_VISITED",
                    )
                )
                continue

            if state.status == "COMPLETED":
                predictions.append(
                    StopPredictionDto(
                        stop_id=stop.stop_id,
                        stop_name=stop.name,
                        sequence_index=stop.sequence_index,
                        visited=False,
                        prediction_available=False,
                        remaining_time_s=None,
                        predicted_arrival_s=None,
                        predicted_arrival_iso=None,
                        reference_timetable_s=reference_timetable_s,
                        predicted_delay_s=None,
                        unavailable_reason="JOURNEY_COMPLETED",
                    )
                )
                continue

            try:
                raw_remaining = predictor.predict_remaining_time_s(
                    state=state,
                    target_stop=stop,
                    ordered_stops=ordered_stops,
                    last_visited_index=last_visited_idx,
                    history=causal_history,
                )
            except Exception as exc:  # noqa: BLE001 - BR-002 isolates any predictor error
                logger.warning(
                    "Prediction failed for journey=%s stop=%s: %s",
                    state.journey_id,
                    stop.stop_id,
                    exc,
                )
                raw_remaining = None

            if (
                raw_remaining is None
                or isinstance(raw_remaining, bool)
                or not isinstance(raw_remaining, (int, float))
                or not math.isfinite(float(raw_remaining))
            ):
                predictions.append(
                    StopPredictionDto(
                        stop_id=stop.stop_id,
                        stop_name=stop.name,
                        sequence_index=stop.sequence_index,
                        visited=False,
                        prediction_available=False,
                        remaining_time_s=None,
                        predicted_arrival_s=None,
                        predicted_arrival_iso=None,
                        reference_timetable_s=reference_timetable_s,
                        predicted_delay_s=None,
                        unavailable_reason="PREDICTION_UNAVAILABLE",
                    )
                )
                continue

            remaining_time_s = max(0, round(float(raw_remaining)))
            predicted_arrival_s = state.simulation_clock_s + remaining_time_s
            predicted_delay_s = (
                predicted_arrival_s - reference_timetable_s
                if reference_timetable_s is not None
                else None
            )

            predictions.append(
                StopPredictionDto(
                    stop_id=stop.stop_id,
                    stop_name=stop.name,
                    sequence_index=stop.sequence_index,
                    visited=False,
                    prediction_available=True,
                    remaining_time_s=remaining_time_s,
                    predicted_arrival_s=predicted_arrival_s,
                    predicted_arrival_iso=format_simulation_time_iso(predicted_arrival_s),
                    reference_timetable_s=reference_timetable_s,
                    predicted_delay_s=predicted_delay_s,
                    unavailable_reason=None,
                )
            )

        prediction_completed_at_ms = _now_ms()
        return predictions, prediction_completed_at_ms

    def build_journey_snapshot_dto(
        self,
        state: CanonicalVehicleState,
        stops: Sequence[RouteStopDto],
        *,
        departure_time_s: int,
        history: Sequence[CanonicalVehicleState] | None = None,
    ) -> JourneySnapshotDto:
        """Enrich a `CanonicalVehicleState` into a canonical `JourneySnapshotDto`."""
        predictions, prediction_completed_at_ms = self.predict_for_snapshot(
            state=state,
            stops=stops,
            departure_time_s=departure_time_s,
            history=history,
        )
        vehicle = VehicleStateDto(
            vehicle_id=state.vehicle_id,
            status=state.status,
            edge_id=state.edge_id,
            lane_position_m=state.lane_position_m,
            distance_travelled_m=state.distance_travelled_m,
            speed_mps=state.speed_mps,
            current_segment_index=state.current_segment_index,
            last_visited_stop_id=state.last_visited_stop_id,
            next_stop_id=state.next_stop_id,
            ongoing_stop_elapsed_s=state.ongoing_stop_elapsed_s,
            last_completed_stop_dwell_s=state.last_completed_stop_dwell_s,
        )
        generation_time_ms = max(prediction_completed_at_ms, _now_ms())
        return JourneySnapshotDto(
            source=state.source,
            journey_id=state.journey_id,
            route_id=state.route_id,
            scenario_id=state.scenario_id,
            execution_id=state.execution_id,
            sequence_number=state.sequence_number,
            simulation_clock_s=state.simulation_clock_s,
            playback_state=state.playback_state,
            demand_profile=state.demand_profile,
            model_version=self.model_version,
            worker_generated_at_ms=state.worker_generated_at_ms,
            prediction_completed_at_ms=prediction_completed_at_ms,
            generation_time_ms=generation_time_ms,
            vehicle=vehicle,
            predictions=predictions,
        )
