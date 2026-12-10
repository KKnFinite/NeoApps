"""Read-only current-sort data for NeoRain operational screens."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, literal, select, union_all
from sqlalchemy.orm import aliased, joinedload, selectinload

from app.extensions import db
from app.services.arrival_variance import arrival_planned_utc, arrival_sort_window, arrival_variance_minutes
from app.models import (
    MasterFlightSchedule,
    SortDateMission,
    SortDateParkingAssignment,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
    NeoRainFuelReviewAcknowledgement,
    NeoRainGoogleFuelValue,
    NeoRainOutboundServiceState,
    NeoScorpionFuelAssignment,
    NeoScorpionFuelingEvent,
    NeoScorpionFuelWorkState,
    NeoScorpionFuelTankState,
    MotherBrainGoogleIntegrationSetting,
)
from app.models import NeoRainOperationalSetting, NeoRainCrewAdminAssignment, NeoRainDelayInfo, NeoRainMissionNote
from app.services.neorain_delay_info import delay_entry_payload, mission_delay_entries
from app.services.neorain_ground_time_settings import neorain_ground_time_threshold_minutes
from app.services.neorain_outbound_service_fields import (
    outbound_service_states,
    serialize_outbound_service_state,
)
from app.services.neorain_fuel_authority import (
    RAIN_FUEL_SOURCE_NEO,
    completed_scorpion_fuel_by_mission,
    planner_fuel_states,
    google_rain_fuel_by_mission,
    rain_fuel_data_source,
    scorpion_board_fuel_by_mission,
)
from app.services.neorain_load_planner_contacts import (
    neorain_load_planner_contact_values,
    neorain_load_planner_contacts,
    effective_load_planner_assignment,
    planner_contacts_by_mission,
)
from app.services.live_screen_refresh import live_screen_refresh_value
from app.services.live_collaboration import entity_version
from app.services.memory_diagnostics import memory_diagnostics
from app.services.neostaffing import attendance_operation_department_counts
from app.services.gateway_matrix import (
    physical_poll_windows,
    current_gateway_local_datetime,
    gateway_timezone,
)
from app.services.neorain_performance import (
    completed_variance_minutes, eligible_for_performance, flight_lateness_comparison,
    late_average_display as _late_average_display, late_inclusion,
)
from app.services.operation_scope import current_operational_sort_operation
from app.services.sort_date_operations import mission_display_timing_data, normalize_wave
from app.services.time_display import format_local_hhmm
from app.services.departure_progress import (
    DEPARTURE_STATUS_RANK,
    recompute_departure_status_after_external_clear,
)
from app.services.google_motherbrain_live_missions import (
    _parse_optional_live_datetime,
)


NEORAIN_OUTBOUND_REFRESH_KEY = "neorain.outbound"
NEORAIN_INBOUND_REFRESH_KEY = "neorain.inbound"
_OPERATION_UNSET = object()
NEORAIN_MILESTONE_SOURCE = "neorain"
_UNOWNED_SOURCES = {"", "unknown"}
_RAIN_MILESTONES = {
    "ramp_load_complete": {
        "label": "Ramp Load Complete",
        "timestamp_attr": "ramp_load_completed_at_utc",
        "source_attr": "ramp_load_completed_source",
        "status": "ramp_load_complete",
    },
    "crew_load_complete": {
        "label": "Crew Load Complete",
        "timestamp_attr": "crew_load_completed_at_utc",
        "source_attr": "crew_load_completed_source",
        "status": "crew_load_complete",
    },
    "official_block_out": {
        "label": "Official Block-Out",
        "timestamp_attr": "actual_block_out_datetime_utc",
        "source_attr": "actual_block_out_source",
        "status": "blocked_out",
    },
}
NEORAIN_MUTABLE_MILESTONE_FIELDS = frozenset(
    (*_RAIN_MILESTONES, "no_return")
)
_LOAD_PLANNER_UNIT_PATH = ("night", "ramp", "load planning", "load planners")


class NeoRainMilestoneError(ValueError):
    """Safe validation/conflict error for a later NeoRain mutation route."""


class LoadPlannerAssignmentError(ValueError):
    """Safe validation error for canonical NeoRain Load Planner assignments."""

    def __init__(self, message, *, field=None):
        super().__init__(message)
        self.field = field


@memory_diagnostics("neorain_outbound_context")
def neorain_outbound_context(gateway, *, operation=_OPERATION_UNSET):
    """Build the current-sort Outbound board without mutating operational state."""
    if operation is _OPERATION_UNSET:
        operation = current_neorain_outbound_operation(gateway)
    refresh = neorain_outbound_refresh_status(gateway, operation=operation)
    missions = _outbound_departure_missions(operation)
    summary, flight_data = _flight_statistics(missions)
    return {
        "operation": operation,
        "rows": _outbound_rows(operation, missions=missions),
        "late_summary": summary,
        "flight_data": flight_data,
        "flight_data_by_direction": {
            "inbound": neorain_direction_flight_data(operation, "inbound"),
            "outbound": flight_data,
        },
        "staffing_summary": neorain_outbound_staffing_summary(operation),
        "refresh_status": refresh,
    }


def current_neorain_outbound_operation(gateway):
    """Return an existing lifecycle-current operation, never a historical fallback."""
    return current_operational_sort_operation(gateway)


@memory_diagnostics("neorain_inbound_context")
def neorain_inbound_context(gateway, *, operation=_OPERATION_UNSET):
    """Build the bounded current-sort arrival board."""
    if operation is _OPERATION_UNSET:
        operation = current_neorain_outbound_operation(gateway)
    arrivals = _inbound_arrival_missions(operation)
    departures = _performance_missions(operation, "departure")
    summary, flight_data = _flight_statistics(arrivals)
    parking_by_tail = {
        _tail_key(a.tail_number): _text(a.position_code)
        for a in (SortDateParkingAssignment.query.filter_by(sort_date_operation_id=operation.id).all() if operation else [])
        if _tail_key(a.tail_number)
    }
    departures_by_tail = _inbound_departures_by_tail(departures, operation)
    ground_time_threshold = neorain_ground_time_threshold_minutes(gateway)
    window = arrival_sort_window(gateway, operation) if arrivals else (None, None, None)
    rows = [
        _inbound_row(mission, parking_by_tail, departures_by_tail, ground_time_threshold, window)
        for mission in arrivals
    ]
    rows.sort(key=lambda row: (row["sort_time"] is None, row["sort_time"] or datetime.max, row["flight_number"], row["mission_id"]))
    return {
        "operation": operation,
        "rows": rows,
        "late_summary": summary,
        "flight_data": flight_data,
        "flight_data_by_direction": {
            "inbound": flight_data,
            "outbound": _completed_flight_data(departures),
        },
        "staffing_summary": neorain_outbound_staffing_summary(operation),
        "ground_time_threshold_minutes": ground_time_threshold,
    }


def neorain_inbound_revision(gateway, *, operation=_OPERATION_UNSET, arrival_window=None):
    if operation is _OPERATION_UNSET:
        operation = current_neorain_outbound_operation(gateway)
    operation_id = operation.id if operation else None
    criterion = (SortDateMission.sort_date_operation_id == operation_id if operation_id is not None else SortDateMission.sort_date_operation_id.is_(None))
    parking_criterion = (SortDateParkingAssignment.sort_date_operation_id == operation_id if operation_id is not None else SortDateParkingAssignment.sort_date_operation_id.is_(None))
    rows = sorted(db.session.execute(union_all(
        _revision_aggregate("arrivals", SortDateMission, SortDateMission.updated_at, criterion, SortDateMission.mission_type == "arrival"),
        _revision_aggregate("departures", SortDateMission, SortDateMission.updated_at, criterion, SortDateMission.mission_type == "departure"),
        _revision_aggregate("parking", SortDateParkingAssignment, SortDateParkingAssignment.updated_at, parking_criterion),
        _revision_aggregate("ground_time_setting", NeoRainOperationalSetting, NeoRainOperationalSetting.updated_at, NeoRainOperationalSetting.gateway_id == gateway.id),
        _revision_aggregate("crew_admin", NeoRainCrewAdminAssignment, NeoRainCrewAdminAssignment.updated_at, NeoRainCrewAdminAssignment.sort_date_operation_id == operation_id) if operation_id else _revision_aggregate("crew_admin", NeoRainCrewAdminAssignment, NeoRainCrewAdminAssignment.updated_at, NeoRainCrewAdminAssignment.id.is_(None)),
        _revision_aggregate("arrival_delay_info", NeoRainDelayInfo, NeoRainDelayInfo.updated_at, NeoRainDelayInfo.sort_date_mission_id.in_(select(SortDateMission.id).where(criterion, SortDateMission.mission_type == "arrival"))),
        _revision_aggregate("arrival_mission_notes", NeoRainMissionNote, NeoRainMissionNote.updated_at,
            NeoRainMissionNote.sort_date_mission_id.in_(select(SortDateMission.id).where(criterion, SortDateMission.mission_type == "arrival"))),
    )).all(), key=lambda row: row.source)
    window = arrival_window if arrival_window is not None else (arrival_sort_window(gateway, operation) if operation else ())
    payload = {"gateway_id": gateway.id, "operation_id": operation_id,
               "arrival_window": tuple(str(part) for part in window), "inputs": [{"source": r.source, "row_count": int(r.row_count or 0), "max_id": int(r.max_id or 0), "id_sum": int(r.id_sum or 0), "latest_updated_at": _revision_value(r.latest_updated_at)} for r in rows]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def mutate_neorain_departure_milestone(mission, operation, field, value):
    """Mutate one Rain-owned departure fact without committing the transaction.

    Timestamp inputs are validated local clock values; an empty string clears
    only a NeoRain-owned timestamp. No Return is a separate explicit boolean
    action so changing a factual timestamp never silently reverses departure.
    """
    _validate_departure_mission(mission, operation)
    normalized_field = str(field or "").strip().lower()
    if normalized_field == "no_return":
        return _mutate_no_return(mission, value)
    specification = _RAIN_MILESTONES.get(normalized_field)
    if specification is None:
        raise NeoRainMilestoneError("Choose a valid NeoRain milestone.")

    timestamp_utc = _parse_operational_hhmm(value, operation, specification["label"])
    timestamp_attr = specification["timestamp_attr"]
    source_attr = specification["source_attr"]
    current_timestamp = getattr(mission, timestamp_attr)
    current_source = _normalized_source(getattr(mission, source_attr))
    if not _neorain_may_mutate_timestamp(current_timestamp, current_source):
        raise NeoRainMilestoneError(
            f"{specification['label']} is owned by {current_source} and cannot be changed in NeoRain."
        )

    next_source = NEORAIN_MILESTONE_SOURCE if timestamp_utc else "unknown"
    changed = (
        current_timestamp != timestamp_utc or current_source != next_source
    )
    if changed:
        setattr(mission, timestamp_attr, timestamp_utc)
        setattr(mission, source_attr, next_source)

    status_changed = False
    if timestamp_utc is not None:
        status_changed = _advance_departure_status(
            mission,
            specification["status"],
        )
    elif current_timestamp is not None:
        status_changed = recompute_departure_status_after_external_clear(
            mission,
            specification["status"],
        )

    return _mutation_result(
        mission,
        normalized_field,
        changed=changed or status_changed,
        value=getattr(mission, timestamp_attr),
        source=getattr(mission, source_attr),
    )


def neorain_departure_milestone_value(mission, field):
    """Return the canonical value accepted by the focused Google writer."""
    normalized_field = str(field or "").strip().lower()
    if normalized_field == "no_return":
        return _normalized_status(mission.departure_status) == "departed"
    specification = _RAIN_MILESTONES.get(normalized_field)
    if specification is None:
        raise NeoRainMilestoneError("Choose a valid NeoRain milestone.")
    return getattr(mission, specification["timestamp_attr"])


def mutate_neorain_arrival_block_in(mission, operation, value):
    """Stage one NeoRain-owned Block-In correction without committing.

    The mobile board uses the same operational clock/date-resolution rule as the
    departure milestones. Existing non-Rain facts stay protected.
    """
    if mission is None or operation is None:
        raise NeoRainMilestoneError("A current arrival mission is required.")
    if mission.mission_type != "arrival":
        raise NeoRainMilestoneError("Block-In applies only to arrival missions.")
    if mission.sort_date_operation_id != operation.id:
        raise NeoRainMilestoneError("Arrival mission is outside the current sort.")

    timestamp_utc = _parse_operational_hhmm(value, operation, "Block-In")
    current_timestamp = mission.actual_block_in_datetime_utc
    current_source = _normalized_source(mission.actual_block_in_source)
    if not _neorain_may_mutate_timestamp(current_timestamp, current_source):
        raise NeoRainMilestoneError(
            f"Block-In is owned by {current_source} and cannot be changed in NeoRain."
        )
    next_source = NEORAIN_MILESTONE_SOURCE if timestamp_utc else "unknown"
    changed = (
        current_timestamp != timestamp_utc
        or current_source != next_source
    )
    if changed:
        mission.actual_block_in_datetime_utc = timestamp_utc
        mission.actual_block_in_source = next_source
    return {
        "changed": changed,
        "field": "block_in",
        "value": mission.actual_block_in_datetime_utc,
        "source": mission.actual_block_in_source,
    }


def neorain_late_metrics_inclusion(mission):
    return late_inclusion(mission)


def set_neorain_late_metrics_included(mission, included):
    """Persist an explicit Neo-only late-metrics inclusion override without commit."""
    if type(included) is not bool:
        raise ValueError("Late-metrics inclusion must be true or false.")
    changed = mission.late_metrics_included_override is not included
    if changed:
        mission.late_metrics_included_override = included
    inclusion = neorain_late_metrics_inclusion(mission)
    return {"changed": changed, **inclusion}


def _mutate_no_return(mission, value):
    desired = _parse_no_return(value)
    current_status = _normalized_status(mission.departure_status)
    current_source = _normalized_source(mission.departure_status_source)

    if desired:
        missing = _missing_no_return_prerequisites(mission)
        if missing:
            raise NeoRainMilestoneError(
                "No Return requires " + ", ".join(missing) + "."
            )
        if current_status == "departed":
            return _mutation_result(
                mission,
                "no_return",
                changed=False,
                value=True,
                source=mission.departure_status_source,
            )
        mission.departure_status = "departed"
        mission.departure_status_source = NEORAIN_MILESTONE_SOURCE
        return _mutation_result(
            mission,
            "no_return",
            changed=True,
            value=True,
            source=NEORAIN_MILESTONE_SOURCE,
        )

    if current_status != "departed":
        return _mutation_result(
            mission,
            "no_return",
            changed=False,
            value=False,
            source=mission.departure_status_source,
        )
    if current_source != NEORAIN_MILESTONE_SOURCE:
        raise NeoRainMilestoneError("No Return is not owned by NeoRain.")
    changed = recompute_departure_status_after_external_clear(mission, "departed")
    return _mutation_result(
        mission,
        "no_return",
        changed=changed,
        value=False,
        source=mission.departure_status_source,
    )


def _parse_operational_hhmm(value, operation, field_label):
    from app.services.clock_time import parse_clock_time

    try:
        clock = parse_clock_time(value)
    except ValueError as exc:
        raise NeoRainMilestoneError(f"{field_label} is not a valid time.") from exc
    if clock is None:
        return None
    _local_value, timestamp_utc = _parse_optional_live_datetime(
        clock,
        operation,
        field_label,
    )
    return timestamp_utc


def _parse_no_return(value):
    if value is True or str(value or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "set",
    }:
        return True
    if value is False or str(value or "").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
        "clear",
        "",
    }:
        return False
    raise NeoRainMilestoneError("No Return must be set or cleared.")


def _validate_departure_mission(mission, operation):
    if mission is None or operation is None:
        raise NeoRainMilestoneError("A current departure mission is required.")
    if mission.mission_type != "departure":
        raise NeoRainMilestoneError("NeoRain milestones apply only to departures.")
    if mission.sort_date_operation_id != operation.id:
        raise NeoRainMilestoneError("Departure mission is outside the current sort.")


def _neorain_may_mutate_timestamp(current_timestamp, current_source):
    return current_source == NEORAIN_MILESTONE_SOURCE or (
        current_timestamp is None and current_source in _UNOWNED_SOURCES
    )


def _advance_departure_status(mission, target_status):
    current_status = _normalized_status(mission.departure_status)
    if current_status == "cancelled":
        return False
    if DEPARTURE_STATUS_RANK.get(current_status, -1) >= DEPARTURE_STATUS_RANK[
        target_status
    ]:
        return False
    mission.departure_status = target_status
    mission.departure_status_source = NEORAIN_MILESTONE_SOURCE
    return True


def _missing_no_return_prerequisites(mission):
    required = (
        ("Ramp Load Complete", mission.ramp_load_completed_at_utc),
        ("Crew Load Complete", mission.crew_load_completed_at_utc),
        ("Official Block-Out", mission.actual_block_out_datetime_utc),
    )
    return tuple(label for label, value in required if value is None)


def _mutation_result(mission, field, *, changed, value, source):
    return {
        "changed": bool(changed),
        "field": field,
        "departure_status": _normalized_status(mission.departure_status),
        "value": value,
        "source": _normalized_source(source),
    }


def _normalized_status(value):
    return str(value or "").strip().lower()


def _normalized_source(value):
    return str(value or "").strip().lower()


def neorain_refresh_status(gateway, operation, *, is_current):
    """Authorize automatic requests only inside an explicitly configured Sort window."""
    status = {
        "auto_refresh_enabled": False,
        "sort_end_ms": None,
        "reason": "outside_sort_window",
        "message": "Live updates off - outside Sort window",
    }
    if operation is None or not is_current or operation.archived_at_utc is not None:
        return status
    try:
        zone = ZoneInfo(gateway_timezone(gateway))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return status
    windows = physical_poll_windows(gateway, operation.sort_date, operation.sort_name)
    if not windows:
        return status
    start_ms, end_ms = windows[0]
    now = current_gateway_local_datetime(gateway).replace(tzinfo=zone).timestamp() * 1000
    status.update(sort_start_ms=start_ms, sort_end_ms=end_ms)
    if start_ms <= now < end_ms:
        status.update(
            auto_refresh_enabled=True,
            reason="active",
            message="Live updates on",
        )
    return status


def _board_refresh_status(gateway, operation, key):
    status = neorain_refresh_status(gateway, operation, is_current=True)
    setting = live_screen_refresh_value(gateway, key)
    status["live_screen_refresh_interval_ms"] = setting.effective_interval_ms
    if not setting.enabled:
        status.update(auto_refresh_enabled=False, sort_end_ms=None, reason="disabled", message="Live updates off")
    return status


def neorain_outbound_refresh_status(gateway, *, operation=None):
    return _board_refresh_status(gateway, operation, NEORAIN_OUTBOUND_REFRESH_KEY)


def neorain_inbound_refresh_status(gateway, *, operation=None):
    return _board_refresh_status(gateway, operation, NEORAIN_INBOUND_REFRESH_KEY)


def _fuel_revision_inputs(gateway, operation, ids=None):
    operation_id = operation.id if operation else None
    assignment = NeoScorpionFuelAssignment
    work = NeoScorpionFuelWorkState
    def scope(model):
        criteria = [model.sort_date_operation_id == operation_id]
        if ids is not None:
            criteria.append(model.sort_date_mission_id.in_(ids))
        return criteria
    assignment_ids = select(assignment.id).where(*scope(assignment))
    work_ids = select(work.id).where(work.fuel_assignment_id.in_(assignment_ids))
    events = NeoScorpionFuelingEvent
    event_scope = events.sort_date_operation_id == operation_id if ids is None else events.fuel_assignment_id.in_(assignment_ids)
    return (
        _revision_aggregate("rain_fuel_source", MotherBrainGoogleIntegrationSetting, MotherBrainGoogleIntegrationSetting.updated_at,
            MotherBrainGoogleIntegrationSetting.gateway_id == gateway.id,
            MotherBrainGoogleIntegrationSetting.sort_name == (operation.sort_name if operation else "night")),
        _revision_aggregate("google_fuel", NeoRainGoogleFuelValue, NeoRainGoogleFuelValue.updated_at, *scope(NeoRainGoogleFuelValue)),
        _revision_aggregate("scorpion_assignments", assignment, assignment.updated_at, *scope(assignment)),
        _revision_aggregate("scorpion_events", events, events.updated_at, event_scope),
        _revision_aggregate("scorpion_work", work, work.updated_at, work.fuel_assignment_id.in_(assignment_ids)),
        _revision_aggregate("scorpion_tanks", NeoScorpionFuelTankState, NeoScorpionFuelTankState.updated_at,
            NeoScorpionFuelTankState.fuel_work_state_id.in_(work_ids)),
        _revision_aggregate("fuel_review", NeoRainFuelReviewAcknowledgement, NeoRainFuelReviewAcknowledgement.reviewed_at,
            *scope(NeoRainFuelReviewAcknowledgement)),
    )


def planner_revision(gateway, operation, person, can_ack):
    if operation is None:
        return ""
    if person is None:
        # A distinct revision clears any previously assigned rows after unlinking.
        return "unassigned"
    from app.models import NeoScorpionTailFuelState, SortDateTailState
    mission = SortDateMission
    scope = assigned_planner_missions(operation, person.id).with_entities(mission.id, mission.assigned_tail_number,
        mission.destination, mission.master_flight_schedule_id).cte("planner_departures")
    ids = select(scope.c.id)
    tails = select(scope.c.assigned_tail_number)
    inputs = [
        _revision_aggregate("missions", mission, mission.updated_at, mission.id.in_(ids)),
        _revision_aggregate("master", MasterFlightSchedule, MasterFlightSchedule.updated_at,
            MasterFlightSchedule.id.in_(select(scope.c.master_flight_schedule_id))),
        _revision_aggregate("connections", mission, mission.updated_at, mission.sort_date_operation_id == operation.id,
            db.or_(db.and_(mission.mission_type == "arrival", mission.assigned_tail_number.in_(tails)),
                   db.and_(mission.mission_type == "departure", mission.destination.in_(select(scope.c.destination))))),
        *_fuel_revision_inputs(gateway, operation, ids),
    ]
    inputs.append(_revision_aggregate("tail_state", SortDateTailState, SortDateTailState.updated_at,
        SortDateTailState.gateway_code == gateway.code, SortDateTailState.sort_date == operation.sort_date,
        SortDateTailState.sort_name == operation.sort_name, SortDateTailState.tail_number.in_(tails)))
    for model in (SortDateParkingAssignment, NeoScorpionTailFuelState):
        inputs.append(_revision_aggregate(model.__tablename__, model, model.updated_at,
            model.sort_date_operation_id == operation.id, model.tail_number.in_(tails)))
    rows = sorted(tuple(row) for row in db.session.execute(union_all(*inputs)))
    return hashlib.sha256(repr((operation.id, operation.updated_at, person.id, can_ack, rows)).encode()).hexdigest()


def neorain_outbound_revision(gateway, *, operation=_OPERATION_UNSET):
    """Compact revision for the persisted inputs rendered on the Outbound board."""
    if operation is _OPERATION_UNSET:
        operation = current_neorain_outbound_operation(gateway)
    operation_id = operation.id if operation else None
    criterion = (
        SortDateMission.sort_date_operation_id == operation_id
        if operation_id is not None
        else SortDateMission.sort_date_operation_id.is_(None)
    )
    parking_criterion = (
        SortDateParkingAssignment.sort_date_operation_id == operation_id
        if operation_id is not None
        else SortDateParkingAssignment.sort_date_operation_id.is_(None)
    )
    from app.models.staffing_account_identity import StaffingAccountIdentity as Identity
    ack = NeoRainFuelReviewAcknowledgement
    authorized_receipts = _revision_aggregate("linked_receipts", ack, ack.reviewed_at,
        ack.sort_date_operation_id == operation_id, Identity.state == "linked", StaffingPerson.active.is_(True),
        StaffingWorkAssignment.active.is_(True), StaffingWorkAssignment.work_area_unit_id.in_(_load_planner_work_area_ids()),
        Identity.person_id == ack.evidence["fuel"]["planner"].as_integer()
    ).select_from(ack).join(Identity, Identity.user_id == ack.reviewed_by_user_id).join(
        StaffingPerson, StaffingPerson.id == Identity.person_id).join(StaffingWorkAssignment)
    aggregates = (
        authorized_receipts,
        _revision_aggregate(
            "missions",
            SortDateMission,
            SortDateMission.updated_at,
            criterion,
            SortDateMission.mission_type == "departure",
        ),
        _revision_aggregate("arrival_flight_data", SortDateMission, SortDateMission.updated_at,
            criterion, SortDateMission.mission_type == "arrival", SortDateMission.master_retirement.is_(None)),
        _revision_aggregate("departure_delay_info", NeoRainDelayInfo, NeoRainDelayInfo.updated_at, NeoRainDelayInfo.sort_date_mission_id.in_(select(SortDateMission.id).where(criterion, SortDateMission.mission_type == "departure"))),
        _revision_aggregate("departure_mission_notes", NeoRainMissionNote, NeoRainMissionNote.updated_at,
            NeoRainMissionNote.sort_date_mission_id.in_(select(SortDateMission.id).where(criterion, SortDateMission.mission_type == "departure"))),
        _revision_aggregate(
            "parking",
            SortDateParkingAssignment,
            SortDateParkingAssignment.updated_at,
            parking_criterion,
        ),
        _revision_aggregate(
            "master_planners",
            MasterFlightSchedule,
            MasterFlightSchedule.updated_at,
            MasterFlightSchedule.gateway_code == gateway.code,
            MasterFlightSchedule.sort_name == (operation.sort_name if operation else "night"),
            MasterFlightSchedule.mission_type == "departure",
            MasterFlightSchedule.active.is_(True),
        ),
        *_fuel_revision_inputs(gateway, operation),
        _revision_aggregate("outbound_service", NeoRainOutboundServiceState, NeoRainOutboundServiceState.updated_at, NeoRainOutboundServiceState.sort_date_operation_id == operation_id) if operation_id else _revision_aggregate("outbound_service", NeoRainOutboundServiceState, NeoRainOutboundServiceState.updated_at, NeoRainOutboundServiceState.id.is_(None)),
    )
    rows = sorted(
        db.session.execute(union_all(*aggregates)).all(),
        key=lambda row: row.source,
    )
    payload = {
        "gateway_id": gateway.id,
        "operation_id": operation_id,
        "operation_updated_at": _revision_value(getattr(operation, "updated_at", None)),
        "inputs": [
            {
                "source": row.source,
                "row_count": int(row.row_count or 0),
                "max_id": int(row.max_id or 0),
                "id_sum": int(row.id_sum or 0),
                "latest_updated_at": _revision_value(row.latest_updated_at),
            }
            for row in rows
        ],
        # Keep the live-board revision tied to exactly the canonical staffing
        # totals displayed by Rain. The helper is bounded to this operation and
        # does not create or persist any staffing state.
        "staffing_summary": neorain_outbound_staffing_summary(operation),
        "departure_status_presentation": 3,
    }
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def board_fuel_states(operation, missions, eligible_ids):
    source = rain_fuel_data_source(operation.gateway, operation.sort_name)
    ids = [mission.id for mission in missions]
    finals = completed_scorpion_fuel_by_mission(operation, include_identity=True, mission_ids=ids)
    center = finals if source == RAIN_FUEL_SOURCE_NEO else google_rain_fuel_by_mission(operation, mission_ids=ids, include_version=True)
    projection = scorpion_board_fuel_by_mission(operation, missions, finals=finals, include_evidence=True)
    states = planner_fuel_states(operation, missions, projection, center, source, eligible_ids)
    return source, center, states


def _outbound_rows(operation, *, missions):
    if operation is None:
        return []
    parking_by_tail = {
        _tail_key(assignment.tail_number): _text(assignment.position_code)
        for assignment in SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=operation.id,
        ).all()
        if _tail_key(assignment.tail_number)
    }
    eligible_planners = eligible_neorain_load_planners()
    eligible_person_ids = {planner.id for planner in eligible_planners}
    planner_contacts = planner_contacts_by_mission(
        operation.gateway, operation, missions, eligible_planners=eligible_planners,
    )
    fuel_source, fuel_by_mission, states = board_fuel_states(operation, missions, eligible_person_ids)
    from app.services.departure_labels import departure_occurrences, destination_label
    ranks = departure_occurrences(missions, operation)
    service_by_mission = outbound_service_states(operation)
    rows = [
        _outbound_row(
            mission,
            operation,
            parking_by_tail,
            planner_contact=planner_contacts.get(mission.id),
            fuel_source=fuel_source,
            fuel_value=fuel_by_mission.get(mission.id, {}),
            service_state=service_by_mission.get(mission.id),
            display_destination=destination_label(mission.destination, ranks.get(mission.id)),
        )
        for mission in missions
    ]
    for row in rows:
        row.update(states[row['mission_id']][0])
    return sorted(rows, key=_row_sort_key)


def neorain_outbound_late_summary(operation):
    """Return derived late metrics for current-sort departure missions only."""
    return _outbound_late_summary(_outbound_departure_missions(operation))


def _active_load_planner_people():
    return StaffingPerson.query.join(StaffingWorkAssignment).filter(
        StaffingPerson.active.is_(True),
        StaffingWorkAssignment.active.is_(True),
        StaffingWorkAssignment.work_area_unit_id.in_(_load_planner_work_area_ids()),
    )


def eligible_neorain_load_planners():
    """Return active people assigned to the canonical Load Planners Work Area."""
    return (
        _active_load_planner_people()
        .order_by(
            StaffingPerson.last_name,
            StaffingPerson.first_name,
            StaffingPerson.id,
        )
        .all()
    )


def _linked_load_planner_people():
    from app.models.staffing_account_identity import StaffingAccountIdentity as Identity

    return _active_load_planner_people().join(Identity, Identity.person_id == StaffingPerson.id).filter(
        Identity.state == 'linked',
    )


def linked_load_planner_account_ids():
    """Narrow subject pickers to the same linked staffing eligibility as the workspace."""
    from app.models.staffing_account_identity import StaffingAccountIdentity as Identity

    return _linked_load_planner_people().with_entities(Identity.user_id).statement


def linked_load_planner(user, *, lock=False):
    """Use only reconciled identity and active membership in the lineup's work area."""
    from app.models.staffing_account_identity import StaffingAccountIdentity as Identity
    from app.services.staffing_identity import ID
    if not user.is_active or not ID.fullmatch((user.employee_id or "").strip()):
        return None
    query = _linked_load_planner_people().filter(Identity.user_id == user.id)
    if lock:
        return query.with_for_update(read=True).first()
    from app.services.request_cache import request_cached
    return request_cached("rain.linked_planner", user.id, query.first)


