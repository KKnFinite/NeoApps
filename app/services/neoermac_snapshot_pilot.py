"""Isolated NeoErmac STATE delivery. Enable only on a disposable test application."""

from datetime import datetime, timezone
import time
from zoneinfo import ZoneInfo

from flask import current_app, jsonify, request
from sqlalchemy import event, or_, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Gateway, SortDateMission, SortDateOperation
from app.services.gateway_matrix import current_gateway_local_datetime, gateway_timezone, physical_poll_windows
from app.services.node_finalization import STATE, advance, current_state, gate
from app.services.operation_lifecycle import resolved_operational_sort_setting
from app.services.request_cache import set_request_cached
from app.services.operational_snapshots import FileSnapshotStore, SnapshotPending, SnapshotUnavailable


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
MAX_AGE_SECONDS = 10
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


QUALIFICATION_TABLES = {"sort_date_missions", "sort_date_operations", "master_flight_schedules",
                        "neoermac_building_lineups"}


@event.listens_for(Session, "before_flush")
def _note_writes(session, context, instances):
    store = _configured_store()
    if store is None:
        return
    changed = session.new.union(session.dirty).union(session.deleted)
    relevant = [obj for obj in changed if getattr(obj, "__tablename__", "") in RELEVANT_TABLES]
    if relevant:
        session.info["ermac_snapshot_hint"] = store
        session.info.setdefault("ermac_changes", []).extend(relevant)


@event.listens_for(Session, "before_commit")
def _qualify_in_writer_transaction(session):
    if session.in_nested_transaction() or _configured_store() is None:
        return
    session.flush()
    changes = session.info.pop("ermac_changes", ())
    gateway_ids = set()
    gateway_codes = set()
    for change in changes:
        gateway_ids.add(getattr(change, "gateway_id", None))
        gateway_codes.add(getattr(change, "gateway_code", None))
        operation_id = getattr(change, "sort_date_operation_id", None)
        if operation_id and not (getattr(change, "gateway_id", None) or getattr(change, "gateway_code", None)):
            operation = session.get(SortDateOperation, operation_id)
            if operation:
                gateway_ids.add(operation.gateway_id)
                gateway_codes.add(operation.gateway_code)
    gateway_ids.discard(None)
    gateway_codes.discard(None)
    if not gateway_ids and not gateway_codes:
        return
    from app.services.operation_lifecycle import current_existing_operational_sort_operations
    gateways = Gateway.query.filter(or_(Gateway.id.in_(gateway_ids), Gateway.code.in_(gateway_codes))
        ).order_by(Gateway.id).all()
    invalidations = session.info.setdefault("ermac_invalidations", {})
    for gateway in gateways:
        gate(gateway.id, "ermac")
        invalidations.setdefault(gateway.id, False)
    if not any(change.__tablename__ in QUALIFICATION_TABLES for change in changes):
        return
    for gateway in gateways:
        for operation in current_existing_operational_sort_operations(gateway):
            window = open_physical_window(gateway, operation)
            if window and not operation.archived_at_utc and not operation.locked_at_utc:
                row = reconcile(gateway, operation, window, writer=True, locked=True)
                if row is not None:
                    invalidations[gateway.id] |= bool(row.get("transition"))
                    session.info.setdefault("ermac_after_commit_deadlines", []).append((gateway.id, operation.id, row))


@event.listens_for(Session, "after_commit")
def _invalidate(session):
    if session.in_nested_transaction():
        return
    store = session.info.pop("ermac_snapshot_hint", None)
    invalidations = session.info.pop("ermac_invalidations", {})
    if store is not None:
        try:
            if invalidations:
                for gateway_id, urgent in invalidations.items():
                    store.invalidate(("ermac", gateway_id), urgent=urgent)
            else:
                store.invalidate()
        except OSError:
            current_app.logger.warning("Ermac snapshot hint unavailable. Demand expiry will reconcile.")
    for gateway_id, operation_id, row in session.info.pop("ermac_after_commit_deadlines", ()):
        arm_deadline(gateway_id, operation_id, row)


@event.listens_for(Session, "after_rollback")
def _forget_hint(session):
    if not session.in_nested_transaction():
        for key in ("ermac_snapshot_hint", "ermac_changes", "ermac_after_commit_deadlines", "ermac_invalidations"):
            session.info.pop(key, None)


def snapshot_scope(gateway, operation):
    return ["ermac-pilot-v1", gateway.id, operation.id, operation.sort_date.isoformat(), operation.sort_name]


def open_physical_window(gateway, operation):
    if (not operation or operation.gateway_id not in (None, gateway.id) or operation.gateway_code != gateway.code
            or operation.archived_at_utc or operation.locked_at_utc):
        return None
    setting = resolved_operational_sort_setting(gateway, operation.sort_name)
    if setting and setting.gateway_id == gateway.id:
        set_request_cached("sort_timeline_sort_setting", (gateway.id, operation.sort_name), setting)
    windows = physical_poll_windows(gateway, operation.sort_date, operation.sort_name)
    if not windows:
        return None
    local = current_gateway_local_datetime(gateway).replace(tzinfo=ZoneInfo(gateway_timezone(gateway)))
    now = local.timestamp() * 1000
    return next(((start, end) for start, end in windows if start <= now < end), None)


