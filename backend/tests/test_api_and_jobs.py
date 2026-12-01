"""Comprehensive REST, SSE, playback, prediction, telemetry, and paired experiment tests (T004)."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from backend.app.adapter.source_adapter import CanonicalVehicleState
from backend.app.api.journeys import SnapshotBus, stream_journey_snapshots
from backend.app.db.repositories import list_journeys
from backend.app.db.session import session_scope
from backend.app.jobs.experiment_manager import ExperimentJobManager
from backend.app.main import DEMO_JOURNEY_ID, create_app
from backend.app.prediction.service import (
    DEFAULT_FALLBACK_MODEL_VERSION,
    PredictionService,
)
from backend.app.schemas.contracts import (
    ErrorEnvelope,
    ExperimentComparisonDto,
    ExperimentDetailDto,
    JourneySnapshotDto,
    PlaybackControlRequest,
    RouteStopDto,
    TelemetrySummaryDto,
)
from backend.app.settings import Settings
from backend.app.simulation.manifest_loader import DEFAULT_FIXTURE_NETWORK_DIR
from backend.app.simulation.traci_runner import (
    ObservedStopArrival,
    RawVehicleState,
    SimulationRunConfig,
    SimulationRunResult,
)


def _make_test_settings(tmp_path: Path, **overrides: Any) -> Settings:
    db_file = tmp_path / "mobilistransit_test.db"
    params: dict[str, Any] = {
        "database_url": f"sqlite:///{db_file.as_posix()}",
        "sumo_network_dir": DEFAULT_FIXTURE_NETWORK_DIR,
        "active_model_pointer": tmp_path / "missing_active_model.json",
        "max_concurrent_sumo_jobs": 1,
        "sumo_run_timeout_s": 120,
    }
    params.update(overrides)
    return Settings(_env_file=None, **params)  # type: ignore[call-arg]


def _make_stub_sim_result(
    config: SimulationRunConfig,
    *,
    extra_downstream_delay_s: int = 0,
) -> SimulationRunResult:
    base_arrivals = [35, 100, 175, 255]
    hold_offset = config.stop_hold_s + extra_downstream_delay_s
    arrivals = [
        ObservedStopArrival(
            stop_id=sid,
            sequence_index=idx,
            sumo_bus_stop_id=f"bs_{sid.lower()}",
            observed_arrival_s=base_arrivals[idx] + (hold_offset if idx >= 2 else 0),
            dwell_duration_s=10 + (config.stop_hold_s if sid == config.intervention_stop_id else 0),
        )
        for idx, sid in enumerate(("P01", "P02", "P03", "P04"))
    ]
    snapshots = [
        RawVehicleState(
            journey_id=config.journey_id,
            route_id="LINE-9",
            scenario_id=config.scenario_id,
            execution_id=config.execution_id,
            sequence_number=seq,
            simulation_clock_s=config.departure_time_s + seq * 10,
            worker_generated_at_ms=int(time.time() * 1000),
            vehicle_id="bus_line9_0",
            status="COMPLETED" if seq == 3 else "IN_TRANSIT",
            edge_id=f"e{seq - 1}",
            lane_position_m=float(seq * 40),
            distance_travelled_m=float(seq * 300),
            speed_mps=0.0 if seq == 3 else 8.0,
            current_segment_index=min(seq, 3),
            last_visited_stop_id="P01" if seq >= 2 else None,
            next_stop_id="P02" if seq < 3 else None,
            ongoing_stop_elapsed_s=0,
            last_completed_stop_dwell_s=10 if seq >= 2 else 0,
            demand_profile=config.demand_profile,
        )
        for seq in range(1, 4)
    ]
    return SimulationRunResult(
        config=config,
        network_version="sample-line9-v1.0",
        raw_snapshots=snapshots,
        observed_arrivals=arrivals,
        completed_cleanly=True,
        sim_duration_s=max(0, arrivals[-1].observed_arrival_s - config.departure_time_s),
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def shared_app_client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    """Module-scoped TestClient backed by an isolated temp SQLite DB on `sample_line9`."""
    tmp_dir = tmp_path_factory.mktemp("t004_shared")
    settings = _make_test_settings(tmp_dir)
    app = create_app(settings)
    with TestClient(app) as client:
        yield client


class TestSystemAndRoutesEndpoints:
    def test_health_and_time_endpoints(self, shared_app_client: TestClient) -> None:
        health_resp = shared_app_client.get("/health")
        assert health_resp.status_code == 200
        health = health_resp.json()
        assert health["status"] == "ok"
        assert health["db_available"] is True
        assert health["sumo_available"] is True
        assert health["route_id"] == "LINE-9"
        assert health["network_version"] == "sample-line9-v1.0"
        assert health["model_version"] == DEFAULT_FALLBACK_MODEL_VERSION
        assert health["llm_provider"] == "ollama"
        assert abs(health["server_wall_time_ms"] - int(time.time() * 1000)) < 10_000
        assert "SUMO" in health["simulation_domain_notice"]

        time_resp = shared_app_client.get("/time")
        assert time_resp.status_code == 200
        time_body = time_resp.json()
        assert abs(time_body["server_wall_time_ms"] - int(time.time() * 1000)) < 5_000
        assert "T" in time_body["server_time_iso"]

    def test_routes_and_ordered_stops_endpoints(self, shared_app_client: TestClient) -> None:
        routes_resp = shared_app_client.get("/routes")
        assert routes_resp.status_code == 200
        routes = routes_resp.json()
        assert len(routes) == 1
        assert routes[0]["route_id"] == "LINE-9"
        assert routes[0]["route_code"] == "L9"
        assert routes[0]["network_version"] == "sample-line9-v1.0"
        assert routes[0]["stop_count"] == 4

        stops_resp = shared_app_client.get("/routes/LINE-9/stops")
        assert stops_resp.status_code == 200
        stops = stops_resp.json()
        assert [s["stop_id"] for s in stops] == ["P01", "P02", "P03", "P04"]
        assert [s["sequence_index"] for s in stops] == [0, 1, 2, 3]
        assert stops[0]["reference_offset_s"] == 0
        assert stops[3]["reference_offset_s"] is None
        assert all(s["ar_marker_id"] is not None for s in stops)

    def test_not_found_and_cors_return_structured_error_envelope(
        self, shared_app_client: TestClient
    ) -> None:
        missing_route = shared_app_client.get("/routes/UNKNOWN-LINE/stops")
        assert missing_route.status_code == 404
        env = ErrorEnvelope.model_validate(missing_route.json())
        assert env.error_code == "NOT_FOUND"

        unknown_path = shared_app_client.get("/this-route-does-not-exist")
        assert unknown_path.status_code == 404
        env_path = ErrorEnvelope.model_validate(unknown_path.json())
        assert env_path.error_code == "NOT_FOUND"

        cors_resp = shared_app_client.options(
            "/routes",
            headers={
                "Origin": "http://192.168.1.50:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert cors_resp.status_code == 200
        assert cors_resp.headers.get("access-control-allow-origin") == "*"

    def test_unexpected_internal_error_returns_sanitized_error_envelope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        with TestClient(app, raise_server_exceptions=False) as client:
            def _boom(_session: Any) -> Any:
                raise RuntimeError("secret-db-token-should-never-leak")

            monkeypatch.setattr("backend.app.api.routes.list_routes", _boom)
            resp = client.get("/routes")
            assert resp.status_code == 500
            env = ErrorEnvelope.model_validate(resp.json())
            assert env.error_code == "INTERNAL_SERVER_ERROR"
            assert "secret-db-token" not in env.message
            assert "secret-db-token" not in json.dumps(env.details)


class TestJourneysSnapshotAndPredictions:
    def test_seeded_demo_journey_snapshot_metadata_and_br001(
        self, shared_app_client: TestClient
    ) -> None:
        journeys_resp = shared_app_client.get("/journeys")
        assert journeys_resp.status_code == 200
        journeys = journeys_resp.json()
        assert any(j["journey_id"] == DEMO_JOURNEY_ID for j in journeys)

        filtered = shared_app_client.get(
            "/journeys",
            params={"route_id": "LINE-9", "source": "RECORDED_REPLAY", "status": "ACTIVE"},
        )
        assert filtered.status_code == 200
        assert any(j["journey_id"] == DEMO_JOURNEY_ID for j in filtered.json())

        snap_resp = shared_app_client.get(f"/journeys/{DEMO_JOURNEY_ID}/snapshot")
        assert snap_resp.status_code == 200
        raw_snap = snap_resp.json()

        # Verify all mandatory metadata fields required by T004 & ARCHITECTURE.md §4.2
        for mandatory_field in (
            "source",
            "journey_id",
            "route_id",
            "scenario_id",
            "execution_id",
            "sequence_number",
            "simulation_clock_s",
            "playback_state",
            "generation_time_ms",
            "model_version",
        ):
            assert mandatory_field in raw_snap and raw_snap[mandatory_field] is not None

        snapshot = JourneySnapshotDto.model_validate(raw_snap)
        assert snapshot.journey_id == DEMO_JOURNEY_ID
        assert snapshot.source == "RECORDED_REPLAY"
        assert snapshot.model_version == DEFAULT_FALLBACK_MODEL_VERSION
        assert len(snapshot.predictions) == 4

        preds_by_stop = {p.stop_id: p for p in snapshot.predictions}
        # P02 and P03 have reference timetables -> BR-001 delay = predicted_arrival - reference
        for stop_id in ("P02", "P03"):
            p = preds_by_stop[stop_id]
            assert p.prediction_available is True
            assert p.reference_timetable_s is not None
            assert p.predicted_arrival_s is not None
            assert p.remaining_time_s == p.predicted_arrival_s - snapshot.simulation_clock_s
            assert p.predicted_delay_s == p.predicted_arrival_s - p.reference_timetable_s

        # P04 has reference_offset_s=None -> BR-001 MUST omit predicted_delay_s
        p04 = preds_by_stop["P04"]
        assert p04.prediction_available is True
        assert p04.reference_timetable_s is None
        assert p04.predicted_delay_s is None
        assert p04.remaining_time_s is not None
        assert p04.predicted_arrival_s == snapshot.simulation_clock_s + p04.remaining_time_s

    def test_missing_journey_snapshot_returns_404_error_envelope(
        self, shared_app_client: TestClient
    ) -> None:
        resp = shared_app_client.get("/journeys/J-DOES-NOT-EXIST/snapshot")
        assert resp.status_code == 404
        env = ErrorEnvelope.model_validate(resp.json())
        assert env.error_code == "NOT_FOUND"

    def test_br002_failed_predictor_marks_unavailable_without_fabricating_times(self) -> None:
        class _BrokenPredictor:
            model_version = "broken-test-v0.0.1"

            def predict_remaining_time_s(
                self,
                state: CanonicalVehicleState,
                target_stop: RouteStopDto,
                ordered_stops: list[RouteStopDto],
                last_visited_index: int,
                history: list[CanonicalVehicleState],
            ) -> float | None:
                _ = (state, ordered_stops, last_visited_index, history)
                if target_stop.stop_id == "P02":
                    raise RuntimeError("Simulated inference crash")
                return None

        service = PredictionService(predictor=_BrokenPredictor())  # type: ignore[arg-type]
        stops = [
            RouteStopDto(
                route_id="LINE-9",
                stop_id="P01",
                sumo_bus_stop_id="bs_p01",
                name="Stop 1",
                sequence_index=0,
                distance_from_start_m=0.0,
                x_norm=0.1,
                y_norm=0.5,
                reference_offset_s=0,
            ),
            RouteStopDto(
                route_id="LINE-9",
                stop_id="P02",
                sumo_bus_stop_id="bs_p02",
                name="Stop 2",
                sequence_index=1,
                distance_from_start_m=500.0,
                x_norm=0.5,
                y_norm=0.5,
                reference_offset_s=60,
            ),
            RouteStopDto(
                route_id="LINE-9",
                stop_id="P03",
                sumo_bus_stop_id="bs_p03",
                name="Stop 3",
                sequence_index=2,
                distance_from_start_m=1000.0,
                x_norm=0.9,
                y_norm=0.5,
                reference_offset_s=None,
            ),
        ]
        state = CanonicalVehicleState(
            source="RECORDED_REPLAY",
            journey_id="J-BR002",
            route_id="LINE-9",
            scenario_id="SCEN-1",
            execution_id="exec-1",
            sequence_number=1,
            simulation_clock_s=40,
            playback_state="PAUSED",
            worker_generated_at_ms=int(time.time() * 1000),
            vehicle_id="bus_line9_0",
            status="IN_TRANSIT",
            edge_id="e1",
            lane_position_m=100.0,
            distance_travelled_m=100.0,
            speed_mps=8.0,
            current_segment_index=1,
            last_visited_stop_id="P01",
            next_stop_id="P02",
            demand_profile="campus_rush",
        )
        dto = service.build_journey_snapshot_dto(state, stops, departure_time_s=30)
        assert dto.model_version == "broken-test-v0.0.1"
        preds = {p.stop_id: p for p in dto.predictions}
        assert preds["P01"].visited is True
        assert preds["P01"].prediction_available is False
        for stop_id in ("P02", "P03"):
            p = preds[stop_id]
            assert p.visited is False
            assert p.prediction_available is False
            assert p.remaining_time_s is None
            assert p.predicted_arrival_s is None
            assert p.predicted_arrival_iso is None
            assert p.predicted_delay_s is None
            assert p.unavailable_reason == "PREDICTION_UNAVAILABLE"

    def test_prediction_service_rejects_pointer_path_traversal_and_falls_back(
        self, tmp_path: Path
    ) -> None:
        artifacts_dir = tmp_path / "artifacts"
        artifacts_dir.mkdir()
        outside_dir = tmp_path / "outside_bundle"
        outside_dir.mkdir()
        pointer = artifacts_dir / "active_model.json"
        pointer.write_text(
            json.dumps({"artifact_dir": "../outside_bundle", "model_version": "evil-v1"}),
            encoding="utf-8",
        )
        service = PredictionService(active_model_pointer=pointer)
        assert service.using_fallback is True
        assert service.model_version == DEFAULT_FALLBACK_MODEL_VERSION

    def test_server_restart_preserves_seeded_journey_without_rerunning_sumo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app1 = create_app(settings)
        with TestClient(app1) as client1:
            assert client1.get(f"/journeys/{DEMO_JOURNEY_ID}/snapshot").status_code == 200
            with session_scope(app1.state.session_factory) as session:
                count_after_first = len(list_journeys(session))
            assert count_after_first == 1

        # Second boot against same DB must NOT invoke SUMO again
        def _fail_if_sumo_called(_cfg: SimulationRunConfig) -> SimulationRunResult:
            raise AssertionError("SUMO should not be invoked when DB already contains journeys.")

        monkeypatch.setattr("backend.app.main.run_sumo_simulation", _fail_if_sumo_called)
        app2 = create_app(settings)
        with TestClient(app2) as client2:
            snap = client2.get(f"/journeys/{DEMO_JOURNEY_ID}/snapshot")
            assert snap.status_code == 200
            assert snap.json()["journey_id"] == DEMO_JOURNEY_ID


class TestPlaybackControlsAndSseStream:
    def test_playback_pause_step_play_and_restart_invariants(self, tmp_path: Path) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        with TestClient(app) as client:
            bus: SnapshotBus = app.state.snapshot_bus
            bus._tick_interval_s = 0.1  # Speed up ticker verification

            # 1. Pause freezes simulation_clock_s (BR-003)
            paused = client.post(
                f"/journeys/{DEMO_JOURNEY_ID}/playback",
                json={"action": "pause"},
            )
            assert paused.status_code == 200
            paused_dto = JourneySnapshotDto.model_validate(paused.json())
            assert paused_dto.playback_state == "PAUSED"
            clock_before_wait = paused_dto.simulation_clock_s
            seq_before_wait = paused_dto.sequence_number

            time.sleep(0.35)
            after_wait = JourneySnapshotDto.model_validate(
                client.get(f"/journeys/{DEMO_JOURNEY_ID}/snapshot").json()
            )
            assert after_wait.simulation_clock_s == clock_before_wait
            assert after_wait.sequence_number == seq_before_wait

            # 2. Step advances sequence_number and simulation_clock_s
            stepped = client.post(
                f"/journeys/{DEMO_JOURNEY_ID}/playback",
                json={"action": "step", "steps": 3},
            )
            assert stepped.status_code == 200
            stepped_dto = JourneySnapshotDto.model_validate(stepped.json())
            assert stepped_dto.sequence_number == seq_before_wait + 1
            assert stepped_dto.simulation_clock_s > clock_before_wait

            # 3. Play advances via background ticker, then pause freezes again
            played = client.post(
                f"/journeys/{DEMO_JOURNEY_ID}/playback",
                json={"action": "play"},
            )
            assert played.status_code == 200
            assert played.json()["playback_state"] == "PLAYING"
            seq_on_play = played.json()["sequence_number"]

            time.sleep(0.45)
            ticked = JourneySnapshotDto.model_validate(
                client.get(f"/journeys/{DEMO_JOURNEY_ID}/snapshot").json()
            )
            assert ticked.sequence_number > seq_on_play

            # 4. Restart issues a brand new execution_id with sequence_number == 1 (BR-009)
            old_execution_id = ticked.execution_id
            restarted = client.post(
                f"/journeys/{DEMO_JOURNEY_ID}/playback",
                json={"action": "restart", "auto_play": False},
            )
            assert restarted.status_code == 200
            restarted_dto = JourneySnapshotDto.model_validate(restarted.json())
            assert restarted_dto.execution_id != old_execution_id
            assert restarted_dto.sequence_number == 1
            assert restarted_dto.playback_state == "PAUSED"

            # Invalid action -> 422 ErrorEnvelope
            bad_action = client.post(
                f"/journeys/{DEMO_JOURNEY_ID}/playback",
                json={"action": "rewind"},
            )
            assert bad_action.status_code == 422
            assert ErrorEnvelope.model_validate(bad_action.json()).error_code == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_sse_stream_pushes_step_within_1s_sends_keepalive_and_cleans_up(
        self, tmp_path: Path
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        port = _find_free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(config)
        server_task = asyncio.create_task(server.serve())

        base_url = f"http://127.0.0.1:{port}"
        try:
            async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
                # Wait for uvicorn startup + lifespan completion
                for _ in range(100):
                    try:
                        resp = await client.get("/health")
                        if resp.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    pytest.fail("Live uvicorn test server failed to start in time.")

                # Unknown journey on SSE stream must return 404 ErrorEnvelope
                missing_stream = await client.get("/journeys/J-UNKNOWN/stream")
                assert missing_stream.status_code == 404
                assert (
                    ErrorEnvelope.model_validate(missing_stream.json()).error_code == "NOT_FOUND"
                )

                # Shorten keepalive so we test heartbeat frames quickly
                app.state.snapshot_bus.heartbeat_interval_s = 0.2

                async def _read_next_sse_event(
                    line_iter: Any,
                ) -> tuple[str | None, str | None, list[str]]:
                    event_name: str | None = None
                    data_lines: list[str] = []
                    comments: list[str] = []
                    async for raw_line in line_iter:
                        line = raw_line.strip("\r\n")
                        if line.startswith(":"):
                            comments.append(line)
                            continue
                        if line.startswith("event:"):
                            event_name = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line.split(":", 1)[1].strip())
                        elif line == "":
                            if event_name is not None or data_lines:
                                return event_name, "\n".join(data_lines), comments
                            if comments:
                                return None, None, comments
                    return event_name, ("\n".join(data_lines) if data_lines else None), comments

                async with client.stream("GET", f"/journeys/{DEMO_JOURNEY_ID}/stream") as stream:
                    assert stream.status_code == 200
                    assert "text/event-stream" in stream.headers.get("content-type", "")
                    line_iter = stream.aiter_lines()

                    # 1. Immediate initial snapshot event
                    ev_name, ev_data, _ = await asyncio.wait_for(
                        _read_next_sse_event(line_iter), timeout=2.0
                    )
                    assert ev_name == "snapshot"
                    assert ev_data is not None
                    initial_dto = JourneySnapshotDto.model_validate_json(ev_data)
                    assert initial_dto.journey_id == DEMO_JOURNEY_ID
                    assert app.state.snapshot_bus.subscriber_count(DEMO_JOURNEY_ID) == 1

                    # 2. Idle keepalive heartbeat frame
                    ka_ev, ka_data, ka_comments = await asyncio.wait_for(
                        _read_next_sse_event(line_iter), timeout=2.0
                    )
                    assert ka_ev is None and ka_data is None
                    assert any("keepalive" in c for c in ka_comments)

                    # 3. Step playback and verify SSE push arrives in < 1.0 s (DEC-003)
                    t_start = time.monotonic()
                    step_resp = await client.post(
                        f"/journeys/{DEMO_JOURNEY_ID}/playback",
                        json={"action": "step", "steps": 2},
                    )
                    assert step_resp.status_code == 200
                    expected_seq = step_resp.json()["sequence_number"]

                    pushed_dto: JourneySnapshotDto | None = None
                    while True:
                        ev_name, ev_data, _ = await asyncio.wait_for(
                            _read_next_sse_event(line_iter), timeout=1.0
                        )
                        if ev_name == "snapshot" and ev_data is not None:
                            pushed_dto = JourneySnapshotDto.model_validate_json(ev_data)
                            break
                    latency_s = time.monotonic() - t_start
                    assert pushed_dto is not None
                    assert pushed_dto.sequence_number == expected_seq
                    assert latency_s < 1.0

                # 4. Disconnected SSE client must unsubscribe cleanly with zero leaked queues
                for _ in range(30):
                    if app.state.snapshot_bus.subscriber_count(DEMO_JOURNEY_ID) == 0:
                        break
                    await asyncio.sleep(0.05)
                assert app.state.snapshot_bus.subscriber_count(DEMO_JOURNEY_ID) == 0
        finally:
            server.should_exit = True
            await asyncio.wait_for(server_task, timeout=10.0)

    @pytest.mark.asyncio
    async def test_snapshot_bus_backpressure_drops_stale_frames_without_blocking(
        self, shared_app_client: TestClient
    ) -> None:
        bus: SnapshotBus = shared_app_client.app.state.snapshot_bus  # type: ignore[attr-defined]
        base_snapshot = bus.ensure_journey_loaded(DEMO_JOURNEY_ID)
        bus._queue_maxsize = 2
        subscriber, _ = bus.subscribe_with_initial(DEMO_JOURNEY_ID)
        try:
            for seq in range(10, 15):
                bus.publish(base_snapshot.model_copy(update={"sequence_number": seq}))
            # Let scheduled call_soon_threadsafe callbacks flush
            await asyncio.sleep(0.05)

            received: list[int] = []
            while not subscriber.queue.empty():
                item = subscriber.queue.get_nowait()
                if item is not None:
                    received.append(item.sequence_number)
            assert received == [13, 14]
        finally:
            bus.unsubscribe(DEMO_JOURNEY_ID, subscriber)
            bus._queue_maxsize = 32
            # Restore original latest snapshot on shared bus
            bus.publish(base_snapshot)

    @pytest.mark.asyncio
    async def test_sse_pre_body_abort_does_not_leak_subscriber(
        self, shared_app_client: TestClient
    ) -> None:
        bus: SnapshotBus = shared_app_client.app.state.snapshot_bus  # type: ignore[attr-defined]
        assert bus.subscriber_count(DEMO_JOURNEY_ID) == 0

        class _StubRequest:
            def __init__(self, app_obj: Any) -> None:
                self.app = app_obj

            async def is_disconnected(self) -> bool:
                return False

        response = await stream_journey_snapshots(
            DEMO_JOURNEY_ID,
            _StubRequest(shared_app_client.app),  # type: ignore[arg-type]
        )
        # Before body iteration starts (e.g. client disconnects pre-body), zero subscribers exist
        assert bus.subscriber_count(DEMO_JOURNEY_ID) == 0

        body_iter = response.body_iterator
        first_chunk = await anext(body_iter)  # type: ignore[arg-type]
        assert "event: snapshot" in str(first_chunk)
        assert bus.subscriber_count(DEMO_JOURNEY_ID) == 1

        await body_iter.aclose()  # type: ignore[union-attr]
        assert bus.subscriber_count(DEMO_JOURNEY_ID) == 0

    def test_concurrent_cold_hydration_preserves_winning_player_without_overwrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        with TestClient(app):
            bus: SnapshotBus = app.state.snapshot_bus
            # Evict J-DEMO-001 from memory so it must be cold-hydrated from DB concurrently
            with bus._lock:
                bus._players.pop(DEMO_JOURNEY_ID, None)
                bus._latest_snapshots.pop(DEMO_JOURNEY_ID, None)

            orig_build = bus._prediction_service.build_journey_snapshot_dto
            both_entered_build = threading.Barrier(2)
            first_registered = threading.Event()
            thread_order_lock = threading.Lock()
            assigned_order = 0
            winner_tid: int | None = None
            winning_reg_holder: list[Any] = []

            def _racy_build(*args: Any, **kwargs: Any) -> JourneySnapshotDto:
                nonlocal assigned_order, winner_tid
                with thread_order_lock:
                    assigned_order += 1
                    my_slot = assigned_order
                    if my_slot == 1:
                        winner_tid = threading.get_ident()
                if my_slot <= 2:
                    both_entered_build.wait(timeout=5.0)
                    if my_slot == 2:
                        # Force losing thread to arrive at register_recorded_journey's lock AFTER
                        # the winning thread has registered AND advanced the player by 1 step.
                        assert first_registered.wait(timeout=5.0)
                return orig_build(*args, **kwargs)

            monkeypatch.setattr(
                bus._prediction_service,
                "build_journey_snapshot_dto",
                _racy_build,
            )

            def _worker() -> JourneySnapshotDto:
                dto = bus.ensure_journey_loaded(DEMO_JOURNEY_ID)
                if threading.get_ident() == winner_tid:
                    with bus._lock:
                        winning_reg_holder.append(bus._players[DEMO_JOURNEY_ID])
                    stepped = bus.control_playback(
                        DEMO_JOURNEY_ID,
                        PlaybackControlRequest(action="step", steps=2),
                    )
                    assert stepped.sequence_number == 2
                    first_registered.set()
                    return stepped
                return dto

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut1 = pool.submit(_worker)
                fut2 = pool.submit(_worker)
                res1 = fut1.result(timeout=10.0)
                res2 = fut2.result(timeout=10.0)

            assert len(winning_reg_holder) == 1
            with bus._lock:
                assert bus._players[DEMO_JOURNEY_ID] is winning_reg_holder[0]
            assert res1.sequence_number == 2
            assert res2.sequence_number == 2
            latest = bus.ensure_journey_loaded(DEMO_JOURNEY_ID)
            assert latest.sequence_number == 2
            assert latest.execution_id == res1.execution_id


class TestExperimentsValidationDeduplicationAndRealSumo:
    @pytest.mark.parametrize(
        ("payload", "expected_status"),
        [
            (
                {
                    "name": "Invalid Stop",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P99",
                    "stop_hold_s": 120,
                    "traffic_multiplier": 1.0,
                },
                422,
            ),
            (
                {
                    "name": "Hold Too Large",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": 901,
                    "traffic_multiplier": 1.0,
                },
                422,
            ),
            (
                {
                    "name": "Negative Hold",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": -10,
                    "traffic_multiplier": 1.0,
                },
                422,
            ),
            (
                {
                    "name": "Float Hold",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": 120.5,
                    "traffic_multiplier": 1.0,
                },
                422,
            ),
            (
                {
                    "name": "Multiplier Too High",
                    "route_id": "LINE-9",
                    "stop_hold_s": 0,
                    "traffic_multiplier": 2.6,
                },
                422,
            ),
            (
                {
                    "name": "Multiplier Too Low",
                    "route_id": "LINE-9",
                    "stop_hold_s": 0,
                    "traffic_multiplier": 0.4,
                },
                422,
            ),
            (
                {
                    "name": "Hold Without Stop",
                    "route_id": "LINE-9",
                    "intervention_stop_id": None,
                    "stop_hold_s": 120,
                    "traffic_multiplier": 1.0,
                },
                422,
            ),
            (
                {
                    "name": "Zero Intervention",
                    "route_id": "LINE-9",
                    "stop_hold_s": 0,
                    "traffic_multiplier": 1.0,
                },
                422,
            ),
            (
                {
                    "name": "Privacy Violation Field",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": 120,
                    "user_latitude": 39.74,
                },
                422,
            ),
            (
                {
                    "name": "Unknown Route",
                    "route_id": "LINE-404",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": 120,
                },
                404,
            ),
        ],
    )
    def test_experiment_validation_rejects_before_spawning_sumo(
        self,
        shared_app_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
        expected_status: int,
    ) -> None:
        sumo_calls = 0

        def _spy_runner(_cfg: SimulationRunConfig) -> SimulationRunResult:
            nonlocal sumo_calls
            sumo_calls += 1
            raise AssertionError("SUMO must never be spawned for invalid requests!")

        monkeypatch.setattr(
            shared_app_client.app.state.experiment_manager,  # type: ignore[attr-defined]
            "_simulation_runner",
            _spy_runner,
        )
        resp = shared_app_client.post("/experiments", json=payload)
        assert resp.status_code == expected_status
        env = ErrorEnvelope.model_validate(resp.json())
        assert env.error_code == ("NOT_FOUND" if expected_status == 404 else "VALIDATION_ERROR")
        assert sumo_calls == 0

    def test_custom_settings_bounds_and_compare_route_precedence(self, tmp_path: Path) -> None:
        settings = _make_test_settings(tmp_path, stop_hold_max_s=300, traffic_multiplier_max=2.0)
        app = create_app(settings)
        with TestClient(app) as client:
            resp = client.post(
                "/experiments",
                json={
                    "name": "Exceeds Custom Max Hold",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": 400,
                },
            )
            assert resp.status_code == 422
            assert ErrorEnvelope.model_validate(resp.json()).error_code == "VALIDATION_ERROR"

            # Verify /experiments/compare is NOT matched by /experiments/{experiment_id}
            missing_params = client.get("/experiments/compare")
            assert missing_params.status_code == 422
            assert (
                ErrorEnvelope.model_validate(missing_params.json()).error_code == "VALIDATION_ERROR"
            )

            missing_exp = client.get("/experiments/EXP-9999")
            assert missing_exp.status_code == 404
            assert ErrorEnvelope.model_validate(missing_exp.json()).error_code == "NOT_FOUND"

            inverted_filters = client.get(
                "/experiments",
                params={"min_hold_s": 300, "max_hold_s": 100},
            )
            assert inverted_filters.status_code == 422
            assert (
                ErrorEnvelope.model_validate(inverted_filters.json()).error_code
                == "VALIDATION_ERROR"
            )

    def test_concurrent_duplicate_submissions_deduplicate_and_failed_job_retries(
        self, tmp_path: Path
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        started_gate = threading.Event()
        release_gate = threading.Event()
        runner_calls: list[SimulationRunConfig] = []
        calls_lock = threading.Lock()

        def _gated_runner(cfg: SimulationRunConfig) -> SimulationRunResult:
            with calls_lock:
                runner_calls.append(cfg)
            started_gate.set()
            assert release_gate.wait(timeout=10.0)
            return _make_stub_sim_result(cfg)

        with TestClient(app) as client:
            manager: ExperimentJobManager = app.state.experiment_manager
            manager._simulation_runner = _gated_runner

            body = {
                "name": "Concurrent Dedup Test",
                "route_id": "LINE-9",
                "intervention_stop_id": "P02",
                "stop_hold_s": 180,
                "traffic_multiplier": 1.0,
                "demand_profile": "campus_rush",
                "departure_time_s": 30,
                "random_seed": 77,
            }

            first = client.post("/experiments", json=body)
            assert first.status_code == 202
            first_data = first.json()
            assert first_data["deduplicated"] is False
            job_id = first_data["job_id"]
            assert started_gate.wait(timeout=5.0)

            # Burst of concurrent duplicate submissions while job is RUNNING
            def _submit_dup() -> tuple[int, dict[str, Any]]:
                r = client.post("/experiments", json=body)
                return r.status_code, r.json()

            with ThreadPoolExecutor(max_workers=4) as pool:
                dup_results = list(pool.map(lambda _: _submit_dup(), range(4)))

            for status_code, dup_data in dup_results:
                assert status_code == 200
                assert dup_data["deduplicated"] is True
                assert dup_data["job_id"] == job_id
                assert dup_data["baseline_experiment_id"] == first_data["baseline_experiment_id"]
                assert dup_data["perturbed_experiment_id"] == first_data["perturbed_experiment_id"]

            release_gate.set()
            manager.wait_for_job(job_id, timeout_s=10.0)

            detail = ExperimentDetailDto.model_validate(
                client.get(f"/experiments/{job_id}").json()
            )
            assert detail.status == "COMPLETED"
            # Exactly 2 runs executed (1 baseline + 1 perturbed), zero duplicates
            assert len(runner_calls) == 2

            # Failed job records clean error_message and allows retry (BR-008)
            def _failing_runner(_cfg: SimulationRunConfig) -> SimulationRunResult:
                raise RuntimeError("Simulated TraCI crash for failure test")

            manager._simulation_runner = _failing_runner
            fail_body = {
                "name": "Failure Transition Test",
                "route_id": "LINE-9",
                "intervention_stop_id": "P02",
                "stop_hold_s": 120,
                "traffic_multiplier": 1.2,
                "demand_profile": "off_peak",
                "departure_time_s": 30,
                "random_seed": 99,
            }
            fail_submit = client.post("/experiments", json=fail_body)
            assert fail_submit.status_code == 202
            fail_job_id = fail_submit.json()["job_id"]
            manager.wait_for_job(fail_job_id, timeout_s=10.0)

            failed_detail = ExperimentDetailDto.model_validate(
                client.get(f"/experiments/{fail_job_id}").json()
            )
            assert failed_detail.status == "FAILED"
            assert failed_detail.error_message is not None
            assert "Simulated TraCI crash" in failed_detail.error_message

            # Retrying the exact same parameters after FAILED must create a new job (not dedup)
            manager._simulation_runner = lambda cfg: _make_stub_sim_result(cfg)
            retry_submit = client.post("/experiments", json=fail_body)
            assert retry_submit.status_code == 202
            retry_data = retry_submit.json()
            assert retry_data["deduplicated"] is False
            assert retry_data["job_id"] != fail_job_id
            manager.wait_for_job(retry_data["job_id"], timeout_s=10.0)
            retry_detail = client.get(f"/experiments/{retry_data['job_id']}").json()
            assert retry_detail["status"] == "COMPLETED"

    def test_bounded_concurrency_traffic_multiplier_only_and_incomplete_compare(
        self, tmp_path: Path
    ) -> None:
        settings = _make_test_settings(tmp_path, max_concurrent_sumo_jobs=1)
        app = create_app(settings)
        lock = threading.Lock()
        in_flight = 0
        peak_in_flight = 0
        first_started = threading.Event()
        allow_finish = threading.Event()

        def _bounded_runner(cfg: SimulationRunConfig) -> SimulationRunResult:
            nonlocal in_flight, peak_in_flight
            with lock:
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
            first_started.set()
            assert allow_finish.wait(timeout=10.0)
            try:
                return _make_stub_sim_result(cfg, extra_downstream_delay_s=25)
            finally:
                with lock:
                    in_flight -= 1

        with TestClient(app) as client:
            manager: ExperimentJobManager = app.state.experiment_manager
            manager._simulation_runner = _bounded_runner

            # Traffic-multiplier-only intervention (DEC-002: stop_hold_s=0, no stop required)
            job1 = client.post(
                "/experiments",
                json={
                    "name": "Traffic Multiplier Only 1.5x",
                    "route_id": "LINE-9",
                    "stop_hold_s": 0,
                    "traffic_multiplier": 1.5,
                    "demand_profile": "campus_rush",
                    "departure_time_s": 30,
                    "random_seed": 11,
                },
            )
            assert job1.status_code == 202
            job1_data = job1.json()
            assert first_started.wait(timeout=5.0)

            # Second distinct job queues behind job1 because max_concurrent_sumo_jobs == 1
            job2 = client.post(
                "/experiments",
                json={
                    "name": "Second Queued Experiment",
                    "route_id": "LINE-9",
                    "intervention_stop_id": "P02",
                    "stop_hold_s": 60,
                    "traffic_multiplier": 1.0,
                    "demand_profile": "campus_rush",
                    "departure_time_s": 30,
                    "random_seed": 12,
                },
            )
            assert job2.status_code == 202
            job2_data = job2.json()

            # Comparing an incomplete job returns 422 ErrorEnvelope (BR-006)
            early_compare = client.get(
                "/experiments/compare",
                params={
                    "baseline_id": job1_data["baseline_experiment_id"],
                    "perturbed_id": job1_data["perturbed_experiment_id"],
                },
            )
            assert early_compare.status_code == 422
            assert (
                ErrorEnvelope.model_validate(early_compare.json()).error_code == "VALIDATION_ERROR"
            )

            allow_finish.set()
            manager.wait_for_job(job1_data["job_id"], timeout_s=10.0)
            manager.wait_for_job(job2_data["job_id"], timeout_s=10.0)

            assert peak_in_flight == 1
            d1 = ExperimentDetailDto.model_validate(
                client.get(f"/experiments/{job1_data['job_id']}").json()
            )
            d2 = ExperimentDetailDto.model_validate(
                client.get(f"/experiments/{job2_data['job_id']}").json()
            )
            assert d1.status == "COMPLETED"
            assert d1.traffic_multiplier == 1.5
            assert d1.stop_hold_s == 0
            assert d2.status == "COMPLETED"

            # Persisted experiment journey lazy-hydrates cleanly via GET /journeys/{id}/snapshot
            assert d1.baseline_journey_id is not None
            hydrated = client.get(f"/journeys/{d1.baseline_journey_id}/snapshot")
            assert hydrated.status_code == 200
            hydrated_dto = JourneySnapshotDto.model_validate(hydrated.json())
            assert hydrated_dto.journey_id == d1.baseline_journey_id

    def test_real_paired_sumo_experiment_on_sample_line9(
        self, shared_app_client: TestClient
    ) -> None:
        """Execute a real paired baseline vs. 180s stop-hold SUMO experiment on `sample_line9`."""
        submit = shared_app_client.post(
            "/experiments",
            json={
                "name": "Real SUMO 180s Hold at P02",
                "route_id": "LINE-9",
                "intervention_stop_id": "P02",
                "stop_hold_s": 180,
                "traffic_multiplier": 1.0,
                "demand_profile": "campus_rush",
                "departure_time_s": 30,
                "random_seed": 42,
            },
        )
        assert submit.status_code == 202
        created = submit.json()
        assert created["deduplicated"] is False
        job_id = created["job_id"]
        baseline_exp_id = created["baseline_experiment_id"]
        perturbed_exp_id = created["perturbed_experiment_id"]
        assert baseline_exp_id.startswith("EXP-")
        assert perturbed_exp_id.startswith("EXP-")

        # Wait for real SUMO paired runs to finish
        detail_json: dict[str, Any] = {}
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            resp = shared_app_client.get(f"/experiments/{job_id}")
            assert resp.status_code == 200
            detail_json = resp.json()
            if detail_json["status"] in ("COMPLETED", "FAILED"):
                break
            time.sleep(0.2)

        detail = ExperimentDetailDto.model_validate(detail_json)
        assert detail.status == "COMPLETED", f"Job failed: {detail.error_message}"
        assert detail.invariants is not None
        assert detail.invariants.route_id == "LINE-9"
        assert detail.invariants.network_version == "sample-line9-v1.0"
        assert detail.invariants.demand_profile == "campus_rush"
        assert detail.invariants.departure_time_s == 30
        assert detail.invariants.random_seed == 42

        assert detail.comparison is not None
        comp = detail.comparison
        assert comp.data_origin == "OBSERVED_SIMULATED_ARRIVALS"
        assert comp.invariants_match is True
        assert comp.baseline_experiment_id == baseline_exp_id
        assert comp.perturbed_experiment_id == perturbed_exp_id

        rows_by_stop = {row.stop_id: row for row in comp.rows}
        assert list(rows_by_stop.keys()) == ["P01", "P02", "P03", "P04"]
        assert rows_by_stop["P01"].observed_difference_s == 0
        assert rows_by_stop["P02"].baseline_dwell_s is not None
        assert rows_by_stop["P02"].perturbed_dwell_s is not None
        assert rows_by_stop["P02"].perturbed_dwell_s - rows_by_stop["P02"].baseline_dwell_s >= 170
        assert rows_by_stop["P03"].observed_difference_s is not None
        assert rows_by_stop["P03"].observed_difference_s >= 170
        assert rows_by_stop["P04"].observed_difference_s is not None
        assert rows_by_stop["P04"].observed_difference_s >= 170

        # Resolve by EXP-xxx ID as well as job_id
        by_exp_id = shared_app_client.get(f"/experiments/{perturbed_exp_id}")
        assert by_exp_id.status_code == 200
        assert by_exp_id.json()["job_id"] == job_id

        # Dedicated /experiments/compare endpoint matches embedded comparison
        compare_resp = shared_app_client.get(
            "/experiments/compare",
            params={"baseline_id": baseline_exp_id, "perturbed_id": perturbed_exp_id},
        )
        assert compare_resp.status_code == 200
        compare_dto = ExperimentComparisonDto.model_validate(compare_resp.json())
        assert compare_dto.model_dump() == comp.model_dump()

        # Listing & filtering
        listed = shared_app_client.get(
            "/experiments",
            params={
                "demand_profile": "campus_rush",
                "min_hold_s": 100,
                "max_hold_s": 300,
                "status": "COMPLETED",
            },
        )
        assert listed.status_code == 200
        assert any(item["job_id"] == job_id for item in listed.json())


class TestTelemetryEndpoints:
    def test_telemetry_ingest_variants_validation_and_summary(self, tmp_path: Path) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        with TestClient(app) as client:
            # Empty summary
            empty = TelemetrySummaryDto.model_validate(client.get("/telemetry/summary").json())
            assert empty.total_events == 0
            assert empty.groups == []

            # Batch object payload (LIVE_DEMO_STREAM)
            batch_resp = client.post(
                "/telemetry/events",
                json={
                    "events": [
                        {
                            "journey_id": DEMO_JOURNEY_ID,
                            "scenario_id": "SCEN-DEMO-BASELINE",
                            "execution_id": "exec-demo-001",
                            "sequence_number": 1,
                            "transport_mode": "LIVE_DEMO_STREAM",
                            "poll_interval_s": None,
                            "worker_generated_at_ms": 1000,
                            "prediction_completed_at_ms": 1020,
                            "server_published_at_ms": 1050,
                            "client_request_start_ms": 1060,
                            "client_received_at_ms": 1150,
                            "client_rendered_at_ms": 1200,
                            "clock_offset_ms": 10,
                            "status": "OK",
                        },
                        {
                            "journey_id": DEMO_JOURNEY_ID,
                            "scenario_id": "SCEN-DEMO-BASELINE",
                            "execution_id": "exec-demo-001",
                            "sequence_number": 2,
                            "transport_mode": "LIVE_DEMO_STREAM",
                            "poll_interval_s": None,
                            "worker_generated_at_ms": 2000,
                            "prediction_completed_at_ms": 2030,
                            "server_published_at_ms": 2050,
                            "client_request_start_ms": 2060,
                            "client_received_at_ms": 2250,
                            "client_rendered_at_ms": 2350,
                            "clock_offset_ms": 10,
                            "status": "OK",
                        },
                    ]
                },
            )
            assert batch_resp.status_code == 201
            assert batch_resp.json() == {"accepted": 2}

            # Raw JSON array payload (POLLING 5s with 1 OK + 1 TIMEOUT)
            list_resp = client.post(
                "/telemetry/events",
                json=[
                    {
                        "journey_id": DEMO_JOURNEY_ID,
                        "scenario_id": "SCEN-DEMO-BASELINE",
                        "execution_id": "exec-demo-001",
                        "sequence_number": 3,
                        "transport_mode": "POLLING",
                        "poll_interval_s": 5,
                        "worker_generated_at_ms": 5000,
                        "server_published_at_ms": 5100,
                        "client_request_start_ms": 7500,
                        "client_received_at_ms": 7600,
                        "client_rendered_at_ms": 7700,
                        "clock_offset_ms": 0,
                        "status": "OK",
                    },
                    {
                        "journey_id": DEMO_JOURNEY_ID,
                        "scenario_id": "SCEN-DEMO-BASELINE",
                        "execution_id": "exec-demo-001",
                        "sequence_number": 4,
                        "transport_mode": "POLLING",
                        "poll_interval_s": 5,
                        "status": "TIMEOUT",
                        "error_code": "HTTP_TIMEOUT",
                    },
                ],
            )
            assert list_resp.status_code == 201
            assert list_resp.json() == {"accepted": 2}

            # Single event payload
            single_resp = client.post(
                "/telemetry/events",
                json={
                    "journey_id": DEMO_JOURNEY_ID,
                    "scenario_id": "SCEN-DEMO-BASELINE",
                    "execution_id": "exec-demo-001",
                    "sequence_number": 2,
                    "transport_mode": "POLLING",
                    "poll_interval_s": 5,
                    "status": "DISCARDED_STALE",
                },
            )
            assert single_resp.status_code == 201
            assert single_resp.json() == {"accepted": 1}

            # Reject empty batch and privacy-violating extra field
            assert client.post("/telemetry/events", json=[]).status_code == 422
            bad_privacy = client.post(
                "/telemetry/events",
                json={
                    "journey_id": DEMO_JOURNEY_ID,
                    "scenario_id": "SCEN-DEMO-BASELINE",
                    "execution_id": "exec-demo-001",
                    "transport_mode": "POLLING",
                    "gps_lon": -8.807,
                },
            )
            assert bad_privacy.status_code == 422
            assert ErrorEnvelope.model_validate(bad_privacy.json()).error_code == "VALIDATION_ERROR"

            # Verify summary metrics
            summary = TelemetrySummaryDto.model_validate(client.get("/telemetry/summary").json())
            assert summary.total_events == 5
            groups = {(g.transport_mode, g.poll_interval_s): g for g in summary.groups}

            sse_group = groups[("LIVE_DEMO_STREAM", None)]
            assert sse_group.total_events == 2
            assert sse_group.failure_rate == 0.0
            assert sse_group.server_to_display_median_ms == 235.0
            assert sse_group.server_to_display_p95_ms == 302.5
            assert sse_group.meets_demo_2s_target is True

            poll_group = groups[("POLLING", 5)]
            assert poll_group.total_events == 3
            assert poll_group.success_count == 1
            assert poll_group.failure_count == 1
            assert poll_group.discarded_stale_count == 1
            assert poll_group.server_to_display_median_ms == 2600.0
            assert poll_group.meets_demo_2s_target is False

            # Filtered summary
            filtered = TelemetrySummaryDto.model_validate(
                client.get(
                    "/telemetry/summary",
                    params={"transport_mode": "LIVE_DEMO_STREAM"},
                ).json()
            )
            assert filtered.total_events == 2
            assert len(filtered.groups) == 1
