"""Immutable PostgreSQL evidence for exact, authorized Ermac replay."""

import hashlib
import json
import zlib

from flask import current_app
from sqlalchemy import select

from app.extensions import db
from app.services.node_finalization import CAPSULE
from app.services.operational_snapshots import SnapshotUnavailable


CODEC = "json-zlib-v1"
MAX_DECODED = 8 * 1024 * 1024
MAX_STORED = 1024 * 1024


def capture(gateway, operation, generation, now):
    from app.services.neoermac_building_lineup import building_lineup_state_payload, get_outbound_door_options
    from app.services.neoermac_dashboard import neoermac_dashboard_context
    from app.services.neoermac_door_view import door_view_operational_state, door_view_uld_state
    from app.services.neoermac_transport import outbound_response, outbound_snapshot
    from app.services.neoermac_view_outbound import view_outbound_context
    from app.services.uld_requests import uld_workspace_state_payload

    quiet = {"auto_refresh_enabled": False, "reason": "finalized"}
    dashboard = neoermac_dashboard_context(gateway, operation=operation, refresh_status=quiet, initialize_lineup=False)
    board = current_app.jinja_env.get_template("neonodes/neoermac/_upcoming_pulls_board.html")
    outbound = view_outbound_context(gateway, operation=operation, refresh_status=quiet, initialize_lineup=False)
    snapshot = outbound_snapshot(outbound)
    bundle = door_view_operational_state(gateway, operation=operation, initialize_lineup=False)
    doors = get_outbound_door_options()
    capsule = {
        "upcoming": {"board_html": board.render(dashboard_context=dashboard, can_edit_upcoming_pulls=False)},
        "lineup": {"state": building_lineup_state_payload(gateway, operation=operation)},
        "outbound": {"snapshot": snapshot, "full": outbound_response(outbound, snapshot, None)},
        "door": {door: door_view_uld_state(gateway, door, supervised_doors=doors, operation=operation,
            refresh_status=quiet, bundle=bundle, initialize_lineup=False, render_pull_content=True, pilot_shared=True)
            for door in doors},
        "uld": uld_workspace_state_payload(gateway, (), None, operation=operation,
            request_records=bundle.uld_requests, event_records=bundle.uld_events, _publisher_partition=True),
    }
    # Only the separate security envelope contains requester identity. There
    # is no viewer cookie, CSRF token or shared response with another user.
    for state in capsule["door"].values():
        for key in ("uld_workspace", "requests", "on_the_way_events"):
            state.pop(key, None)
    raw = json.dumps(capsule, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode()
    if len(raw) > MAX_DECODED:
        raise SnapshotUnavailable("Finalized snapshot exceeds its decoded size limit.")
    packed = zlib.compress(raw)
    if len(packed) > MAX_STORED:
        raise SnapshotUnavailable("Finalized snapshot exceeds its storage limit.")
    db.session.execute(CAPSULE.insert().values(gateway_id=gateway.id, operation_id=operation.id,
        node="ermac", generation=generation, sort_date=operation.sort_date.isoformat(),
        sort_name=operation.sort_name, created_at=now, sha256=hashlib.sha256(raw).hexdigest(),
        codec=CODEC, payload=packed))


def load_screen(gateway_id, operation_id, generation, screen, cohort):
    row = db.session.execute(select(CAPSULE.c.codec, CAPSULE.c.sha256, CAPSULE.c.payload).where(
        CAPSULE.c.gateway_id == gateway_id, CAPSULE.c.operation_id == operation_id, CAPSULE.c.node == "ermac",
        CAPSULE.c.generation == generation)).one_or_none()
    if row is None or row.codec != CODEC or len(row.payload) > MAX_STORED:
        raise SnapshotUnavailable("Finalized snapshot is unavailable.")
    try:
        reader = zlib.decompressobj()
        raw = reader.decompress(row.payload, MAX_DECODED + 1)
        if (not reader.eof or reader.unused_data or len(raw) > MAX_DECODED
                or hashlib.sha256(raw).hexdigest() != row.sha256):
            raise ValueError("Snapshot integrity mismatch.")
        payload = json.loads(raw)
    except (ValueError, zlib.error):
        raise SnapshotUnavailable("Finalized snapshot failed verification.") from None
    if screen == "door":
        door, supervised, _ = cohort
        state = payload["door"][door]
        state["door_tab_alerts"] = {key: value for key, value in state["door_tab_alerts"].items()
                                    if key in supervised or key == door}
        return {"state": state, "workspace": payload["uld"]}
    return payload[screen]


def finalized_receipts(gateway_id):
    return db.session.execute(select(CAPSULE.c.operation_id, CAPSULE.c.generation,
        CAPSULE.c.sort_date, CAPSULE.c.sort_name, CAPSULE.c.created_at).where(
        CAPSULE.c.gateway_id == gateway_id, CAPSULE.c.node == "ermac")
        .order_by(CAPSULE.c.created_at.desc()).limit(20)).all()
