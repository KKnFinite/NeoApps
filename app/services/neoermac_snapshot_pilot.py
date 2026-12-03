"""Isolated NeoErmac STATE delivery. Enable only on a disposable test application."""

from datetime import datetime, timezone
import time
from zoneinfo import ZoneInfo

from flask import current_app, jsonify, request
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Gateway, NeoErmacUldRequest, SortDateMission, SortDateOperation
from app.services.gateway_matrix import current_gateway_local_datetime, gateway_timezone, physical_poll_windows
from app.services.node_finalization import evaluate_node
from app.services.operational_snapshots import FileSnapshotStore, SnapshotUnavailable
from app.services.uld_requests import active_on_the_way_events, request_has_counts


SCREENS = {
    "neoermac.upcoming_pulls": "upcoming",
    "neoermac.building_lineup": "lineup",
    "neoermac.view_outbound": "outbound",
    "neoermac.door_view": "door",
}
STATE_ENDPOINTS = {f"{endpoint}_state": screen for endpoint, screen in SCREENS.items()}
RELEVANT_TABLES = frozenset({
    "sort_date_missions", "sort_date_operations", "sort_date_parking_assignments",
    "sort_date_tail_states", "master_flight_schedules", "neoermac_building_lineups",
    "neoermac_door_pulls", "neoermac_uld_requests", "neosektor_uld_on_the_way_events",
    "neorain_mission_overrides",
})
MAX_AGE_SECONDS = 5
MAX_UNCHANGED_PROJECTION_AGE_SECONDS = 30


def pilot_store():
    directory = current_app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")
    if not current_app.testing or not directory:
        return None
    if "ermac_snapshot_store" not in current_app.extensions:
        current_app.extensions["ermac_snapshot_store"] = FileSnapshotStore(directory)
    return current_app.extensions["ermac_snapshot_store"]


def _configured_store():
    from flask import has_app_context
    return pilot_store() if has_app_context() else None


@event.listens_for(Session, "before_flush")
def _note_writes(session, context, instances):
    store = _configured_store()
    if store is not None and any(getattr(obj, "__tablename__", "") in RELEVANT_TABLES
                                 for obj in session.new.union(session.dirty).union(session.deleted)):
        session.info["ermac_snapshot_hint"] = store


@event.listens_for(Session, "after_commit")
def _invalidate(session):
    if session.in_nested_transaction():
        return
    store = session.info.pop("ermac_snapshot_hint", None)
    if store is not None:
        try:
            store.invalidate()
        except OSError:
            current_app.logger.warning("Ermac snapshot hint unavailable. Demand expiry will reconcile.")


@event.listens_for(Session, "after_rollback")
def _forget_hint(session):
    if not session.in_nested_transaction():
        session.info.pop("ermac_snapshot_hint", None)


def snapshot_scope(gateway, operation):
    return ["ermac-pilot-v1", gateway.id, operation.id, operation.sort_date.isoformat(), operation.sort_name]


def open_physical_window(gateway, operation):
    if not operation or operation.gateway_id not in (None, gateway.id) or operation.gateway_code != gateway.code:
        return None
    windows = physical_poll_windows(gateway, operation.sort_date, operation.sort_name)
    if not windows:
        return None
    local = current_gateway_local_datetime(gateway).replace(tzinfo=ZoneInfo(gateway_timezone(gateway)))
    now = local.timestamp() * 1000
    return next(((start, end) for start, end in windows if start <= now < end), None)


def completion_blockers(gateway, operation):
    from app.services.mission_removal import removed_master
    from app.services.neoermac_building_lineup import get_lineup_departures
    from app.services.neoermac_dashboard import neoermac_dashboard_context
    from app.services.sort_date_operations import master_schedule_runs_on_date

    mission = SortDateMission
    departures = db.session.execute(select(mission.master_flight_schedule_id, mission.departure_status,
        mission.master_retirement, mission.ramp_load_completed_at_utc).where(
        mission.sort_date_operation_id == operation.id, mission.gateway_code == gateway.code,
        mission.mission_type == "departure")).all()
    applicable = [row for row in departures if not row.master_retirement and row.departure_status != "cancelled"]
    if not applicable:
        yield "no-applicable-departures"
        return
    if any(row.ramp_load_completed_at_utc is None for row in applicable):
        yield "missing-ramp-load-complete"
        return

    materialized = {row.master_flight_schedule_id for row in departures}
    if any(master.id not in materialized and master.sort_name == operation.sort_name
           and master_schedule_runs_on_date(master, operation.sort_date)
           and not removed_master(operation.mission_removals or (), master)
           for master in get_lineup_departures(gateway)):
        yield "missing-master-departure"
    pulls = neoermac_dashboard_context(gateway, operation=operation, initialize_lineup=False)
    if pulls["both"]:
        yield "outstanding-pulls"
    requests = NeoErmacUldRequest.query.filter_by(gateway_id=gateway.id, sort_date_operation_id=operation.id)
    if any(map(request_has_counts, requests)) or active_on_the_way_events(gateway, operation=operation):
        yield "outstanding-uld"


