import hashlib
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, select, union_all

from app.extensions import db
from app.models import (
    NeoSubZeroPretreatState, SortDateMission, SortDateParkingAssignment,
    SortDateTailState,
)
from app.services.live_collaboration import entity_version
from app.services.live_screen_refresh import live_screen_refresh_value
from app.services.night_sorting import sort_datetime_for_local_time
from app.services.node_refresh import node_auto_refresh_status
from app.services.operation_scope import current_operational_sort_operation
from app.services.parking_plan import tail_operational_status, tail_operational_status_label
from app.services.time_display import format_local_hhmm

PRETREAT_REFRESH_KEY = "neosubzero.pretreat"
DEFAULT_PRETREAT_REASON = "Pretreat"
SURFACE_LABELS = {"wings_only": "Wings Only", "wings_tail": "Wings + Tail", "entire_aircraft": "Entire Aircraft"}
PRETREAT_SURFACE = "wings_tail"
PRETREAT_PLANS = ("type_i", "type_iv")
PRETREAT_MILESTONES = tuple(
    (f"pass{number}_{milestone}", f"pass{number}_{attribute}_at_utc")
    for number in (1, 2)
    for milestone, attribute in (("start", "started"), ("end", "ended"))
)
_OPERATION_UNSET = object()


class NeoSubZeroPretreatError(ValueError):
    def __init__(self, message, *, field=None):
        super().__init__(message)
        self.field = field


def current_neosubzero_operation(gateway):
    return current_operational_sort_operation(gateway)


def pretreat_context(gateway, operation=_OPERATION_UNSET):
    if operation is _OPERATION_UNSET:
        operation = current_neosubzero_operation(gateway)
    if operation is None:
        return {"operation": None, "rows": []}
    missions = SortDateMission.query.filter_by(sort_date_operation_id=operation.id).all()
    states = {_tail(row.tail_number): row for row in NeoSubZeroPretreatState.query.filter_by(sort_date_operation_id=operation.id).all()}
    arrivals_by_tail = {}
    last_arrival = {}
    last_exit = {}
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    for mission in missions:
        tail = _tail(mission.assigned_tail_number)
        if not tail:
            continue
        if mission.mission_type == "departure":
            # Cancelling or retiring the schedule cannot undo a physical exit.
            exit_at = mission.actual_block_out_datetime_utc
            if exit_at is None and mission.departure_status != "cancelled" and _past_departure(mission):
                exit_at = mission.planned_datetime_utc or now_utc
            if exit_at is not None:
                last_exit[tail] = max(last_exit.get(tail, datetime.min), exit_at)
            continue
        block_in = mission.actual_block_in_datetime_utc
        if block_in is not None and block_in <= now_utc:
            # Actual presence survives cancellation of the old timetable row.
            last_arrival[tail] = max(last_arrival.get(tail, datetime.min), block_in)
        if mission.arrival_status == "cancelled":
            continue
        # Keep the existing earliest ETA for display, Ground Time and ordering.
        # Prefer confirmed evidence only when the ETA is otherwise identical.
        confirmed = mission.arrival_status in {"arrived", "unloaded"} or (
            block_in is not None and block_in <= now_utc
        )
        assumed_at = mission.api_assumed_arrived_time_utc
        if block_in is None or block_in > now_utc:
            presence_at = None
            if assumed_at is not None and assumed_at <= now_utc:
                presence_at = assumed_at
            elif confirmed:
                presence_at = mission.planned_datetime_utc or datetime.min
            if presence_at is not None:
                last_arrival[tail] = max(last_arrival.get(tail, datetime.min), presence_at)
        previous = arrivals_by_tail.get(tail)
        if previous is None or (mission.eta_datetime_utc or datetime.max, not confirmed) < (
            previous[0] or datetime.max, not previous[1]
        ):
            arrivals_by_tail[tail] = (mission.eta_datetime_utc, confirmed)
    departures = [m for m in missions if m.mission_type == 'departure']
    tail_keys = {_tail(m.assigned_tail_number) for m in departures if _tail(m.assigned_tail_number)}
    tail_states = {_tail(row.tail_number): row for row in SortDateTailState.query.filter_by(sort_date=operation.sort_date, gateway_code=operation.gateway_code, sort_name=operation.sort_name).all() if _tail(row.tail_number) in tail_keys}
    parking = {_tail(row.tail_number): row for row in SortDateParkingAssignment.query.filter_by(sort_date_operation_id=operation.id).all()}
    rows = []
    for mission in departures:
        tail = _tail(mission.assigned_tail_number)
        state = states.get(tail)
        status = str(mission.departure_status or '').strip().lower()
        if status == 'cancelled' or (status == 'departed' and not has_departed_pretreat(mission, state)):
            continue
        inbound_eta, inbound_arrived = arrivals_by_tail.get(tail, (None, False))
        outbound_std = mission.planned_datetime_utc
        tail_state = tail_states.get(tail)
        assignment = parking.get(tail)
        completed = pretreat_complete(state)
        # A reserved stand alone cannot establish that an expected inbound has arrived.
        parked = bool(assignment and assignment.position_code and tail not in arrivals_by_tail and tail not in last_exit)
        present = tail in last_arrival and (tail not in last_exit or last_arrival[tail] > last_exit[tail])
        rows.append({
            "mission_id": mission.id, "tail": tail or "-", "inbound_eta": format_local_hhmm(inbound_eta, mission.timezone or None),
            "inbound_arrived": inbound_arrived,
            "tail_status": tail_operational_status_label(tail_operational_status(tail_state, assignment=assignment)) or "NORMAL",
            "outbound_std": format_local_hhmm(outbound_std, mission.timezone or None), "parking": assignment.position_code if assignment else "TBD",
            "ground_time": _ground_time(inbound_eta, outbound_std), "state": state, "planned": bool(state and state.pretreat_planned),
            "reason_for_application": DEFAULT_PRETREAT_REASON,
            "deice_status": str(getattr(tail_state, "deice_status", "unknown") or "unknown").replace("_", " ").upper(),
            "configured": format_local_hhmm(state.configured_at_utc, mission.timezone or None) if state else "", "completed": completed,
            "departed": status == 'departed',
            "pretreat_priority": bool(not mission.master_retirement and not _past_departure(mission) and (present or parked)),
            "recorded_passes": _nonstandard_passes(state),
            "pass1_start": _display(state, "pass1_started_at_utc", mission), "pass1_end": _display(state, "pass1_ended_at_utc", mission),
            "pass2_start": _display(state, "pass2_started_at_utc", mission), "pass2_end": _display(state, "pass2_ended_at_utc", mission),
            "version": entity_version(state), "sort_eta": inbound_eta or datetime.max,
        })
    rows.sort(key=lambda row: (not row["pretreat_priority"], row["sort_eta"], row["tail"], row["mission_id"]))
    return {"operation": operation, "rows": rows}


