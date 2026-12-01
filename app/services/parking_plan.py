from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func

from app.extensions import db
from app.models import (
    SortDateMission,
    SortDateOperation,
    SortDateParkingAssignment,
    SortDateTailState,
    SortTimelineSettings,
)
from app.services.flight_rules import derive_aircraft_type_from_tail_number
from app.services.gateway_matrix import (
    current_gateway_local_datetime,
    current_operations_for_gateway,
    gateway_timezone,
    operation_is_active_at,
)
from app.services.parking_physical_validator import (
    parking_physical_validation_context,
    sync_parking_physical_alerts,
    validate_configurable_parking_placement,
)


PARKING_RAMP_GROUPS = (
    ("Alpha", "A", tuple(f"A{number:02d}" for number in range(1, 11))),
    ("Bravo", "B", tuple(f"B{number:02d}" for number in range(1, 11))),
    ("Charlie", "C", tuple(f"C{number:02d}" for number in range(1, 11))),
    ("Delta", "D", tuple(f"D{number:02d}" for number in range(1, 11))),
    ("Echo", "E", tuple(f"E{number:02d}" for number in range(1, 11))),
    ("Remote", "R", ("R04", "R03", "R02", "R01")),
)

PARKING_LANES = (1, 2)
QUICK_TURN_THRESHOLDS = {
    "757": 45,
    "A300": 75,
    "767": 75,
}
TAIL_STATUS_NORMAL = "normal"
TAIL_STATUS_HOT = "hot"
TAIL_STATUS_SPARE = "spare"
TAIL_STATUS_QT = "qt"
TAIL_STATUS_OOS = "oos"
TAIL_OPERATIONAL_STATUSES = {
    TAIL_STATUS_NORMAL,
    TAIL_STATUS_HOT,
    TAIL_STATUS_SPARE,
    TAIL_STATUS_QT,
    TAIL_STATUS_OOS,
}
STANDALONE_SPARE_AIRCRAFT_TYPE_OPTIONS = ("757", "767", "A300", "Other")
TAIL_STATUS_LABELS = {
    TAIL_STATUS_HOT: "HOT",
    TAIL_STATUS_SPARE: "SPARE",
    TAIL_STATUS_QT: "QT",
    TAIL_STATUS_OOS: "OOS",
}
_TIMELINE_SETTINGS_UNSET = object()


class ParkingPlanError(ValueError):
    pass


class ParkingLaneOccupied(ParkingPlanError):
    def __init__(self, occupied_tail):
        self.occupied_tail = occupied_tail
        super().__init__(f"{occupied_tail} is already assigned to that slot.")


class ParkingRuleConflict(ParkingPlanError):
    pass


@dataclass
class ParkingPlanOperationalStateBundle:
    """Request-local Parking Plan collections and their stable indexes."""

    gateway: object
    operation: SortDateOperation
    assignments: list = field(default_factory=list)
    tail_states: list = field(default_factory=list)
    missions: list = field(default_factory=list)
    timeline_settings: object = None
    assignments_by_tail: dict = field(init=False, default_factory=dict)
    assignments_by_slot: dict = field(init=False, default_factory=dict)
    tail_states_by_tail: dict = field(init=False, default_factory=dict)
    missions_by_tail: dict = field(init=False, default_factory=dict)
    _tail_rows: object = field(init=False, default=None)

    def __post_init__(self):
        self.reindex()

    @classmethod
    def load(
        cls,
        gateway,
        operation,
        *,
        include_assignments=True,
        include_tail_states=True,
        include_missions=True,
        include_timeline=True,
    ):
        assignments = []
        if include_assignments:
            assignments = (
                SortDateParkingAssignment.query.filter_by(
                    sort_date_operation_id=operation.id,
                )
                .order_by(SortDateParkingAssignment.id.asc())
                .all()
            )
        tail_states = []
        if include_tail_states:
            tail_states = (
                SortDateTailState.query.filter_by(
                    sort_date=operation.sort_date,
                    gateway_code=operation.gateway_code,
                    sort_name=operation.sort_name,
                )
                .order_by(SortDateTailState.id.asc())
                .all()
            )
        missions = []
        if include_missions:
            missions = (
                SortDateMission.query.filter_by(sort_date_operation_id=operation.id)
                .filter(SortDateMission.assigned_tail_number.isnot(None))
                .order_by(
                    SortDateMission.planned_datetime_utc.asc(),
                    SortDateMission.id.asc(),
                )
                .all()
            )
        timeline_settings = None
        if include_timeline:
            timeline_settings = SortTimelineSettings.query.filter_by(
                gateway_id=gateway.id,
            ).first()
        return cls(
            gateway=gateway,
            operation=operation,
            assignments=assignments,
            tail_states=tail_states,
            missions=missions,
            timeline_settings=timeline_settings,
        )

    def reindex(self):
        self.assignments_by_tail = {}
        self.assignments_by_slot = {}
        for assignment in self.assignments:
            tail = _normalize_tail(getattr(assignment, "tail_number", ""))
            if tail:
                self.assignments_by_tail[tail] = assignment
            slot = self._slot_key(assignment)
            if slot:
                self.assignments_by_slot[slot] = assignment

        self.tail_states_by_tail = {
            tail: state
            for state in self.tail_states
            if (tail := _normalize_tail(getattr(state, "tail_number", "")))
        }
        self.missions_by_tail = {}
        for mission in self.missions:
            tail = _normalize_tail(getattr(mission, "assigned_tail_number", ""))
            if tail:
                self.missions_by_tail.setdefault(tail, []).append(mission)
        self._tail_rows = None

    def seed_assignment(self, assignment):
        if assignment is None:
            return None
        if assignment not in self.assignments:
            self.assignments.append(assignment)
            self.reindex()
        return assignment

    def assignment_for_tail(self, tail_number, *, create=False):
        tail = _normalize_tail(tail_number)
        assignment = self.assignments_by_tail.get(tail)
        if assignment is None and create:
            assignment = SortDateParkingAssignment(
                sort_date_operation_id=self.operation.id,
                tail_number=tail,
            )
            db.session.add(assignment)
            self.assignments.append(assignment)
            self.assignments_by_tail[tail] = assignment
            self._tail_rows = None
        return assignment

    def assignment_for_slot(self, ramp_code, position_code, lane_number):
        return self.assignments_by_slot.get(
            (
                _normalize_ramp_code(ramp_code),
                _normalize_position_code(position_code),
                _normalize_lane(lane_number),
            )
        )

    def tail_state_for_tail(self, tail_number, *, create=False):
        tail = _normalize_tail(tail_number)
        tail_state = self.tail_states_by_tail.get(tail)
        if tail_state is None and create:
            tail_state = SortDateTailState(
                sort_date=self.operation.sort_date,
                gateway_code=self.operation.gateway_code,
                sort_name=self.operation.sort_name,
                tail_number=tail,
                aircraft_type_source="unknown",
                operational_status=TAIL_STATUS_NORMAL,
                is_out_of_service=False,
            )
            db.session.add(tail_state)
            self.tail_states.append(tail_state)
            self.tail_states_by_tail[tail] = tail_state
            self._tail_rows = None
        return tail_state

    def current_tail_assets(self):
        mission_tails = set(self.missions_by_tail)
        parked_tails = {
            tail
            for tail, assignment in self.assignments_by_tail.items()
            if getattr(assignment, "position_code", None)
        }
        spare_tails = {
            tail
            for tail, state in self.tail_states_by_tail.items()
            if normalize_tail_operational_status(
                getattr(state, "operational_status", None)
            )
            == TAIL_STATUS_SPARE
        }
        return mission_tails | parked_tails | spare_tails

    def active_mission_for_tail(self, tail_number, mission_type):
        return next(
            (
                mission
                for mission in self.missions_by_tail.get(
                    _normalize_tail(tail_number), ()
                )
                if mission.mission_type == mission_type
                and not _mission_is_cancelled(mission)
            ),
            None,
        )

    def tail_rows(self):
        if self._tail_rows is None:
            self._tail_rows = _tail_rows_from_bundle(self)
        return self._tail_rows

    def invalidate_derived(self):
        self.reindex()

    @staticmethod
    def _slot_key(assignment):
        ramp = _normalize_ramp_code(getattr(assignment, "ramp_code", ""))
        position = _normalize_position_code(
            getattr(assignment, "position_code", "")
        )
        try:
            lane = int(getattr(assignment, "lane_number", None))
        except (TypeError, ValueError):
            return None
        if not ramp or not position or lane not in PARKING_LANES:
            return None
        return ramp, position, lane


