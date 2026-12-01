"""Route topology and ordered stops endpoints (`GET /routes`, `GET /routes/{route_id}/stops`)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from backend.app.db.repositories import get_route_stops, list_routes
from backend.app.db.session import session_scope
from backend.app.schemas.contracts import RouteDto, RouteStopDto

router = APIRouter(prefix="/routes", tags=["routes"])


@router.get("", response_model=list[RouteDto])
def get_routes(request: Request) -> list[RouteDto]:
    """Return all configured transit routes."""
    with session_scope(request.app.state.session_factory) as session:
        return list_routes(session)


@router.get("/{route_id}/stops", response_model=list[RouteStopDto])
def get_stops_for_route(route_id: str, request: Request) -> list[RouteStopDto]:
    """Return ordered stops with geometry, optional reference offsets, and AR marker metadata."""
    with session_scope(request.app.state.session_factory) as session:
        return get_route_stops(session, route_id)