def _past_departure(mission):
    return (mission.departure_status in {"blocked_out", "departed"}
            or mission.actual_block_out_datetime_utc is not None or mission.api_status == "In Air")


def has_departed_pretreat(mission, state):
    return bool(state and state.pass1_started_at_utc and state.original_mission_id in (None, mission.id))


def mutate_pretreat(operation, mission, action, values, state=None, *, actor_id=None):
    from app.services.neosubzero_evidence import evidence_values,audit_change
    before=evidence_values(state)
    tail = _tail(getattr(mission, "assigned_tail_number", None))
    if mission is None or mission.mission_type != "departure" or mission.sort_date_operation_id != operation.id or not tail:
        raise NeoSubZeroPretreatError("Choose a current departure with an assigned tail.")
    if state is None:
        state = NeoSubZeroPretreatState(sort_date_operation_id=operation.id, tail_number=tail)
        db.session.add(state)
    elif state.tail_number != tail or state.sort_date_operation_id != operation.id:
        raise NeoSubZeroPretreatError('Pretreat evidence belongs to another physical tail.')
    if action == "toggle_planned":
        requested = values.get("planned")
        if requested not in (None, "0", "1"):
            raise NeoSubZeroPretreatError("Choose a valid Pretreat planning state.")
        state.pretreat_planned = not state.pretreat_planned if requested is None else requested == "1"
    elif action == "toggle_configured":
        state.configured_at_utc = None if state.configured_at_utc else datetime.utcnow().replace(second=0, microsecond=0)
    elif action == "save_notes":
        notes = str(values.get("notes") or "").strip()
        if len(notes) > 2000:
            raise NeoSubZeroPretreatError("Notes must be 2,000 characters or fewer.", field="notes")
        state.notes = notes or None
    elif action == "save_treatment":
        correcting = pretreat_complete(state)
        if operation.locked_at_utc or operation.archived_at_utc:
            raise NeoSubZeroPretreatError("This Sort is locked or archived.")
        if not correcting and (not (before or {}).get('pass1_started_at_utc') or not state.reason_for_application):
            state.reason_for_application = DEFAULT_PRETREAT_REASON
        for number, plan in enumerate(PRETREAT_PLANS, 1):
            if (values.get(f"pass{number}_plan", plan) != plan or
                    values.get(f"pass{number}_surface_area", PRETREAT_SURFACE) != PRETREAT_SURFACE):
                raise NeoSubZeroPretreatError("Pretreat uses Type I on Pass 1 and Type IV on Pass 2, both on Wings + Tail.")
        existing_evidence = state.pass_evidence or {}
        for number in (1, 2):
            has_recorded_pass = (getattr(state, f"pass{number}_started_at_utc") or
                                 getattr(state, f"pass{number}_ended_at_utc") or existing_evidence.get(str(number)))
            if not has_recorded_pass:
                setattr(state, f"pass{number}_surface_area", PRETREAT_SURFACE)
                if number == 2:
                    state.pass2_plan = PRETREAT_PLANS[1]
        for field, attribute in PRETREAT_MILESTONES:
            original = getattr(state, attribute)
            try:
                entered = _parse_hhmm(values.get(field), operation, mission)
            except NeoSubZeroPretreatError as error:
                raise NeoSubZeroPretreatError(str(error), field=field) from error
            if original and entered is None:
                raise NeoSubZeroPretreatError("Recorded physical treatment cannot be erased.", field=field)
            if original and entered == original.replace(second=0, microsecond=0):
                entered = original
            setattr(state, attribute, entered)
        if not correcting and "notes" in values:
            state.notes = str(values.get("notes") or "").strip() or None
        _validate_sequence(state)
        if state.pass1_started_at_utc and not (before or {}).get("pass1_started_at_utc") and not state.configured_at_utc:
            state.configured_at_utc = state.pass1_started_at_utc
    elif action == 'save_participant':
        from app.models import Gateway
        from app.services.neosubzero_departure_deice import neosubzero_fluid_settings
        from app.services.neosubzero_participation import save_pretreat_participant

        gateway = db.session.get(Gateway, operation.gateway_id) if operation.gateway_id else Gateway.query.filter_by(code=operation.gateway_code).one()
        db.session.flush()
        return state, save_pretreat_participant(operation, mission, state, values,
                                               neosubzero_fluid_settings(gateway), actor_id=actor_id)
    else:
        raise NeoSubZeroPretreatError("Choose a valid Pretreat action.")
    if before is not None and before == evidence_values(state):
        return state
    if action == "save_treatment":
        _sync_completion(operation, tail, state)
        from app.models import Gateway
        from app.services.neosubzero_departure_deice import neosubzero_fluid_settings
        from app.services.neosubzero_participation import snapshot_treatment_passes
        if not state.original_mission_id and not (before or {}).get('pass1_ended_at_utc'):
            state.original_mission_id=mission.id;state.flight_number_snapshot=mission.flight_number
        gateway=db.session.get(Gateway,operation.gateway_id) if operation.gateway_id else Gateway.query.filter_by(code=operation.gateway_code).one()
        snapshot_treatment_passes(operation,mission,state,neosubzero_fluid_settings(gateway),kind='pretreat',actor_id=actor_id,previous=before,correction_reason=values.get('correction_reason'))
    audit_change(operation,'pretreat_'+action,actor_id=actor_id,mission=mission,tail=tail,
        reason=values.get('correction_reason'),before=before,after=evidence_values(state))
    return state