def parking_plan_landing_context(gateway):
    local_now = current_gateway_local_datetime(gateway)
    operations = current_operations_for_gateway(gateway, now=local_now)
    options = []
    for operation in operations:
        tail_rows = tail_rows_for_operation(gateway, operation)
        summary = _summary_for_rows(tail_rows)
        options.append(
            {
                "operation": operation,
                "is_active": operation_is_active_at(operation, local_now, gateway),
                "mission_count": len(operation.missions),
                "assigned_count": summary["assigned_tails"],
                "unassigned_tail_count": summary["unassigned_tails"],
                "total_tails": summary["total_tails"],
            }
        )

    return {
        "operation_options": options,
        "local_date": local_now.date(),
    }


def parking_plan_context(
    gateway,
    operation=None,
    *,
    sync_physical_alerts=True,
    bundle=None,
):
    operation = operation or current_active_sort_operation(gateway)
    if not operation:
        return {
            "operation": None,
            "summary": _empty_summary(),
            "tail_rows": [],
            "unassigned_tail_rows": [],
            "ramp_groups": _empty_ramp_groups(),
            "positions": PARKING_RAMP_GROUPS,
        }

    bundle = bundle or ParkingPlanOperationalStateBundle.load(gateway, operation)
    tail_rows = tail_rows_for_operation(gateway, operation, bundle=bundle)
    assignments = bundle.assignments
    assignment_by_tail = {row["tail"]: row["assignment"] for row in tail_rows}
    _apply_departure_order(tail_rows)
    ramp_groups = _ramp_groups_for_rows(tail_rows, assignment_by_tail)
    unassigned = [
        row
        for row in tail_rows
        if not row["assigned_position"]
    ]
    parking_status = parking_status_for_rows(tail_rows, assignments)
    physical_validation = parking_physical_validation_context(
        operation,
        tail_rows=tail_rows,
        assignments=assignments,
    )
    parking_status["physical_conflicts"] = physical_validation["conflicts"]
    parking_status["physical_conflict_count"] = physical_validation["conflict_count"]
    parking_status["conflict_count"] += physical_validation["conflict_count"]
    parking_status["has_conflicts"] = parking_status["has_conflicts"] or physical_validation[
        "has_conflicts"
    ]
    parking_status["has_warnings"] = parking_status["has_warnings"] or physical_validation[
        "has_conflicts"
    ]
    parking_status["is_clean"] = not parking_status["has_warnings"]
    alert_sync = (
        sync_parking_physical_alerts(gateway, operation, physical_validation)
        if sync_physical_alerts
        else {"changed": False, "active_keys": [], "skipped": True}
    )
    summary = _summary_for_rows(tail_rows)
    summary["conflict_count"] = parking_status["conflict_count"]

    return {
        "operation": operation,
        "summary": summary,
        "parking_status": parking_status,
        "parking_physical_validation": physical_validation,
        "parking_physical_alert_sync": alert_sync,
        "tail_rows": tail_rows,
        "unassigned_tail_rows": unassigned,
        "ramp_groups": ramp_groups,
        "positions": PARKING_RAMP_GROUPS,
    }


def parking_status_for_rows(tail_rows, assignments=None):
    assignments = [
        assignment
        for assignment in (assignments or [])
        if assignment is not None
    ]
    unassigned_rows = [
        row
        for row in tail_rows
        if not row.get("assigned_position")
    ]
    duplicate_tail_conflicts = _duplicate_tail_conflicts(assignments)
    duplicate_slot_conflicts = _duplicate_slot_conflicts(assignments)
    parked_unlinked_tails = _parked_unlinked_tail_warnings(tail_rows)
    not_parked_missions = _not_parked_mission_warnings(tail_rows)
    oos_active_missions = _oos_active_mission_warnings(tail_rows)
    has_warnings = bool(
        unassigned_rows
        or duplicate_tail_conflicts
        or duplicate_slot_conflicts
        or parked_unlinked_tails
        or not_parked_missions
        or oos_active_missions
    )

    return {
        "summary": {
            "total_tails_needing_parking": len(tail_rows),
            "assigned_tails": len(tail_rows) - len(unassigned_rows),
            "unassigned_tails": len(unassigned_rows),
        },
        "unassigned_tails": [row["tail"] for row in unassigned_rows],
        "duplicate_tail_conflicts": duplicate_tail_conflicts,
        "duplicate_slot_conflicts": duplicate_slot_conflicts,
        "parked_unlinked_tails": parked_unlinked_tails,
        "not_parked_missions": not_parked_missions,
        "oos_active_missions": oos_active_missions,
        "conflict_count": len(duplicate_tail_conflicts) + len(duplicate_slot_conflicts),
        "has_conflicts": bool(duplicate_tail_conflicts or duplicate_slot_conflicts),
        "has_warnings": has_warnings,
        "is_clean": not has_warnings,
    }


def current_active_sort_operation(gateway):
    local_now = current_gateway_local_datetime(gateway)
    for operation in current_operations_for_gateway(gateway, now=local_now):
        if operation_is_active_at(operation, local_now, gateway):
            return operation
    return None


def tail_rows_for_operation(gateway, operation, *, bundle=None):
    bundle = bundle or ParkingPlanOperationalStateBundle.load(gateway, operation)
    return bundle.tail_rows()