def assigned_planner_missions(operation, person_id):
    master = MasterFlightSchedule
    mission = SortDateMission
    return mission.query.outerjoin(master, master.id == mission.master_flight_schedule_id).filter(
        mission.sort_date_operation_id == operation.id, mission.gateway_code == operation.gateway_code,
        mission.sort_name == operation.sort_name, mission.mission_type == 'departure', mission.master_retirement.is_(None),
        db.or_(db.and_(mission.master_flight_schedule_id.is_(None), mission.load_planner_person_id == person_id),
               db.and_(master.gateway_code == operation.gateway_code, master.sort_name == operation.sort_name,
                       master.mission_type == 'departure', master.active.is_(True), master.load_planner_person_id == person_id,
                       db.or_(master.gateway_id.is_(None), master.gateway_id == operation.gateway_id))))


def effective_neorain_load_planner(mission, *, eligible_person_ids=None):
    """Resolve a departure's valid master or current-sort-only planner."""
    master = mission.master_flight_schedule if mission and mission.master_flight_schedule_id else None
    source = effective_load_planner_assignment(mission, master)
    planner = source.load_planner_person if source is not None else None
    if planner is None:
        return None
    if eligible_person_ids is None:
        eligible_person_ids = _eligible_load_planner_person_ids()
    return planner if planner.id in eligible_person_ids else None