def lifecycle(gateway, operation):
    return evaluate_node(operation, lambda: completion_blockers(gateway, operation)).as_payload()


def _repeatable_build(gateway_id, operation_id, build):
    # A publisher that waited for the file lock must start a fresh transaction.
    # The viewer's own auth transaction remains separate and is never cached.
    with current_app.app_context():
        if db.engine.dialect.name == "postgresql":
            db.session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        gateway = db.session.get(Gateway, gateway_id)
        operation = db.session.get(SortDateOperation, operation_id)
        if not gateway or not open_physical_window(gateway, operation):
            raise SnapshotUnavailable("Physical Sort closed during publication.")
        value = build(gateway, operation)
        if not open_physical_window(gateway, operation):
            raise SnapshotUnavailable("Physical Sort closed during publication.")
        return value


def refresh_for_lifecycle(refresh, state):
    refresh = {**refresh, "snapshot_pilot": True}
    if state == "live":
        return refresh
    label = {
        "finalized": "Finalized · reload to check for operational changes",
        "outside_sort_window": "Live updates off - outside physical Sort hours",
        "archived": "Sort archived",
    }.get(state, refresh["message"])
    return {**refresh, "auto_refresh_enabled": False, "resume_at_ms": None,
            "reason": state, "message": label, "live_status_label": label}


def pilot_page_refresh(gateway, operation, refresh):
    if pilot_store() is None or request.method != "GET":
        return refresh
    window = open_physical_window(gateway, operation)
    if not window:
        return refresh_for_lifecycle(refresh, "outside_sort_window")
    refresh = {**refresh, "physical_sort_end_ms": window[1], "snapshot_operation_id": operation.id}
    # A normal page is an authorized manual read. Its first state request
    # supplies the final packet from a single consistent database snapshot.
    return refresh_for_lifecycle(refresh, "live")


def pilot_state(gateway, operation, refresh, cohort, source_revision, project, delta=None, restrict=None):
    store = pilot_store()
    if store is None:
        return None
    prior = request.args.get("revision", "")
    window = open_physical_window(gateway, operation)
    expected_operation = request.args.get("snapshot_operation", type=int)
    if not refresh.get("auto_refresh_enabled") or not window or expected_operation not in (None, operation.id):
        reason = "outside_sort_window" if refresh.get("auto_refresh_enabled") else "disabled"
        return _private(ok=True, changed=False, revision=prior, refresh=refresh_for_lifecycle(refresh, reason))
    refresh = {**refresh, "physical_sort_end_ms": window[1], "snapshot_operation_id": operation.id}

    def publish(previous):
        def read(pub_gateway, pub_operation):
            status = lifecycle(pub_gateway, pub_operation)
            source = source_revision(pub_gateway, pub_operation)
            identity = [scope, source, status]
            from app.services.neoermac_transport import fingerprint
            source_key = fingerprint(identity)
            checked = time.time()
            if (previous and previous.get("source_key") == source_key
                    and checked - previous.get("projection_checked", 0) < MAX_UNCHANGED_PROJECTION_AGE_SECONDS):
                return previous
            content = project(pub_gateway, pub_operation)
            revision = fingerprint([scope, status, content])
            return {"revision": revision, "source_key": source_key, "projection_checked": checked,
                    "lifecycle": status, "content": content, "evidence_at": datetime.now(timezone.utc).isoformat()}
        return _repeatable_build(gateway.id, operation.id, read)

    scope = [*snapshot_scope(gateway, operation), STATE_ENDPOINTS[request.endpoint], *cohort]
    try:
        entry = store.deliver(scope, publish, max_age=MAX_AGE_SECONDS)
    except (OSError, SnapshotUnavailable):
        response = _private(ok=False, error="Operational snapshot temporarily unavailable.")
        response.status_code = 503
        return response

    status = entry["lifecycle"]
    refresh = refresh_for_lifecycle(refresh, status["state"])
    revision = entry["revision"]
    content = entry["content"]
    if restrict:
        from app.services.neoermac_transport import fingerprint
        content = restrict(content)
        revision = fingerprint([scope, status, content])
    changed = revision != prior
    if changed and delta:
        content = delta(content)
    return _private(ok=True, changed=changed, revision=revision, refresh=refresh,
                    lifecycle=status, evidence_at=entry["evidence_at"], **(content if changed else {}))


def _private(**payload):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store"
    response.vary.add("Cookie")
    return response
