"""Administration web interface, asset integrity, and end-to-end form workflow tests (T007)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.jobs.experiment_manager import ExperimentJobManager
from backend.app.main import create_app
from backend.app.schemas.contracts import (
    ErrorEnvelope,
    ExperimentComparisonDto,
    ExperimentDetailDto,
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
    db_file = tmp_path / "test_admin_web.db"
    params: dict[str, Any] = {
        "database_url": f"sqlite:///{db_file.as_posix()}",
        "sumo_network_dir": DEFAULT_FIXTURE_NETWORK_DIR,
        "active_model_pointer": tmp_path / "missing_active_model.json",
        "max_concurrent_sumo_jobs": 1,
        "sumo_run_timeout_s": 120,
    }
    params.update(overrides)
    return Settings(_env_file=None, **params)  # type: ignore[call-arg]


def _make_stub_sim_result(config: SimulationRunConfig) -> SimulationRunResult:
    base_arrivals = [35, 100, 175, 255]
    hold_offset = config.stop_hold_s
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
            status="COMPLETED" if seq == 2 else "IN_TRANSIT",
            edge_id=f"e{seq - 1}",
            lane_position_m=float(seq * 40),
            distance_travelled_m=float(seq * 300),
            speed_mps=0.0 if seq == 2 else 8.0,
            current_segment_index=min(seq, 3),
            last_visited_stop_id="P01" if seq >= 2 else None,
            next_stop_id="P02" if seq < 2 else None,
            ongoing_stop_elapsed_s=0,
            last_completed_stop_dwell_s=10 if seq >= 2 else 0,
            demand_profile=config.demand_profile,
        )
        for seq in range(1, 3)
    ]
    return SimulationRunResult(
        config=config,
        network_version="sample-line9-v1.0",
        raw_snapshots=snapshots,
        observed_arrivals=arrivals,
        completed_cleanly=True,
        sim_duration_s=max(0, arrivals[-1].observed_arrival_s - config.departure_time_s),
    )


@pytest.fixture(scope="module")
def shared_web_client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    """Module-scoped TestClient backed by an isolated temp SQLite DB on `sample_line9`."""
    tmp_dir = tmp_path_factory.mktemp("t007_web")
    settings = _make_test_settings(tmp_dir)
    app = create_app(settings)
    with TestClient(app) as client:
        yield client


class TestAdminWebRenderingAndAssets:
    def test_root_redirects_to_admin(self, shared_web_client: TestClient) -> None:
        res = shared_web_client.get("/", follow_redirects=False)
        assert res.status_code == 307
        assert res.headers["location"] == "/admin"

    def test_admin_page_renders_required_controls_and_provenance(
        self, shared_web_client: TestClient
    ) -> None:
        res = shared_web_client.get("/admin")
        assert res.status_code == 200
        html = res.text

        # Provenance & BR-004 / BR-006 disclaimers
        assert "Simulation-Based Prototype — Not Live Mobilis Telemetry" in html
        assert "Observed Simulated Arrivals" in html

        # Paired experiment form controls (DEC-002)
        for field_name in (
            'name="name"',
            'name="route_id"',
            'name="intervention_stop_id"',
            'name="stop_hold_s"',
            'name="traffic_multiplier"',
            'name="demand_profile"',
            'name="departure_time"',
            'name="random_seed"',
        ):
            assert field_name in html

        # Browser filter controls
        for filter_id in (
            'id="filter-demand"',
            'id="filter-min-hold"',
            'id="filter-max-hold"',
            'id="filter-status"',
        ):
            assert filter_id in html

        # Offline inline SVG chart, T014 assistant placeholder, zero external CDN (CON-011)
        assert 'id="propagation-svg"' in html
        assert 'id="agent-chat-panel"' in html
        assert "cdn." not in html.lower()

    def test_static_assets_served_securely_with_canonical_endpoints(
        self, shared_web_client: TestClient
    ) -> None:
        css_res = shared_web_client.get("/static/admin.css")
        assert css_res.status_code == 200
        assert "#F8FAFC" in css_res.text

        js_res = shared_web_client.get("/static/admin.js")
        assert js_res.status_code == 200
        for endpoint in ("/health", "/routes", "/experiments", "/experiments/compare"):
            assert endpoint in js_res.text
        # XSS prevention: strict DOM textContent usage instead of innerHTML
        assert "innerHTML" not in js_res.text


class TestAdminWebApiIntegration:
    @pytest.mark.parametrize(
        ("invalid_overrides", "expected_status"),
        [
            ({"stop_hold_s": 901}, 422),
            ({"stop_hold_s": -5}, 422),
            ({"traffic_multiplier": 2.6}, 422),
            ({"traffic_multiplier": 0.4}, 422),
            ({"intervention_stop_id": "P99"}, 422),
            ({"route_id": "LINE-404"}, 404),
        ],
    )
    def test_invalid_web_form_payloads_return_structured_error_envelope(
        self,
        shared_web_client: TestClient,
        invalid_overrides: dict[str, Any],
        expected_status: int,
    ) -> None:
        payload: dict[str, Any] = {
            "name": "Validation Check",
            "route_id": "LINE-9",
            "intervention_stop_id": "P02",
            "stop_hold_s": 120,
            "traffic_multiplier": 1.0,
            "demand_profile": "off_peak",
            "departure_time_s": 28800,
            "random_seed": 42,
        }
        payload.update(invalid_overrides)

        res = shared_web_client.post("/experiments", json=payload)
        assert res.status_code == expected_status
        env = ErrorEnvelope.model_validate(res.json())
        assert env.error_code == ("NOT_FOUND" if expected_status == 404 else "VALIDATION_ERROR")
        assert len(env.message) > 0

    def test_end_to_end_web_form_submission_filtering_and_comparison(
        self, tmp_path: Path
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        with TestClient(app) as client:
            manager: ExperimentJobManager = app.state.experiment_manager
            manager._simulation_runner = _make_stub_sim_result

            # 1. Populate route and stops dropdowns just like admin.js
            routes = client.get("/routes").json()
            assert len(routes) >= 1
            route_id = routes[0]["route_id"]

            stops = client.get(f"/routes/{route_id}/stops").json()
            assert len(stops) >= 2
            stop_id = stops[1]["stop_id"]  # P02

            # 2. Submit paired experiment payload (HH:MM:SS converted to departure_time_s)
            payload = {
                "name": "Web Dashboard 180s Hold",
                "route_id": route_id,
                "intervention_stop_id": stop_id,
                "stop_hold_s": 180,
                "traffic_multiplier": 1.25,
                "demand_profile": "campus_rush",
                "departure_time_s": 28800,  # 08:00:00
                "random_seed": 42,
            }
            submit_res = client.post("/experiments", json=payload)
            assert submit_res.status_code == 202
            created = submit_res.json()
            job_id = created["job_id"]
            baseline_id = created["baseline_experiment_id"]
            perturbed_id = created["perturbed_experiment_id"]

            manager.wait_for_job(job_id, timeout_s=10.0)

            # 3. Verify job detail and filtering in Runs Browser
            detail = ExperimentDetailDto.model_validate(
                client.get(f"/experiments/{job_id}").json()
            )
            assert detail.status == "COMPLETED"

            listed = client.get(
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

            # 4. Inspect stop-by-stop comparison for chart & table rendering
            compare_res = client.get(
                "/experiments/compare",
                params={"baseline_id": baseline_id, "perturbed_id": perturbed_id},
            )
            assert compare_res.status_code == 200
            comp = ExperimentComparisonDto.model_validate(compare_res.json())
            assert comp.invariants_match is True
            assert comp.data_origin == "OBSERVED_SIMULATED_ARRIVALS"
            assert len(comp.rows) == 4
            assert comp.rows[2].observed_difference_s == 180

    def test_double_submit_guard_deduplicates_identical_in_flight_form_post(
        self, tmp_path: Path
    ) -> None:
        settings = _make_test_settings(tmp_path)
        app = create_app(settings)
        started = threading.Event()
        release = threading.Event()

        def _slow_runner(cfg: SimulationRunConfig) -> SimulationRunResult:
            started.set()
            assert release.wait(timeout=10.0)
            return _make_stub_sim_result(cfg)

        with TestClient(app) as client:
            manager: ExperimentJobManager = app.state.experiment_manager
            manager._simulation_runner = _slow_runner

            payload = {
                "name": "Double Click Guard Test",
                "route_id": "LINE-9",
                "intervention_stop_id": "P02",
                "stop_hold_s": 90,
                "traffic_multiplier": 1.0,
                "demand_profile": "off_peak",
                "departure_time_s": 28800,
                "random_seed": 7,
            }
            first = client.post("/experiments", json=payload)
            assert first.status_code == 202
            assert started.wait(timeout=5.0)

            second = client.post("/experiments", json=payload)
            assert second.status_code == 200
            assert second.json()["deduplicated"] is True
            assert second.json()["job_id"] == first.json()["job_id"]

            release.set()
            manager.wait_for_job(first.json()["job_id"], timeout_s=10.0)