def assign_master_departure_load_planner(master_departure, planner=None):
    """Stage the long-term planner assignment for one Master departure."""
    if master_departure is None or master_departure.mission_type != "departure":
        raise LoadPlannerAssignmentError(
            "Load Planner assignments apply only to departure Master Schedule rows."
        )
    master_departure.load_planner_person_id = _validated_load_planner_id(planner)
    return master_departure


def assign_current_sort_only_departure_load_planner(mission, planner=None):
    """Stage a temporary planner assignment for one unlinked departure mission."""
    if mission is None or mission.mission_type != "departure":
        raise LoadPlannerAssignmentError(
            "Load Planner assignments apply only to departure missions."
        )
    if mission.master_flight_schedule_id:
        raise LoadPlannerAssignmentError(
            "Master-linked departures use their Master Schedule Load Planner."
        )
    mission.load_planner_person_id = _validated_load_planner_id(planner)
    return mission


def neorain_load_planner_lineup(gateway, operation=None, *, eligible_planners=None, planner_contacts=None):
    """Build bounded persistent and current-sort-only Load Planner sections."""
    if eligible_planners is None:
        eligible_planners = eligible_neorain_load_planners()
    eligible_person_ids = {planner.id for planner in eligible_planners}
    if planner_contacts is None:
        planner_contacts = neorain_load_planner_contacts(gateway, eligible_planners)
    sort_name = operation.sort_name if operation is not None else "night"
    master_departures = (
        MasterFlightSchedule.query.options(
            joinedload(MasterFlightSchedule.load_planner_person)
        )
        .filter_by(
            gateway_code=gateway.code,
            sort_name=sort_name,
            mission_type="departure",
            active=True,
        )
        .order_by(
            MasterFlightSchedule.planned_time_local,
            MasterFlightSchedule.flight_number,
            MasterFlightSchedule.id,
        )
        .all()
    )
    current_sort_only = []
    if operation is not None:
        current_sort_only = (
            SortDateMission.query.options(joinedload(SortDateMission.load_planner_person))
            .filter_by(
                sort_date_operation_id=operation.id,
                mission_type="departure",
                master_flight_schedule_id=None,
            )
            .order_by(
                SortDateMission.planned_datetime_utc,
                SortDateMission.flight_number,
                SortDateMission.id,
            )
            .all()
        )
    return {
        "master_departures": tuple(
            {
                "departure": departure,
                "planner": (
                    departure.load_planner_person
                    if departure.load_planner_person_id in eligible_person_ids
                    else None
                ),
                "planner_contact": neorain_load_planner_contact_values(
                    planner_contacts.get(departure.load_planner_person_id)
                ),
                "planned_time": _time_value(departure.planned_time_local),
                "version": entity_version(departure),
            }
            for departure in master_departures
        ),
        "current_sort_only_departures": tuple(
            {
                "departure": mission,
                "planner": effective_neorain_load_planner(
                    mission,
                    eligible_person_ids=eligible_person_ids,
                ),
                "planner_contact": neorain_load_planner_contact_values(
                    planner_contacts.get(mission.load_planner_person_id)
                ),
                "planned_time": _time_value(
                    mission_display_timing_data(mission, operation).get(
                        "adjusted_planned_departure_time"
                    )
                    or mission.planned_datetime_local
                ),
                "etd": format_local_hhmm(mission.eta_datetime_utc, mission.timezone or None),
                "version": entity_version(mission),
            }
            for mission in current_sort_only
        ),
    }