def _tail_rows_from_bundle(bundle):
    gateway = bundle.gateway
    assignment_rows = bundle.assignments
    assignments = bundle.assignments_by_tail
    tail_states = bundle.tail_states_by_tail
    grouped = {}
    missions = bundle.missions

    for mission in missions:
        tail = _normalize_tail(mission.assigned_tail_number)
        if not tail:
            continue
        grouped.setdefault(tail, {"arrivals": [], "departures": []})
        if mission.mission_type == "arrival":
            grouped[tail]["arrivals"].append(mission)
        elif mission.mission_type == "departure":
            grouped[tail]["departures"].append(mission)

    for assignment in assignment_rows:
        tail = _normalize_tail(assignment.tail_number)
        if tail and assignment.position_code:
            grouped.setdefault(tail, {"arrivals": [], "departures": []})

    for tail, tail_state in tail_states.items():
        if (
            tail
            and normalize_tail_operational_status(
                getattr(tail_state, "operational_status", None)
            )
            == TAIL_STATUS_SPARE
        ):
            grouped.setdefault(tail, {"arrivals": [], "departures": []})

    rows = []
    taxi_minutes = _taxi_to_ramp_minutes(
        gateway,
        settings=bundle.timeline_settings,
    )
    timezone_name = gateway_timezone(gateway)
    for tail, mission_group in sorted(grouped.items()):
        arrival = _first_mission(mission_group["arrivals"])
        tail_missions = mission_group["arrivals"] + mission_group["departures"]
        departure = _normal_departure_mission(mission_group["departures"])
        has_9xxx_positioning = _has_9xxx_mission(tail_missions)
        active_missions = _active_missions_for_tail(
            mission_group["arrivals"],
            mission_group["departures"],
        )
        tail_state = tail_states.get(tail)
        assignment = assignments.get(tail)
        block_in_local, arrival_source = _operational_block_in_local(
            arrival,
            timezone_name,
            taxi_minutes,
        )
        departure_local = _departure_local(departure)
        ground_minutes = _ground_minutes(block_in_local, departure_local)
        aircraft_type = _aircraft_type_for_tail(tail, arrival, departure, tail_state)
        quick_turn = _is_quick_turn(aircraft_type, ground_minutes)
        operational_status = tail_operational_status(
            tail_state,
            assignment=assignment,
            quick_turn=quick_turn,
        )
        if operational_status == TAIL_STATUS_SPARE and departure is not None:
            operational_status = TAIL_STATUS_NORMAL
        hot_origin_rfd = _hot_status_has_rfd_origin(
            operational_status,
            arrival,
            departure,
        )
        hot_positioning_with_normal_outbound = (
            operational_status == TAIL_STATUS_HOT
            and has_9xxx_positioning
            and departure is not None
            and not _mission_is_9xxx(departure)
        )
        suppress_arrival_movement = hot_origin_rfd or hot_positioning_with_normal_outbound
        suppress_departure_movement = (
            operational_status == TAIL_STATUS_SPARE
            or (hot_origin_rfd and not hot_positioning_with_normal_outbound)
        )
        display_active_missions = _movement_missions_for_status(
            active_missions,
            suppress_arrival_movement=suppress_arrival_movement,
            suppress_departure_movement=suppress_departure_movement,
        )
        if hot_positioning_with_normal_outbound:
            display_active_missions = [
                mission for mission in display_active_missions if not _mission_is_9xxx(mission)
            ]
        assigned_position = _assignment_position_label(assignment)

        rows.append(
            {
                "tail": tail,
                "arrival": arrival,
                "departure": departure,
                "spare_type": _spare_type_label(operational_status, arrival, departure),
                "arrival_origin": "" if suppress_arrival_movement else _mission_origin(arrival),
                "arrival_time": "" if suppress_arrival_movement else _format_local_time(block_in_local),
                "arrival_source": arrival_source,
                "arrival_block_in_local": block_in_local,
                "departure_destination": "" if suppress_departure_movement else _mission_destination(departure),
                "departure_time": "" if suppress_departure_movement else _format_local_time(departure_local),
                "departure_datetime_local": departure_local,
                "ground_minutes": ground_minutes,
                "ground_time": "" if suppress_arrival_movement or suppress_departure_movement else _format_ground_time(ground_minutes),
                "aircraft_type": aircraft_type,
                "quick_turn": operational_status == TAIL_STATUS_QT,
                "calculated_quick_turn": quick_turn,
                "operational_status": operational_status,
                "operational_status_label": tail_operational_status_label(operational_status),
                "show_qt_status_option": quick_turn or operational_status == TAIL_STATUS_QT,
                "suppress_arrival_movement": suppress_arrival_movement,
                "suppress_departure_movement": suppress_departure_movement,
                "active_mission_lines": [
                    _mission_display_line(mission) for mission in display_active_missions
                ],
                "all_mission_lines": [
                    _mission_display_line(mission) for mission in tail_missions
                ],
                "cancelled_mission_lines": [
                    _mission_display_line(mission)
                    for mission in tail_missions
                    if _mission_is_cancelled(mission)
                ],
                "has_active_mission": bool(active_missions),
                "has_cancelled_mission": any(
                    _mission_is_cancelled(mission) for mission in tail_missions
                ),
                "mission_attachment_label": _mission_attachment_label(
                    tail_missions,
                    active_missions,
                    operational_status=operational_status,
                    has_arrival=bool(arrival),
                    has_departure=bool(departure),
                ),
                "assignment": assignment,
                "assigned_position": assigned_position,
                "is_hot": operational_status == TAIL_STATUS_HOT,
                "is_spare": operational_status == TAIL_STATUS_SPARE,
                "is_out_of_service": operational_status == TAIL_STATUS_OOS,
                "note": assignment.note if assignment else "",
                "status": _row_status(assignment),
                "departure_order": None,
            }
        )

    return rows


def assign_tail_to_lane(
    operation,
    tail_number,
    ramp_code,
    position_code,
    lane_number,
    user=None,
    replace_occupied=False,
    is_hot=None,
    note=None,
    confirm_rule_override=False,
    bundle=None,
    source_assignment=None,
    target_assignment=None,
    preserve_unchanged=False,
):
    tail_number = _normalize_tail(tail_number)
    ramp_code = _normalize_ramp_code(ramp_code)
    position_code = _normalize_position_code(position_code)
    lane_number = _normalize_lane(lane_number)
    if not tail_number:
        raise ParkingPlanError("Select a tail before assigning parking.")
    _validate_position(ramp_code, position_code)

    bundle = bundle or ParkingPlanOperationalStateBundle.load(
        operation.gateway,
        operation,
    )
    bundle.seed_assignment(source_assignment)
    bundle.seed_assignment(target_assignment)

    if tail_number not in bundle.current_tail_assets():
        raise ParkingPlanError(f"{tail_number or 'Tail'} is not in the current sort.")

    assignment = (
        source_assignment
        if source_assignment is not None
        else bundle.assignment_for_tail(tail_number, create=True)
    )
    if assignment is None:
        assignment = bundle.assignment_for_tail(tail_number, create=True)
    occupied = (
        target_assignment
        if target_assignment is not None
        else bundle.assignment_for_slot(ramp_code, position_code, lane_number)
    )
    if occupied and occupied.tail_number != tail_number:
        if not replace_occupied:
            raise ParkingLaneOccupied(occupied.tail_number)
        occupied.ramp_code = None
        occupied.position_code = None
        occupied.lane_number = None
        occupied.assigned_by_user_id = getattr(user, "id", None)
        occupied.assigned_at = _utc_now()

    conflict = validate_configurable_parking_placement(
        operation,
        tail_number,
        ramp_code,
        position_code,
        lane_number=lane_number,
        tail_rows=tail_rows_for_operation(
            operation.gateway,
            operation,
            bundle=bundle,
        ),
        excluded_tail_numbers=(
            _normalize_tail(occupied.tail_number)
            if occupied and occupied.tail_number != tail_number and replace_occupied
            else "",
        ),
        assignments=bundle.assignments,
    )
    if conflict and not confirm_rule_override:
        raise ParkingRuleConflict(conflict.message)

    # Synchronization must preserve attribution for an already effective placement.
    # Explicit operator reassignments retain their existing timestamp semantics.
    # A lone requested Slot 2 is effectively Slot 1 after native promotion.
    effective_lane = lane_number
    if preserve_unchanged and lane_number == 2:
        primary = bundle.assignment_for_slot(ramp_code, position_code, 1)
        if primary is None or primary is assignment:
            effective_lane = 1
    if (
        preserve_unchanged
        and is_hot is None
        and note is None
        and (occupied is None or occupied is assignment)
        and bundle._slot_key(assignment) == (ramp_code, position_code, effective_lane)
    ):
        # Still repair a genuinely orphaned secondary elsewhere, but do not run
        # the flushing promotion helper for an unchanged, consistent snapshot.
        needs_promotion = any(
            row.lane_number == 2
            and row.position_code
            and bundle.assignment_for_slot(row.ramp_code, row.position_code, 1) is None
            for row in bundle.assignments
        )
        if needs_promotion:
            promote_secondary_parking_slots(operation, user=user, assignments=bundle.assignments)
            bundle.invalidate_derived()
        return assignment

    assignment.ramp_code = ramp_code
    assignment.position_code = position_code
    assignment.lane_number = lane_number
    if is_hot is not None:
        set_tail_operational_status(
            operation,
            tail_number,
            TAIL_STATUS_HOT if is_hot else TAIL_STATUS_NORMAL,
            user=user,
            bundle=bundle,
        )
        assignment.is_hot = False
    if note is not None:
        assignment.note = str(note or "").strip()
    assignment.assigned_by_user_id = getattr(user, "id", None)
    assignment.assigned_at = _utc_now()
    promote_secondary_parking_slots(
        operation,
        user=user,
        assignments=bundle.assignments,
    )
    bundle.invalidate_derived()
    return assignment