def pretreat_revision(gateway, operation=_OPERATION_UNSET):
    if operation is _OPERATION_UNSET:
        operation = current_neosubzero_operation(gateway)
    operation_id = operation.id if operation else None
    mission_ids = select(SortDateMission.id).where(SortDateMission.sort_date_operation_id == operation_id) if operation_id else select(SortDateMission.id).where(SortDateMission.id.is_(None))
    aggregates = (
        _aggregate("missions", SortDateMission, SortDateMission.updated_at, SortDateMission.id.in_(mission_ids)),
        _aggregate("parking", SortDateParkingAssignment, SortDateParkingAssignment.updated_at, SortDateParkingAssignment.sort_date_operation_id == operation_id),
        _aggregate("pretreat", NeoSubZeroPretreatState, NeoSubZeroPretreatState.updated_at, NeoSubZeroPretreatState.sort_date_operation_id == operation_id),
        _aggregate("tails", SortDateTailState, SortDateTailState.updated_at, SortDateTailState.sort_date == (operation.sort_date if operation else None), SortDateTailState.gateway_code == gateway.code, SortDateTailState.sort_name == (operation.sort_name if operation else "night")),
    )
    values = db.session.execute(union_all(*aggregates)).all()
    payload = [(r.source, int(r.row_count or 0), int(r.max_id or 0), str(r.latest or "")) for r in values]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def pretreat_refresh_status(gateway, operation=None):
    return subzero_refresh_status(gateway, operation, PRETREAT_REFRESH_KEY)


