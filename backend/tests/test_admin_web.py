from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.settings import Settings


@pytest.fixture()
def client(tmp_path: Path):
    db_path = tmp_path / "test_admin_web.db"
    settings = Settings(database_url=f"sqlite:///{db_path.as_posix()}")
    test_app = create_app(settings=settings)
    with TestClient(test_app) as test_client:
        yield test_client


def test_root_redirects_to_admin(client: TestClient):
    res = client.get("/", follow_redirects=False)
    assert res.status_code == 307
    assert res.headers["location"] == "/admin"


def test_admin_page_renders_required_controls_and_provenance(client: TestClient):
    res = client.get("/admin")
    assert res.status_code == 200
    html = res.text

    # Provenance & BR-004 / BR-006 disclaimers
    assert "Simulation-Based Prototype — Not Live Mobilis Telemetry" in html
    assert "Observed Simulated Arrivals" in html

    # Paired experiment form controls (DEC-002)
    for field_name in [
        'name="name"',
        'name="route_id"',
        'name="intervention_stop_id"',
        'name="stop_hold_s"',
        'name="traffic_multiplier"',
        'name="demand_profile"',
        'name="departure_time"',
        'name="random_seed"',
    ]:
        assert field_name in html

    # Filter controls
    assert 'id="filter-demand"' in html
    assert 'id="filter-min-hold"' in html
    assert 'id="filter-max-hold"' in html
    assert 'id="filter-status"' in html

    # Offline chart & T014 assistant placeholder
    assert 'id="propagation-svg"' in html
    assert 'id="agent-chat-panel"' in html
    assert "cdn." not in html.lower()


def test_static_assets_served_and_reference_canonical_endpoints(client: TestClient):
    css_res = client.get("/static/admin.css")
    assert css_res.status_code == 200
    assert "#F8FAFC" in css_res.text

    js_res = client.get("/static/admin.js")
    assert js_res.status_code == 200
    assert "/routes" in js_res.text
    assert "/experiments" in js_res.text
    assert "/experiments/compare" in js_res.text
    assert "innerHTML" not in js_res.text


def test_web_form_payload_submits_to_experiments_endpoint(client: TestClient):
    routes_res = client.get("/routes")
    assert routes_res.status_code == 200
    routes_data = routes_res.json()
    routes = routes_data if isinstance(routes_data, list) else routes_data.get("routes", [])
    assert len(routes) > 0
    route_id = routes[0].get("route_id") or routes[0].get("id")

    stops_res = client.get(f"/routes/{route_id}/stops")
    assert stops_res.status_code == 200
    stops_data = stops_res.json()
    stops = stops_data if isinstance(stops_data, list) else stops_data.get("stops", [])
    assert len(stops) > 0
    stop_id = stops[0].get("stop_id") or stops[0].get("id")

    payload = {
        "name": "Web Form Paired Test",
        "route_id": route_id,
        "intervention_stop_id": stop_id,
        "stop_hold_s": 120,
        "traffic_multiplier": 1.15,
        "demand_profile": "off_peak",
        "departure_time_s": 25790,
        "random_seed": 42,
    }
    post_res = client.post("/experiments", json=payload)
    assert post_res.status_code in (200, 201, 202)