def unassign_tail(
    operation,
    tail_number,
    user=None,
    *,
    bundle=None,
    source_assignment=None,
):
    bundle = bundle or ParkingPlanOperationalStateBundle.load(
        operation.gateway,
        operation,
        include_tail_states=False,
        include_missions=False,
        include_timeline=False,
    )
    bundle.seed_assignment(source_assignment)
    assignment = (
        source_assignment
        if source_assignment is not None
        else bundle.assignment_for_tail(tail_number)
    )
    if not assignment:
        return None
    assignment.ramp_code = None
    assignment.position_code = None
    assignment.lane_number = None
    assignment.assigned_by_user_id = getattr(user, "id", None)
    assignment.assigned_at = _utc_now()
    promote_secondary_parking_slots(
        operation,
        user=user,
        assignments=bundle.assignments,
    )
    bundle.invalidate_derived()
    return assignment


def clear_parking_assignments(operation, user=None):
    assignments = SortDateParkingAssignment.query.filter_by(
        sort_date_operation_id=operation.id,
    ).all()
    assigned = [
        assignment
        for assignment in assignments
        if assignment.ramp_code or assignment.position_code or assignment.lane_number
    ]
    now = _utc_now()
    user_id = getattr(user, "id", None)
    for assignment in assigned:
        assignment.ramp_code = None
        assignment.position_code = None
        assignment.lane_number = None
        assignment.assigned_by_user_id = user_id
        assignment.assigned_at = now
    promote_secondary_parking_slots(operation, user=user)
    return len(assigned)


def promote_secondary_parking_slots(operation, user=None, *, assignments=None):
    """Promote lone Slot 2 occupants into Slot 1 at the same position."""
    db.session.flush()
    if assignments is None:
        assignments = (
            SortDateParkingAssignment.query.filter_by(
                sort_date_operation_id=operation.id,
            )
            .filter(
                SortDateParkingAssignment.position_code.isnot(None),
                SortDateParkingAssignment.lane_number.in_(PARKING_LANES),
            )
            .order_by(
                SortDateParkingAssignment.ramp_code.asc(),
                SortDateParkingAssignment.position_code.asc(),
                SortDateParkingAssignment.lane_number.asc(),
                SortDateParkingAssignment.id.asc(),
            )
            .all()
        )
    else:
        assignments = sorted(
            (
                assignment
                for assignment in assignments
                if getattr(assignment, "position_code", None)
                and getattr(assignment, "lane_number", None) in PARKING_LANES
            ),
            key=lambda assignment: (
                _normalize_ramp_code(assignment.ramp_code),
                _normalize_position_code(assignment.position_code),
                assignment.lane_number,
                assignment.id or 0,
            ),
        )
    lanes_by_position = {}
    for assignment in assignments:
        position_key = (
            _normalize_ramp_code(assignment.ramp_code),
            _normalize_position_code(assignment.position_code),
        )
        if not all(position_key):
            continue
        lanes_by_position.setdefault(position_key, {})[
            assignment.lane_number
        ] = assignment

    promoted = []
    user_id = getattr(user, "id", None)
    now = _utc_now()
    for lanes in lanes_by_position.values():
        secondary = lanes.get(2)
        if lanes.get(1) is not None or secondary is None:
            continue
        secondary.lane_number = 1
        if user is not None:
            secondary.assigned_by_user_id = user_id
        secondary.assigned_at = now
        promoted.append(secondary)

    db.session.flush()
    return promoted


def set_tail_hot(
    operation,
    tail_number,
    is_hot,
    user=None,
    note=None,
    *,
    bundle=None,
    mission_source="manual",
    preserve_unchanged=False,
):
    tail_number = _normalize_tail(tail_number)
    bundle = bundle or ParkingPlanOperationalStateBundle.load(
        operation.gateway,
        operation,
        include_timeline=False,
    )
    if tail_number not in bundle.current_tail_assets():
        raise ParkingPlanError(f"{tail_number or 'Tail'} is not in the current sort.")
    assignment = bundle.assignment_for_tail(tail_number, create=note is not None)
    if is_hot is not None:
        set_tail_operational_status(
            operation,
            tail_number,
            TAIL_STATUS_HOT if is_hot else TAIL_STATUS_NORMAL,
            user=user,
            bundle=bundle,
            preserve_unchanged=preserve_unchanged,
        )
        if is_hot:
            ensure_hot_departure_mission(
                operation,
                tail_number,
                bundle=bundle,
                mission_source=mission_source,
            )
        if assignment:
            assignment.is_hot = False
    note_changed = note is not None and (
        assignment is None or assignment.note != str(note or "").strip()
    )
    if note is not None:
        assignment = assignment or bundle.assignment_for_tail(tail_number, create=True)
        assignment.note = str(note or "").strip()
    if assignment and (not preserve_unchanged or note_changed):
        assignment.assigned_by_user_id = getattr(user, "id", None)
        assignment.assigned_at = _utc_now()
    db.session.flush()
    return bundle.tail_state_for_tail(tail_number, create=True)


def ensure_hot_departure_mission(
    operation,
    tail_number,
    *,
    bundle=None,
    mission_source="manual",
):
    """Guarantee a HOT tail has the pending departure Fuel Dispatch consumes."""
    tail_number = _normalize_tail(tail_number)
    if not operation or not tail_number:
        raise ParkingPlanError("A current-sort tail is required to mark HOT.")
    bundle = bundle or ParkingPlanOperationalStateBundle.load(
        operation.gateway,
        operation,
        include_timeline=False,
    )
    existing = bundle.active_mission_for_tail(tail_number, "departure")
    if existing is not None:
        return existing

    source = (
        "google_motherbrain"
        if str(mission_source or "").strip().lower() == "google_motherbrain"
        else "manual"
    )
    if source == "google_motherbrain":
        from app.services.mission_removal import lock_removals, removed_flight
        if removed_flight(lock_removals(operation), "departure", _hot_placeholder_flight_number(tail_number), "HOT"):
            return None  # Preserve updates to the arrival and its shared tail.
    mission = SortDateMission(
        sort_date_operation=operation,
        sort_date=operation.sort_date,
        gateway_code=operation.gateway_code,
        sort_name=operation.sort_name,
        mission_type="departure",
        mission_source=source,
        flight_number=_hot_placeholder_flight_number(tail_number),
        origin=str(operation.gateway_code or "").strip().upper(),
        destination="HOT",
        timezone=gateway_timezone(operation.gateway),
        planned_datetime_local=None,
        planned_datetime_utc=None,
        planned_source="unknown",
        assigned_tail_number=tail_number,
        tail_source=source,
        fuel_status="waiting",
        departure_status="scheduled",
    )
    db.session.add(mission)
    db.session.flush()

    from app.services.sort_date_operations import create_default_crew_assignments_for_mission

    aircraft_type = derive_aircraft_type_from_tail_number(tail_number)
    create_default_crew_assignments_for_mission(mission, aircraft_type)
    bundle.missions.append(mission)
    bundle.reindex()
    db.session.flush()
    return mission