def _validated_load_planner_id(planner):
    if planner is None:
        return None
    if not isinstance(planner, StaffingPerson) or planner.id is None:
        raise LoadPlannerAssignmentError("Choose an eligible Load Planner.", field="planner_person_id")
    if planner.id not in _eligible_load_planner_person_ids():
        raise LoadPlannerAssignmentError("Choose an active eligible Load Planner.", field="planner_person_id")
    return planner.id


def _eligible_load_planner_person_ids():
    return {person.id for person in eligible_neorain_load_planners()}


def _load_planner_work_area_ids():
    work_area = aliased(StaffingUnit)
    department = aliased(StaffingUnit)
    operation = aliased(StaffingUnit)
    staffing_sort = aliased(StaffingUnit)
    return (
        select(work_area.id)
        .join(department, work_area.parent_id == department.id)
        .join(operation, department.parent_id == operation.id)
        .join(staffing_sort, operation.parent_id == staffing_sort.id)
        .where(
            work_area.active.is_(True),
            department.active.is_(True),
            operation.active.is_(True),
            staffing_sort.active.is_(True),
            work_area.unit_type == "work_area",
            department.unit_type == "department",
            operation.unit_type == "operation",
            staffing_sort.unit_type == "sort",
            func.lower(work_area.name) == _LOAD_PLANNER_UNIT_PATH[3],
            func.lower(department.name) == _LOAD_PLANNER_UNIT_PATH[2],
            func.lower(operation.name) == _LOAD_PLANNER_UNIT_PATH[1],
            func.lower(staffing_sort.name) == _LOAD_PLANNER_UNIT_PATH[0],
        )
    )