def qualification(gateway, operation):
    """Only canonical lineup identities for this Gateway/Sort require R-LC."""
    from app.services.mission_removal import removed_master
    from app.services.neoermac_building_lineup import get_building_lineup_assignments, get_lineup_departures
    from app.services.sort_date_operations import master_schedule_runs_on_date

    slots = get_building_lineup_assignments(gateway, include_blank=True, initialize=False)
    selected = {slot["master_flight_schedule_id"] for slot in slots if slot["master_flight_schedule_id"]}
    scoped = {}
    if selected:
        receipts = db.session.scalar(select(SortDateOperation.mission_removals)
                                     .where(SortDateOperation.id == operation.id)) or ()
        scoped = {master.id: master for master in get_lineup_departures(gateway, master_ids=selected)
                  if master.sort_name == operation.sort_name and not removed_master(receipts, master)}
    blockers, required = set(), {}
    if any(slot["destination"] and not slot["master_flight_schedule_id"] for slot in slots):
        blockers.add("unresolved-lineup-flight")
    mission = SortDateMission
    rows = db.session.execute(select(mission.id, mission.master_flight_schedule_id, mission.departure_status,
        mission.master_retirement, mission.ramp_load_completed_at_utc).where(
        mission.sort_date_operation_id == operation.id, mission.gateway_code == gateway.code,
        mission.mission_type == "departure", mission.master_flight_schedule_id.in_(scoped))).all() if scoped else ()
    materialized = set()
    for row in rows:
        materialized.add(row.master_flight_schedule_id)
        if row.master_retirement or row.departure_status == "cancelled":
            continue
        actual = row.ramp_load_completed_at_utc
        required[str(row.id)] = actual.isoformat() if actual else None
        if not actual:
            blockers.add("missing-ramp-load-complete")
    for master_id, master in scoped.items():
        if master_id not in materialized and master_schedule_runs_on_date(master, operation.sort_date):
            blockers.add("missing-master-departure")
    if not required:
        blockers.add("no-applicable-departures")
    return {"blockers": sorted(blockers), "required": required}


def completion_blockers(gateway, operation):
    return qualification(gateway, operation)["blockers"]


def clock(gateway):
    local = current_gateway_local_datetime(gateway).replace(tzinfo=ZoneInfo(gateway_timezone(gateway)))
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def reconcile(gateway, operation, window, *, actor=None, expected_generation=None, writer=False, locked=False):
    from app.services.neoermac_final_capsule import capture
    if not locked:
        gate(gateway.id, "ermac")
    opening, closing = (datetime.fromtimestamp(value / 1000, timezone.utc).replace(tzinfo=None) for value in window)
    now = clock(gateway)
    if not opening <= now < closing:
        if writer:
            return None
        raise SnapshotUnavailable("Physical Sort closed while the node waited to reconcile.")
    return advance(operation, gateway.id, "ermac", now, opening, closing,
        lambda: qualification(gateway, operation), lambda generation, now: capture(gateway, operation, generation, now),
        actor=actor, expected_generation=expected_generation, writer=writer)