def is_hot_placeholder_mission(mission):
    return bool(
        mission
        and mission.mission_type == "departure"
        and str(mission.destination or "").strip().upper() == "HOT"
        and str(mission.flight_number or "").strip().upper().startswith("HOT-")
        and mission.planned_datetime_local is None
        and mission.planned_datetime_utc is None
        and not _mission_is_cancelled(mission)
    )


def _hot_placeholder_flight_number(tail_number):
    tail_number = _normalize_tail(tail_number)
    return f"HOT-{tail_number[-28:]}"


def set_tail_out_of_service(
    operation,
    tail_number,
    is_out_of_service,
    user=None,
    *,
    bundle=None,
):
    return set_tail_operational_status(
        operation,
        tail_number,
        TAIL_STATUS_OOS if is_out_of_service else TAIL_STATUS_NORMAL,
        user=user,
        bundle=bundle,
    )


def set_tail_operational_status(
    operation,
    tail_number,
    operational_status,
    user=None,
    *,
    bundle=None,
    preserve_unchanged=False,
):
    tail_number = _normalize_tail(tail_number)
    bundle = bundle or ParkingPlanOperationalStateBundle.load(
        operation.gateway,
        operation,
        include_timeline=False,
    )
    if tail_number not in bundle.current_tail_assets():
        raise ParkingPlanError(f"{tail_number or 'Tail'} is not in the current sort.")

    normalized_status = normalize_tail_operational_status(operational_status)
    if (
        normalized_status == TAIL_STATUS_SPARE
        and bundle.active_mission_for_tail(tail_number, "departure")
    ):
        raise ParkingPlanError("A tail with a departure mission cannot be marked SPARE.")

    tail_state = bundle.tail_state_for_tail(tail_number, create=True)
    assignment = bundle.assignment_for_tail(tail_number)
    unchanged = (
        tail_state.operational_status == normalized_status
        and tail_state.is_out_of_service == (normalized_status == TAIL_STATUS_OOS)
        and (assignment is None or not assignment.is_hot)
    )
    tail_state.operational_status = normalized_status
    tail_state.is_out_of_service = tail_state.operational_status == TAIL_STATUS_OOS
    if assignment and (not preserve_unchanged or not unchanged):
        assignment.is_hot = False
        assignment.assigned_by_user_id = getattr(user, "id", None)
        assignment.assigned_at = _utc_now()
    db.session.flush()
    return tail_state


def mark_arrival_tail_spare(operation, tail_number, user=None, *, preserve_unchanged=False):
    tail_number = _normalize_tail(tail_number)
    if not tail_number:
        raise ParkingPlanError("Tail is required to mark a Spare.")
    arrival = _active_arrival_for_tail(operation, tail_number)
    if not arrival:
        raise ParkingPlanError("Only a real arrival without a departure can be marked SPARE.")
    if _active_departure_for_tail(operation, tail_number):
        raise ParkingPlanError("A tail with a departure mission cannot be marked SPARE.")
    return set_tail_operational_status(
        operation,
        tail_number,
        TAIL_STATUS_SPARE,
        user=user,
        preserve_unchanged=preserve_unchanged,
    )


def create_standalone_spare(
    operation,
    tail_number,
    aircraft_type,
    ramp_code=None,
    position_code=None,
    lane_number=None,
    user=None,
):
    tail_number = _normalize_tail(tail_number)
    aircraft_type = _normalize_standalone_spare_aircraft_type(aircraft_type)
    if not tail_number:
        raise ParkingPlanError("Tail is required to create a standalone Spare.")
    if not aircraft_type:
        raise ParkingPlanError("AC Type must be 757, 767, A300, or Other.")

    if _mission_count_for_tail(operation, tail_number, "arrival"):
        raise ParkingPlanError("This tail already has an arrival. Use MARK SPARE instead.")
    if _mission_count_for_tail(operation, tail_number, "departure"):
        raise ParkingPlanError("A tail with a departure mission cannot be marked SPARE.")

    tail_state = _tail_state_for_operation(operation, tail_number, create=True)
    tail_state.aircraft_type = aircraft_type
    tail_state.aircraft_type_source = "manual"
    tail_state.operational_status = TAIL_STATUS_SPARE
    tail_state.is_out_of_service = False
    db.session.flush()

    if _normalize_position_code(position_code):
        assign_tail_to_lane(
            operation,
            tail_number,
            ramp_code or str(position_code)[0],
            position_code,
            lane_number or 1,
            user=user,
        )

    db.session.flush()
    return tail_state


def clear_tail_spare(operation, tail_number, user=None):
    tail_number = _normalize_tail(tail_number)
    tail_state = _tail_state_for_operation(operation, tail_number)
    if not tail_state or normalize_tail_operational_status(
        getattr(tail_state, "operational_status", None)
    ) != TAIL_STATUS_SPARE:
        raise ParkingPlanError(f"{tail_number or 'Tail'} is not marked SPARE.")
    tail_state.operational_status = TAIL_STATUS_NORMAL
    tail_state.is_out_of_service = False
    assignment = _assignment_for_tail(operation, tail_number)
    if assignment:
        assignment.is_hot = False
        assignment.assigned_by_user_id = getattr(user, "id", None)
        assignment.assigned_at = _utc_now()
    db.session.flush()
    return tail_state


def clear_spare_for_departure(operation, tail_number, user=None):
    tail_number = _normalize_tail(tail_number)
    tail_state = _tail_state_for_operation(operation, tail_number)
    if not tail_state or normalize_tail_operational_status(
        getattr(tail_state, "operational_status", None)
    ) != TAIL_STATUS_SPARE:
        return tail_state
    tail_state.operational_status = TAIL_STATUS_NORMAL
    tail_state.is_out_of_service = False
    assignment = _assignment_for_tail(operation, tail_number)
    if assignment:
        assignment.is_hot = False
        assignment.assigned_by_user_id = getattr(user, "id", None)
        assignment.assigned_at = _utc_now()
    db.session.flush()
    return tail_state


def remove_standalone_spare(operation, tail_number):
    tail_number = _normalize_tail(tail_number)
    tail_state = _tail_state_for_operation(operation, tail_number)
    if not tail_state or normalize_tail_operational_status(
        getattr(tail_state, "operational_status", None)
    ) != TAIL_STATUS_SPARE:
        raise ParkingPlanError(f"{tail_number or 'Tail'} is not marked SPARE.")
    if _mission_count_for_tail(operation, tail_number):
        raise ParkingPlanError("Only standalone Spares can be removed.")

    assignment = _assignment_for_tail(operation, tail_number)
    if assignment:
        db.session.delete(assignment)
    db.session.delete(tail_state)
    db.session.flush()
    promote_secondary_parking_slots(operation)
    return tail_number


def spare_rows_for_operation(gateway, operation, *, bundle=None):
    return [
        row
        for row in tail_rows_for_operation(gateway, operation, bundle=bundle)
        if row["is_spare"]
    ]


