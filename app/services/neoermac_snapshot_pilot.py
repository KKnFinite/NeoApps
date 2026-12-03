"""Isolated NeoErmac STATE delivery. Enable only on a disposable test application."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from flask import current_app, jsonify, request
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.elements import TextClause

from app.extensions import db
from app.models import Gateway, SortDateMission, SortDateOperation
from app.services.gateway_matrix import current_gateway_local_datetime, gateway_timezone, physical_poll_windows
from app.services.node_finalization import STATE, advance, current_state, gate
from app.services.neoermac_publication_fence import SOURCES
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
RELEVANT_TABLES = frozenset(SOURCES) - {STATE.name}
MAX_AGE_SECONDS = 10
MAX_UNCHANGED_PROJECTION_AGE_SECONDS = 30


def pilot_store():
    directory = current_app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")
    if not current_app.testing or not directory or (Path(directory) / ".canonical-direct").exists():
        return None
    if "ermac_snapshot_store" not in current_app.extensions:
        current_app.extensions["ermac_snapshot_store"] = FileSnapshotStore(directory)
    return current_app.extensions["ermac_snapshot_store"]


def _configured_store():
    from flask import has_app_context
    return pilot_store() if has_app_context() else None


@event.listens_for(Session, "before_flush")
def _note_writes(session, context, instances):
    if _configured_store() is None:
        return
    if any(getattr(obj, "__tablename__", "") in RELEVANT_TABLES
           for obj in session.new.union(session.dirty).union(session.deleted)):
        session.info["ermac_source_dml"] = True


@event.listens_for(Session, "do_orm_execute")
def _note_bulk_writes(state):
    stmt = state.statement
    if state.execution_options.get("ermac_internal"):
        return
    if isinstance(stmt, TextClause):
        # A CTE or stored procedure can write through a textual statement. PostgreSQL
        # decides whether any relevant rows actually changed in this transaction.
        possible = True
    else:
        possible = ((state.is_insert or state.is_update or state.is_delete)
                    and getattr(getattr(stmt, "table", None), "name", "") in RELEVANT_TABLES)
    if possible and _configured_store() is not None:
        state.session.info["ermac_source_dml"] = True


@event.listens_for(Session, "before_commit")
def _qualify_in_writer_transaction(session):
    store = _configured_store()
    if store is None or session.in_nested_transaction() or session is not db.session():
        return
    session.flush()
    if not session.info.pop("ermac_source_dml", False):
        return
    marks = session.scalar(text(
        "SELECT coalesce(nullif(current_setting('neoapps.ermac_writes', true), ''), '{}')::jsonb"
    ).execution_options(ermac_internal=True))
    if not marks:
        return
    session.info["ermac_snapshot_hint"] = store
    invalidations = session.info.setdefault("ermac_invalidations", {})
    for key in marks:
        invalidations.setdefault(int(key), False)
    changed_windows = {int(key) for key, priority in marks.items() if priority == 2}
    if changed_windows:
        from app.services.request_cache import clear_request_cache
        clear_request_cache()
        session.info["ermac_changed_windows"] = changed_windows
    qualifying = [int(key) for key, relevant in marks.items() if relevant]
    if not qualifying:
        return
    for gateway in session.scalars(select(Gateway).where(Gateway.id.in_(qualifying)).order_by(Gateway.id)):
        # The statement triggers already locked the affected gateways in this transaction.
        # The planning/lifecycle window can exclude a physically open Sort. Only the
        # canonical matrix and physical clock below decide eligibility for a writer.
        day = current_gateway_local_datetime(gateway).date()
        op = SortDateOperation
        candidates = select(op).options(load_only(op.id, op.gateway_id, op.gateway_code, op.sort_date, op.sort_name,
                                                op.archived_at_utc, op.locked_at_utc)).where(
            op.gateway_code == gateway.code, op.sort_date.in_((day - timedelta(days=1), day)),
            op.archived_at_utc.is_(None), op.locked_at_utc.is_(None)).order_by(op.id)
        for operation in session.scalars(candidates):
            window = open_physical_window(gateway, operation)
            if window:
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
    changed_windows = session.info.pop("ermac_changed_windows", set())
    if store is not None:
        try:
            for gateway_id in changed_windows:
                store.invalidate_schedule(("ermac", gateway_id))
            if invalidations:
                for gateway_id, urgent in invalidations.items():
                    store.invalidate(("ermac", gateway_id), urgent=urgent)
            else:
                store.invalidate()
        except OSError:
            current_app.logger.warning("Ermac snapshot hint unavailable. Demand expiry will reconcile.")
    for gateway_id, operation_id, row in session.info.pop("ermac_after_commit_deadlines", ()):
        arm_deadline(gateway_id, operation_id, row, replace=gateway_id in changed_windows)


@event.listens_for(Session, "after_rollback")
def _forget_hint(session):
    if not session.in_nested_transaction():
        for key in ("ermac_snapshot_hint", "ermac_source_dml", "ermac_after_commit_deadlines", "ermac_invalidations",
                    "ermac_changed_windows"):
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
    from app.models import MasterFlightSchedule
    from app.services.neoermac_building_lineup import get_building_lineup_assignments, get_lineup_departures, lineup_master_scope
    from app.services.sort_date_operations import master_schedule_runs_on_date

    slots = get_building_lineup_assignments(gateway, include_blank=True, initialize=False)
    selected = {slot["master_flight_schedule_id"] for slot in slots if slot["master_flight_schedule_id"]}
    blockers, required = set(), {}
    if any(slot["destination"] and not slot["master_flight_schedule_id"] for slot in slots):
        blockers.add("unresolved-lineup-flight")
    mission = SortDateMission
    rows = db.session.execute(select(mission.id, mission.master_flight_schedule_id, mission.departure_status,
        mission.master_retirement, mission.ramp_load_completed_at_utc)
        .join(MasterFlightSchedule, MasterFlightSchedule.id == mission.master_flight_schedule_id).where(
        *lineup_master_scope(gateway),
        mission.sort_date_operation_id == operation.id, mission.gateway_code == gateway.code,
        mission.mission_type == "departure", mission.master_flight_schedule_id.in_(selected))).all() if selected else ()
    materialized = set()
    for row in rows:
        materialized.add(row.master_flight_schedule_id)
        if row.master_retirement or row.departure_status == "cancelled":
            continue
        actual = row.ramp_load_completed_at_utc
        required[str(row.id)] = actual.isoformat() if actual else None
        if not actual:
            blockers.add("missing-ramp-load-complete")
    # As on Door View, a materialized operating flight survives a master edit
    # affecting future Sorts. Only missing missions depend on the current schedule.
    missing = selected - materialized
    if missing:
        receipts = db.session.scalar(select(SortDateOperation.mission_removals)
                                     .where(SortDateOperation.id == operation.id)) or ()
        if any(master.sort_name == operation.sort_name and master_schedule_runs_on_date(master, operation.sort_date)
               and not removed_master(receipts, master) for master in get_lineup_departures(gateway, master_ids=missing)):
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
    def prepare(generation, provisional_deadline):
        reserve = current_app.extensions.get("ermac_reserve_deadline")
        proposal = dict(generation=generation, deadline=provisional_deadline, closes_at=closing)
        if reserve is None or not reserve(gateway.id, operation.id, proposal):
            raise SnapshotUnavailable("No independent worker accepted the proposed deadline.")
        accepted = clock(gateway)
        if not now <= accepted < closing:
            raise SnapshotUnavailable("Physical Sort or clock changed during deadline preparation.")
        return accepted

    coordinated = current_app.testing and current_app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES")
    return advance(operation, gateway.id, "ermac", now, opening, closing,
        lambda: qualification(gateway, operation), lambda generation, now: capture(gateway, operation, generation, now),
        actor=actor, expected_generation=expected_generation, writer=writer,
        prepare_deadline=prepare if coordinated else None)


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


def deadline_callback(gateway_id, operation_id, row, *, expected_generation=None):
    """Build the same guarded transition for local timers and a prepared peer handoff."""
    app = current_app._get_current_object()
    deadline, close = row["deadline"], row["closes_at"]
    family = ("ermac", gateway_id)
    schedule_revision = pilot_store().schedule_revision(family)

    def advance_due():
        with app.app_context(), admission() as allowed:
            if not allowed:
                return
            store = pilot_store()
            if store is None or (expected_generation is None and store.schedule_revision(family) != schedule_revision):
                return
            gate(gateway_id, "ermac")
            current = current_state(operation_id, "ermac")
            if (not current or current["gateway_id"] != gateway_id or current["closes_at"] != close
                    or (expected_generation is not None and current["generation"] != expected_generation)):
                return
            if current["deadline"] != deadline:
                if (expected_generation is not None and current["deadline"]
                        and deadline < current["deadline"] < close):
                    arm_prepared_deadline(gateway_id, operation_id, current)
                return
            gateway = db.session.get(Gateway, gateway_id)
            operation = db.session.get(SortDateOperation, operation_id)
            if not gateway or not operation or operation.archived_at_utc or operation.locked_at_utc:
                return
            window = open_physical_window(gateway, operation)
            if not window:
                return
            result = reconcile(gateway, operation, window, locked=True)
            store = pilot_store()
            if store is None or not open_physical_window(gateway, operation):
                return
            db.session.commit()
            store.invalidate(("ermac", gateway_id), urgent=True)
            arm_deadline(gateway_id, operation_id, result)

    def admission():
        if not app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES"):
            return nullcontext(True)
        physical_gate = app.extensions.get("ermac_physical_admission")
        # A restarted or partially configured worker has no permission to check
        # PostgreSQL to discover whether it may check PostgreSQL.
        return physical_gate(gateway_id, operation_id) if physical_gate else nullcontext(False)

    return advance_due


def arm_prepared_deadline(gateway_id, operation_id, row):
    """Reserve a peer one-shot before COMMIT; rolled-back generations cannot finalize."""
    if not (current_app.testing and current_app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES")
            and current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES") and pilot_store()
            and current_app.extensions.get("ermac_physical_admission")):
        return False
    from app.services.background_deadlines import arm_bounded_deadline
    deadline = row["deadline"]
    key = ("prepared-ermac", gateway_id, operation_id, row["generation"], deadline, row["closes_at"])
    return arm_bounded_deadline(current_app._get_current_object(), key, deadline, row["closes_at"],
        deadline_callback(gateway_id, operation_id, row, expected_generation=row["generation"]))


def arm_deadline(gateway_id, operation_id, row, *, replace=False):
    if not current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES") or pilot_store() is None:
        return
    from app.services.background_deadlines import arm_bounded_deadline
    app = current_app._get_current_object()
    deadline, close = row["deadline"], row["closes_at"]
    advance_due = deadline_callback(gateway_id, operation_id, row)
    arm_bounded_deadline(app, ("node-finalization", gateway_id, operation_id), deadline, close, advance_due,
                         replace=replace)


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


def pilot_state(gateway, operation, refresh, cohort, project, delta=None, *,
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

    stamp = operation.ermac_publication_stamp
    if stamp is None:
        # An operation supplied by a caller outside the normal scoped lookup cannot authorize a cache hit.
        from app.services.neoermac_publication_fence import stamp_expression
        stamp = db.session.scalar(select(stamp_expression(gateway.id, operation.id)))

    def publish(previous):
        from app.services.neoermac_final_capsule import load_screen
        from app.services.neoermac_transport import fingerprint

        # Reuse the authorization request's checked-out connection. Committed
        # application writers share the Gateway gate with durable capture.
        gateway_id, operation_id = gateway.id, operation.id
        row = reconcile(gateway, operation, window)
        from app.services.neoermac_publication_fence import stamp_expression
        # Reconcile can itself advance the durable lifecycle. Read the committed-source
        # marker under the gate rather than publishing under a pre-lock generation.
        sealed_stamp = db.session.scalar(select(stamp_expression(gateway_id, operation_id)))
        status = public_lifecycle(row)
        if row["phase"] == "finalized":
            content = load_screen(gateway.id, operation.id, row["final_generation"],
                                  STATE_ENDPOINTS[request.endpoint], cohort)
            source_key = "final:" + str(row["final_generation"])
        else:
            source_key = fingerprint([scope, sealed_stamp, status])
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
                "projection_checked": time.time(), "lifecycle": status, "content": content, "source_stamp": sealed_stamp,
                "evidence_at": datetime.now(timezone.utc).isoformat()}

    scope = [*snapshot_scope(gateway, operation), STATE_ENDPOINTS[request.endpoint], *cohort]
    if prepare:
        scope.append("compiled-delivery-v1")
    now = clock(gateway)

    def usable(entry):
        deadline = entry["lifecycle"]["deadline"]
        # A frozen or expiring packet can stop a browser. Reconcile a different committed
        # source generation immediately, even after an independent SQL writer exits.
        if entry["lifecycle"]["state"] != "live" and entry.get("source_stamp") != stamp:
            return False
        return deadline is None or datetime.fromisoformat(deadline.rstrip("Z")) > now

    try:
        min_interval = current_app.config.get("NEOERMAC_PILOT_REBUILD_INTERVAL", 0)
        max_age = MAX_UNCHANGED_PROJECTION_AGE_SECONDS if min_interval else MAX_AGE_SECONDS
        entry = store.deliver(scope, publish, max_age=max_age, usable=usable,
                              family=("ermac", gateway.id), min_interval=min_interval, source_stamp=stamp)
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