def neorain_outbound_staffing_summary(operation):
    """Project canonical current-sort Hub/Ramp attendance totals for Rain."""
    summary = {
        "hub": {"on_payroll": 0, "worked": 0},
        "ramp": {"on_payroll": 0, "worked": 0},
    }
    if operation is None:
        return summary

    try:
        counts = attendance_operation_department_counts(operation)
    except ValueError:
        # A gateway without a matching NeoStaffing hierarchy has no applicable
        # staffing totals; preserve the read-only board with neutral values.
        return summary

    for scope_count in counts["scopes"]:
        scope = scope_count["scope"]
        if scope.unit_type != "operation":
            continue
        key = str(scope.name or "").strip().casefold()
        if key not in summary:
            continue
        summary[key] = {
            "on_payroll": int(scope_count["on_payroll"] or 0),
            "worked": int(scope_count["working"] or 0),
        }
    return summary


def _outbound_departure_missions(operation):
    if operation is None:
        return []
    return (
        SortDateMission.query.options(
            joinedload(SortDateMission.delay_info_rows),
            selectinload(SortDateMission.neorain_mission_notes),
            joinedload(SortDateMission.load_planner_person),
            joinedload(SortDateMission.master_flight_schedule).joinedload(
                MasterFlightSchedule.load_planner_person
            ),
        )
        .filter_by(sort_date_operation_id=operation.id, mission_type="departure", master_retirement=None)
        .all()
    )