def normalize_tail_operational_status(value):
    text = str(value or "").strip().lower().replace("/", " ").replace("-", " ")
    text = " ".join(text.split())
    if text in {"", "normal", "clear", "green", "clear normal"}:
        return TAIL_STATUS_NORMAL
    if text in {"hot"}:
        return TAIL_STATUS_HOT
    if text in {"spare"}:
        return TAIL_STATUS_SPARE
    if text in {"qt", "quick turn", "quickturn"}:
        return TAIL_STATUS_QT
    if text in {"oos", "red", "red oos", "out of service"}:
        return TAIL_STATUS_OOS
    if text in TAIL_OPERATIONAL_STATUSES:
        return text
    return TAIL_STATUS_NORMAL


def tail_operational_status(tail_state, assignment=None, quick_turn=False):
    status = normalize_tail_operational_status(
        getattr(tail_state, "operational_status", None)
    )
    if status == TAIL_STATUS_NORMAL and _tail_state_is_out_of_service(tail_state):
        status = TAIL_STATUS_OOS
    if status == TAIL_STATUS_NORMAL and bool(getattr(assignment, "is_hot", False)):
        status = TAIL_STATUS_HOT
    if status == TAIL_STATUS_NORMAL and quick_turn:
        status = TAIL_STATUS_QT
    return status


def tail_operational_status_label(status):
    return TAIL_STATUS_LABELS.get(normalize_tail_operational_status(status), "")


def tail_status_is_hot_for_operation(operation, tail_number):
    tail_state = _tail_state_for_operation(operation, tail_number, create=False)
    assignment = _assignment_for_tail(operation, tail_number)
    return tail_operational_status(tail_state, assignment=assignment) == TAIL_STATUS_HOT


def parking_position_options():
    return PARKING_RAMP_GROUPS


def _empty_ramp_groups():
    return [
        {
            "name": name,
            "code": code,
            "positions": [
                {
                    "code": position,
                    **_position_layout(code, position),
                    "lanes": [
                        {"number": lane, "tail": None, "row": None}
                        for lane in PARKING_LANES
                    ],
                }
                for position in positions
            ],
        }
        for name, code, positions in PARKING_RAMP_GROUPS
    ]


def _ramp_groups_for_rows(tail_rows, assignment_by_tail):
    row_by_tail = {row["tail"]: row for row in tail_rows}
    groups = _empty_ramp_groups()
    for group in groups:
        for position in group["positions"]:
            for lane in position["lanes"]:
                assignment = _assignment_for_position(
                    assignment_by_tail.values(),
                    group["code"],
                    position["code"],
                    lane["number"],
                )
                if not assignment:
                    continue
                lane["tail"] = assignment.tail_number
                lane["row"] = row_by_tail.get(assignment.tail_number)
    return groups


def _assignment_for_position(assignments, ramp_code, position_code, lane_number):
    return next(
        (
            assignment
            for assignment in assignments
            if assignment
            and assignment.ramp_code == ramp_code
            and assignment.position_code == position_code
            and assignment.lane_number == lane_number
        ),
        None,
    )


def _position_layout(ramp_code, position_code):
    if ramp_code == "R":
        remote_slots = {
            "R04": ("remote-top", "remote-top-left"),
            "R03": ("remote-top", "remote-top-right"),
            "R02": ("remote-bottom", "remote-bottom-left"),
            "R01": ("remote-bottom", "remote-bottom-right"),
        }
        side, slot = remote_slots.get(position_code, ("remote", "remote"))
        return {"side": side, "slot": slot}

    try:
        number = int(position_code[1:])
    except (TypeError, ValueError):
        return {"side": "unknown", "slot": "unknown"}

    if 1 <= number <= 4:
        return {"side": "left", "slot": f"left-{number}"}
    if 5 <= number <= 8:
        return {"side": "right", "slot": f"right-{number - 4}"}
    if number == 9:
        return {"side": "bottom", "slot": "bottom"}
    if number == 10:
        return {"side": "top", "slot": "top"}
    return {"side": "unknown", "slot": "unknown"}


def _apply_departure_order(tail_rows):
    rows_by_ramp = {}
    for row in tail_rows:
        assignment = row["assignment"]
        if not assignment or not assignment.ramp_code or not row["departure_datetime_local"]:
            continue
        rows_by_ramp.setdefault(assignment.ramp_code, []).append(row)

    for rows in rows_by_ramp.values():
        rows.sort(
            key=lambda row: (
                row["departure_datetime_local"],
                row["tail"],
            )
        )
        for index, row in enumerate(rows, start=1):
            row["departure_order"] = index


def _summary_for_rows(rows):
    assigned = [row for row in rows if row["assigned_position"]]
    hot = [row for row in rows if row["is_hot"]]
    spare = [row for row in rows if row["is_spare"]]
    quick_turn = [row for row in rows if row["operational_status"] == TAIL_STATUS_QT]
    conflicts = [row for row in rows if row["status"] == "conflict"]
    return {
        "total_tails": len(rows),
        "assigned_tails": len(assigned),
        "unassigned_tails": len(rows) - len(assigned),
        "hot_count": len(hot),
        "spare_count": len(spare),
        "quick_turn_count": len(quick_turn),
        "conflict_count": len(conflicts),
    }


def _empty_summary():
    return {
        "total_tails": 0,
        "assigned_tails": 0,
        "unassigned_tails": 0,
        "hot_count": 0,
        "spare_count": 0,
        "quick_turn_count": 0,
        "conflict_count": 0,
    }


def _duplicate_tail_conflicts(assignments):
    grouped = defaultdict(list)
    for assignment in assignments:
        tail = _normalize_tail(getattr(assignment, "tail_number", ""))
        if tail:
            grouped[tail].append(assignment)

    conflicts = []
    for tail, tail_assignments in sorted(grouped.items()):
        if len(tail_assignments) <= 1:
            continue
        conflicts.append(
            {
                "tail": tail,
                "locations": [
                    _assignment_location_label(assignment)
                    for assignment in tail_assignments
                ],
                "anchor": _parking_anchor_fragment(f"parking-tail-{tail}"),
            }
        )
    return conflicts


def _duplicate_slot_conflicts(assignments):
    grouped = defaultdict(list)
    for assignment in assignments:
        ramp_code = _normalize_ramp_code(getattr(assignment, "ramp_code", ""))
        position_code = _normalize_position_code(getattr(assignment, "position_code", ""))
        lane_number = getattr(assignment, "lane_number", None)
        if not ramp_code or not position_code or lane_number is None:
            continue
        grouped[(ramp_code, position_code, lane_number)].append(assignment)

    conflicts = []
    for (_ramp_code, position_code, lane_number), slot_assignments in sorted(grouped.items()):
        if len(slot_assignments) <= 1:
            continue
        conflicts.append(
            {
                "position": f"{position_code} Slot {lane_number}",
                "position_code": position_code,
                "lane_number": lane_number,
                "anchor": _parking_anchor_fragment(f"parking-position-{position_code}"),
                "tails": [
                    _normalize_tail(getattr(assignment, "tail_number", ""))
                    for assignment in slot_assignments
                    if _normalize_tail(getattr(assignment, "tail_number", ""))
                ],
            }
        )
    return conflicts


def _parked_unlinked_tail_warnings(tail_rows):
    warnings = []
    for row in tail_rows:
        if row.get("is_spare"):
            continue
        if not row.get("assigned_position") or row.get("has_active_mission"):
            continue
        tail = _normalize_tail(row.get("tail"))
        if not tail:
            continue
        warnings.append(
            {
                "tail": tail,
                "position": row.get("assigned_position") or "-",
                "status": row.get("mission_attachment_label") or "NO ACTIVE MISSION",
                "mission_lines": _row_mission_lines(row, active_only=False),
                "anchor": _parking_anchor_fragment(f"parking-tail-{tail}"),
            }
        )
    return warnings


