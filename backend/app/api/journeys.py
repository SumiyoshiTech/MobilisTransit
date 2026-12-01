"""Journeys REST endpoints, SSE live push stream, playback controls, and `SnapshotBus`.

Implements:
- `GET /journeys`
- `GET /journeys/{journey_id}/snapshot`
- `GET /journeys/{journey_id}/stream` (SSE `text/event-stream`, immediate push + keepalive)
- `POST /journeys/{journey_id}/playback` (`play`, `pause`, `step`, `restart`)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import cast

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, sessionmaker

from backend.app.adapter.source_adapter import (
    CanonicalVehicleState,
    PlaybackState,
    ReplaySourceAdapter,
)
from backend.app.api import ApiError
from backend.app.db.models import JourneyModel, VehicleSnapshotModel
from backend.app.db.repositories import (
    EntityNotFoundError,
    get_journey,
    get_journey_snapshots,
    get_route_stops,
    list_journeys,
)
from backend.app.db.session import session_scope
from backend.app.prediction.service import HISTORY_MAX_SNAPSHOTS, PredictionService
from backend.app.schemas.contracts import (
    DemandProfile,
    JourneySnapshotDto,
    JourneyStatus,
    JourneySummaryDto,
    PlaybackControlRequest,
    RouteStopDto,
    SnapshotSource,
)
from backend.app.simulation.replay import RecordedJourneyPlayer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/journeys", tags=["journeys"])

_DEFAULT_TICK_INTERVAL_S = 1.0
_DEFAULT_HEARTBEAT_INTERVAL_S = 15.0
_DISCONNECT_POLL_SLICE_S = 0.25


def _enqueue_latest(
    queue: asyncio.Queue[JourneySnapshotDto | None],
    item: JourneySnapshotDto | None,
) -> None:
    """Push `item` into bounded subscriber queue, dropping stale frames if client is slow."""
    if item is None:
        while queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(None)
        return

    if queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(item)


@dataclass(frozen=True)
class _Subscriber:
    subscriber_id: int
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[JourneySnapshotDto | None]


@dataclass
class _RegisteredPlayer:
    journey_id: str
    route_id: str
    departure_time_s: int
    stops: tuple[RouteStopDto, ...]
    canonical_snapshots: tuple[CanonicalVehicleState, ...]
    player: RecordedJourneyPlayer
    last_tick_mono: float
    op_lock: threading.Lock = field(default_factory=threading.Lock)


def _db_snapshots_to_canonical(
    journey: JourneyModel,
    db_snapshots: Sequence[VehicleSnapshotModel],
    adapter: ReplaySourceAdapter,
) -> list[CanonicalVehicleState]:
    """Convert persisted `VehicleSnapshotModel` rows into canonical replay vehicle states."""
    canonical: list[CanonicalVehicleState] = []
    for row in db_snapshots:
        canonical.append(
            adapter.adapt(
                {
                    "journey_id": journey.journey_id,
                    "route_id": journey.route_id,
                    "scenario_id": journey.scenario_id,
                    "execution_id": journey.execution_id,
                    "sequence_number": row.sequence_number,
                    "simulation_clock_s": row.simulation_clock_s,
                    "worker_generated_at_ms": row.worker_generated_at_ms,
                    "vehicle_id": row.vehicle_id,
                    "status": row.status,
                    "edge_id": row.edge_id,
                    "lane_position_m": row.lane_position_m,
                    "distance_travelled_m": row.distance_travelled_m,
                    "speed_mps": row.speed_mps,
                    "current_segment_index": row.current_segment_index,
                    "last_visited_stop_id": row.last_visited_stop_id,
                    "next_stop_id": row.next_stop_id,
                    "ongoing_stop_elapsed_s": row.ongoing_stop_elapsed_s,
                    "last_completed_stop_dwell_s": row.last_completed_stop_dwell_s,
                    "demand_profile": cast(DemandProfile, journey.demand_profile),
                },
                playback_state=cast(PlaybackState, journey.playback_state),
                execution_id=journey.execution_id,
                sequence_number=row.sequence_number,
                worker_generated_at_ms=row.worker_generated_at_ms,
            )
        )
    return canonical


class SnapshotBus:
    """Thread-safe latest-snapshot store, SSE fan-out broker, and `RecordedJourneyPlayer` registry."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        prediction_service: PredictionService,
        tick_interval_s: float = _DEFAULT_TICK_INTERVAL_S,
        heartbeat_interval_s: float = _DEFAULT_HEARTBEAT_INTERVAL_S,
        queue_maxsize: int = 32,
    ) -> None:
        self._session_factory = session_factory
        self._prediction_service = prediction_service
        self._tick_interval_s = tick_interval_s
        self.heartbeat_interval_s = heartbeat_interval_s
        self._queue_maxsize = queue_maxsize

        self._lock = threading.RLock()
        self._replay_adapter = ReplaySourceAdapter()
        self._latest_snapshots: dict[str, JourneySnapshotDto] = {}
        self._players: dict[str, _RegisteredPlayer] = {}
        self._subscribers: dict[str, set[_Subscriber]] = {}
        self._next_subscriber_id = 1
        self._closed = False
        self._playback_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the background playback ticker task."""
        with self._lock:
            self._closed = False
        if self._playback_task is None or self._playback_task.done():
            self._playback_task = asyncio.create_task(
                self._playback_loop(),
                name="snapshot-bus-playback-ticker",
            )

    async def close(self) -> None:
        """Stop playback ticker and notify all open SSE streams to terminate cleanly."""
        with self._lock:
            self._closed = True
            all_subscribers = [
                sub for sub_set in self._subscribers.values() for sub in sub_set
            ]

        for sub in all_subscribers:
            if sub.loop.is_closed():
                continue
            with contextlib.suppress(RuntimeError):
                sub.loop.call_soon_threadsafe(_enqueue_latest, sub.queue, None)

        task = self._playback_task
        self._playback_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def subscriber_count(self, journey_id: str | None = None) -> int:
        """Return number of currently connected SSE subscribers (total or per journey)."""
        with self._lock:
            if journey_id is not None:
                return len(self._subscribers.get(journey_id, ()))
            return sum(len(subs) for subs in self._subscribers.values())

    def subscribe_with_initial(
        self,
        journey_id: str,
    ) -> tuple[_Subscriber, JourneySnapshotDto | None]:
        """Atomically register an SSE subscriber and capture the current latest snapshot."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[JourneySnapshotDto | None] = asyncio.Queue(
            maxsize=self._queue_maxsize
        )
        with self._lock:
            sub = _Subscriber(
                subscriber_id=self._next_subscriber_id,
                loop=loop,
                queue=queue,
            )
            self._next_subscriber_id += 1
            self._subscribers.setdefault(journey_id, set()).add(sub)
            initial = self._latest_snapshots.get(journey_id)
            if self._closed:
                _enqueue_latest(queue, None)
            return sub, initial

    def unsubscribe(self, journey_id: str, subscriber: _Subscriber) -> None:
        """Remove an SSE subscriber and prune empty subscriber sets to prevent memory leaks."""
        with self._lock:
            subs = self._subscribers.get(journey_id)
            if subs is None:
                return
            subs.discard(subscriber)
            if not subs:
                self._subscribers.pop(journey_id, None)

    def publish(self, snapshot: JourneySnapshotDto) -> None:
        """Store `snapshot` as latest and push immediately to all SSE subscribers."""
        with self._lock:
            self._latest_snapshots[snapshot.journey_id] = snapshot
            subscribers = list(self._subscribers.get(snapshot.journey_id, ()))

        for sub in subscribers:
            if sub.loop.is_closed():
                continue
            with contextlib.suppress(RuntimeError):
                sub.loop.call_soon_threadsafe(_enqueue_latest, sub.queue, snapshot)

    def _causal_history_for_player(
        self,
        reg: _RegisteredPlayer,
        current_state: CanonicalVehicleState,
    ) -> list[CanonicalVehicleState]:
        idx = reg.player.current_index
        start = max(0, idx - (HISTORY_MAX_SNAPSHOTS - 1))
        prefix = list(reg.canonical_snapshots[start:idx])
        prefix.append(current_state)
        return prefix

    def register_recorded_journey(
        self,
        *,
        journey_id: str,
        route_id: str,
        departure_time_s: int,
        stops: Sequence[RouteStopDto],
        snapshots: Sequence[CanonicalVehicleState],
        execution_id: str | None = None,
        initial_state: PlaybackState = "PAUSED",
        replace_existing: bool = True,
    ) -> JourneySnapshotDto:
        """Register a `RecordedJourneyPlayer` for `journey_id` and publish its initial snapshot."""
        if not snapshots:
            raise ApiError(
                status_code=409,
                error_code="SNAPSHOT_UNAVAILABLE",
                message=f"Journey {journey_id!r} has no recorded snapshots available.",
                details={"journey_id": journey_id},
            )

        ordered_stops = tuple(sorted(stops, key=lambda s: s.sequence_index))
        canonical_tuple = tuple(snapshots)
        player = RecordedJourneyPlayer(
            canonical_tuple,
            execution_id=execution_id,
            initial_state=initial_state,
            adapter=self._replay_adapter,
        )
        reg = _RegisteredPlayer(
            journey_id=journey_id,
            route_id=route_id,
            departure_time_s=departure_time_s,
            stops=ordered_stops,
            canonical_snapshots=canonical_tuple,
            player=player,
            last_tick_mono=time.monotonic(),
        )
        initial_vehicle = player.current_state()
        initial_dto = self._prediction_service.build_journey_snapshot_dto(
            state=initial_vehicle,
            stops=ordered_stops,
            departure_time_s=departure_time_s,
            history=[initial_vehicle],
        )

        with self._lock:
            if not replace_existing and journey_id in self._latest_snapshots:
                return self._latest_snapshots[journey_id]
            self._players[journey_id] = reg
            self._latest_snapshots[journey_id] = initial_dto
            subscribers = list(self._subscribers.get(journey_id, ()))

        for sub in subscribers:
            if sub.loop.is_closed():
                continue
            with contextlib.suppress(RuntimeError):
                sub.loop.call_soon_threadsafe(_enqueue_latest, sub.queue, initial_dto)

        return initial_dto

    def ensure_journey_loaded(self, journey_id: str) -> JourneySnapshotDto:
        """Return latest snapshot for `journey_id`, lazily hydrating from DB if needed."""
        with self._lock:
            existing = self._latest_snapshots.get(journey_id)
            if existing is not None:
                return existing

        with session_scope(self._session_factory) as session:
            journey = get_journey(session, journey_id)
            if journey is None:
                raise EntityNotFoundError(f"Journey {journey_id!r} does not exist.")
            db_snapshots = get_journey_snapshots(session, journey_id)
            if not db_snapshots:
                raise ApiError(
                    status_code=409,
                    error_code="SNAPSHOT_UNAVAILABLE",
                    message=f"Journey {journey_id!r} has no recorded snapshots.",
                    details={"journey_id": journey_id},
                )
            stops = get_route_stops(session, journey.route_id)
            canonical_snaps = _db_snapshots_to_canonical(
                journey, db_snapshots, self._replay_adapter
            )
            initial_playback: PlaybackState = (
                "PLAYING" if journey.playback_state == "PLAYING" else "PAUSED"
            )
            route_id = journey.route_id
            departure_time_s = journey.departure_time_s
            execution_id = journey.execution_id

        with self._lock:
            existing = self._latest_snapshots.get(journey_id)
            if existing is not None:
                return existing

        return self.register_recorded_journey(
            journey_id=journey_id,
            route_id=route_id,
            departure_time_s=departure_time_s,
            stops=stops,
            snapshots=canonical_snaps,
            execution_id=execution_id,
            initial_state=initial_playback,
            replace_existing=False,
        )

    def _persist_playback_metadata(
        self,
        journey_id: str,
        *,
        playback_state: PlaybackState,
        execution_id: str,
    ) -> None:
        try:
            with session_scope(self._session_factory) as session:
                journey = get_journey(session, journey_id)
                if journey is not None:
                    journey.playback_state = playback_state
                    journey.execution_id = execution_id
        except Exception:
            logger.debug(
                "Could not persist playback metadata update for journey %s.",
                journey_id,
                exc_info=True,
            )

    def control_playback(
        self,
        journey_id: str,
        command: PlaybackControlRequest,
    ) -> JourneySnapshotDto:
        """Execute `play`, `pause`, `step`, or `restart`, publish to SSE, and return snapshot."""
        self.ensure_journey_loaded(journey_id)

        with self._lock:
            reg = self._players.get(journey_id)
        if reg is None:
            raise ApiError(
                status_code=409,
                error_code="PLAYBACK_NOT_SUPPORTED",
                message=f"Journey {journey_id!r} does not have an interactive replay player.",
                details={"journey_id": journey_id},
            )

        with reg.op_lock:
            if command.action == "play":
                state = reg.player.play()
            elif command.action == "pause":
                state = reg.player.pause()
            elif command.action == "step":
                state = reg.player.step(steps=command.steps)
            elif command.action == "restart":
                state = reg.player.restart(auto_play=command.auto_play)
            else:  # pragma: no cover - guarded by Pydantic Literal
                raise ApiError(
                    status_code=422,
                    error_code="VALIDATION_ERROR",
                    message=f"Unsupported playback action: {command.action!r}",
                )

            reg.last_tick_mono = time.monotonic()
            history = self._causal_history_for_player(reg, state)
            snapshot = self._prediction_service.build_journey_snapshot_dto(
                state=state,
                stops=reg.stops,
                departure_time_s=reg.departure_time_s,
                history=history,
            )
            self.publish(snapshot)

        self._persist_playback_metadata(
            journey_id,
            playback_state=snapshot.playback_state,
            execution_id=snapshot.execution_id,
        )
        return snapshot

    def _tick_due_players(self) -> list[tuple[str, PlaybackState, str]]:
        """Advance any `PLAYING` journey whose tick interval has elapsed."""
        with self._lock:
            registered = list(self._players.values())

        state_transitions: list[tuple[str, PlaybackState, str]] = []
        now_mono = time.monotonic()

        for reg in registered:
            if reg.player.playback_state != "PLAYING":
                continue
            with reg.op_lock:
                if reg.player.playback_state != "PLAYING":
                    continue
                if now_mono - reg.last_tick_mono < self._tick_interval_s:
                    continue
                prev_state = reg.player.playback_state
                state = reg.player.tick()
                reg.last_tick_mono = now_mono
                history = self._causal_history_for_player(reg, state)
                snapshot = self._prediction_service.build_journey_snapshot_dto(
                    state=state,
                    stops=reg.stops,
                    departure_time_s=reg.departure_time_s,
                    history=history,
                )
                self.publish(snapshot)
                if state.playback_state != prev_state:
                    state_transitions.append(
                        (reg.journey_id, state.playback_state, state.execution_id)
                    )

        return state_transitions

    async def _playback_loop(self) -> None:
        poll_sleep = max(0.05, min(0.25, self._tick_interval_s / 2.0))
        while True:
            with self._lock:
                if self._closed:
                    return
            transitions = self._tick_due_players()
            for journey_id, playback_state, execution_id in transitions:
                await asyncio.to_thread(
                    self._persist_playback_metadata,
                    journey_id,
                    playback_state=playback_state,
                    execution_id=execution_id,
                )
            await asyncio.sleep(poll_sleep)