def subzero_refresh_status(gateway, operation, screen_key):
    status = node_auto_refresh_status(gateway, operation=operation)
    setting = live_screen_refresh_value(gateway, screen_key)
    status["live_screen_refresh_interval_ms"] = setting.effective_interval_ms
    if not setting.enabled: status.update({"auto_refresh_enabled": False, "reason": "disabled", "message": "Live updates off", "live_status_label": "Live updates off"})
    return status


def _parse_hhmm(value, operation, mission):
    from app.services.clock_time import parse_clock_time

    try:
        clock = parse_clock_time(value)
    except ValueError as exc:
        raise NeoSubZeroPretreatError("Times must use valid HH:MM values.") from exc
    if clock is None: return None
    local = sort_datetime_for_local_time(operation.sort_date, operation.sort_name, clock)
    timezone = ZoneInfo(mission.timezone or "America/Chicago")
    return local.replace(tzinfo=timezone).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _validate_sequence(state):
    values = [getattr(state, attribute) for _, attribute in PRETREAT_MILESTONES]
    for previous, current in zip(values, values[1:]):
        if current is None:
            continue
        if previous is None:
            raise NeoSubZeroPretreatError("Complete Pretreat milestones in pass order.")
        if current < previous:
            raise NeoSubZeroPretreatError("Pretreat times must remain chronological.")


def pretreat_complete(state):
    if state is None or not all(getattr(state, attribute) for _, attribute in PRETREAT_MILESTONES):
        return False
    try:
        _validate_sequence(state)
    except NeoSubZeroPretreatError:
        return False
    return True


def _nonstandard_passes(state):
    if state is None:
        return {}
    review = {}
    for number, plan in enumerate(PRETREAT_PLANS, 1):
        evidence = (state.pass_evidence or {}).get(str(number)) or {}
        surface = getattr(state, f"pass{number}_surface_area")
        recorded_surface = evidence.get("surface", surface)
        recorded_plan = evidence.get("pass_type") or (state.pass2_plan if number == 2 else None)
        if (recorded_plan not in (None, plan) or
                (number == 2 and state.pass2_plan not in (None, plan)) or
                recorded_surface not in (None, PRETREAT_SURFACE) or
                (getattr(state, f"pass{number}_started_at_utc") and not recorded_surface) or
                (evidence and surface != recorded_surface)):
            review[number] = {
                "plan": {"type_i": "Type I", "type_iv": "Type IV", "unused": "Unused"}.get(recorded_plan, recorded_plan),
                "surface": SURFACE_LABELS.get(recorded_surface, recorded_surface),
                "stored_surface": SURFACE_LABELS.get(surface, surface) if surface != recorded_surface else None,
                "stored_plan_conflict": number == 2 and bool(state.pass2_plan and state.pass2_plan != recorded_plan),
            }
    return review


def _sync_completion(operation, tail, state):
    row = SortDateTailState.query.filter_by(sort_date=operation.sort_date, gateway_code=operation.gateway_code, sort_name=operation.sort_name, tail_number=tail).one_or_none()
    completed = pretreat_complete(state)
    if row is None and completed:
        from app.services.sort_date_operations import new_sort_tail_state
        row = new_sort_tail_state(operation, tail)
    if row is not None:
        row.pretreat_status = completed


def _display(state, attribute, mission):
    return format_local_hhmm(getattr(state, attribute, None), mission.timezone or None) if state else ""

def _tail(value): return str(value or "").strip().upper()

def _ground_time(start, end):
    if not start or not end or end < start: return "-"
    minutes = int((end - start).total_seconds() // 60); return f"{minutes // 60}:{minutes % 60:02d}"

def _aggregate(source, model, timestamp, *criteria):
    return select(literal(source).label("source"), func.count(model.id).label("row_count"), func.max(model.id).label("max_id"), func.max(timestamp).label("latest")).where(*criteria)