def _not_parked_mission_warnings(tail_rows):
    warnings = []
    for row in tail_rows:
        if row.get("assigned_position") or not row.get("has_active_mission"):
            continue
        tail = _normalize_tail(row.get("tail"))
        if not tail:
            continue
        warnings.append(
            {
                "tail": tail,
                "mission_lines": _row_mission_lines(row),
                "anchor": _parking_anchor_fragment(f"parking-tail-{tail}"),
            }
        )
    return warnings


def _oos_active_mission_warnings(tail_rows):
    warnings = []
    for row in tail_rows:
        if not row.get("is_out_of_service") or not row.get("has_active_mission"):
            continue
        tail = _normalize_tail(row.get("tail"))
        if not tail:
            continue
        warnings.append(
            {
                "tail": tail,
                "position": row.get("assigned_position") or "-",
                "mission_lines": _row_mission_lines(row),
                "anchor": _parking_anchor_fragment(f"parking-tail-{tail}"),
            }
        )
    return warnings


def _row_mission_lines(row, active_only=True):
    key = "active_mission_lines" if active_only else "all_mission_lines"
    lines = [line for line in (row.get(key) or []) if line]
    if lines:
        return lines
    if not active_only:
        return [line for line in (row.get("cancelled_mission_lines") or []) if line]
    return []


def _assignment_location_label(assignment):
    position_code = _normalize_position_code(getattr(assignment, "position_code", ""))
    lane_number = getattr(assignment, "lane_number", None)
    if position_code and lane_number:
        return f"{position_code} Slot {lane_number}"
    return "UNASSIGNED"


def _parking_anchor_fragment(value):
    text = str(value or "").strip().upper()
    cleaned = "".join(character if character.isalnum() else "-" for character in text)
    return "-".join(part for part in cleaned.split("-") if part)


def _current_operation_tails(operation):
    if not operation:
        return set()
    return {
        _normalize_tail(tail)
        for tail, in db.session.query(SortDateMission.assigned_tail_number)
        .filter_by(sort_date_operation_id=operation.id)
        .filter(SortDateMission.assigned_tail_number.isnot(None))
        .all()
        if _normalize_tail(tail)
    }


def _current_operation_tail_assets(operation):
    tails = _current_operation_tails(operation)
    if not operation:
        return tails
    assigned_tails = {
        _normalize_tail(tail)
        for tail, in db.session.query(SortDateParkingAssignment.tail_number)
        .filter_by(sort_date_operation_id=operation.id)
        .filter(SortDateParkingAssignment.position_code.isnot(None))
        .all()
        if _normalize_tail(tail)
    }
    return tails | assigned_tails | _spare_tail_state_numbers(operation)


def _mission_count_for_tail(operation, tail_number, mission_type=None):
    tail_number = _normalize_tail(tail_number)
    if not operation or not tail_number:
        return 0
    query = SortDateMission.query.filter(
        SortDateMission.sort_date_operation_id == operation.id,
        func.upper(SortDateMission.assigned_tail_number) == tail_number,
    )
    if mission_type:
        query = query.filter(SortDateMission.mission_type == mission_type)
    return query.count()


def _active_arrival_for_tail(operation, tail_number):
    return _active_mission_for_tail(operation, tail_number, "arrival")


def _active_departure_for_tail(operation, tail_number):
    return _active_mission_for_tail(operation, tail_number, "departure")


def _active_mission_for_tail(operation, tail_number, mission_type):
    tail_number = _normalize_tail(tail_number)
    if not operation or not tail_number:
        return None
    missions = (
        SortDateMission.query.filter(
            SortDateMission.sort_date_operation_id == operation.id,
            SortDateMission.mission_type == mission_type,
            func.upper(SortDateMission.assigned_tail_number) == tail_number,
        )
        .order_by(SortDateMission.planned_datetime_utc.asc(), SortDateMission.id.asc())
        .all()
    )
    return next((mission for mission in missions if not _mission_is_cancelled(mission)), None)


def _spare_tail_state_numbers(operation):
    if not operation:
        return set()
    return {
        _normalize_tail(tail)
        for tail, in db.session.query(SortDateTailState.tail_number)
        .filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            operational_status=TAIL_STATUS_SPARE,
        )
        .all()
        if _normalize_tail(tail)
    }


def _tail_state_for_operation(operation, tail_number, create=False):
    tail_number = _normalize_tail(tail_number)
    tail_state = SortDateTailState.query.filter_by(
        sort_date=operation.sort_date,
        gateway_code=operation.gateway_code,
        sort_name=operation.sort_name,
        tail_number=tail_number,
    ).first()
    if not tail_state and create:
        tail_state = SortDateTailState(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number=tail_number,
            aircraft_type_source="unknown",
            operational_status=TAIL_STATUS_NORMAL,
            is_out_of_service=False,
        )
        db.session.add(tail_state)
    return tail_state