def recover_deadlines_on_archive_startup(at):
    """One metadata lookup on the already active archive startup connection."""
    if not (current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES") and pilot_store() is not None):
        return
    pending = db.session.execute(select(
        STATE.c.gateway_id, STATE.c.operation_id, STATE.c.deadline, STATE.c.closes_at
    ).join(SortDateOperation, SortDateOperation.id == STATE.c.operation_id)
        .join(Gateway, Gateway.id == STATE.c.gateway_id)
        .where(
            STATE.c.node == "ermac", STATE.c.phase.in_(("grace", "reopened")),
            STATE.c.opens_at <= at, STATE.c.closes_at > at, STATE.c.deadline < STATE.c.closes_at,
            SortDateOperation.archived_at_utc.is_(None), SortDateOperation.locked_at_utc.is_(None),
            Gateway.is_active.is_(True),
        )).mappings().all()
    for row in pending:
        arm_deadline(row["gateway_id"], row["operation_id"], row)


def arm_deadline(gateway_id, operation_id, row):
    if not current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES"):
        return
    from app.services.background_deadlines import arm_bounded_deadline
    app = current_app._get_current_object()
    deadline, close = row["deadline"], row["closes_at"]

    def advance_due():
        with app.app_context():
            gate(gateway_id, "ermac")
            current = current_state(operation_id, "ermac")
            if (not current or current["gateway_id"] != gateway_id
                    or current["deadline"] != deadline or current["closes_at"] != close):
                return
            gateway = db.session.get(Gateway, gateway_id)
            operation = db.session.get(SortDateOperation, operation_id)
            if not gateway or not operation or operation.archived_at_utc or operation.locked_at_utc:
                return
            window = open_physical_window(gateway, operation)
            if not window:
                return
            result = reconcile(gateway, operation, window, locked=True)
            if not open_physical_window(gateway, operation):
                return
            db.session.commit()
            pilot_store().invalidate(("ermac", gateway_id), urgent=True)
            arm_deadline(gateway_id, operation_id, result)

    arm_bounded_deadline(app, ("node-finalization", gateway_id, operation_id), deadline, close, advance_due)


def commit_publication():
    # The scoped ORM authority records already passed this request's security
    # checks. Avoid rehydrating them when response security headers are stamped.
    session = db.session()
    original = session.expire_on_commit
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = original


def public_lifecycle(row):
    if not row:
        return {"state": "live", "generation": 0, "deadline": None, "blockers": []}
    return {"state": row["phase"], "generation": row["generation"],
            "deadline": row["deadline"].isoformat() + "Z" if row["deadline"] else None,
            "blockers": row["evidence"]["blockers"]}


def refresh_for_lifecycle(refresh, state):
    refresh = {**refresh, "snapshot_pilot": True}
    if state in {"live", "grace", "reopened"}:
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


def pilot_state(gateway, operation, refresh, cohort, source_revision, project, delta=None, *,
                prepare=None, viewer_delivery=None):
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
        from app.services.neoermac_final_capsule import load_screen
        from app.services.neoermac_transport import fingerprint

        # Reuse the authorization request's checked-out connection. Committed
        # application writers share the Gateway gate with durable capture.
        gateway_id, operation_id = gateway.id, operation.id
        row = reconcile(gateway, operation, window)
        status = public_lifecycle(row)
        if row["phase"] == "finalized":
            content = load_screen(gateway.id, operation.id, row["final_generation"],
                                  STATE_ENDPOINTS[request.endpoint], cohort)
            source_key = "final:" + str(row["final_generation"])
        else:
            source_key = fingerprint([scope, source_revision(gateway, operation), status])
            checked = time.time()
            if (previous and previous.get("source_key") == source_key
                    and 0 <= checked - previous.get("projection_checked", 0) < MAX_UNCHANGED_PROJECTION_AGE_SECONDS):
                commit_publication()
                arm_deadline(gateway_id, operation_id, row)
                return previous
            content = project(gateway, operation)
        if not open_physical_window(gateway, operation):
            db.session.rollback()
            raise SnapshotUnavailable("Physical Sort closed during publication.")
        commit_publication()
        arm_deadline(gateway_id, operation_id, row)
        if prepare:
            content = prepare(content)
        return {"revision": fingerprint([scope, status, content]), "source_key": source_key,
                "projection_checked": time.time(), "lifecycle": status, "content": content,
                "evidence_at": datetime.now(timezone.utc).isoformat()}

    scope = [*snapshot_scope(gateway, operation), STATE_ENDPOINTS[request.endpoint], *cohort]
    if prepare:
        scope.append("compiled-delivery-v1")
    now = clock(gateway)

    def usable(entry):
        deadline = entry["lifecycle"]["deadline"]
        return deadline is None or datetime.fromisoformat(deadline.rstrip("Z")) > now

    try:
        min_interval = current_app.config.get("NEOERMAC_PILOT_REBUILD_INTERVAL", 0)
        max_age = MAX_UNCHANGED_PROJECTION_AGE_SECONDS if min_interval else MAX_AGE_SECONDS
        entry = store.deliver(scope, publish, max_age=max_age, usable=usable,
                              family=("ermac", gateway.id), min_interval=min_interval)
    except SnapshotPending:
        db.session.rollback()
        if not open_physical_window(gateway, operation):
            refresh = refresh_for_lifecycle(refresh, "outside_sort_window")
        return _private(ok=True, changed=False, revision=prior, refresh=refresh, publication_pending=True)
    except (OSError, SnapshotUnavailable):
        db.session.rollback()
        response = _private(ok=False, error="Operational snapshot temporarily unavailable.")
        response.status_code = 503
        return response

    status = entry["lifecycle"]
    if status["deadline"]:
        # Re-arm a recoverable one-shot after a worker restart, including hits
        # on a still-valid snapshot published by another process.
        arm_deadline(gateway.id, operation.id, {
            "deadline": datetime.fromisoformat(status["deadline"].rstrip("Z")),
            "closes_at": datetime.fromtimestamp(window[1] / 1000, timezone.utc).replace(tzinfo=None),
        })
    refresh = refresh_for_lifecycle(refresh, status["state"])
    revision = entry["revision"]
    content = entry["content"]
    if viewer_delivery:
        revision, content = viewer_delivery(content, scope, status, prior)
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
