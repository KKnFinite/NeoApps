"""Opt-in NeoErmac STATE delivery with canonical fallback."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import after_this_request, current_app, g, has_app_context, jsonify, request, session as browser_session
from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.elements import TextClause

from app.extensions import db
from app.models import Gateway, SortDateMission, SortDateOperation
from app.services.gateway_matrix import current_gateway_local_datetime, gateway_timezone, physical_poll_windows
from app.services.node_finalization import STATE, advance, current_state, gate, record_missed_deadlines
from app.services.neoermac_publication_fence import QUALIFICATION, SOURCES, seal_coordinated_write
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
SCREEN_PATHS = frozenset("/neoermac/" + name.split(".")[1].replace("_", "-") for name in SCREENS)
RELEVANT_TABLES = frozenset(SOURCES) - {STATE.name}
GUARDED_TABLES = QUALIFICATION | {"gateways", "sort_timeline_settings"}
MAX_AGE_SECONDS = 10
MAX_UNCHANGED_PROJECTION_AGE_SECONDS = 30


def configure_coordinated_pilot(app):
    """Prepare private same-host storage without starting a worker or touching SQL."""
    if (not hasattr(socket, "SO_PEERCRED")
            or make_url(app.config["SQLALCHEMY_DATABASE_URI"]).get_backend_name() != "postgresql"):
        raise RuntimeError("Coordinated Ermac delivery requires Linux and PostgreSQL")
    from app.services.neoermac_archive_connection import configure_archive_connection
    from app.services.single_host_background import private_directory
    directory = private_directory(app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")
                                  or Path(app.instance_path) / "ermac-pilot", app.static_folder)
    configure_archive_connection(app)
    app.config.update(NEOERMAC_SNAPSHOT_PILOT_DIR=str(directory), NEOERMAC_PILOT_COORDINATED_WRITES=True,
                      NEOERMAC_PILOT_ARM_DEADLINES=True)
    from app.services.data_delivery_settings import DEFAULT_REBUILD_SECONDS
    app.config.setdefault("NEOERMAC_PILOT_REBUILD_INTERVAL", DEFAULT_REBUILD_SECONDS)


def coordinated():
    return (has_app_context() and (current_app.testing or current_app.config.get("NEOERMAC_COORDINATED_PILOT"))
            and current_app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")
            and current_app.config.get("NEOERMAC_PILOT_COORDINATED_WRITES"))


def local_peer():
    if not coordinated():
        return None
    peer = current_app.extensions.get("ermac_deadline_peer") or current_app.extensions.get("ermac_writer_peer")
    if peer is None:
        from app.services.neoermac_deadline_handoff import DeadlinePeers
        peer = DeadlinePeers(current_app._get_current_object())
        current_app.extensions["ermac_writer_peer"] = peer
    return peer


def local_window(gateway_id, operation_id):
    try:
        peer = local_peer()
        return peer.window_status(gateway_id, operation_id) if peer else (None, False)
    except (OSError, RuntimeError, ValueError):
        return None, False


def utc_interval(window):
    return tuple(datetime.fromtimestamp(value / 1000, timezone.utc).replace(tzinfo=None) for value in window)


def refresh_clock_inputs(session):
    from app.services.request_cache import clear_request_cache
    clear_request_cache()
    for obj in list(session.identity_map.values()):
        if getattr(obj, "__tablename__", "") in {
            "gateways", "gateway_sort_matrix", "sort_timeline_settings", "sort_timeline_sort_settings",
            "sort_date_operations",
        } and obj not in session.dirty:
            session.expire(obj)


def pilot_store():
    directory = current_app.config.get("NEOERMAC_SNAPSHOT_PILOT_DIR")
    if not directory or not (current_app.testing or coordinated()):
        return None
    if (current_app.config.get("NEOERMAC_REQUIRE_ARCHIVE_IDENTITY")
            and "ermac_archive_engine" not in current_app.extensions):
        return None
    try:
        if (Path(directory) / ".canonical-direct").exists():
            return None
        if not current_app.testing and not (Path(directory) / ".snapshot-enabled").is_file():
            return None
        if "ermac_snapshot_store" not in current_app.extensions:
            current_app.extensions["ermac_snapshot_store"] = FileSnapshotStore(directory)
    except OSError:
        return None
    return current_app.extensions["ermac_snapshot_store"]


def _configured_store():
    from flask import has_app_context
    return pilot_store() if has_app_context() else None


@event.listens_for(Session, "before_flush")
def _note_writes(session, context, instances):
    if not has_app_context() or session is not db.session():
        return
    tables = RELEVANT_TABLES if coordinated() or _configured_store() is not None else GUARDED_TABLES
    if any(getattr(obj, "__tablename__", "") in tables
           for obj in session.new.union(session.dirty).union(session.deleted)):
        session.info["ermac_source_dml"] = True


@event.listens_for(Session, "do_orm_execute")
def _note_bulk_writes(state):
    stmt = state.statement
    if (state.execution_options.get("ermac_internal") or not has_app_context()
            or state.session is not db.session()):
        return
    if isinstance(stmt, TextClause):
        # A CTE or stored procedure can write through a textual statement. PostgreSQL
        # decides whether any relevant rows actually changed in this transaction.
        possible = True
    else:
        tables = RELEVANT_TABLES if coordinated() or _configured_store() is not None else GUARDED_TABLES
        possible = ((state.is_insert or state.is_update or state.is_delete)
                    and getattr(getattr(stmt, "table", None), "name", "") in tables)
    if possible:
        state.session.info["ermac_source_dml"] = True


@event.listens_for(Session, "before_commit")
def _qualify_in_writer_transaction(session):
    if not has_app_context() or session.in_nested_transaction() or session is not db.session():
        return
    session.flush()
    if not session.info.pop("ermac_source_dml", False):
        return
    if session.get_bind().dialect.name != "postgresql":
        return
    store = _configured_store()
    marks, pending = session.execute(text(
        "SELECT coalesce(nullif(current_setting('neoapps.ermac_writes', true), ''), '{}')::jsonb, "
        "current_setting('neoapps.ermac_commit_guard',true)='pending'"
    ).execution_options(ermac_internal=True)).one()
    if not marks:
        return
    if store is None and not coordinated():
        # A canonical rollback can leave the database's writer binding in place.
        # Retain trigger validation and publication epochs without staging a handoff.
        if pending:
            seal_coordinated_write(session)
        return
    session.info["ermac_snapshot_hint"] = store
    invalidations = session.info.setdefault("ermac_invalidations", {})
    for key in marks:
        invalidations.setdefault(int(key), False)
    changed_windows = {int(key) for key, priority in marks.items() if priority == 2}
    if changed_windows:
        refresh_clock_inputs(session)
        session.info["ermac_changed_windows"] = changed_windows
    qualifying = [int(key) for key, relevant in marks.items() if relevant]
    if store is None:
        # A rollback stops snapshot work immediately. Old browser/worker permits
        # still need to be revoked when the operational clock changes.
        qualifying = sorted(changed_windows)
    if not qualifying:
        if pending and coordinated():
            seal_coordinated_write(session)
        return
    proposed = {}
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
            if coordinated() and gateway.id in changed_windows:
                intervals = physical_poll_windows(gateway, operation.sort_date, operation.sort_name)
                if intervals:
                    proposed[(gateway.id, operation.id)] = utc_interval(intervals[0])
            if window and store is not None:
                row = reconcile(gateway, operation, window, writer=True, locked=True)
                if row is not None:
                    invalidations[gateway.id] |= bool(row.get("transition"))
                    session.info.setdefault("ermac_after_commit_deadlines", []).append((gateway.id, operation.id, row))
                    if coordinated() and row.get("transition") and permitted_window(gateway, operation, window)[1]:
                        record_missed_deadlines(gateway.id, "ermac", clock(gateway))
    if coordinated() and changed_windows:
        peer = local_peer()
        if peer is None and pending:
            raise RuntimeError("A coordinated physical clock change requires the local cutoff fence")
        if peer is not None:
            scope = peer.stage_schedule(changed_windows, proposed)
            session.info["ermac_schedule_guard"] = (scope, scope.__enter__())
    if pending and coordinated():
        seal_coordinated_write(session)


@event.listens_for(Session, "after_commit")
def _invalidate(session):
    if session.in_nested_transaction():
        return
    guard = session.info.pop("ermac_schedule_guard", None)
    if guard:
        scope, seal = guard
        try:
            seal()
        except OSError as error:
            current_app.logger.warning("Committed Ermac schedule requires confirmation: %s", type(error).__name__)
        finally:
            scope.__exit__(None, None, None)
    for gateway, operation, generation, deadline, prepared in session.info.pop("ermac_commit_times", ()):
        try:
            committed = clock(None)
            peer = local_peer()
            if peer and committed >= prepared:
                peer.confirm_commit(gateway, operation, generation, deadline, deadline + (committed - prepared))
        except (OSError, RuntimeError, ValueError):
            current_app.logger.warning("Ermac commit time unconfirmed; canonical reads remain available.")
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
        _release_unconfirmed_schedule(session)
        for key in ("ermac_snapshot_hint", "ermac_source_dml", "ermac_after_commit_deadlines", "ermac_invalidations",
                    "ermac_changed_windows", "ermac_commit_times"):
            session.info.pop(key, None)


def _release_unconfirmed_schedule(session):
    guard = session.info.pop("ermac_schedule_guard", None)
    if guard:
        guard[0].__exit__(None, None, None)


@event.listens_for(Session, "after_transaction_end")
def _release_abandoned_schedule(session, transaction):
    if transaction.parent is None:
        _release_unconfirmed_schedule(session)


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


def reconcile(gateway, operation, window, *, actor=None, expected_generation=None, writer=False, locked=False,
              deadline_owner=False):
    from app.services.neoermac_final_capsule import capture
    if not locked:
        gate(gateway.id, "ermac")
    opening, closing = utc_interval(window)
    now = clock(gateway)
    if not opening <= now < closing:
        if writer:
            return None
        raise SnapshotUnavailable("Physical Sort closed while the node waited to reconcile.")
    prepared = None
    def prepare(generation, provisional_deadline):
        nonlocal prepared
        if not current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES") or (not writer and actor is None):
            return None
        proposal = dict(generation=generation, deadline=provisional_deadline, closes_at=closing)
        try:
            permit, confirmed = local_window(gateway.id, operation.id)
            if not confirmed or permit != (opening, closing):
                return None
            if not db.session.scalar(text("SELECT ermac_writer_policy() IS NOT NULL").execution_options(ermac_internal=True)):
                return None
            reserve = current_app.extensions.get("ermac_reserve_deadline")
            if reserve is None:
                peer = local_peer()
                reserve = peer.reserve if peer else None
            accepted_by_worker = reserve and reserve(gateway.id, operation.id, proposal)
        except (OSError, ValueError, RuntimeError) as error:
            current_app.logger.warning("Ermac deadline handoff unavailable: %s", type(error).__name__)
            accepted_by_worker = False
        if not accepted_by_worker:
            return None
        accepted = clock(gateway)
        if not now <= accepted < closing:
            return None
        prepared = accepted
        return accepted

    row = advance(operation, gateway.id, "ermac", now, opening, closing,
        lambda: qualification(gateway, operation), lambda generation, now: capture(gateway, operation, generation, now),
        actor=actor, expected_generation=expected_generation, writer=writer or (coordinated() and not deadline_owner),
        prepare_deadline=prepare if coordinated() else None)
    if prepared is not None and row["phase"] in ("grace", "reopened"):
        db.session.info.setdefault("ermac_commit_times", []).append((
            gateway.id, operation.id, row["generation"], row["deadline"], prepared))
    return row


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
    initial_store = pilot_store()
    schedule_revision = initial_store.schedule_revision(family) if initial_store else None

    def advance_due():
        with app.app_context(), admission() as allowed:
            if not allowed:
                return
            store = pilot_store()
            if store is None or (expected_generation is None and store.schedule_revision(family) != schedule_revision):
                return
            if archive := app.extensions.get("ermac_archive_engine"):
                db.session.info["ermac_archive_engine"] = archive
            elif app.config.get("NEOERMAC_REQUIRE_ARCHIVE_IDENTITY"):
                return
            if coordinated():
                # A schedule writer may own the database gate while waiting
                # for our host lock. Relinquish this optional evaluation.
                if not db.session.scalar(text(
                        "SELECT pg_try_advisory_xact_lock(hashtext('node-finalization:ermac'), :gateway)"
                    ).execution_options(ermac_internal=True), {"gateway": gateway_id}):
                    return
            else:
                gate(gateway_id, "ermac")
            current = current_state(operation_id, "ermac")
            if (not current or current["phase"] not in ("grace", "reopened")
                    or current["gateway_id"] != gateway_id or current["closes_at"] != close
                    or (expected_generation is not None and current["generation"] != expected_generation)):
                return
            if current["deadline"] != deadline:
                if (expected_generation is not None and current["deadline"]
                        and deadline < current["deadline"] < close):
                    arm_prepared_deadline(gateway_id, operation_id, current)
                return
            if coordinated():
                safe_due = local_peer().confirmed_deadline(gateway_id, operation_id, current["generation"], deadline)
                if safe_due is None or safe_due >= close:
                    return
                if clock(None) < safe_due:
                    arm_prepared_deadline(gateway_id, operation_id, current, not_before=safe_due)
                    return
            gateway = db.session.get(Gateway, gateway_id)
            operation = db.session.get(SortDateOperation, operation_id)
            if not gateway or not operation or operation.archived_at_utc or operation.locked_at_utc:
                return
            window = open_physical_window(gateway, operation)
            if not window or utc_interval(window) != (current["opens_at"], current["closes_at"]):
                return
            result = reconcile(gateway, operation, window, locked=True, deadline_owner=True)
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


def arm_prepared_deadline(gateway_id, operation_id, row, *, not_before=None):
    """Reserve a peer one-shot before COMMIT; rolled-back generations cannot finalize."""
    if not (coordinated() and current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES") and pilot_store()
            and current_app.extensions.get("ermac_physical_admission")):
        return False
    if (current_app.config.get("NEOERMAC_REQUIRE_ARCHIVE_IDENTITY")
            and "ermac_archive_engine" not in current_app.extensions):
        return False
    from app.services.background_deadlines import arm_bounded_deadline
    deadline = row["deadline"]
    at = max(deadline, not_before) if not_before else deadline
    key = ("prepared-ermac", gateway_id, operation_id, row["generation"], at, row["closes_at"])
    return arm_bounded_deadline(current_app._get_current_object(), key, at, row["closes_at"],
        deadline_callback(gateway_id, operation_id, row, expected_generation=row["generation"]))


def arm_deadline(gateway_id, operation_id, row, *, replace=False):
    if (coordinated() or row.get("phase") == "suspended" or not current_app.config.get("NEOERMAC_PILOT_ARM_DEADLINES")
            or pilot_store() is None):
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
        "unknown_sort_scope": "Reload this screen to verify the current Sort",
        "archived": "Sort archived",
    }.get(state, refresh.get("message", "Live updates off"))
    return {**refresh, "auto_refresh_enabled": False, "resume_at_ms": None,
            "reason": state, "message": label, "live_status_label": label}


def permitted_window(gateway, operation, physical):
    if not physical or not coordinated():
        return physical, bool(physical)
    permit, confirmed = local_window(gateway.id, operation.id)
    if permit:
        actual = utc_interval(physical)
        start, end = actual
        start, end = max(start, permit[0]), min(end, permit[1])
        if start <= clock(gateway) < end:
            interval = tuple(int(t.replace(tzinfo=timezone.utc).timestamp() * 1000) for t in (start, end))
            return interval, confirmed and permit == actual
    return None, False


def manual_window(gateway, operation, *, direct_only):
    """A normal signed-in page load can establish a new Sort and settle older receipts."""
    bound = db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext('node-finalization:ermac'), :gw), "
                                    "ermac_writer_policy() IS NOT NULL").execution_options(ermac_internal=True),
                               {"gw": gateway.id}).one()[1]
    if not bound:
        return None
    refresh_clock_inputs(db.session)
    physical = open_physical_window(gateway, operation)
    if not physical:
        return None
    peer = local_peer()
    if peer:
        row = None if direct_only else current_state(operation.id, "ermac")
        peer.first_window(gateway.id, operation.id, utc_interval(physical),
                          direct_only=direct_only or bool(row and row["phase"] not in ("live", "suspended")),
                          verified_read=True)
        allowed, confirmed = permitted_window(gateway, operation, physical)
        if not direct_only and allowed and confirmed and record_missed_deadlines(gateway.id, "ermac", clock(gateway)):
            commit_publication()
    return physical


def stop_closed_browser_request():
    """Decline an already-open screen's automatic request before auth can check out SQL.

    The signed session scope can only stop a read. Serving any operational
    content still requires the regular session, gateway and node authorization.
    """
    state = request.method == "GET" and request.endpoint in STATE_ENDPOINTS
    heartbeat = request.method == "POST" and request.endpoint == "neomotherbrain.execute_google_live_poll"
    renewal = (request.method == "GET" and request.endpoint == "auth.renew_csrf"
               and "snapshot_operation" in request.args)
    if not (state or heartbeat or renewal) or not coordinated():
        return None
    if heartbeat and "snapshot_operation" not in request.args:
        # Older Ermac tabs predate signed operation scopes. Other nodes still
        # use the existing importer. A referrer may only stop a request.
        try:
            screen_path = urlsplit(request.referrer or "").path
        except ValueError:
            screen_path = ""
        if screen_path not in SCREEN_PATHS:
            return None
    if "snapshot_operation" not in request.args and not current_app.config.get("NEOERMAC_COORDINATED_PILOT"):
        # Legacy unscoped calls are exercised by the isolated prototype only.
        return None
    operation = request.args.get("snapshot_operation", type=int)
    scope = browser_session.get("ermac_screen_scopes", {}).get(str(operation))
    def stop(reason):
        response = (_private(status=reason, continue_heartbeat=False) if heartbeat or renewal else
                    _private(ok=True, changed=False, refresh=refresh_for_lifecycle({}, reason)))
        response.headers["X-Neo-Ermac-Physical-End"] = "0"
        return response
    if not scope or scope[0] != browser_session.get("_user_id"):
        return stop("unknown_sort_scope")
    window, _ = local_window(scope[1], operation)
    if not window or not window[0] <= clock(None) < window[1]:
        return stop("outside_sort_window")
    @after_this_request
    def retain_cutoff(response):
        if response.status_code != 200 or not response.is_json:
            return response
        latest, _ = local_window(scope[1], operation)
        if not latest or not max(window[0], latest[0]) <= clock(None) < min(window[1], latest[1]):
            return stop("outside_sort_window")
        until = int(min(window[1], latest[1]).replace(tzinfo=timezone.utc).timestamp() * 1000)
        response.headers["X-Neo-Ermac-Physical-End"] = str(until)
        if state and (latest != window or pilot_store() is None):
            packet = response.get_json()
            if isinstance(packet, dict):
                status = packet.get("refresh") or (packet.get("state") or {}).get("refresh")
                if isinstance(status, dict):
                    status["physical_sort_end_ms"] = min(until, status.get("physical_sort_end_ms") or until)
                    response.set_data(current_app.json.dumps(packet))
        return response
    return None


def pilot_page_refresh(gateway, operation, refresh):
    if (pilot_store() is None and not coordinated()) or request.method != "GET":
        return refresh
    window = open_physical_window(gateway, operation)
    if coordinated() and window:
        try:
            window = manual_window(gateway, operation, direct_only=pilot_store() is None)
        except (OSError, RuntimeError, ValueError):
            window = None
    window, _ = permitted_window(gateway, operation, window)
    if not window:
        return refresh_for_lifecycle(refresh, "outside_sort_window")
    if coordinated():
        g.ermac_physical_scope = (operation.id, window[1])
        scopes = browser_session.get("ermac_screen_scopes", {})
        key, value = str(operation.id), [browser_session.get("_user_id"), gateway.id]
        if scopes.get(key) != value:
            scopes = dict(list(scopes.items())[-7:])
            scopes[key] = value
            browser_session["ermac_screen_scopes"] = scopes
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
    window, confirmed = permitted_window(gateway, operation, open_physical_window(gateway, operation))
    expected_operation = request.args.get("snapshot_operation", type=int)
    if not refresh.get("auto_refresh_enabled") or not window or expected_operation not in (None, operation.id):
        reason = "outside_sort_window" if refresh.get("auto_refresh_enabled") else "disabled"
        return _private(ok=True, changed=False, revision=prior, refresh=refresh_for_lifecycle(refresh, reason))
    # Direct-route fallthrough uses this same screen's status and interval.
    refresh.update(physical_sort_end_ms=window[1], snapshot_operation_id=operation.id)
    gateway_id, operation_id = gateway.id, operation.id

    def cutoff_response():
        # This check must also work after rollback expires all ORM objects.
        # Re-reading the database to decide whether it is closed would be too late.
        now = clock(None)
        start, end = utc_interval(window)
        if coordinated():
            permit, _ = local_window(gateway_id, operation_id)
            if permit:
                start, end = max(start, permit[0]), min(end, permit[1])
            else:
                end = start
        if not start <= now < end:
            return _private(ok=True, changed=False, revision=prior, refresh=refresh_for_lifecycle(refresh, "outside_sort_window"))
        return None

    if not confirmed:
        return cutoff_response()

    stamp = operation.ermac_publication_stamp
    if stamp is None:
        # An operation supplied by a caller outside the normal scoped lookup cannot authorize a cache hit.
        from app.services.neoermac_publication_fence import stamp_expression
        stamp = db.session.scalar(select(stamp_expression(gateway.id, operation.id)))
    if coordinated() and stamp.startswith("unbound:"):
        return cutoff_response()
    if "/direct:" in stamp:
        due = stamp.partition("/direct:")[2]
        if due and clock(gateway).replace(tzinfo=timezone.utc).timestamp() >= float(due):
            gate(gateway.id, "ermac")
            if permitted_window(gateway, operation, open_physical_window(gateway, operation))[1]:
                if record_missed_deadlines(gateway.id, "ermac", clock(gateway)):
                    commit_publication()
        return cutoff_response()

    class DirectRead(Exception):
        pass

    def publish(previous):
        from app.services.neoermac_final_capsule import load_screen
        from app.services.neoermac_transport import fingerprint

        # Reuse the authorization request's checked-out connection. Committed
        # application writers share the Gateway gate with durable capture.
        gateway_id, operation_id = gateway.id, operation.id
        row = reconcile(gateway, operation, window)
        if row["phase"] == "suspended":
            commit_publication()
            raise DirectRead
        if coordinated() and row["deadline"]:
            safe_due = local_peer().confirmed_deadline(gateway_id, operation_id, row["generation"], row["deadline"])
            if safe_due is None or row["deadline"] <= clock(gateway):
                # A viewer never substitutes for the owner of an unconfirmed or overdue deadline.
                raise DirectRead
        from app.services.neoermac_publication_fence import stamp_expression
        # Reconcile can itself advance the durable lifecycle. Read the committed-source
        # marker under the gate rather than publishing under a pre-lock generation.
        sealed_stamp = db.session.scalar(select(stamp_expression(gateway_id, operation_id)))
        status = public_lifecycle(row)
        if row["phase"] == "finalized" and not coordinated():
            content = load_screen(gateway.id, operation.id, row["final_generation"],
                                  STATE_ENDPOINTS[request.endpoint], cohort)
            source_key = "final:" + str(row["final_generation"])
        else:
            # A correction to a tail, flight number or ULD can leave R-LC
            # eligibility intact. Current screens use the current source
            # revision; the explicit historical viewer serves the sealed capsule.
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
    if coordinated():
        scope.append("coordinated-current-v2")
    if prepare:
        scope.append("compiled-delivery-v1")
    now = clock(gateway)

    def usable(entry):
        deadline = entry["lifecycle"]["deadline"]
        # A frozen or expiring packet can stop a browser. Reconcile a different committed
        # source generation immediately, even after an independent SQL writer exits.
        if (coordinated() or entry["lifecycle"]["state"] != "live") and entry.get("source_stamp") != stamp:
            return False
        if deadline and coordinated() and local_peer().confirmed_deadline(gateway_id, operation_id,
                entry["lifecycle"]["generation"], datetime.fromisoformat(deadline.rstrip("Z"))) is None:
            return False
        return deadline is None or datetime.fromisoformat(deadline.rstrip("Z")) > now

    try:
        min_interval = operation.ermac_minimum_rebuild_seconds
        if min_interval is None:
            min_interval = current_app.config.get("NEOERMAC_PILOT_REBUILD_INTERVAL", 0)
        max_age = MAX_UNCHANGED_PROJECTION_AGE_SECONDS if min_interval else MAX_AGE_SECONDS
        entry = store.deliver(scope, publish, max_age=max_age, usable=usable,
                              family=("ermac", gateway.id), min_interval=min_interval, source_stamp=stamp)
    except SnapshotPending:
        db.session.rollback()
        closed = cutoff_response()
        if closed is not None:
            return closed
        if coordinated():
            return None
        return _private(ok=True, changed=False, revision=prior, refresh=refresh, publication_pending=True)
    except (OSError, SnapshotUnavailable, DirectRead):
        db.session.rollback()
        if not coordinated():
            response = _private(ok=False, error="Operational snapshot temporarily unavailable.")
            response.status_code = 503
            return response
        return cutoff_response()

    closed = cutoff_response()
    if closed is not None:
        return closed
    if pilot_store() is None or (coordinated() and not local_window(gateway_id, operation_id)[1]):
        return None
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