def _tail_state_is_out_of_service(tail_state):
    if not tail_state:
        return False
    if normalize_tail_operational_status(
        getattr(tail_state, "operational_status", None)
    ) == TAIL_STATUS_OOS:
        return True
    value = getattr(tail_state, "is_out_of_service", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return value is True or value == 1


def _assignment_for_tail(operation, tail_number, create=False):
    tail_number = _normalize_tail(tail_number)
    assignment = SortDateParkingAssignment.query.filter_by(
        sort_date_operation_id=operation.id,
        tail_number=tail_number,
    ).first()
    if not assignment and create:
        assignment = SortDateParkingAssignment(
            sort_date_operation_id=operation.id,
            tail_number=tail_number,
        )
        db.session.add(assignment)
    return assignment


def _assignment_for_lane(operation, ramp_code, position_code, lane_number):
    return SortDateParkingAssignment.query.filter_by(
        sort_date_operation_id=operation.id,
        ramp_code=ramp_code,
        position_code=position_code,
        lane_number=lane_number,
    ).first()


def _first_mission(missions):
    return missions[0] if missions else None


def _normal_departure_mission(missions):
    return next((mission for mission in missions if not _mission_is_9xxx(mission)), None) or _first_mission(missions)


def _has_9xxx_mission(missions):
    return any(_mission_is_9xxx(mission) for mission in missions)


def _mission_is_9xxx(mission):
    if not mission:
        return False
    digits = "".join(
        character for character in str(getattr(mission, "flight_number", "") or "") if character.isdigit()
    )
    if not digits:
        return False
    return f"{int(digits):04d}".startswith("9")


def _active_missions_for_tail(arrivals, departures):
    active = []
    active.extend(
        mission for mission in arrivals if not _mission_is_cancelled(mission)
    )
    active.extend(
        mission for mission in departures if not _mission_is_cancelled(mission)
    )
    return sorted(
        active,
        key=lambda mission: (
            getattr(mission, "planned_datetime_local", None) or datetime.max,
            getattr(mission, "id", 0) or 0,
        ),
    )


def _movement_missions_for_status(
    active_missions,
    suppress_arrival_movement=False,
    suppress_departure_movement=False,
):
    if suppress_arrival_movement and suppress_departure_movement:
        return []
    return [
        mission
        for mission in active_missions
        if not (
            (suppress_arrival_movement and mission.mission_type == "arrival")
            or (suppress_departure_movement and mission.mission_type == "departure")
        )
    ]


def _hot_status_has_rfd_origin(operational_status, arrival, departure):
    if operational_status != TAIL_STATUS_HOT:
        return False
    mission = arrival or departure
    return bool(
        mission
        and str(getattr(mission, "origin", "") or "").strip().upper() == "RFD"
    )


def _mission_is_cancelled(mission):
    if not mission:
        return False
    status = (
        mission.arrival_status
        if mission.mission_type == "arrival"
        else mission.departure_status
    )
    return str(status or "").strip().lower() == "cancelled"


def _mission_display_line(mission):
    if not mission:
        return ""
    mission_label = "ARR" if mission.mission_type == "arrival" else "DEP"
    route = (
        f"{_mission_origin(mission)}-{_mission_destination(mission)}"
        if (_mission_origin(mission) or _mission_destination(mission))
        else "-"
    )
    return " ".join(
        part
        for part in (
            mission_label,
            _normalize_flight_display(mission.flight_number),
            route,
            _format_local_time(mission.planned_datetime_local),
        )
        if part
    )


def _mission_attachment_label(
    tail_missions,
    active_missions,
    operational_status=TAIL_STATUS_NORMAL,
    has_arrival=False,
    has_departure=False,
):
    if operational_status == TAIL_STATUS_SPARE:
        return "ARRIVAL SPARE" if has_arrival and not has_departure else "STANDALONE SPARE"
    if active_missions:
        return ""
    if any(_mission_is_cancelled(mission) for mission in tail_missions):
        return "MISSION CANCELLED"
    if tail_missions:
        return "NO ACTIVE MISSION"
    return "UNATTACHED TAIL"


def _spare_type_label(operational_status, arrival, departure):
    if operational_status != TAIL_STATUS_SPARE:
        return ""
    if arrival and not departure:
        return "ARRIVAL SPARE"
    return "STANDALONE SPARE"


def _operational_block_in_local(mission, timezone_name, taxi_minutes):
    if not mission:
        return None, "missing"
    if mission.api_assumed_arrived_time_utc:
        return _utc_to_local(mission.api_assumed_arrived_time_utc, timezone_name), "api block-in"
    if mission.actual_block_in_datetime_utc:
        return _utc_to_local(mission.actual_block_in_datetime_utc, timezone_name), "actual block-in"
    if mission.eta_datetime_utc:
        return (
            _utc_to_local(mission.eta_datetime_utc, timezone_name)
            + timedelta(minutes=taxi_minutes),
            "api eta + taxi",
        )
    if mission.planned_datetime_local:
        return mission.planned_datetime_local + timedelta(minutes=taxi_minutes), "sta + taxi"
    return None, "missing"


def _departure_local(mission):
    return mission.planned_datetime_local if mission else None


def _ground_minutes(block_in_local, departure_local):
    if not block_in_local or not departure_local:
        return None
    departure = departure_local
    while departure < block_in_local:
        departure += timedelta(days=1)
    return int((departure - block_in_local).total_seconds() // 60)


def _aircraft_type_for_tail(tail, arrival, departure, tail_state):
    for value in (
        getattr(departure, "api_aircraft_model", None),
        getattr(arrival, "api_aircraft_model", None),
        getattr(tail_state, "aircraft_type", None),
        derive_aircraft_type_from_tail_number(tail),
    ):
        normalized = _normalize_aircraft_type(value)
        if normalized:
            return normalized
    return ""


def _normalize_aircraft_type(value):
    text = str(value or "").strip().upper()
    if not text or text == "UNKNOWN":
        return ""
    if text == "OTHER":
        return "Other"
    if "A300" in text or "A-300" in text:
        return "A300"
    for aircraft_type in ("747", "757", "767"):
        if aircraft_type in text:
            return aircraft_type
    return text


def _normalize_standalone_spare_aircraft_type(value):
    text = str(value or "").strip().upper()
    options_by_upper = {
        option.upper(): option
        for option in STANDALONE_SPARE_AIRCRAFT_TYPE_OPTIONS
    }
    return options_by_upper.get(text, "")


def _is_quick_turn(aircraft_type, ground_minutes):
    if ground_minutes is None:
        return False
    threshold = QUICK_TURN_THRESHOLDS.get(_normalize_aircraft_type(aircraft_type))
    return bool(threshold is not None and ground_minutes <= threshold)


def _taxi_to_ramp_minutes(gateway, *, settings=_TIMELINE_SETTINGS_UNSET):
    if settings is _TIMELINE_SETTINGS_UNSET:
        settings = SortTimelineSettings.query.filter_by(gateway_id=gateway.id).first()
    if not settings:
        return 10
    try:
        return max(0, int(settings.taxi_to_ramp_minutes or 0))
    except (TypeError, ValueError):
        return 10


def _utc_to_local(value, timezone_name):
    if not value:
        return None
    if value.tzinfo:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    try:
        return value.replace(tzinfo=timezone.utc).astimezone(
            ZoneInfo(timezone_name)
        ).replace(tzinfo=None)
    except ZoneInfoNotFoundError:
        if timezone_name == "America/Chicago":
            standard_local = value - timedelta(hours=6)
            if _is_us_central_daylight_time(standard_local):
                return value - timedelta(hours=5)
        return value


def _is_us_central_daylight_time(local_datetime):
    year = local_datetime.year
    dst_start = _nth_weekday_of_month(year, 3, 6, 2).replace(hour=2)
    dst_end = _nth_weekday_of_month(year, 11, 6, 1).replace(hour=2)
    return dst_start <= local_datetime < dst_end


def _nth_weekday_of_month(year, month, weekday, occurrence):
    candidate = datetime(year, month, 1)
    days_until_weekday = (weekday - candidate.weekday()) % 7
    return candidate + timedelta(days=days_until_weekday + (occurrence - 1) * 7)


def _format_local_time(value):
    if not value:
        return "-"
    return value.strftime("%H:%M")


def _normalize_flight_display(value):
    return str(value or "").strip().upper() or "-"


def _format_ground_time(minutes):
    if minutes is None:
        return "GT -"
    hours, remainder = divmod(max(0, minutes), 60)
    return f"GT {hours}:{remainder:02d}"


def _mission_origin(mission):
    return str(getattr(mission, "origin", "") or "-").strip().upper() or "-"


def _mission_destination(mission):
    return str(getattr(mission, "destination", "") or "-").strip().upper() or "-"


def _assignment_position_label(assignment):
    if not assignment or not assignment.ramp_code or not assignment.position_code:
        return ""
    lane = assignment.lane_number or "-"
    return f"{assignment.position_code}-{lane}"


def _row_status(assignment):
    if not assignment or not assignment.ramp_code or not assignment.position_code:
        return "unassigned"
    return "assigned"


def _validate_position(ramp_code, position_code):
    positions = {
        code: set(positions)
        for _name, code, positions in PARKING_RAMP_GROUPS
    }
    if ramp_code not in positions or position_code not in positions[ramp_code]:
        raise ParkingPlanError("Select a valid parking position.")


def _normalize_tail(value):
    return str(value or "").strip().upper()


def _normalize_ramp_code(value):
    return str(value or "").strip().upper()


def _normalize_position_code(value):
    value = str(value or "").strip().upper().replace(" ", "")
    if len(value) >= 2:
        ramp_code = value[0]
        slot_digits = value[1:]
        if ramp_code in {"A", "B", "C", "D", "E", "R"} and slot_digits.isdigit():
            return f"{ramp_code}{int(slot_digits):02d}"
    return value


def _normalize_lane(value):
    try:
        lane = int(value)
    except (TypeError, ValueError) as exc:
        raise ParkingPlanError("Select slot 1 or 2.") from exc
    if lane not in PARKING_LANES:
        raise ParkingPlanError("Select slot 1 or 2.")
    return lane


def _utc_now():
    return datetime.utcnow()