def _inbound_arrival_missions(operation):
    if operation is None:
        return []
    return SortDateMission.query.options(joinedload(SortDateMission.delay_info_rows),
        selectinload(SortDateMission.neorain_mission_notes)).filter_by(
        sort_date_operation_id=operation.id,
        mission_type="arrival", master_retirement=None,
    ).all()


def _performance_missions(operation, mission_type):
    """Retrieve the existing performance inputs without rows, notes or fuel joins."""
    if operation is None:
        return []
    mission = SortDateMission
    columns = [mission.mission_type, mission.wave, mission.planned_datetime_utc, mission.late_metrics_included_override]
    if mission_type == "departure":
        columns.extend((mission.departure_status, mission.actual_block_out_datetime_utc,
                        mission.id, mission.flight_number, mission.assigned_tail_number, mission.destination))
    else:
        columns.extend((mission.arrival_status, mission.actual_block_in_datetime_utc))
    return db.session.execute(select(*columns).where(
        mission.sort_date_operation_id == operation.id, mission.gateway_code == operation.gateway_code,
        mission.sort_name == operation.sort_name, mission.mission_type == mission_type,
        mission.master_retirement.is_(None),
    )).all()


def neorain_direction_flight_data(operation, direction):
    mission_type = {"inbound": "arrival", "outbound": "departure"}[direction]
    return _completed_flight_data(_performance_missions(operation, mission_type))