@router.get("", response_model=list[JourneySummaryDto])
def get_journeys(
    request: Request,
    route_id: str | None = None,
    source: SnapshotSource | None = None,
    status: JourneyStatus | None = None,
) -> list[JourneySummaryDto]:
    """List persisted active and recorded journeys with optional filtering."""
    with session_scope(request.app.state.session_factory) as session:
        return list_journeys(session, route_id=route_id, source=source, status=status)


@router.get("/{journey_id}/snapshot", response_model=JourneySnapshotDto)
def get_journey_snapshot(journey_id: str, request: Request) -> JourneySnapshotDto:
    """Return the canonical latest state + downstream prediction snapshot for `journey_id`."""
    snapshot_bus: SnapshotBus = request.app.state.snapshot_bus
    return snapshot_bus.ensure_journey_loaded(journey_id)


@router.get("/{journey_id}/stream")
async def stream_journey_snapshots(journey_id: str, request: Request) -> StreamingResponse:
    """Stream `JourneySnapshotDto` updates over Server-Sent Events (`text/event-stream`)."""
    snapshot_bus: SnapshotBus = request.app.state.snapshot_bus
    await asyncio.to_thread(snapshot_bus.ensure_journey_loaded, journey_id)

    async def _event_stream() -> AsyncIterator[str]:
        subscriber: _Subscriber | None = None
        last_emit_mono = time.monotonic()
        try:
            subscriber, initial_snapshot = snapshot_bus.subscribe_with_initial(journey_id)
            if initial_snapshot is not None:
                yield f"event: snapshot\ndata: {initial_snapshot.model_dump_json()}\n\n"
                last_emit_mono = time.monotonic()

            while True:
                if await request.is_disconnected():
                    break

                heartbeat_s = max(0.05, float(snapshot_bus.heartbeat_interval_s))
                elapsed = time.monotonic() - last_emit_mono
                remaining_heartbeat = max(0.0, heartbeat_s - elapsed)
                wait_slice = min(_DISCONNECT_POLL_SLICE_S, max(0.02, remaining_heartbeat))

                try:
                    item = await asyncio.wait_for(subscriber.queue.get(), timeout=wait_slice)
                except TimeoutError:
                    if await request.is_disconnected():
                        break
                    if (time.monotonic() - last_emit_mono) >= heartbeat_s:
                        yield ": keepalive\n\n"
                        last_emit_mono = time.monotonic()
                    continue

                if item is None:
                    break

                yield f"event: snapshot\ndata: {item.model_dump_json()}\n\n"
                last_emit_mono = time.monotonic()
        finally:
            if subscriber is not None:
                snapshot_bus.unsubscribe(journey_id, subscriber)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{journey_id}/playback", response_model=JourneySnapshotDto)
def post_journey_playback(
    journey_id: str,
    body: PlaybackControlRequest,
    request: Request,
) -> JourneySnapshotDto:
    """Control recorded journey replay (`play`, `pause`, `step`, `restart`) and notify SSE."""
    snapshot_bus: SnapshotBus = request.app.state.snapshot_bus
    return snapshot_bus.control_playback(journey_id, body)
