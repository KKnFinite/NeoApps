"""Classification for operational requests that only reconcile live UI state."""

from __future__ import annotations

from flask import g, has_request_context, request


def sektor_state_read():
    return (has_request_context() and request.method == "GET" and request.endpoint in {
        "neosektor.live_counts_state", "neosektor.ballmat_state",
        "neosektor.driver_routing_state", "neosektor.tunnel_conductor_state",
    })


def operation_read_options(gateway_id=None):
    """Avoid transferring unused provider history to these read-only screens.

    Sektor state only needs Sort identity and bounds. Other screens retain
    operation identity, chronology and revision fields. An
    unexpected consumer can still explicitly load the deferred history. Never
    apply this to writes, other NeoNodes, lifecycle jobs or provider workflows.
    """
    if sektor_state_read():
        from sqlalchemy.orm import load_only
        from app.models import SortDateOperation as op
        return (load_only(op.id, op.gateway_id, op.gateway_code, op.sort_date, op.sort_name,
                          op.archived_at_utc, op.locked_at_utc),)
    if (has_request_context() and request.method in {'GET', 'HEAD'}
            and request.endpoint in SCORPION_READONLY_LIVE_ENDPOINTS | {
                'neoscorpion.fuel_assignments_revision', 'neoscorpion.fuel_dispatch_revision',
                'neoscorpion.fuel_dispatch', 'neoscorpion.fueler', 'neoscorpion.fueling_board',
                'neoscorpion.truck_driver',
                'neosektor.driver_routing', 'neosektor.tunnel_conductor',
                'neosektor.ebm', 'neosektor.wbm', 'neosektor.ballmat_operations',
                'neosektor.live_counts', 'neosektor.discharge',
                'neosektor.driver_routing_state', 'neosektor.tunnel_conductor_state',
                'neosektor.ballmat_state', 'neosektor.live_counts_state', 'neosektor.discharge_state',
                'neoraiden.index', 'neoraiden.state',
                'neoreptile.sim', 'neoreptile.mine', 'neoreptile.crews', 'neoreptile.settings', 'neoreptile.state',
                'neoermac.door_view', 'neoermac.building_lineup', 'neoermac.manage_employees',
                'neoermac.upcoming_pulls', 'neoermac.view_outbound',
                'neoermac.door_view_state', 'neoermac.building_lineup_state',
                'neoermac.upcoming_pulls_state', 'neoermac.view_outbound_state',
            }):
        from sqlalchemy.orm import defer
        from app.models import SortDateOperation
        options = (defer(SortDateOperation.flight_api_last_poll_snapshot_json),)
        if gateway_id is not None and request.blueprint == "neoermac" and request.endpoint.endswith("_state"):
            from app.services.neoermac_snapshot_pilot import pilot_store
            if pilot_store() is not None:
                from app.services.neoermac_publication_fence import delivery_options
                return (*options, *delivery_options(gateway_id))
        return options
    return ()

# These handlers render private state but perform no operational mutation.
# Reuse the same fresh, request-local authority projection as revision reads.
SCORPION_READONLY_LIVE_ENDPOINTS = frozenset({
    'neoscorpion.fuel_assignments_live_panel', 'neoscorpion.fuel_dispatch_live_panel',
    'neoscorpion.fueling_board_live_panel', 'neoscorpion.truck_driver_live_panel',
    'neoscorpion.hanzo_live_panel', 'neoscorpion.fueling_board_revision',
    'neoscorpion.truck_driver_revision', 'neoscorpion.hanzo_revision',
})

LIGHTWEIGHT_LIVE_STATE_ENDPOINTS = SCORPION_READONLY_LIVE_ENDPOINTS | frozenset(
    {
        "neoreptile.state",
        "neoermac.door_view_state",
        "neoermac.building_lineup_state",
        "neoermac.upcoming_pulls_state",
        "neoermac.view_outbound_state",
        "neomotherbrain.parking_plan_live_state_endpoint",
        "neomotherbrain.planning_live_state",
        "neoscorpion.fuel_assignments_revision",
        "neoscorpion.fuel_dispatch_revision",
        "neosektor.ballmat_state",
        "neosektor.discharge_state",
        "neosektor.driver_routing_state",
        "neosektor.driver_routing_version",
        "neosektor.live_counts_state",
        "neosektor.tunnel_conductor_state",
    }
)

LIGHTWEIGHT_LIVE_STATE_NODE_CODES = {
    **dict.fromkeys(SCORPION_READONLY_LIVE_ENDPOINTS, 'scorpion'),
    "neoreptile.state": "reptile",
    "neoermac.door_view_state": "ermac",
    "neoermac.building_lineup_state": "ermac",
    "neoermac.upcoming_pulls_state": "ermac",
    "neoermac.view_outbound_state": "ermac",
    "neomotherbrain.parking_plan_live_state_endpoint": "motherbrain",
    "neomotherbrain.planning_live_state": "motherbrain",
    "neoscorpion.fuel_assignments_revision": "scorpion",
    "neoscorpion.fuel_dispatch_revision": "scorpion",
    "neosektor.ballmat_state": "sektor",
    "neosektor.discharge_state": "sektor",
    "neosektor.driver_routing_state": "sektor",
    "neosektor.driver_routing_version": "sektor",
    "neosektor.live_counts_state": "sektor",
    "neosektor.tunnel_conductor_state": "sektor",
}

OPERATION_ID_LIVE_STATE_ENDPOINTS = frozenset(
    {
        "neomotherbrain.parking_plan_live_state_endpoint",
        "neomotherbrain.planning_live_state",
    }
)

CURRENT_ERMAC_OPERATION_ENDPOINTS = frozenset(
    {
        # Door View and ULD requests resolve current_operations_for_gateway
        # together. They never consume this speculative lifecycle selection.
        "neoermac.building_lineup_state",
        "neoermac.upcoming_pulls_state",
        "neoermac.view_outbound_state",
    }
)

# NeoSektor state routes use virtual defaults and pure calculations. Required
# row initialization remains on normal page/setup and write paths.

def is_lightweight_live_state_request(endpoint, method, args=None):
    """Return whether a matched request may skip global lifecycle maintenance."""
    if str(method or "").upper() not in {"GET", "HEAD"}:
        return False
    if endpoint in LIGHTWEIGHT_LIVE_STATE_ENDPOINTS:
        return True
    return False


def lightweight_live_state_scope_spec(endpoint, view_args=None):
    """Describe the shared read-only scope an approved live route needs."""
    node_code = LIGHTWEIGHT_LIVE_STATE_NODE_CODES.get(endpoint)
    if not node_code:
        return None

    view_args = view_args or {}
    operation_id = (
        view_args.get("operation_id")
        if endpoint in OPERATION_ID_LIVE_STATE_ENDPOINTS
        else None
    )
    spec = {
        "node_code": node_code,
        "operation_id": operation_id,
        "include_current_ermac_operation": endpoint
        in CURRENT_ERMAC_OPERATION_ENDPOINTS,
    }
    if endpoint == "neosektor.driver_routing_version":
        spec["include_sektor_routing_signal"] = True
    return spec


def current_request_is_lightweight_live_state():
    return bool(
        has_request_context()
        and getattr(g, "is_lightweight_live_state_request", False)
    )