def _mobile_flight_status(status):
    return {
        "load_complete": "Load Complete",
        "ramp_load_complete": "Ramp LC",
        "crew_load_complete": "Crew LC",
        "last_uld_enroute": "ULD moving",
        "blocked_out": "Block-Out",
        "gate_return": "Returned",
    }.get(status, status.replace("_", " ").capitalize())


def _inbound_row(mission, parking_by_tail, departures_by_tail, ground_time_threshold_minutes, window):
    effective = mission.eta_datetime_utc or mission.planned_datetime_utc
    arrival_anchor = mission.actual_block_in_datetime_utc or effective
    late_metrics = neorain_late_metrics_inclusion(mission)
    connection = _inbound_connection(mission, arrival_anchor, departures_by_tail or {})
    status = _normalized_status(mission.arrival_status or "scheduled")
    planned = arrival_planned_utc(mission)
    return {
        "wave": normalize_wave(mission.wave) or "-",
        "flight_number": _text(mission.flight_number),
        "tail": _text(mission.assigned_tail_number),
        "origin": _text(mission.origin),
        "parking": parking_by_tail.get(_tail_key(mission.assigned_tail_number), ""),
        "eta_sta": format_local_hhmm(effective, mission.timezone or None),
        "sta": format_local_hhmm(planned, mission.timezone or None),
        "eta": format_local_hhmm(mission.eta_datetime_utc, mission.timezone or None),
        "status": status.replace("_", " ").upper(),
        "mobile_status": _mobile_flight_status(status),
        "block_in": format_local_hhmm(mission.actual_block_in_datetime_utc, mission.timezone or None),
        "arrival_status_color": status if status in {"arrived", "unloaded", "en_route", "on_ground", "cancelled"} else "",
        **_variance_display(arrival_variance_minutes(mission, planned, window), "arrival"),
        "late_metrics_included": late_metrics["included"],
        "late_metrics_inclusion_source": late_metrics["source"],
        "connecting_outbound": connection["display"],
        "connecting_flight": connection["flight_number"],
        "ground_time": connection["ground_time"],
        "ground_time_warning": bool(
            connection.get("ground_time_minutes") is not None
            and ground_time_threshold_minutes is not None
            and connection["ground_time_minutes"] < ground_time_threshold_minutes
        ),
        "sort_time": effective,
        "mission_id": mission.id,
        "version": entity_version(mission),
        "delay_info": tuple(delay_entry_payload(entry) for entry in mission_delay_entries(mission)),
    }


def neorain_inbound_row(mission, operation, *, arrival_window=None):
    """Format one arrival for the in-place late-inclusion response."""
    parking_by_tail = {
        _tail_key(assignment.tail_number): _text(assignment.position_code)
        for assignment in SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=operation.id,
        ).all()
        if _tail_key(assignment.tail_number)
    }
    row = _inbound_row(
        mission,
        parking_by_tail,
        _inbound_departures_by_tail(_performance_missions(operation, "departure"), operation),
        neorain_ground_time_threshold_minutes(operation.gateway),
        arrival_window if arrival_window is not None else arrival_sort_window(operation.gateway, operation),
    )
    row.pop("sort_time", None)
    return row


def _inbound_departures_by_tail(departures, operation):
    values = {}
    for departure in departures:
        tail = _tail_key(departure.assigned_tail_number)
        if not tail:
            continue
        effective = departure.actual_block_out_datetime_utc or departure.planned_datetime_utc
        if effective is not None:
            values.setdefault(tail, []).append((effective, departure))
    for candidates in values.values():
        candidates.sort(key=lambda item: (item[0], item[1].flight_number, item[1].id))
    return values


def _inbound_connection(mission, arrival_anchor, departures_by_tail):
    if arrival_anchor is None:
        return {"flight_number": "", "display": "", "ground_time": "", "ground_time_minutes": None}
    for departure_time, departure in departures_by_tail.get(_tail_key(mission.assigned_tail_number), ()):
        if departure_time < arrival_anchor:
            continue
        minutes = int((departure_time - arrival_anchor).total_seconds() / 60)
        return {
            "flight_number": _text(departure.flight_number),
            "display": " · ".join((
                _text(departure.flight_number) or "-",
                _text(departure.assigned_tail_number) or "-",
                _text(departure.destination) or "-",
            )),
            "ground_time": _duration_hhmm(minutes),
            "ground_time_minutes": minutes,
        }
    return {"flight_number": "", "display": "", "ground_time": "", "ground_time_minutes": None}


def _duration_hhmm(minutes):
    hours, remainder = divmod(max(0, int(minutes)), 60)
    return f"{hours}:{remainder:02d}"


def _outbound_late_summary(missions):
    return _late_summary(missions)


def neorain_inbound_late_summary(operation):
    """Return derived Block-In-versus-STA metrics for current-sort arrivals."""
    return _late_summary(_inbound_arrival_missions(operation))


def neorain_inbound_flight_statistics(operation):
    return _flight_statistics(_performance_missions(operation, "arrival"))


def _flight_statistics(missions):
    evidence = [(mission, completed_variance_minutes(mission)) for mission in missions]
    return _late_summary_from_evidence(evidence), flight_lateness_comparison(evidence)[1]


def _completed_flight_data(missions):
    _, waves = flight_lateness_comparison(
        (mission, completed_variance_minutes(mission)) for mission in missions
    )
    return waves


def _inbound_late_summary(missions):
    return _late_summary(missions)


def _late_summary(missions):
    return _late_summary_from_evidence(
        (mission, completed_variance_minutes(mission)) for mission in missions
    )


def _late_summary_from_evidence(evidence):
    summary = {key: {"aircraft_late": 0, "late_minutes": 0}
               for key in ("first_wave", "second_wave", "total")}
    for mission, minutes in evidence:
        if not eligible_for_performance(mission) or minutes is None or minutes <= 0:
            continue
        wave_bucket = {"1": "first_wave", "2": "second_wave"}.get(normalize_wave(mission.wave))
        for key in ("total", wave_bucket) if wave_bucket else ("total",):
            summary[key]["aircraft_late"] += 1
            summary[key]["late_minutes"] += minutes
    for bucket in summary.values():
        bucket["average"] = _late_average_display(bucket["late_minutes"], bucket["aircraft_late"])
    return summary


def neorain_outbound_row(mission, operation):
    """Format one updated mission with the same canonical Outbound presentation."""
    parking_by_tail = {
        _tail_key(assignment.tail_number): _text(assignment.position_code)
        for assignment in SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=operation.id,
        ).all()
        if _tail_key(assignment.tail_number)
    }
    eligible_planners = eligible_neorain_load_planners()
    eligible_ids = {planner.id for planner in eligible_planners}
    fuel_source, fuel_by_mission, states = board_fuel_states(operation, [mission], eligible_ids)
    row = _outbound_row(
        mission,
        operation,
        parking_by_tail,
        planner_contact=planner_contacts_by_mission(
            operation.gateway, operation, (mission,), eligible_planners=eligible_planners,
        ).get(mission.id),
        fuel_source=fuel_source,
        fuel_value=fuel_by_mission.get(mission.id, {}),
        service_state=NeoRainOutboundServiceState.query.filter_by(
            sort_date_operation_id=operation.id, sort_date_mission_id=mission.id,
        ).first(),
    )
    row.update(states[mission.id][0])
    row.pop("sort_time", None)
    row["departure_status"] = _normalized_status(mission.departure_status)
    return row


def departure_display(mission, operation, parking_by_tail, display_destination):
    timing = mission_display_timing_data(mission, operation)
    planned = timing.get("adjusted_planned_departure_time") or mission.planned_datetime_local
    timezone_name = mission.timezone or None
    status = mission.display_departure_status or "scheduled"
    mobile_status = _mobile_flight_status(status)
    return {
        "wave": timing.get("wave") or "-",
        "flight_number": _text(mission.flight_number),
        "tail": _text(mission.assigned_tail_number),
        "destination": _text(mission.destination),
        "destination_label": display_destination or mission.display_destination,
        "parking": parking_by_tail.get(_tail_key(mission.assigned_tail_number), ""),
        "planned_time": _time_value(planned),
        "etd": format_local_hhmm(mission.eta_datetime_utc, timezone_name) or _time_value(planned),
        "status": mobile_status if status == "load_complete" else status.replace("_", " ").upper(),
        "mobile_status": mobile_status,
        "ramp_load_complete": format_local_hhmm(
            mission.ramp_load_completed_at_utc, timezone_name
        ),
        "crew_load_complete": format_local_hhmm(
            mission.crew_load_completed_at_utc, timezone_name
        ),
        "official_block_out": format_local_hhmm(
            mission.actual_block_out_datetime_utc, timezone_name
        ),
        **_variance_display(completed_variance_minutes(mission), "departure"),
        "sort_time": planned,
        "mission_id": mission.id,
    }


def planner_rows(operation, person):
    if operation is None or person is None:
        return []
    missions = assigned_planner_missions(operation, person.id).options(
        joinedload(SortDateMission.master_flight_schedule).joinedload(MasterFlightSchedule.load_planner_person),
        joinedload(SortDateMission.load_planner_person)).all()
    if not missions:
        return []
    from app.services.departure_labels import destination_label, operation_departure_occurrences
    ranks = operation_departure_occurrences(operation)
    tails = {_tail_key(m.assigned_tail_number) for m in missions} - {''}
    parking = dict(db.session.query(SortDateParkingAssignment.tail_number, SortDateParkingAssignment.position_code)
        .filter(SortDateParkingAssignment.sort_date_operation_id == operation.id,
                SortDateParkingAssignment.tail_number.in_(tails)).all())
    _, center, states = board_fuel_states(operation, missions, {person.id})
    rows = []
    for mission in missions:
        row = departure_display(mission, operation, parking, destination_label(mission.destination, ranks.get(mission.id)))
        row.update(states[mission.id][0])
        row['center_fuel_display'] = _fuel_display_value(center.get(mission.id, {}).get('center_fuel', ''))
        rows.append(row)
    return sorted(rows, key=_row_sort_key)


def _outbound_row(
    mission,
    operation,
    parking_by_tail,
    *,
    planner_contact=None,
    fuel_source=None,
    fuel_value=None,
    service_state=None,
    display_destination=None,
):
    late_metrics = neorain_late_metrics_inclusion(mission)
    planner_contact = planner_contact or {}
    fuel_value = fuel_value or {}
    return {
        **departure_display(mission, operation, parking_by_tail, display_destination),
        "load_planner": planner_contact.get("planner_name", "UNASSIGNED"),
        "load_planner_contact": {
            "extension": planner_contact.get("extension", ""),
            "radio_channel": planner_contact.get("radio_channel", ""),
        },
        "elmac": format_local_hhmm(mission.elmac_completed_at_utc, mission.timezone),
        **serialize_outbound_service_state(service_state),
        "fuel_source": fuel_source or rain_fuel_data_source(operation.gateway, operation.sort_name),
        "neo_fuel": fuel_value.get("neo_fuel", ""),
        "center_fuel": fuel_value.get("center_fuel", ""),
        "neo_fuel_display": _fuel_display_value(fuel_value.get("neo_fuel", "")),
        "center_fuel_display": _fuel_display_value(fuel_value.get("center_fuel", "")),
        "fuel_revision": fuel_value.get("revision", ""),
        "late_metrics_included": late_metrics["included"],
        "late_metrics_inclusion_source": late_metrics["source"],
        "no_return": "NO RETURN" if mission.departure_status == "departed" else "",
        "version": entity_version(mission),
        "delay_info": tuple(delay_entry_payload(entry) for entry in mission_delay_entries(mission)),
    }


def _variance_display(minutes, direction):
    if minutes is None:
        return {f"{direction}_variance": "-", "variance_color": ""}
    return {
        f"{direction}_variance": f"+{minutes}" if minutes > 0 else str(minutes),
        "variance_color": "late" if minutes > 0 else "on_time",
    }


def _departure_variance_minutes(mission):
    return completed_variance_minutes(mission)


def _revision_aggregate(source, model, timestamp_column, *criteria):
    return select(
        literal(source).label("source"),
        func.count(model.id).label("row_count"),
        func.max(model.id).label("max_id"),
        func.coalesce(func.sum(model.id), 0).label("id_sum"),
        func.max(timestamp_column).label("latest_updated_at"),
    ).where(*criteria)


def _row_sort_key(row):
    return (
        row["sort_time"] is None,
        row["sort_time"] or datetime.max,
        row["flight_number"],
        row["mission_id"],
    )


def _tail_key(value):
    return _text(value)


def _text(value):
    return str(value or "").strip().upper()


def _time_value(value):
    return value.strftime("%H:%M") if value else ""


def _fuel_display_value(value):
    """Render canonical full-unit fuel as one-decimal thousands for Rain only."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        amount = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return text
    return f"{amount / Decimal('1000'):.1f}"


def _revision_value(value):
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds")
    return str(value or "")
