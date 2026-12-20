from datetime import date, datetime, timedelta
import re
from time import time_ns

from flask import current_app
from itsdangerous import BadSignature, URLSafeSerializer
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import joinedload

from app.services.staffing_identity import Identity, linked_person
from app.services.form_feedback import FormFieldError, parse_form_field
from app.extensions import db
from app.services.live_collaboration import entity_version, version_conflict
from app.services import neostaffing_assignments as assignment_service
from app.models import (
    StaffingDailyAttendance,
    StaffingChangeRequest,
    Gateway,
    StaffingGroup,
    StaffingGroupMembership,
    StaffingLeadershipAssignment,
    StaffingPerson,
    StaffingShiftFlowPlan,
    StaffingReportingRelationship,
    StaffingTwentyCAffiliation,
    SortDateOperation,
    StaffingUnit,
    StaffingWorkAssignment,
    User,
)
from app.models.staffing_leadership_assignment import STAFFING_LEADERSHIP_LEVELS
from app.models.staffing_daily_attendance import (
    STAFFING_DAILY_ATTENDANCE_STATUSES,
    STAFFING_DAILY_ATTENDANCE_WRITABLE_STATUSES,
    StaffingUnmarkedAttendanceNote,
)
from app.models.staffing_person import (
    OPTIONAL_SENIORITY, STAFFING_MANAGEMENT_CLASSIFICATIONS,
    STAFFING_CLASSIFICATIONS,
    STAFFING_DATABASE_CLASSIFICATIONS,
    STAFFING_EMPLOYEE_STATUSES,
)
from app.models.staffing_unit import STAFFING_UNIT_TYPES
from app.services.gateway_matrix import current_operations_for_gateway


CLASSIFICATION_LABELS = {
    "part_time": "Part Time",
    "full_time_combo": "Full Time Combo",
    "part_time_supervisor": "Part Time Supervisor",
    "full_time_supervisor": "Full Time Supervisor",
    "twenty_c_full_time_supervisor": "20C Full-Time Supervisor",
    "full_time_specialist": "Full Time Specialist",
    "manager": "Manager",
    "division_manager": "Division Manager",
    "seasonal": "Seasonal",
    "pre_seniority": "Pre-Seniority",
    "domiciled_full_time_combo": "Domiciled FT Combo",
    "non_domiciled_full_time_combo": "Non-Domiciled FT Combo",
}

UNIT_TYPE_LABELS = {
    "sort": "Sort",
    "operation": "Operation",
    "department": "Department",
    "work_area": "Work Area",
}

LEADERSHIP_LEVEL_LABELS = {
    "work_area": "Work Area",
    "department": "Department",
    "operation": "Operation",
    "sort": "Sort",
}

EMPLOYEE_STATUS_LABELS = {
    "active": "Active",
    "disability": "Disability",
    "comp": "Comp",
    "military": "Military",
    "fmla": "FMLA",
}

ATTENDANCE_STATUS_LABELS = {
    "here": "Here",
    "call_in": "Call In",
    "no_call": "No Call",
    "vacation": "Vacation",
    "optional_day": "Optional Day",
    "anniversary_day": "Anniversary Day",
    "funeral": "Funeral",
    "jury": "Jury",
    "int_fmla": "Int FMLA",
    "disability": "Disability",
    "comp": "Comp",
    "military": "Military",
    "cleared": "Cleared",
    "scheduled_off": "Scheduled Off",
    "personal_leave": "Personal Leave",
}

ATTENDANCE_STAFFING_COUNT_STATUS_BY_KEY = {
    "working": "here",
    "called_in": "call_in",
    "no_call": "no_call",
    "scheduled_off": "scheduled_off",
    "anniversary_day": "anniversary_day",
    "vacation": "vacation",
    "opt_day": "optional_day",
    "disability": "disability",
    "work_comp": "comp",
    "funeral": "funeral",
    "jury": "jury",
    "fmla": "int_fmla",
    "military": "military",
    "cleared": "cleared",
    "personal_leave": "personal_leave",
}

SHIFT_STAFFING_STATS_STATUS_ITEMS = (
    ("called_in", "Called In"),
    ("no_call", "No Call"),
    ("scheduled_off", "Scheduled Off"),
    ("anniversary_day", "Anniversary Day"),
    ("vacation", "Vacation"),
    ("opt_day", "Opt Day"),
    ("disability", "Disability"),
    ("work_comp", "Work Comp"),
    ("funeral", "Funeral"),
    ("jury", "Jury"),
    ("fmla", "FMLA"),
    ("military", "Military"),
    ("personal_leave", "Personal Leave"),
    ("cleared", "Cleared"),
)

SEASONAL_CLASSIFICATION = "seasonal"
PT_UNION_CLASSIFICATIONS = frozenset({"part_time"})
LEGACY_FT_UNION_CLASSIFICATIONS = frozenset({"full_time_combo"})
DOMICILED_FT_UNION_CLASSIFICATIONS = frozenset({"domiciled_full_time_combo"})
NON_DOMICILED_FT_UNION_CLASSIFICATIONS = frozenset(
    {"non_domiciled_full_time_combo"}
)
FT_UNION_CLASSIFICATIONS = frozenset(
    LEGACY_FT_UNION_CLASSIFICATIONS
    | DOMICILED_FT_UNION_CLASSIFICATIONS
    | NON_DOMICILED_FT_UNION_CLASSIFICATIONS
)
UNION_CLASSIFICATIONS = frozenset(PT_UNION_CLASSIFICATIONS | FT_UNION_CLASSIFICATIONS)
NON_MANAGEMENT_CLASSIFICATIONS = frozenset(
    UNION_CLASSIFICATIONS | {SEASONAL_CLASSIFICATION, "pre_seniority"}
)
WRITABLE_NON_MANAGEMENT_CLASSIFICATIONS = frozenset(
    set(STAFFING_CLASSIFICATIONS) & NON_MANAGEMENT_CLASSIFICATIONS
)
MANAGEMENT_CLASSIFICATIONS = frozenset(
    STAFFING_MANAGEMENT_CLASSIFICATIONS
)
SUPERVISOR_CLASSIFICATIONS = {
    "part_time_supervisor",
    "full_time_supervisor",
    "twenty_c_full_time_supervisor",
    "full_time_specialist",
}
MANAGER_CLASSIFICATIONS = {"manager", "division_manager"}
PARENT_TYPE_BY_UNIT_TYPE = {
    "sort": None,
    "operation": "sort",
    "department": "operation",
    "work_area": ("department", "operation"),
}
STAFFING_NEAR_TARGET_THRESHOLD = 0.8
PEOPLE_DEFAULT_PAGE_SIZE = 100
PEOPLE_MAX_PAGE_SIZE = 250
ATTENDANCE_OPERATION_SORT_NAME = "night"
ATTENDANCE_OPERATION_MISSING_MESSAGE = "NIGHT SORT HAS NOT BEEN CREATED YET."
REPORTING_TARGET_CLASSIFICATION = {
    "part_time_supervisor": "full_time_supervisor",
    "full_time_specialist": "full_time_supervisor",
    "twenty_c_full_time_supervisor": "full_time_supervisor",
    "full_time_supervisor": "manager",
    "manager": "division_manager",
}
REPORTING_HISTORY_RETENTION_DAYS = 30
DIRECT_REPORTING_EDITOR_CLASSIFICATIONS = {
    "full_time_supervisor",
    "twenty_c_full_time_supervisor",
    "manager",
    "division_manager",
}
MANAGEMENT_TREE_CLASSIFICATION_ORDER = {
    "division_manager": 0,
    "manager": 1,
    "full_time_supervisor": 2,
    "twenty_c_full_time_supervisor": 3,
    "part_time_supervisor": 4,
    "full_time_specialist": 5,
}

SHIFT_FLOW_DOOR = "Door"
SHIFT_FLOW_BALLMAT = "Ballmat"
SHIFT_FLOW_DISCHARGE = "Discharge"
SHIFT_FLOW_OTHER = "Other"
SHIFT_FLOW_ROSTER_COLOR_ORDER = {
    "at-door": 0, "wave-1": 1, "wave-2": 2, "discharge": 3, "cleanup": 4,
}


def shift_work_area_type(work_area):
    name = (getattr(work_area, "name", work_area) or "").casefold()
    if "door" in name:
        return SHIFT_FLOW_DOOR
    if "ballmat" in name:
        return SHIFT_FLOW_BALLMAT
    if "discharge" in name:
        return SHIFT_FLOW_DISCHARGE
    return SHIFT_FLOW_OTHER


def shift_flow_area_options(selected_work_area):
    """Return the one bounded Shift-area set available from this PEOPLE scope."""
    units = StaffingUnit.query.filter_by(active=True).all()
    by_id = {unit.id: unit for unit in units}
    selected = by_id.get(getattr(selected_work_area, "id", None))
    if not selected or not _is_shift_work_area(selected, by_id):
        return []
    department = by_id.get(selected.parent_id)
    return [
        unit for unit in units
        if unit.unit_type == "work_area" and unit.parent_id == department.id
        and _is_shift_work_area(unit, by_id)
    ]


def create_shift_flow_plan(person, values, selected_work_area):
    if person.active is False:
        raise ValueError("Inactive employees cannot be edited in Shift Flow.")
    submitted = any(str(values.get(key, "")).strip() for key in (
        "shift_flow_setup_work_area_id", "shift_flow_sort_start_work_area_id",
        "shift_flow_ballmat_transition", "shift_flow_final_door_work_area_id",
    ))
    if not submitted:
        return None
    options = shift_flow_area_options(selected_work_area)
    if not options:
        raise PersonFieldError("initial_work_area_unit_id", "Shift Flow is available only for Night / Ramp / Shift Work Areas.")
    allowed = {unit.id: unit for unit in options}
    setup_field = "shift_flow_setup_work_area_id"
    start_field = "shift_flow_sort_start_work_area_id"
    final_field = "shift_flow_final_door_work_area_id"
    setup = person_field(setup_field, _shift_flow_area, values.get(setup_field), allowed, "Setup Assignment", optional=True)
    home = assignment_service.shift_home(person)
    if not home:
        raise ValueError("Shift Flow requires a Night / Ramp / Shift Home assignment.")
    start = person_field(start_field, _shift_flow_area, values.get(start_field) or home.work_area_unit_id, allowed, "Home / Sort Start")
    final = person_field(final_field, _shift_flow_area, values.get(final_field), allowed, "Final Door", optional=True)
    if final is None and shift_work_area_type(start) == SHIFT_FLOW_DOOR:
        final = start
    if setup and shift_work_area_type(setup) not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT}:
        raise PersonFieldError(setup_field, "Setup Assignment must be a Shift Door or Ballmat.")
    if shift_work_area_type(start) not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE}:
        raise PersonFieldError(start_field, "Sort Start Work Area must be a Shift Door, Ballmat, or Discharge.")
    if final and shift_work_area_type(final) != SHIFT_FLOW_DOOR:
        raise PersonFieldError(final_field, "Final Door must be a Shift Door.")
    transition_field = "shift_flow_ballmat_transition"
    transition = person_field(transition_field, _optional_flow_transition, start, values.get(transition_field))
    plan = StaffingShiftFlowPlan(
        person=person, setup_work_area=setup, sort_start_work_area=start,
        ballmat_transition=transition, final_door_work_area=final,
    )
    db.session.add(plan)
    home.work_area = start
    return plan


def repair_shift_door_finals():
    """Idempotent deployment repair using canonical Home, retaining all other flow data."""
    units = {unit.id: unit for unit in StaffingUnit.query.all()}
    active_units = {identifier: unit for identifier, unit in units.items() if unit.active}
    door_ids = {unit.id for unit in units.values()
                if unit.active and assignment_service.is_shift(unit, active_units)
                and shift_work_area_type(unit) == SHIFT_FLOW_DOOR}
    people = StaffingPerson.query.filter(
        StaffingPerson.active.is_(True),
        StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS),
        StaffingPerson.work_assignments.any(db.and_(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(door_ids or {-1}))),
    ).order_by(StaffingPerson.id).with_for_update().all()
    corrected = 0
    for person in people:
        home = assignment_service.shift_home(person)
        if not home or home.work_area_unit_id not in door_ids:
            continue
        plan = StaffingShiftFlowPlan.query.filter_by(staffing_person_id=person.id).with_for_update().first()
        final = units.get(plan.final_door_work_area_id) if plan else None
        if final and final.id in door_ids and final.parent_id == home.work_area.parent_id:
            continue
        if plan is None:
            plan = StaffingShiftFlowPlan(person=person, sort_start_work_area=home.work_area)
            db.session.add(plan)
        plan.final_door_work_area = home.work_area
        # Keep optional legacy fields intact, with the same Home/revision guard
        # used by roster moves. This repair never rewrites assignment history.
        session = db.session()
        session.info["staffing_final_door_only_plan"] = plan
        try:
            session.flush()
        finally:
            session.info.pop("staffing_final_door_only_plan", None)
        corrected += 1
    return corrected


def save_employee_editor(person, values, *, actor=None):
    """One locked transaction for the profile and its optional canonical flow."""
    if "deice_trained" in values:
        raise ValueError("DEICE TRAINED is managed in NeoSubZero Deicer Management.")
    person = StaffingPerson.query.filter_by(id=person.id).populate_existing().with_for_update().one()
    if values.get("expected_person_version") != entity_version(person):
        raise ValueError("Employee changed while you were editing. Close and reopen the editor.")
    person_values = _person_values(values)
    classification = person_values["classification"]
    changing = classification != person.classification
    converting = (classification in MANAGEMENT_CLASSIFICATIONS) != (person.classification in MANAGEMENT_CLASSIFICATIONS)
    if changing:
        if values.get("confirm_classification_change") != "yes":
            raise PersonFieldError("classification", "Confirm the effect on active assignments before saving.")
        assignment_service.validate_expected_version(person, values.get("expected_assignment_version"))
    if converting and person_values["employee_id"] != person.employee_id:
        raise PersonFieldError("employee_id", "Keep the existing Employee ID when converting this employee.")
    if values.get("editor_work_area_id") and not person_values["active"]:
        raise PersonFieldError("editor_work_area_id", "Only active employees can change assignments.")
    placement = None
    if actor is not None:
        from app.services.neostaffing_editor_placement import prepare

        placement = prepare(person, values, classification, actor)
    if (placement is None and person.active and classification not in MANAGEMENT_CLASSIFICATIONS
            and (actor is None or values.get("expected_version"))):
        home = assignment_service.shift_home(person)
        if home:
            save_shift_flow_plan(person, values, home.work_area)
    _update_person_values(person, person_values)
    if placement is not None:
        person_field("editor_work_area_id", placement.apply, person)
    db.session.flush()
    return placement.unit if placement is not None else None


def _locked_shift_flow_plan(person, expected_version):
    plan, _home, _assignments, conflict = _locked_shift_flow_state(person, expected_version)
    return plan, conflict


def _locked_shift_flow_state(person, expected_version):
    """Read the current revision under transaction locks, never a cached relation.

    The person lock also covers FLOW NOT SET -> created races. Every interactive
    writer takes these locks in the same order and holds them through commit.
    """
    locked_person = StaffingPerson.query.filter_by(
        id=person.id
    ).populate_existing().with_for_update().one()
    if not locked_person.active:
        raise ValueError("Inactive employees cannot be edited in Shift Flow.")
    plan = StaffingShiftFlowPlan.query.options(
        joinedload(StaffingShiftFlowPlan.setup_work_area),
        joinedload(StaffingShiftFlowPlan.final_door_work_area),
    ).filter_by(
        staffing_person_id=person.id
    ).populate_existing().with_for_update(of=StaffingShiftFlowPlan).first()
    assignments = assignment_service.flow_assignments(person)
    home = next((row for row in assignments if row.active and assignment_service.is_shift(row.work_area)), None)
    if not home:
        raise ValueError("Shift Flow requires a Night / Ramp / Shift Home assignment.")
    current = shift_flow_revision(person, plan, home)
    if str(expected_version or "") != current:
        return plan, home, assignments, {"type": "stale_version", "message": "Shift Flow changed while you were editing. Reload and try again.", "current_version": current}
    return plan, home, assignments, None


def shift_flow_revision(person, plan, assignment):
    return f"{assignment_service.version(person)}:{assignment.id}:{assignment.work_area_unit_id}:{entity_version(assignment)}:{entity_version(plan)}"


def _optional_flow_transition(start, value):
    if shift_work_area_type(start) != SHIFT_FLOW_BALLMAT or not str(value or "").strip():
        return None
    return _validated_ballmat_transition(start, value)


def _persist_flow_home(plan):
    with db.session.no_autoflush:
        home = assignment_service.shift_home(plan.person)
    if not home:
        raise ValueError("Shift Flow requires a Night / Ramp / Shift Home assignment.")
    home.work_area = plan.sort_start_work_area
    db.session.flush()
    return shift_flow_revision(plan.person, plan, home)


def save_shift_flow_plan(person, values, selected_work_area):
    """Create or update the one complete plan for a Shift employee."""
    existing, conflict = _locked_shift_flow_plan(person, values.get("expected_version"))
    if conflict:
        raise ValueError(conflict["message"])
    if existing is None:
        return create_shift_flow_plan(person, values, selected_work_area)
    options = shift_flow_area_options(selected_work_area)
    if not options:
        raise ValueError("Shift Flow is available only for Night / Ramp / Shift Work Areas.")
    allowed = {unit.id: unit for unit in options}
    setup = _shift_flow_area(values.get("shift_flow_setup_work_area_id", existing.setup_work_area_id), allowed, "Setup Assignment", optional=True)
    home = assignment_service.shift_home(person)
    start = _shift_flow_area(values.get("shift_flow_sort_start_work_area_id", home.work_area_unit_id), allowed, "Home / Sort Start")
    final = _shift_flow_area(values.get("shift_flow_final_door_work_area_id", existing.final_door_work_area_id), allowed, "Final Door", optional=True)
    if final is None and shift_work_area_type(start) == SHIFT_FLOW_DOOR:
        final = start
    if setup and shift_work_area_type(setup) not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT}:
        raise ValueError("Setup Assignment must be a Shift Door or Ballmat.")
    if shift_work_area_type(start) not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE}:
        raise ValueError("Sort Start Work Area must be a Shift Door, Ballmat, or Discharge.")
    if final and shift_work_area_type(final) != SHIFT_FLOW_DOOR:
        raise ValueError("Final Door must be a Shift Door.")
    transition = _optional_flow_transition(start, values.get("shift_flow_ballmat_transition", existing.ballmat_transition))
    existing.setup_work_area = setup
    existing.sort_start_work_area = start
    existing.ballmat_transition = transition
    existing.final_door_work_area = final
    home.work_area = start
    return existing


def move_shift_flow_final_door(person, final_door_id, selected_work_area, expected_version):
    """Move one employee, preserving flow except for the two roster rules."""
    plan, home, assignments, conflict = _locked_shift_flow_state(person, expected_version)
    if conflict:
        return {"conflict": conflict}
    # No-plan employees are Unassigned. Placing one must create their
    # first plan without guessing a Ballmat wave or Setup.
    created = plan is None

    # Query only this Home's Shift department, not the full board/hierarchy.
    ancestry = [home.work_area, home.work_area.parent,
                home.work_area.parent.parent, home.work_area.parent.parent.parent]
    if not all(area.active for area in ancestry):
        raise ValueError("Shift Flow requires an active Night / Ramp / Shift Home assignment.")
    allowed = {area.id: area for area in StaffingUnit.query.filter_by(
        active=True, unit_type="work_area", parent_id=home.work_area.parent_id).populate_existing().all()}
    destination = _shift_flow_area(final_door_id, allowed, "Final Door")
    if shift_work_area_type(destination) != SHIFT_FLOW_DOOR:
        raise ValueError("Final Door must be a Shift Door.")
    old_final_id = plan.final_door_work_area_id if plan else None
    old_home = home.work_area
    if created:
        plan = StaffingShiftFlowPlan(person=person, sort_start_work_area=old_home)
        db.session.add(plan)
    changed = created or old_final_id != destination.id
    editor_changes = {"shift_flow_final_door_work_area_id": destination.id}
    if changed:
        start = old_home
        if shift_work_area_type(start) == SHIFT_FLOW_DOOR and start.id == old_final_id:
            if plan.setup_work_area_id == old_final_id:
                plan.setup_work_area = destination
                editor_changes["shift_flow_setup_work_area_id"] = destination.id
            start = destination
        elif shift_work_area_type(start) == SHIFT_FLOW_BALLMAT:
            side_by_name = {_shift_flow_normalized_name(name): side
                            for side, _label, names in SHIFT_FLOW_COMPOSITE_SIDES for name in names}
            sides = {area.id: side_by_name.get(_shift_flow_normalized_name(area.name))
                     for area in allowed.values()}
            # A planned employee can be in Needs Assignment with no valid old
            # Final Door; in that case the canonical Ballmat Home supplies the
            # side for the same cross-side adjustment used by placed cards.
            source_side = sides.get(old_final_id) or next(
                (side for side, _label, _names in SHIFT_FLOW_COMPOSITE_SIDES
                 if side in old_home.name.casefold()), None)
            target_side = sides.get(destination.id)
            if source_side and target_side and source_side != target_side:
                issues = []
                start = _shift_flow_composite_area(list(allowed.values()), target_side, SHIFT_FLOW_BALLMAT, issues)
                if not start:
                    raise ValueError(" ".join(issues))
        if start.id != old_home.id:
            home.work_area = start
            plan.sort_start_work_area = start
            editor_changes["shift_flow_sort_start_work_area_id"] = start.id
        plan.final_door_work_area = destination
        units = dict(allowed)
        for assignment in assignments:
            area, seen = assignment.work_area, set()
            while area and area.id not in seen:
                seen.add(area.id)
                units[area.id] = area
                area = area.parent
        session = db.session()
        # The snapshot optimization applies only to existing plans.
        # Pending plans must go through the normal lifecycle validation.
        if not created:
            session.info["staffing_flow_move_snapshot"] = {
                "person": person, "plan": plan, "assignments": assignments, "units": units}
        # Preserve incomplete optional details for correction in the shared editor.
        session.info["staffing_final_door_only_plan"] = plan
        try:
            session.flush()
        finally:
            session.info.pop("staffing_flow_move_snapshot", None)
            session.info.pop("staffing_final_door_only_plan", None)
    def ballmat_side(area):
        name = area.name.casefold()
        return next((side for side, _label, _names in SHIFT_FLOW_COMPOSITE_SIDES
                     if shift_work_area_type(area) == SHIFT_FLOW_BALLMAT and side in name), None)
    card = {
        "person_id": person.id,
        "final_door_work_area_id": destination.id,
        "plan_version": shift_flow_revision(person, plan, home),
        "editor_changes": editor_changes,
        "previous_ballmat_side": ballmat_side(old_home),
        "ballmat_side": ballmat_side(home.work_area),
        **_shift_flow_roster_status(plan, home.work_area, set(allowed)),
    }
    return {
        "changed": changed,
        "created": created,
        "plan": plan,
        "version": card["plan_version"],
        "card": card,
    }


def move_shift_flow_phase_lane(
    person, phase, destination_id, selected_work_area, expected_version, transition=None
):
    """Move a complete plan within one editable Shift Flow board phase."""
    if phase == "final_door":
        return move_shift_flow_final_door(
            person, destination_id, selected_work_area, expected_version
        )
    if phase not in {"setup", "sort_start", "after_w1", "after_w2"}:
        raise ValueError("This Shift Flow phase cannot be changed by drag and drop.")

    plan, conflict = _locked_shift_flow_plan(person, expected_version)
    if conflict:
        return {"conflict": conflict}
    if not plan:
        raise ValueError("FLOW NOT SET employees cannot be moved by drag and drop.")

    allowed = {area.id: area for area in shift_flow_area_options(selected_work_area)}
    if phase in {"after_w1", "after_w2"}:
        return _move_shift_flow_wave_lane(
            plan, phase, destination_id, allowed, expected_version
        )
    if phase == "setup":
        if str(destination_id) == "NO SETUP":
            destination = None
        else:
            destination = _shift_flow_area(destination_id, allowed, "Setup Assignment")
            if shift_work_area_type(destination) not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT}:
                raise ValueError("Setup Assignment must be a Shift Door or Ballmat.")
        if plan.setup_work_area_id == getattr(destination, "id", None):
            return {"changed": False, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}
        plan.setup_work_area = destination
    else:
        destination = _shift_flow_area(destination_id, allowed, "Sort Start Work Area")
        destination_type = shift_work_area_type(destination)
        if destination_type not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE}:
            raise ValueError("Sort Start Work Area must be a Shift Door, Ballmat, or Discharge.")
        if plan.sort_start_work_area_id == destination.id:
            return {"changed": False, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}
        if destination_type == SHIFT_FLOW_BALLMAT:
            chosen_transition = str(transition or "").strip()
            if shift_work_area_type(plan.sort_start_work_area) == SHIFT_FLOW_BALLMAT and not chosen_transition:
                chosen_transition = str(plan.ballmat_transition or "")
            if chosen_transition not in {"1", "2", "3"}:
                raise ValueError("Ballmat Transition must be 1, 2, or 3.")
            plan.ballmat_transition = int(chosen_transition)
        else:
            plan.ballmat_transition = None
        plan.sort_start_work_area = destination

    _persist_flow_home(plan)
    return {"changed": True, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}


def _move_shift_flow_wave_lane(plan, phase, destination_id, allowed, expected_version):
    """Apply one deterministic first/second-wave board move to a complete plan."""
    destination = _shift_flow_area(destination_id, allowed, "Wave destination")
    configurations = {
        key: _shift_flow_composite_configuration(list(allowed.values()), key)
        for key, _label, _doors in SHIFT_FLOW_COMPOSITE_SIDES
    }
    door_sides = {
        door.id: side
        for side, configuration in configurations.items()
        for door in configuration["doors"]
    }
    ballmat_sides = {
        configuration["ballmat"].id: side
        for side, configuration in configurations.items()
        if configuration["ballmat"]
    }
    source = _shift_flow_phase_area(plan, phase)
    source_type = shift_work_area_type(source)
    destination_type = shift_work_area_type(destination)
    if source_type == SHIFT_FLOW_DISCHARGE:
        raise ValueError("Discharge cannot be changed through wave views.")

    if destination_type == SHIFT_FLOW_DOOR:
        side = door_sides.get(destination.id)
        if not side:
            raise ValueError("Wave Door destination must be a configured East or West Final Door.")
        if source_type != SHIFT_FLOW_BALLMAT:
            raise ValueError("Door-to-Door moves are managed in FINAL DOOR.")
        ballmat = configurations[side]["ballmat"]
        if not ballmat:
            raise ValueError(f"Configured {configurations[side]['side_label']} Ballmat was not found.")
        transition = 1 if phase == "after_w1" else 2
        changed = any((
            plan.final_door_work_area_id != destination.id,
            plan.sort_start_work_area_id != ballmat.id,
            plan.ballmat_transition != transition,
        ))
        if not changed:
            return {"changed": False, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}
        plan.final_door_work_area = destination
        plan.sort_start_work_area = ballmat
        plan.ballmat_transition = transition
    elif destination_type == SHIFT_FLOW_BALLMAT:
        if destination.id not in ballmat_sides:
            raise ValueError("Wave Ballmat destination must be the configured East or West Ballmat.")
        if source_type != SHIFT_FLOW_DOOR:
            raise ValueError("Only Door employees can remain on Ballmat through a wave view.")
        transition = 2 if phase == "after_w1" else 3
        changed = any((
            plan.sort_start_work_area_id != destination.id,
            plan.ballmat_transition != transition,
        ))
        if not changed:
            return {"changed": False, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}
        plan.sort_start_work_area = destination
        plan.ballmat_transition = transition
    else:
        raise ValueError("Wave destination must be a configured Door or Ballmat.")

    _persist_flow_home(plan)
    return {"changed": True, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}


def _validated_ballmat_transition(start, value):
    transition_value = str(value or "").strip()
    if shift_work_area_type(start) == SHIFT_FLOW_BALLMAT:
        if transition_value not in {"1", "2", "3"}:
            raise ValueError("Ballmat Transition must be 1, 2, or 3.")
        return int(transition_value)
    if transition_value:
        raise ValueError("Ballmat Transition is only used when Sort Start is Ballmat.")
    return None


def _shift_flow_area(value, allowed, label, optional=False):
    text = str(value or "").strip()
    if not text:
        if optional:
            return None
        raise ValueError(f"{label} is required for Shift Flow.")
    try:
        area = allowed.get(int(text))
    except (TypeError, ValueError):
        area = None
    if not area:
        raise ValueError(f"{label} must be a Shift Work Area.")
    return area


def _is_shift_work_area(area, by_id):
    department = by_id.get(area.parent_id)
    operation = by_id.get(getattr(department, "parent_id", None))
    sort = by_id.get(getattr(operation, "parent_id", None))
    return bool(
        area.unit_type == "work_area" and department and department.unit_type == "department"
        and operation and operation.unit_type == "operation" and sort and sort.unit_type == "sort"
        and department.name.strip().casefold() == "shift"
        and operation.name.strip().casefold() == "ramp"
        and sort.name.strip().casefold() == "night"
    )


SHIFT_FLOW_PHASES = (
    ("setup", "SETUP"),
    ("sort_start", "SORT START"),
    ("after_w1", "1ST WAVE"),
    ("after_w2", "2ND WAVE"),
    ("after_cleanup", "BALLMAT CLEANUP"),
    ("final_door", "FINAL DOOR"),
)

SHIFT_FLOW_COMPOSITE_SIDES = (
    ("west", "WEST", ("Door 34", "Door 32", "Door 29", "Door 26", "Door 24", "Door 21")),
    ("east", "EAST", ("Door 17", "Door 13", "Door 9", "Door 6", "Door 4", "Door 1")),
)
SHIFT_FLOW_COMPOSITE_BANDS = (
    ("at_door", "AT DOOR"),
    ("bm1", "BM1"),
    ("bm2", "BM2"),
    ("discharge", "DISCHARGE"),
    ("bm3", "BM3"),
)


def shift_flow_composite_side_options():
    return tuple((key, label) for key, label, _doors in SHIFT_FLOW_COMPOSITE_SIDES)


def _shift_flow_composite_configuration(shift_areas, side):
    """Resolve one fixed Final Door side from the real Shift area backbone."""
    configured = {key: (label, doors) for key, label, doors in SHIFT_FLOW_COMPOSITE_SIDES}
    side = side if side in configured else "east"
    label, expected_door_names = configured[side]
    exact_names = {
        _shift_flow_normalized_name(area.name): area
        for area in shift_areas
        if shift_work_area_type(area) == SHIFT_FLOW_DOOR
    }
    issues = []
    doors = []
    for name in expected_door_names:
        area = exact_names.get(_shift_flow_normalized_name(name))
        if area is None:
            issues.append(f"Configured {label} final door {name} was not found in Night / Ramp / Shift.")
        else:
            doors.append(area)

    ballmat = _shift_flow_composite_area(shift_areas, side, SHIFT_FLOW_BALLMAT, issues)
    discharges = [area for area in shift_areas if shift_work_area_type(area) == SHIFT_FLOW_DISCHARGE]
    discharge = discharges[0] if len(discharges) == 1 else None
    if len(discharges) != 1:
        issues.append("Configured Shift Discharge Work Area was not found or is ambiguous.")
    return {
        "side": side,
        "side_label": label,
        "doors": doors,
        "door_by_id": {door.id: door for door in doors},
        "ballmat": ballmat,
        "discharge": discharge,
        "issues": issues,
    }


def _shift_flow_composite_placement(
    plan, configurations, door_side_by_id, valid_setup_area_ids
):
    """Return a valid composite placement or a concise attention reason."""
    if not plan:
        return None, "FLOW NOT SET — plan required."
    if (
        plan.setup_work_area_id
        and plan.setup_work_area_id not in valid_setup_area_ids
    ):
        return None, "Setup Assignment is not a valid Shift Door or Ballmat."
    final_side = door_side_by_id.get(plan.final_door_work_area_id)
    if not final_side:
        return None, "Final Door is not a configured East/West final door."
    configuration = configurations[final_side]
    final_door = configuration["door_by_id"][plan.final_door_work_area_id]
    start = plan.sort_start_work_area
    if not start:
        return None, "Sort Start Work Area required."
    if plan.ballmat_transition not in {None, 1, 2, 3}:
        return None, "Ballmat Transition must be 1, 2, or 3."
    if start.id == final_door.id:
        if plan.ballmat_transition is None:
            return (final_side, final_door, "at_door"), None
        return None, "Ballmat Transition is only used when Sort Start is Ballmat."
    if configuration["ballmat"] and start.id == configuration["ballmat"].id:
        if plan.ballmat_transition in {1, 2, 3}:
            return (final_side, final_door, f"bm{plan.ballmat_transition}"), None
        return None, "Ballmat Transition must be 1, 2, or 3."
    if configuration["discharge"] and start.id == configuration["discharge"].id:
        if plan.ballmat_transition is None:
            return (final_side, final_door, "discharge"), None
        return None, "Ballmat Transition is only used when Sort Start is Ballmat."
    start_type = shift_work_area_type(start)
    if start_type == SHIFT_FLOW_BALLMAT:
        return None, "Sort Start Ballmat does not match the Final Door side."
    if start_type == SHIFT_FLOW_DOOR:
        return None, "Sort Start Door must match Final Door."
    return None, "Sort Start is not a valid Final Door flow location."


def shift_flow_final_door_composite(shift_areas, side="east", rows=()):
    """Build the fixed East/West Final Door planning matrix from real areas."""
    configurations = {
        key: _shift_flow_composite_configuration(shift_areas, key)
        for key, _label, _doors in SHIFT_FLOW_COMPOSITE_SIDES
    }
    configuration = configurations.get(side, configurations["east"])
    side = configuration["side"]
    label = configuration["side_label"]
    doors = configuration["doors"]
    issues = configuration["issues"]
    ballmat = configuration["ballmat"]
    discharge = configuration["discharge"]

    valid_setup_area_ids = {
        area.id
        for area in shift_areas
        if shift_work_area_type(area) in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT}
    }
    columns = []
    for door in doors:
        bands = []
        for key, band_label in SHIFT_FLOW_COMPOSITE_BANDS:
            bands.append({"key": key, "label": band_label, "rows": []})
        columns.append({"door": door, "bands": bands})
    cells = {
        (column["door"].id, band["key"]): band
        for column in columns for band in column["bands"]
    }
    door_side_by_id = {
        door.id: side_key
        for side_key, configured_side in configurations.items()
        for door in configured_side["doors"]
    }
    needs_attention = []
    opposite_side = []
    for row in rows:
        projected_row = {
            **row,
            "setup_assignment": shift_flow_setup_assignment_label(row["plan"]),
        }
        placement, reason = _shift_flow_composite_placement(
            row["plan"], configurations, door_side_by_id, valid_setup_area_ids
        )
        if reason:
            needs_attention.append({**projected_row, "attention_reason": reason})
            continue
        placement_side, door, band = placement
        if placement_side != side:
            opposite_side.append(projected_row)
            continue
        cells[(door.id, band)]["rows"].append(projected_row)
    for cell in cells.values():
        cell["rows"].sort(
            key=lambda row: (
                row["person"].last_name.casefold(),
                row["person"].first_name.casefold(),
            )
        )
    display_bands = []
    for band_key, band_label in SHIFT_FLOW_COMPOSITE_BANDS:
        band_columns = [
            {
                "door": column["door"],
                "rows": cells[(column["door"].id, band_key)]["rows"],
            }
            for column in columns
        ]
        occupied_row_count = max(
            (len(column["rows"]) for column in band_columns),
            default=0,
        )
        display_rows = []
        for row_index in range(occupied_row_count + 1):
            display_rows.append(
                {
                    "index": row_index,
                    "trailing": row_index == occupied_row_count,
                    "cells": [
                        {
                            "door": column["door"],
                            "row": (
                                column["rows"][row_index]
                                if row_index < len(column["rows"])
                                else None
                            ),
                        }
                        for column in band_columns
                    ],
                }
            )
        display_bands.append(
            {
                "key": band_key,
                "label": band_label,
                "occupied_row_count": occupied_row_count,
                "rows": display_rows,
            }
        )
    needs_attention.sort(
        key=lambda row: (
            row["person"].last_name.casefold(),
            row["person"].first_name.casefold(),
        )
    )
    placed_count = sum(len(cell["rows"]) for cell in cells.values())
    return {
        "side": side,
        "side_label": label,
        "sides": shift_flow_composite_side_options(),
        "doors": doors,
        "columns": columns,
        "bands": SHIFT_FLOW_COMPOSITE_BANDS,
        "display_bands": display_bands,
        "ballmat": ballmat,
        "discharge": discharge,
        "issues": issues,
        "needs_attention": needs_attention,
        "placed_count": placed_count,
        "opposite_side_count": len(opposite_side),
        "active_shift_count": len(rows),
        "accounted_count": placed_count + len(opposite_side) + len(needs_attention),
    }


def move_shift_flow_final_composite(
    person, final_door_id, band, selected_work_area, expected_version, *, complete_route=False, setup_mode="none"
):
    """Create, repair, or move a plan through one atomic composite-cell drop."""
    plan, conflict = _locked_shift_flow_plan(person, expected_version)
    if conflict:
        return {"conflict": conflict}
    created = plan is None
    if band not in {key for key, _label in SHIFT_FLOW_COMPOSITE_BANDS}:
        raise ValueError("Choose a valid Final Door flow band.")

    areas = shift_flow_area_options(selected_work_area)
    configurations = {
        side: _shift_flow_composite_configuration(areas, side)
        for side, _label, _doors in SHIFT_FLOW_COMPOSITE_SIDES
    }
    all_doors = {
        door.id: (side, door)
        for side, configuration in configurations.items()
        for door in configuration["doors"]
    }
    target = all_doors.get(_shift_flow_int(final_door_id))
    if not target:
        raise ValueError("Final Door must be one of the configured East or West doors.")
    side, final_door = target
    configuration = configurations[side]
    if configuration["issues"]:
        raise ValueError("Shift Flow composite configuration is incomplete.")
    if band in {"bm1", "bm2", "bm3"}:
        sort_start = configuration["ballmat"]
        transition = int(band[-1])
    elif band == "discharge":
        sort_start = configuration["discharge"]
        transition = None
    else:
        sort_start = final_door
        transition = None
    valid_setup_area_ids = {
        area.id
        for area in areas
        if shift_work_area_type(area) in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT}
    }
    standard_setup = None
    if complete_route:
        if setup_mode not in {"none", "door", "ballmat"}:
            raise ValueError("Choose a valid standard Setup location.")
        standard_setup = final_door if setup_mode == "door" else configuration["ballmat"] if setup_mode == "ballmat" else None
        if setup_mode != "none" and standard_setup is None:
            raise ValueError("The standard Setup location is unavailable.")
    setup_repaired = False
    if created:
        plan = StaffingShiftFlowPlan(person=person)
        db.session.add(plan)
    elif (
        plan.setup_work_area_id
        and plan.setup_work_area_id not in valid_setup_area_ids
    ):
        # Repair invalid legacy setup data without inventing a location.
        plan.setup_work_area = None
        setup_repaired = True

    if complete_route:
        setup_repaired = plan.setup_work_area_id != getattr(standard_setup, "id", None)
        plan.setup_work_area = standard_setup

    changed = any((
        created,
        setup_repaired,
        plan.final_door_work_area_id != final_door.id,
        plan.sort_start_work_area_id != sort_start.id,
        plan.ballmat_transition != transition,
    ))
    if not changed:
        return {"changed": False, "plan": plan, "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person))}
    plan.final_door_work_area = final_door
    plan.sort_start_work_area = sort_start
    plan.ballmat_transition = transition
    _persist_flow_home(plan)
    return {
        "changed": True,
        "created": created,
        "plan": plan,
        "version": shift_flow_revision(plan.person, plan, assignment_service.shift_home(plan.person)),
    }


def _shift_flow_composite_area(areas, side, area_type, issues):
    matches = [
        area for area in areas
        if shift_work_area_type(area) == area_type and side in area.name.casefold()
    ]
    if len(matches) == 1:
        return matches[0]
    issues.append(f"Configured {side.title()} Ballmat Work Area was not found or is ambiguous.")
    return None


def _shift_flow_composite_band(plan, final_door, ballmat, discharge):
    if final_door and plan.sort_start_work_area_id == final_door.id and plan.ballmat_transition is None:
        return "at_door"
    if ballmat and plan.sort_start_work_area_id == ballmat.id and plan.ballmat_transition in {1, 2, 3}:
        return f"bm{plan.ballmat_transition}"
    if discharge and plan.sort_start_work_area_id == discharge.id and plan.ballmat_transition is None:
        return "discharge"
    return None


def _shift_flow_normalized_name(name):
    return " ".join(str(name or "").split()).casefold()


def _shift_flow_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def shift_flow_board_lanes(phase, shift_areas):
    """Build the stable Shift Flow lane backbone before projecting people into it."""
    phase = phase if phase in {item[0] for item in SHIFT_FLOW_PHASES} else "final_door"
    ordered = sorted(
        shift_areas,
        key=lambda area: (area.display_order or 0, area.name.casefold(), area.id),
    )
    areas_by_type = {
        area_type: [area for area in ordered if shift_work_area_type(area) == area_type]
        for area_type in (SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE)
    }

    def lane(area, lane_type):
        return {
            "id": area.id,
            "area": area,
            "work_area": area if isinstance(area.id, int) else None,
            "lane_type": lane_type,
            "rows": [],
        }

    lanes = []
    if phase == "setup":
        lanes.append(lane(_shift_flow_virtual_area("NO SETUP"), "No Setup"))
        lanes.extend(lane(area, SHIFT_FLOW_DOOR) for area in areas_by_type[SHIFT_FLOW_DOOR])
        lanes.extend(lane(area, SHIFT_FLOW_BALLMAT) for area in areas_by_type[SHIFT_FLOW_BALLMAT])
    elif phase in {"sort_start", "after_w1", "after_w2"}:
        lanes.extend(lane(area, SHIFT_FLOW_DOOR) for area in areas_by_type[SHIFT_FLOW_DOOR])
        lanes.extend(lane(area, SHIFT_FLOW_BALLMAT) for area in areas_by_type[SHIFT_FLOW_BALLMAT])
        lanes.extend(lane(area, SHIFT_FLOW_DISCHARGE) for area in areas_by_type[SHIFT_FLOW_DISCHARGE])
    elif phase == "after_cleanup":
        lanes.extend(lane(area, SHIFT_FLOW_DOOR) for area in areas_by_type[SHIFT_FLOW_DOOR])
        lanes.extend(lane(area, SHIFT_FLOW_DISCHARGE) for area in areas_by_type[SHIFT_FLOW_DISCHARGE])
    else:
        lanes.extend(lane(area, SHIFT_FLOW_DOOR) for area in areas_by_type[SHIFT_FLOW_DOOR])
    lanes.append(lane(_shift_flow_virtual_area("FLOW NOT SET"), "Flow Not Set"))
    return lanes


def shift_flow_context(phase="final_door", side="east"):
    phase = phase if phase in {item[0] for item in SHIFT_FLOW_PHASES} else "final_door"
    units = StaffingUnit.query.filter_by(active=True).all()
    by_id = {unit.id: unit for unit in units}
    shift_areas = [unit for unit in units if _is_shift_work_area(unit, by_id)]
    shift_area_ids = {unit.id for unit in shift_areas}
    assignments = (
        StaffingWorkAssignment.query.options(
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.setup_work_area),
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.sort_start_work_area),
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.final_door_work_area),
            joinedload(StaffingWorkAssignment.work_area),
        )
        .filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(shift_area_ids or {-1}),
            StaffingWorkAssignment.person.has(StaffingPerson.active.is_(True)),
        )
        .all()
    )
    groups = shift_flow_board_lanes(phase, shift_areas)
    groups_by_id = {group["id"]: group for group in groups}
    flow_not_set = groups_by_id["FLOW NOT SET"]
    seen_people = set()
    for assignment in assignments:
        person = assignment.person
        if person.id in seen_people or person.classification not in NON_MANAGEMENT_CLASSIFICATIONS:
            continue
        seen_people.add(person.id)
        plan = person.shift_flow_plan
        if not plan:
            target = groups_by_id.get(assignment.work_area_unit_id, flow_not_set) if phase == "sort_start" else flow_not_set
            target["rows"].append(
                {"person": person, "plan": None, "assignment": assignment, "shorthand": ""}
            )
            continue
        location = _shift_flow_phase_area(plan, phase)
        group = groups_by_id.get(getattr(location, "id", None), flow_not_set)
        group["rows"].append(
            {"person": person, "plan": plan, "assignment": assignment,
             "shorthand": shift_flow_shorthand(plan)}
        )
    for group in groups:
        group["rows"].sort(key=lambda row: (row["person"].last_name.casefold(), row["person"].first_name.casefold()))
    rows = [row for group in groups for row in group["rows"]]
    for row in rows:
        row["version"] = shift_flow_revision(row["person"], row["plan"], row["assignment"])
    flow_map = _shift_flow_map(rows, shift_areas)
    final_composite = (
        shift_flow_final_door_composite(shift_areas, side, rows)
        if phase == "final_door" else None
    )
    return {
        "phase": phase,
        "phases": SHIFT_FLOW_PHASES,
        "groups": groups,
        "planned_count": sum(
            1 for group in groups for row in group["rows"] if row["plan"] is not None
        ),
        "unplanned": flow_not_set["rows"],
        "rows": rows,
        "final_composite": final_composite,
        "shift_area_ids": shift_area_ids,
        "flow_map": flow_map,
    }


def _shift_flow_map(rows, areas):
    configurations = {side: _shift_flow_composite_configuration(areas, side)
                      for side, _label, _doors in SHIFT_FLOW_COMPOSITE_SIDES}
    side_by_area = {door.id: side for side, config in configurations.items() for door in config["doors"]}
    side_by_area.update({config["ballmat"].id: side for side, config in configurations.items() if config["ballmat"]})
    for row in rows:
        plan, home = row["plan"], row["assignment"].work_area
        final_side = side_by_area.get(getattr(plan, "final_door_work_area_id", None))
        config = configurations.get(final_side, {})
        standard_setups = {None, home.id, getattr(config.get("ballmat"), "id", None), getattr(plan, "final_door_work_area_id", None)}
        has_flow = bool(plan and any((plan.setup_work_area_id, plan.ballmat_transition, plan.final_door_work_area_id)))
        standard_band = _shift_flow_composite_band(plan, plan.final_door_work_area,
            config.get("ballmat"), config.get("discharge")) if plan and final_side else None
        row["custom"] = has_flow and (standard_band is None or plan.setup_work_area_id not in standard_setups)
        if not has_flow:
            row["shorthand"] = ""
        row["home"] = home
        row["locations"] = {phase: (home if phase == "sort_start" else _shift_flow_phase_area(plan, phase) if plan else None)
                            for phase, _ in SHIFT_FLOW_PHASES}
    phases = []
    for phase, label in SHIFT_FLOW_PHASES:
        locations = []
        for area in areas:
            members = [row for row in rows if getattr(row["locations"][phase], "id", None) == area.id]
            if shift_work_area_type(area) == SHIFT_FLOW_DISCHARGE and not members and phase != "sort_start":
                continue
            if members or shift_work_area_type(area) in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE}:
                locations.append({"area": area, "side": side_by_area.get(area.id, "shared"), "rows": members,
                                  "count": len({row["person"].id for row in members})})
        door_order = {door.id: index for config in configurations.values()
                      for index, door in enumerate(config["doors"])}
        locations.sort(key=lambda location: (location["area"].id in door_order,
                                            door_order.get(location["area"].id, 0)))
        phases.append({"key": phase, "label": label, "locations": locations})
    matrix = _shift_flow_staffing_matrix(rows, areas, configurations)
    return {"phases": phases, "configurations": configurations, "staffing_matrix": matrix,
            "door_roster": _shift_flow_door_roster(matrix),
            "route_grid": _shift_flow_route_grid(matrix, configurations),
            "count": len(matrix["rows"])}


def _shift_flow_roster_status(plan, home, allowed_ids):
    """Classify existing flow fields; a different Final Door is not an error."""
    final_id = getattr(plan, "final_door_work_area_id", None)
    transition = getattr(plan, "ballmat_transition", None)
    home_type = shift_work_area_type(home)
    color = ""
    if home_type == SHIFT_FLOW_DISCHARGE:
        color = "discharge"
    elif home and final_id and home.id == final_id:
        color = "at-door"
    elif home_type == SHIFT_FLOW_BALLMAT:
        color = {1: "wave-1", 2: "wave-2", 3: "cleanup"}.get(transition, "")

    issues = []
    if not home or home.id not in allowed_ids or home_type not in {
        SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE
    }:
        issues.append("Start Area is missing or invalid.")
    if not plan:
        issues.append("Shift Flow plan is missing.")
    else:
        if not final_id or final_id not in allowed_ids or shift_work_area_type(plan.final_door_work_area) != SHIFT_FLOW_DOOR:
            issues.append("Final Door is missing or invalid.")
        # No Setup is an explicit, supported choice, not missing information.
        if plan.setup_work_area_id and (plan.setup_work_area_id not in allowed_ids or
                shift_work_area_type(plan.setup_work_area) not in {SHIFT_FLOW_DOOR, SHIFT_FLOW_BALLMAT}):
            issues.append("Setup Area is invalid.")
        if home_type == SHIFT_FLOW_BALLMAT and transition not in {1, 2, 3}:
            issues.append("Ballmat wave / cleanup transition is missing or invalid.")
        elif home_type != SHIFT_FLOW_BALLMAT and transition is not None:
            issues.append("Ballmat transition does not match Start Area.")
    setup_type = ({SHIFT_FLOW_DOOR: "door", SHIFT_FLOW_BALLMAT: "ballmat"}.get(
        shift_work_area_type(plan.setup_work_area), "") if plan and plan.setup_work_area_id else "")
    return {"flow_color": color, "flow_warning": " ".join(issues) if final_id else "",
            "has_setup": bool(plan and plan.setup_work_area_id), "setup_type": setup_type}


def _shift_flow_door_roster(matrix):
    """Group final plans; start-area membership comes only from active Home assignments."""
    columns = [{"id": column["id"], "label": column["label"], "side": column["side"],
                "rows": [], "ballmat_rows": []} for column in matrix["columns"]]
    by_id = {column["id"]: column for column in columns if column["id"] is not None}
    needs_assignment = []
    unassigned = []
    discharge_rows = []
    ballmat_sides = {"west": [], "east": []}
    for row in matrix["rows"]:
        home = row["assignment"].work_area
        home_type = shift_work_area_type(home)
        if home_type == SHIFT_FLOW_DISCHARGE:
            discharge_rows.append(row)
        elif home_type == SHIFT_FLOW_BALLMAT:
            home_label = _shift_flow_area_short_label(home)
            if home_label in ("WBM", "EBM"):
                ballmat_sides["west" if home_label == "WBM" else "east"].append(row)
        column = by_id.get(getattr(row["plan"], "final_door_work_area_id", None))
        if column is None:
            needs_assignment.append(row)
            continue
        column["rows"].append(row)
        if home_type == SHIFT_FLOW_BALLMAT:
            column["ballmat_rows"].append(row)
    name_key = lambda row: (
        row["person"].last_name.casefold(),
        row["person"].first_name.casefold(),
        row["person"].id,
    )
    for column in columns:
        column["rows"].sort(key=lambda row: (
            SHIFT_FLOW_ROSTER_COLOR_ORDER.get(row["flow_color"], 5), *name_key(row)))
        column["ballmat_rows"].sort(key=name_key)
    for rows in ballmat_sides.values():
        rows.sort(key=name_key)
    discharge_rows.sort(key=name_key)
    needs_assignment.sort(key=name_key)
    unassigned.sort(key=name_key)
    return {"columns": columns, "needs_assignment": needs_assignment,
            "unassigned": unassigned, "warnings": matrix["warnings"],
            "count": sum(len(column["rows"]) for column in columns),
            "ballmat_count": sum(len(rows) for rows in ballmat_sides.values()),
            "ballmat_side_counts": {side: len(rows) for side, rows in ballmat_sides.items()},
            "ballmat_sides": ballmat_sides,
            "discharge_rows": discharge_rows, "discharge_count": len(discharge_rows)}


def _shift_flow_route_grid(matrix, configurations):
    """Presentation only: bundle identical canonical journeys, without reprojecting plans."""
    columns = [{"key": "none", "label": "NO SETUP", "side": "shared"},
               {"key": "unset", "label": "NOT SET", "side": "shared"}]
    seen = set()
    def add(area, side, label=None):
        if area and area.id not in seen:
            seen.add(area.id)
            columns.append({"key": str(area.id), "label": label or area.name, "side": side})
    for side, config in configurations.items():
        add(config.get("ballmat"), side, "BALLMAT")
        for door in matrix["columns"]:
            if door["side"] == side:
                if door["area"]:
                    add(door["area"], side, door["label"])
                else:
                    columns.append({"key": "missing-" + door["label"], "label": door["label"], "side": side})
        add(config.get("discharge"), "shared", "DISCHARGE")
    paths = {}
    for entry in matrix["rows"]:
        points = []
        for phase, _ in SHIFT_FLOW_PHASES:
            area = entry["locations"][phase]
            key = str(area.id) if area and isinstance(area.id, int) else "none" if area else "unset"
            if key not in ("none", "unset"):
                add(area, "shared")
            points.append({"column": key, "label": area.name if area else "Not set"})
        signature = tuple(point["column"] for point in points)
        paths.setdefault(signature, {"points": points, "people": []})["people"].append(entry)
    order = {column["key"]: index for index, column in enumerate(columns)}
    routes = []
    for index, signature in enumerate(sorted(paths, key=lambda keys: tuple(order[key] for key in reversed(keys))), 1):
        path = paths[signature]
        for entry in path["people"]:
            entry["route_key"] = str(index)
        routes.append({"key": str(index), "points": path["points"], "count": len(path["people"])})
    return {"columns": columns, "routes": routes,
            "phases": [{"key": key, "label": "SORT START / HOME" if key == "sort_start" else label}
                       for key, label in SHIFT_FLOW_PHASES]}


def _shift_flow_staffing_matrix(rows, areas, configurations):
    """Read-only final-door grouping of already-loaded canonical phase projections."""
    unique = {}
    for row in sorted(rows, key=lambda row: (row["person"].last_name.casefold(),
            row["person"].first_name.casefold(), row["person"].id, row["assignment"].id)):
        unique.setdefault(row["person"].id, row)
    names = {}
    for area in areas:
        if shift_work_area_type(area) == SHIFT_FLOW_DOOR:
            names.setdefault(_shift_flow_normalized_name(area.name), []).append(area)
    warnings = list(dict.fromkeys(issue for config in configurations.values() for issue in config["issues"]))
    columns = []
    for side, _, door_names in SHIFT_FLOW_COMPOSITE_SIDES:
        for name in door_names:
            matches = names.get(_shift_flow_normalized_name(name), [])
            area = matches[0] if len(matches) == 1 else None
            if len(matches) > 1:
                warnings.append(f"Configured {side.upper()} final door {name} is ambiguous in Night / Ramp / Shift.")
            columns.append({"label": name.replace("Door ", "D"), "side": side, "area": area,
                            "id": area.id if area else None, "total": 0,
                            "counts": {phase: 0 for phase, _ in SHIFT_FLOW_PHASES}})
    by_id = {column["id"]: column for column in columns if column["id"] is not None}
    bands = [{"key": key, "label": label, "cells": [[] for _ in columns]} for key, label in (
        ("at_door", "DOOR AT SORT START"), ("bm1", "BALLMAT → 1ST WAVE"),
        ("bm2", "BALLMAT → 2ND WAVE"), ("bm3", "BALLMAT → CLEANUP"),
        ("discharge", "DISCHARGE"), ("custom", "OTHER / CUSTOM"))]
    by_band = {band["key"]: band for band in bands}
    column_index = {column["id"]: index for index, column in enumerate(columns) if column["id"] is not None}
    entries, needs_assignment = [], []
    allowed_ids = {area.id for area in areas}
    for row in unique.values():
        plan, home = row["plan"], row["home"]
        final_id = getattr(plan, "final_door_work_area_id", None)
        column = by_id.get(final_id)
        entry = {**row, "setup_label": ("Not set" if not plan else
            "No Setup" if plan.setup_work_area_id is None else
            plan.setup_work_area.name if plan.setup_work_area else "Not set"),
            "start_label": home.name if home else "Not set", "final_side": column["side"] if column else "",
            "reason": None, **_shift_flow_roster_status(plan, home, allowed_ids)}
        entries.append(entry)
        # Physical planned counts include every eligible employee, even custom
        # routes whose current location differs from their eventual final door.
        for phase, location in row["locations"].items():
            located_column = by_id.get(getattr(location, "id", None))
            if located_column is not None:
                located_column["counts"][phase] += 1
        if column is None:
            final = plan.final_door_work_area if plan else None
            if not plan:
                entry["reason"] = "Final Door not set — flow plan required."
            elif not final_id:
                entry["reason"] = "Final Door not set."
            elif final is None:
                entry["reason"] = "Final Door work area no longer exists."
            elif not final.active:
                entry["reason"] = f"Final Door {final.name} is inactive."
            elif len(names.get(_shift_flow_normalized_name(final.name), [])) > 1:
                entry["reason"] = f"Final Door {final.name} is ambiguous in Shift configuration."
            else:
                entry["reason"] = f"Final Door {final.name} is outside the configured East/West doors."
            needs_assignment.append(entry)
            continue
        column["total"] += 1
        start_type = shift_work_area_type(home)
        transition = plan.ballmat_transition
        if home.id == final_id and transition is None:
            band = "at_door"
        elif start_type == SHIFT_FLOW_BALLMAT and transition in {1, 2, 3}:
            band = f"bm{transition}"
        elif start_type == SHIFT_FLOW_DISCHARGE and transition is None:
            band = "discharge"
        else:
            band = "custom"
            if start_type == SHIFT_FLOW_BALLMAT and transition is None:
                entry["reason"] = "Ballmat transition not set."
        by_band[band]["cells"][column_index[final_id]].append(entry)
    bands = [band for band in bands if band["key"] not in {"discharge", "custom"} or any(band["cells"])]
    return {"columns": columns, "bands": bands, "rows": entries,
            "needs_assignment": needs_assignment, "warnings": warnings}


def _shift_flow_phase_area(plan, phase):
    if phase == "final_door":
        return plan.final_door_work_area
    if phase == "setup":
        return plan.setup_work_area or _shift_flow_virtual_area("NO SETUP")
    if phase == "sort_start":
        return plan.sort_start_work_area
    start_type = shift_work_area_type(plan.sort_start_work_area)
    if start_type == SHIFT_FLOW_BALLMAT:
        if phase == "after_w1" and plan.ballmat_transition == 1:
            return plan.final_door_work_area
        if phase == "after_w2" and plan.ballmat_transition in {1, 2}:
            return plan.final_door_work_area
        if phase == "after_cleanup" and plan.ballmat_transition:
            return plan.final_door_work_area
    return plan.sort_start_work_area


def _shift_flow_virtual_area(name):
    return type("ShiftFlowVirtualArea", (), {"id": name, "name": name, "display_order": -1})()


def _shift_flow_area_short_label(area):
    name = (getattr(area, "name", "") or "").strip()
    lowered = name.casefold()
    if "west ballmat" in lowered or lowered == "wbm":
        return "WBM"
    if "east ballmat" in lowered or lowered == "ebm":
        return "EBM"
    if "discharge" in lowered:
        return "DIS"
    match = re.search(r"door\s*(\d+)", name, re.I)
    return f"D{match.group(1)}" if match else name


def shift_flow_setup_assignment_label(plan):
    """Show the exact independent Setup Assignment used by one plan."""
    if not plan or not plan.setup_work_area_id:
        return "NO SETUP"
    if not plan.setup_work_area:
        return f"SET UNKNOWN #{plan.setup_work_area_id}"
    return f"SET {_shift_flow_area_short_label(plan.setup_work_area)}"


def shift_flow_shorthand(plan):
    setup = "-" if not plan.setup_work_area else shift_work_area_type(plan.setup_work_area)[0].lower()
    start_type = shift_work_area_type(plan.sort_start_work_area)
    if start_type == SHIFT_FLOW_DOOR:
        return f"{setup} DOR"
    if start_type == SHIFT_FLOW_BALLMAT:
        return f"{setup} BM{plan.ballmat_transition}"
    return f"{setup} DSC"


def classification_choices():
    return [(value, CLASSIFICATION_LABELS[value]) for value in STAFFING_CLASSIFICATIONS]


def is_seasonal_classification(classification):
    return str(classification or "").strip().casefold() == SEASONAL_CLASSIFICATION


def union_classification_group(classification):
    normalized = str(classification or "").strip().casefold()
    if normalized in PT_UNION_CLASSIFICATIONS:
        return "part_time"
    if normalized in FT_UNION_CLASSIFICATIONS:
        return "full_time"
    return None


def is_domiciled_ft_union_classification(classification):
    return (
        str(classification or "").strip().casefold()
        in DOMICILED_FT_UNION_CLASSIFICATIONS
    )


def is_non_domiciled_ft_union_classification(classification):
    return (
        str(classification or "").strip().casefold()
        in NON_DOMICILED_FT_UNION_CLASSIFICATIONS
    )


def is_management_classification(classification):
    return (
        str(classification or "").strip().casefold()
        in MANAGEMENT_CLASSIFICATIONS
    )


def classification_is_account_eligible(classification):
    normalized = str(classification or "").strip().casefold()
    return bool(
        normalized in STAFFING_DATABASE_CLASSIFICATIONS
        and normalized != SEASONAL_CLASSIFICATION
    )


def employee_status_choices():
    return [(value, EMPLOYEE_STATUS_LABELS[value]) for value in STAFFING_EMPLOYEE_STATUSES]


def attendance_status_choices():
    return [
        (value, ATTENDANCE_STATUS_LABELS[value])
        for value in STAFFING_DAILY_ATTENDANCE_WRITABLE_STATUSES
    ]


def attendance_staffing_counts(scope, operation, *, group_by_person_id=None):
    """Count active payroll staff and canonical attendance for one sort scope.

    ``group_by_person_id`` is an already-loaded mapping for a future view's
    staffing grouping (for example, Shift Flow final-door IDs).  It never
    changes which attendance record is read or its attendance location.
    """
    hierarchy = _daily_attendance_hierarchy()
    staffing_sort = _staffing_sort_for_operation(operation, hierarchy)
    selected_scope = staffing_sort
    if scope is not None:
        selected_scope = hierarchy["by_id"].get(getattr(scope, "id", None))
        if selected_scope is None:
            raise ValueError("The supplied staffing scope is unavailable.")
    if not _unit_belongs_to_staffing_sort(
        selected_scope,
        staffing_sort,
        hierarchy,
    ):
        raise ValueError(
            "The supplied staffing scope does not belong to the operation sort."
        )

    assignments = _attendance_count_assignments(
        selected_scope,
        staffing_sort,
        hierarchy,
    )
    records = _daily_attendance_records(
        [assignment.person_id for assignment in assignments],
        operation,
        staffing_sort,
    )
    totals = _attendance_staffing_count_totals(assignments, records)
    groups = {}
    if group_by_person_id is not None:
        assignments_by_group = {}
        for assignment in assignments:
            group_key = group_by_person_id.get(assignment.person_id)
            if group_key is None:
                continue
            assignments_by_group.setdefault(group_key, []).append(assignment)
        groups = {
            group_key: _attendance_staffing_count_totals(
                group_assignments,
                records,
            )
            for group_key, group_assignments in assignments_by_group.items()
        }
    return {
        **totals,
        "scope": selected_scope,
        "staffing_sort": staffing_sort,
        "groups": groups,
    }


def shift_staffing_stats_context(selected_operation_id=None):
    """One canonical Night / Ramp / Shift attendance rollup for Sektor + Ermac."""
    current = current_night_attendance_operation()
    operation_choices = node_attendance_operations(current=current)
    operation = current
    if selected_operation_id:
        operation = next(
            (
                item
                for item in operation_choices
                if str(item.id) == str(selected_operation_id)
            ),
            None,
        )
        if operation is None:
            from werkzeug.exceptions import BadRequest

            raise BadRequest(
                "Choose an active or completed Night Sort in the current week."
            )
    elif operation is None:
        operation = next(iter(operation_choices), None)

    empty_counts = _attendance_staffing_count_totals()
    empty_nodes = {
        "sektor": {"key": "sektor", "label": "SEKTOR", "counts": empty_counts, "areas": ()},
        "ermac": {"key": "ermac", "label": "ERMAC", "counts": empty_counts, "areas": ()},
    }
    if operation is None:
        return {
            "operation": None,
            "operation_choices": operation_choices,
            "staffing_sort": None,
            "status_items": SHIFT_STAFFING_STATS_STATUS_ITEMS,
            "total": empty_counts,
            "nodes": empty_nodes,
        }

    hierarchy = _daily_attendance_hierarchy()
    staffing_sort = _staffing_sort_for_operation(operation, hierarchy)
    area_node = {}
    shift_areas = []
    for area in hierarchy["units"]:
        if not _is_shift_work_area(area, hierarchy["by_id"]):
            continue
        area_type = shift_work_area_type(area)
        if area_type in {SHIFT_FLOW_BALLMAT, SHIFT_FLOW_DISCHARGE}:
            node_key = "sektor"
        elif area_type == SHIFT_FLOW_DOOR:
            node_key = "ermac"
        else:
            continue
        area_node[area.id] = node_key
        shift_areas.append(area)

    shift_areas.sort(
        key=lambda area: (
            0 if area_node[area.id] == "sektor" else 1,
            area.display_order,
            area.name.casefold(),
            area.id,
        )
    )
    shift_area_ids = set(area_node)
    assignments = []
    if shift_area_ids:
        assignments = (
            StaffingWorkAssignment.query.options(
                joinedload(StaffingWorkAssignment.person),
                joinedload(StaffingWorkAssignment.work_area),
            )
            .join(StaffingPerson)
            .filter(
                StaffingWorkAssignment.active.is_(True),
                StaffingWorkAssignment.work_area_unit_id.in_(shift_area_ids),
                StaffingPerson.active.is_(True),
            )
            .order_by(
                StaffingPerson.last_name,
                StaffingPerson.first_name,
                StaffingPerson.id,
                StaffingWorkAssignment.id,
            )
            .all()
        )

    unique_assignments = {}
    for assignment in assignments:
        unique_assignments.setdefault(assignment.person_id, assignment)
    assignments = list(unique_assignments.values())

    records = _daily_attendance_records(
        [assignment.person_id for assignment in assignments],
        operation,
        staffing_sort,
    )
    assignments_by_area = {area.id: [] for area in shift_areas}
    assignments_by_node = {"sektor": [], "ermac": []}
    for assignment in assignments:
        if assignment.work_area_unit_id not in assignments_by_area:
            continue
        assignments_by_area[assignment.work_area_unit_id].append(assignment)
        assignments_by_node[area_node[assignment.work_area_unit_id]].append(assignment)

    nodes = {}
    for node_key, label in (("sektor", "SEKTOR"), ("ermac", "ERMAC")):
        nodes[node_key] = {
            "key": node_key,
            "label": label,
            "counts": _attendance_staffing_count_totals(
                assignments_by_node[node_key], records
            ),
            "areas": tuple(
                {
                    "id": area.id,
                    "label": area.name,
                    "counts": _attendance_staffing_count_totals(
                        assignments_by_area[area.id], records
                    ),
                }
                for area in shift_areas
                if area_node[area.id] == node_key
            ),
        }

    return {
        "operation": operation,
        "operation_choices": operation_choices,
        "staffing_sort": staffing_sort,
        "status_items": SHIFT_STAFFING_STATS_STATUS_ITEMS,
        "total": _attendance_staffing_count_totals(assignments, records),
        "nodes": nodes,
    }


def attendance_operation_department_counts(operation, *, include_moved_marks=False):
    """Bulk-build the existing attendance counts for all Operation/Department scopes."""
    hierarchy = _daily_attendance_hierarchy()
    staffing_sort = _staffing_sort_for_operation(operation, hierarchy)
    scope_units = [
        unit
        for unit in hierarchy["units"]
        if unit.unit_type in {"operation", "department"}
        and _unit_belongs_to_staffing_sort(unit, staffing_sort, hierarchy)
    ]
    assignments = _attendance_count_assignments(
        staffing_sort,
        staffing_sort,
        hierarchy,
    )
    records = _daily_attendance_records(
        [assignment.person_id for assignment in assignments],
        operation,
        staffing_sort,
    )
    # A person can have multiple active work areas within the same scope.
    assignments_by_scope = {(unit.unit_type, unit.id): {} for unit in scope_units}
    for assignment in assignments:
        work_area = hierarchy["by_id"].get(assignment.work_area_unit_id)
        department, operation_unit, _row_sort = _daily_attendance_placement(
            work_area,
            hierarchy,
        )
        if operation_unit:
            assignments_by_scope[("operation", operation_unit.id)][assignment.person_id] = assignment
        if department:
            assignments_by_scope[("department", department.id)][assignment.person_id] = assignment

    return {
        "staffing_sort": staffing_sort,
        "scopes": tuple(
            {
                "scope": unit,
                **({"moved_marks": tuple(
                    mark.id for pid in assignments_by_scope[(unit.unit_type, unit.id)]
                    if (mark := records.get(pid)) and mark.status == "here"
                    and mark.department_unit_id != unit.id
                )} if include_moved_marks and unit.unit_type == "department" else {}),
                **_attendance_staffing_count_totals(
                    assignments_by_scope[(unit.unit_type, unit.id)].values(),
                    records,
                ),
            }
            for unit in scope_units
        ),
    }


def operational_flow_shorthand(plan):
    """Compact read-only Shift Flow notation for operational staffing screens."""
    if not plan:
        return "FLOW NOT SET"

    parts = []
    if plan.setup_work_area:
        parts.append(f"SET {_shift_flow_area_short_label(plan.setup_work_area)}")
    parts.append(_shift_flow_area_short_label(plan.sort_start_work_area))
    if plan.ballmat_transition:
        parts.append(f"W{plan.ballmat_transition}")
    if (
        plan.final_door_work_area
        and (
            plan.final_door_work_area_id != plan.sort_start_work_area_id
            or plan.ballmat_transition
        )
    ):
        parts.append(_shift_flow_area_short_label(plan.final_door_work_area))
    return " → ".join(parts)


def operational_manage_employees_context(sort_start_area_ids, *, later_final_area_ids=(), scope_candidates=False, allow_roster_without_operation=False, home_only=False, reports_to_person_id=None, home_ownership=False, selected_operation_id=None, allow_completed=False):
    """Read current attendance, or an explicitly opted-in persistent roster."""
    operation = current_night_attendance_operation()
    operation_choices = []
    if allow_completed:
        operation_choices = node_attendance_operations(current=operation)
        if selected_operation_id:
            operation = next((item for item in operation_choices if str(item.id) == str(selected_operation_id)), None)
            if operation is None:
                from werkzeug.exceptions import BadRequest
                raise BadRequest("Choose an active or completed Night Sort in the current week.")
        elif not operation:
            operation = next(iter(operation_choices), None)
    if not operation and not allow_roster_without_operation:
        return {
            "operation": None,
            "here": [],
            "coming": [],
            "counts": _attendance_staffing_count_totals(),
            "status_choices": attendance_status_choices(),
        }
    hierarchy = _daily_attendance_hierarchy()
    staffing_sort = _staffing_sort_for_operation(operation, hierarchy) if operation else None
    start_ids = _operational_area_id_set(sort_start_area_ids)
    later_ids = _operational_area_id_set(later_final_area_ids)
    shift_area_ids = {
        unit.id for unit in hierarchy["units"] if _is_shift_work_area(unit, hierarchy["by_id"])
    }
    assignment_query = (
        StaffingWorkAssignment.query.options(
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.setup_work_area),
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.sort_start_work_area),
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.final_door_work_area),
            joinedload(StaffingWorkAssignment.work_area),
        )
        .join(StaffingPerson)
        .filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(shift_area_ids or {-1}),
            StaffingPerson.active.is_(True),
        )
        .order_by(StaffingPerson.last_name, StaffingPerson.first_name, StaffingPerson.id)
    )
    if home_only:
        assignment_query = assignment_query.filter(StaffingWorkAssignment.work_area_unit_id.in_(start_ids))
    if reports_to_person_id is not None:
        assignment_query = assignment_query.filter(StaffingPerson.id.in_(
            select(StaffingReportingRelationship.person_id).where(
                StaffingReportingRelationship.active.is_(True),
                StaffingReportingRelationship.reports_to_person_id == reports_to_person_id,
            )
        ))
    if not operation:
        # Persistent assignment/plan truth only: never consult old attendance
        # to present an off-sort roster or fabricate an attendance status.
        assignment_query = assignment_query.filter(or_(
            StaffingWorkAssignment.work_area_unit_id.in_(start_ids),
            StaffingPerson.shift_flow_plan.has(or_(
                StaffingShiftFlowPlan.sort_start_work_area_id.in_(start_ids),
                StaffingShiftFlowPlan.final_door_work_area_id.in_(later_ids),
            )),
        ))
    elif scope_candidates:
        # Candidate superset only: the existing effective-area logic below
        # still resolves attendance overrides and HERE precedence over COMING.
        # Keep legacy NULL-operation attendance within the same sort/date.
        attendance_candidates = select(StaffingDailyAttendance.person_id).where(
            StaffingDailyAttendance.attendance_date == operation.sort_date,
            StaffingDailyAttendance.sort_unit_id == staffing_sort.id,
            or_(StaffingDailyAttendance.sort_date_operation_id == operation.id,
                StaffingDailyAttendance.sort_date_operation_id.is_(None)),
            StaffingDailyAttendance.work_area_unit_id.in_(start_ids),
        )
        assignment_query = assignment_query.filter(or_(
            StaffingWorkAssignment.work_area_unit_id.in_(start_ids),
            StaffingPerson.shift_flow_plan.has(or_(
                StaffingShiftFlowPlan.sort_start_work_area_id.in_(start_ids),
                StaffingShiftFlowPlan.final_door_work_area_id.in_(later_ids),
            )),
            StaffingPerson.id.in_(attendance_candidates),
        ))
    assignments = assignment_query.all()
    person_ids = [assignment.person_id for assignment in assignments]
    records = _daily_attendance_records(person_ids, operation, staffing_sort) if operation else {}
    here = []
    coming = []
    here_assignments = []
    for assignment in assignments:
        person = assignment.person
        plan = person.shift_flow_plan
        record = records.get(person.id)
        effective_area_id = (
            record.work_area_unit_id
            if record and record.work_area_unit_id is not None
            else assignment.work_area_unit_id
        )
        if home_only or home_ownership or (not operation and assignment.work_area_unit_id in start_ids):
            effective_area_id = assignment.work_area_unit_id
        row = {
            "person": person,
            "plan": plan,
            "attendance": record,
            "status": record.status if record else "",
            "status_label": (ATTENDANCE_STATUS_LABELS.get(record.status, "Unmarked") if record else "Unmarked") if operation else "",
            "status_writable": bool(
                operation and (not record or record.status in STAFFING_DAILY_ATTENDANCE_WRITABLE_STATUSES)
            ),
            "assignment_label": assignment.work_area.name,
            "home_work_area_id": assignment.work_area_unit_id,
            "effective_work_area_id": effective_area_id,
            "flow": operational_flow_shorthand(plan),
        }
        if operation:
            row["original_snapshot"] = _attendance_snapshot_serializer().dumps({
                "person_id": person.id, "operation_id": operation.id,
                "original": _attendance_original(record),
            })
        if effective_area_id in start_ids:
            here.append(row)
            here_assignments.append(assignment)
        elif plan and plan.final_door_work_area_id in later_ids:
            coming.append(row)
    counts = _attendance_staffing_count_totals(here_assignments, records) if operation else {}
    return {
        "operation": operation,
        "roster_available": True,
        "operation_choices": operation_choices,
        "staffing_sort": staffing_sort,
        "here": here,
        "coming": coming,
        "counts": counts,
        "status_choices": attendance_status_choices() if operation else (),
    }


def operational_attendance_saved_rows(values):
    """Refresh signed originals for the submitted rows after a successful save."""
    operation_id = int(values.get("sort_date_operation_id"))
    person_ids = _submitted_attendance_person_ids(values)
    records = {row.person_id: row for row in StaffingDailyAttendance.query.filter(
        StaffingDailyAttendance.person_id.in_(person_ids),
        StaffingDailyAttendance.sort_date_operation_id == operation_id).all()}
    return {str(person_id): {
        "status": records[person_id].status if person_id in records else "",
        "original": _attendance_snapshot_serializer().dumps({
            "person_id": person_id, "operation_id": operation_id,
            "original": _attendance_original(records.get(person_id)),
        }),
    } for person_id in person_ids}


def deice_attendance_originals(operation, roster):
    """Use the same signed status/note snapshots as central Attendance."""
    if operation is None or not roster:
        return {}
    people = {row["person"].id: row["attendance"] for row in roster}
    notes = {
        note.person_id: note for note in StaffingUnmarkedAttendanceNote.query.filter(
            StaffingUnmarkedAttendanceNote.sort_date_operation_id == operation.id,
            StaffingUnmarkedAttendanceNote.person_id.in_(people),
        )
    }
    return {
        person_id: _attendance_row_payload(person_id, operation, record, notes.get(person_id))
        for person_id, record in people.items()
    }


def save_operational_manage_attendance(values, user, allowed_sort_start_area_ids, *, form_submission=False, home_only=False, node_workspace=None, node_area=None):
    """Mutate only people whose effective attendance snapshot is in allowed areas."""
    submitted, gateway = _submitted_attendance_operation(values.get("sort_date_operation_id"), include_gateway=True)
    operation = current_night_attendance_operation(gateway) if gateway else None
    historical = bool(node_workspace and submitted and gateway and
        (not operation or submitted.id != operation.id) and
        any(item.id == submitted.id for item in node_attendance_operations(gateway, current=operation)))
    if historical:
        operation = submitted
    if not operation or not submitted or submitted.id != operation.id:
        raise ValueError("The selected Night Sort is no longer current. Reload Manage Employees.")
    allowed = _operational_area_id_set(allowed_sort_start_area_ids)
    person_ids = _submitted_attendance_person_ids(values)
    originals = {}
    if form_submission:
        person_ids, originals = _changed_attendance_form_rows(values, person_ids, operation)
    hierarchy = _daily_attendance_hierarchy()
    staffing_sort = _staffing_sort_for_operation(operation, hierarchy)
    shift_area_ids = {
        unit.id for unit in hierarchy["units"] if _is_shift_work_area(unit, hierarchy["by_id"])
    }
    existing = _locked_attendance_records(person_ids, operation, staffing_sort, allow_finalized=historical)
    _validate_attendance_originals(existing, originals)
    original_statuses = {person_id: record.status for person_id, record in existing.items()}
    if historical and any(person_id not in existing and person_id in existing.timecards
                          and existing.timecards[person_id].attendance_status for person_id in person_ids):
        raise ValueError("This attendance detail was already purged before the correction window was introduced; it cannot be safely reconstructed.")
    assignments = (
        StaffingWorkAssignment.query.options(
            joinedload(StaffingWorkAssignment.person)
            .joinedload(StaffingPerson.shift_flow_plan)
            .joinedload(StaffingShiftFlowPlan.sort_start_work_area)
        )
        .join(StaffingPerson)
        .filter(
            StaffingWorkAssignment.person_id.in_(person_ids or {-1}),
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(shift_area_ids or {-1}),
            StaffingPerson.active.is_(True),
        )
        .populate_existing().all()
    )
    assignments_by_person = {assignment.person_id: assignment for assignment in assignments}
    from app.services.neostaffing_attendance_authority import require_attendance_assignments
    if node_workspace is None:
        require_attendance_assignments(user, assignments_by_person, person_ids, hierarchy)
    else:
        from app.services.neostaffing_attendance_authority import node_attendance_authority
        authority = node_attendance_authority(user, node_workspace, node_area)
        if not authority.work_area_ids or any(
            person_id not in assignments_by_person
            or assignments_by_person[person_id].work_area_unit_id not in authority.work_area_ids
            for person_id in person_ids
        ):
            raise ValueError("Active linked management and node edit permission for this area are required.")
    for person_id in person_ids:
        assignment = assignments_by_person.get(person_id)
        plan = getattr(getattr(assignment, "person", None), "shift_flow_plan", None)
        record = existing.get(person_id)
        effective_area_id = (
            record.work_area_unit_id
            if record and record.work_area_unit_id is not None
            else getattr(assignment, "work_area_unit_id", None)
        )
        if home_only:
            effective_area_id = getattr(assignment, "work_area_unit_id", None)
        if effective_area_id not in allowed:
            raise ValueError("Attendance includes an employee outside the selected attendance areas.")
    saved = 0
    user_id = getattr(user, "id", None)
    saved_statuses = {}
    for person_id in sorted(person_ids):
        status_value = str(values.get(f"status_{person_id}") or "").strip()
        record = existing.get(person_id)
        if not status_value:
            if record:
                db.session.delete(record); saved += 1
                saved_statuses[person_id] = ""
            continue
        status = _normalize_choice(
            status_value,
            STAFFING_DAILY_ATTENDANCE_WRITABLE_STATUSES,
            "attendance status",
        )
        plan = assignments_by_person[person_id].person.shift_flow_plan
        work_area = (
            hierarchy["by_id"].get(record.work_area_unit_id)
            if record and record.work_area_unit_id is not None
            else assignments_by_person[person_id].work_area
        )
        if not work_area:
            raise ValueError("The employee's current attendance area is unavailable.")
        department, operation_unit, _ = _daily_attendance_placement(work_area, hierarchy)
        if not record:
            record = StaffingDailyAttendance(
                person_id=person_id,
                attendance_date=operation.sort_date,
                sort_unit_id=staffing_sort.id,
                sort_date_operation_id=operation.id,
                work_area_unit_id=work_area.id,
                department_unit_id=department.id if department else None,
                operation_unit_id=operation_unit.id if operation_unit else None,
                recorded_by_user_id=user_id,
            )
            db.session.add(record)
        else:
            if record.sort_date_operation_id is None:
                record.sort_date_operation_id = operation.id
            if record.work_area_unit_id is None:
                record.work_area_unit_id = work_area.id
            if record.department_unit_id is None and department:
                record.department_unit_id = department.id
            if record.operation_unit_id is None and operation_unit:
                record.operation_unit_id = operation_unit.id
        record.status = status
        saved_statuses[person_id] = status
        if f"note_{person_id}" in values:
            record.note = _optional_text(values.get(f"note_{person_id}"))
        elif person_id in existing.unmarked_notes:
            record.note = existing.unmarked_notes[person_id].note
        if person_id in existing.unmarked_notes:
            db.session.delete(existing.unmarked_notes[person_id])
        record.updated_by_user_id = user_id
        saved += 1
    _sync_attendance_accountability(operation, saved_statuses, user_id, assignments_by_person,
                                   hierarchy=hierarchy, timecards=existing.timecards if saved_statuses else {},
                                   source_rows=existing)
    db.session.flush()
    if historical and saved_statuses:
        # Do not re-finalize from today's roster or change the original close
        # timestamp. Only the worked count of each retained source scope changes.
        from app.models import StaffingAttendanceSummary
        deltas = {}
        for person_id, status in saved_statuses.items():
            delta = int(status == "here") - int(original_statuses.get(person_id) == "here")
            record = existing.get(person_id)
            if record:
                scope_ids = (record.department_unit_id, record.operation_unit_id)
            else:
                department, operation_unit, _ = _daily_attendance_placement(
                    assignments_by_person[person_id].work_area, hierarchy)
                scope_ids = (getattr(department, "id", None), getattr(operation_unit, "id", None))
            for scope_id in scope_ids:
                if scope_id and delta:
                    deltas[scope_id] = deltas.get(scope_id, 0) + delta
        summaries = StaffingAttendanceSummary.query.filter(
            StaffingAttendanceSummary.sort_date_operation_id == operation.id,
        ).populate_existing().all()
        for summary in summaries:
            delta = deltas.get(summary.scope_unit_id, 0)
            if delta:
                summary.worked_count += delta
                summary.updated_by_user_id = user_id
        if not summaries:
            from app.services.neostaffing_attendance_history import finalize_attendance_summaries
            finalize_attendance_summaries(operation, user)
    return saved


def _operational_area_id_set(values):
    area_ids = set()
    for value in values or ():
        try:
            area_ids.add(int(value))
        except (TypeError, ValueError):
            continue
    return area_ids


def neosektor_manage_default_area(user):
    """Use the supervisor's active Staffing assignment, with the EBM fallback."""
    if not getattr(user, "is_active", False):
        return "ebm"
    assignment = (
        StaffingWorkAssignment.query.join(StaffingPerson).join(Identity, Identity.person_id == StaffingPerson.id)
        .options(joinedload(StaffingWorkAssignment.work_area))
        .filter(
            Identity.user_id == user.id, Identity.state == "linked", StaffingPerson.active.is_(True),
            StaffingWorkAssignment.active.is_(True),
        )
        .first()
    )
    name = str(getattr(getattr(assignment, "work_area", None), "name", "") or "").casefold()
    if "east ballmat" in name:
        return "ebm"
    if "west ballmat" in name:
        return "wbm"
    return "ebm"


def _attendance_count_assignments(scope, staffing_sort, hierarchy):
    """Load the active payroll roster once; attendance location stays separate."""
    work_area_ids = _daily_attendance_work_area_ids(scope, hierarchy)
    if not work_area_ids:
        return []
    return (
        StaffingWorkAssignment.query.options(
            joinedload(StaffingWorkAssignment.person),
            joinedload(StaffingWorkAssignment.work_area),
        )
        .join(StaffingPerson)
        .filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(work_area_ids),
            StaffingPerson.active.is_(True),
        )
        .order_by(StaffingPerson.last_name, StaffingPerson.first_name, StaffingPerson.id)
        .all()
    )


def _attendance_staffing_count_totals(assignments=(), records=None):
    status_counts = {status: 0 for status in STAFFING_DAILY_ATTENDANCE_STATUSES}
    records = records or {}
    on_payroll = 0
    unmarked = 0
    for assignment in assignments:
        on_payroll += 1
        record = records.get(assignment.person_id)
        if record is None:
            unmarked += 1
        else:
            status_counts[record.status] += 1
    return {
        "on_payroll": on_payroll,
        "unmarked": unmarked,
        "canonical_status_counts": status_counts,
        **{
            key: status_counts[status]
            for key, status in ATTENDANCE_STAFFING_COUNT_STATUS_BY_KEY.items()
        },
    }


def unit_type_choices():
    return [(value, UNIT_TYPE_LABELS[value]) for value in STAFFING_UNIT_TYPES]


def leadership_level_choices():
    return [(value, LEADERSHIP_LEVEL_LABELS[value]) for value in STAFFING_LEADERSHIP_LEVELS]


class PersonFieldError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def person_field(field, validate, *args, **kwargs):
    try:
        return validate(*args, **kwargs)
    except PersonFieldError:
        raise
    except ValueError as error:
        raise PersonFieldError(field, str(error)) from error


def create_person(values):
    person_values = _person_values(values)
    person = StaffingPerson()
    _apply_person_values(person, person_values)
    with db.session.no_autoflush:
        existing = StaffingPerson.query.filter_by(
            employee_id=person_values["employee_id"]
        ).first()
        if existing:
            raise PersonFieldError("employee_id", "Employee ID already exists.")
    db.session.add(person)
    db.session.flush()
    return person


def update_person(person, values, is_new=False, *, allow_classification_change=True):
    person_values = _person_values(values)
    if not allow_classification_change and person.classification != person_values["classification"]:
        raise PersonFieldError("classification", "Open the employee editor to confirm a classification change.")
    return _update_person_values(person, person_values, is_new)


def _update_person_values(person, person_values, is_new=False):
    with db.session.no_autoflush:
        existing = StaffingPerson.query.filter_by(
            employee_id=person_values["employee_id"]
        ).first()
        if existing and existing.id != getattr(person, "id", None):
            raise PersonFieldError("employee_id", "Employee ID already exists.")

    old_classification = None if is_new else person.classification
    old_active = None if is_new else person.active
    old_employee_status = None if is_new else person.employee_status
    _apply_person_values(person, person_values)

    if old_classification and old_classification != person_values["classification"]:
        remove_invalid_assignments_for_person(person)
    if person.id and (
        old_classification != person_values["classification"]
        or old_active != person_values["active"]
    ):
        end_invalid_reporting_relationships_for_person(
            person, purge_history=old_classification == person.classification
        )
    if person.id and old_classification != person.classification:
        _end_incompatible_affiliations(person, old_classification)
    if person.id and (
        old_classification != person_values["classification"]
        or old_active != person_values["active"]
        or old_employee_status != person_values["employee_status"]
    ):
        from app.services.neostaffing_vacation import (
            reconcile_management_person_state,
        )

        reconcile_management_person_state(person)

    return person


def create_people_batch(rows, work_area):
    if not work_area or work_area.unit_type != "work_area" or not work_area.active:
        raise ValueError("Select an active Work Area.")
    if not rows:
        raise ValueError("Enter at least one employee row.")

    normalized_rows = [_person_values(row) for row in rows]
    employee_ids = [row["employee_id"].lower() for row in normalized_rows]
    if len(set(employee_ids)) != len(employee_ids):
        raise ValueError("Employee ID is duplicated in this batch.")

    existing_ids = {
        employee_id.lower()
        for (employee_id,) in (
            db.session.query(StaffingPerson.employee_id)
            .filter(func.lower(StaffingPerson.employee_id).in_(employee_ids))
            .all()
        )
    }
    if existing_ids:
        raise ValueError("Employee ID already exists.")

    people = []
    for person_values in normalized_rows:
        person = StaffingPerson()
        _apply_person_values(person, person_values)
        _validate_work_assignment(person, work_area)
        people.append(person)
    db.session.add_all(people)
    db.session.flush()
    db.session.add_all(
        [
            StaffingWorkAssignment(person=person, work_area=work_area, active=True)
            for person in people
        ]
    )
    db.session.flush()
    return people


def _person_values(values):
    employee_id = person_field("employee_id", validate_employee_id, values.get("employee_id"))
    first_name = person_field("first_name", _normalize_person_name, values.get("first_name"), "First name")
    last_name = person_field("last_name", _normalize_person_name, values.get("last_name"), "Last name")
    classification = person_field(
        "classification", _normalize_choice,
        values.get("classification"),
        STAFFING_CLASSIFICATIONS,
        "classification",
    )
    seniority_date = (None if classification in OPTIONAL_SENIORITY
                      and not str(values.get("seniority_date") or '').strip()
                      else person_field("seniority_date", parse_seniority_date, values.get("seniority_date")))
    employee_status = person_field(
        "employee_status", _normalize_choice,
        values.get("employee_status") or "active",
        STAFFING_EMPLOYEE_STATUSES,
        "Employee Status",
    )
    phone_number = person_field("phone_number", _normalize_phone_number, values.get("phone_number"))
    active = _parse_bool(values.get("active"), default=True)

    return {
        "employee_id": employee_id,
        "first_name": first_name,
        "last_name": last_name,
        "seniority_date": seniority_date,
        "classification": classification,
        "employee_status": employee_status,
        "phone_number": phone_number,
        "active": active,
    }


_EMPLOYEE_ID_LABEL = re.compile(r"^(?:employee|emp)\s+(?:id|number|no\.?|#)(?:\s|[:#-]|$)", re.IGNORECASE)


def validate_employee_id(value):
    """Reject pasted field labels without restricting legitimate alphanumeric IDs."""
    employee_id = _required_text(value, "Employee ID")
    if _EMPLOYEE_ID_LABEL.match(employee_id):
        raise ValueError("Enter only the Employee ID, without an Employee ID label.")
    return employee_id


def _apply_person_values(person, person_values):
    person.employee_id = person_values["employee_id"]
    person.first_name = person_values["first_name"]
    person.last_name = person_values["last_name"]
    if person_values["seniority_date"] is not None or person_values["classification"] not in MANAGEMENT_CLASSIFICATIONS:
        person.seniority_date = person_values["seniority_date"]
    person.phone_number = person_values["phone_number"]
    person.classification = person_values["classification"]
    person.employee_status = person_values["employee_status"]
    person.active = person_values["active"]
    return person


def delete_person(person, *, actor, confirmation):
    from app.services.neostaffing_employee_recovery import delete_employee
    return delete_employee(actor,person.id,confirmation)


def toggle_person_active(person):
    person.active = not person.active
    if person.classification != "twenty_c_full_time_supervisor":
        end_invalid_reporting_relationships_for_person(person)
    return person


def create_unit(values):
    unit = StaffingUnit()
    update_unit(unit, values, is_new=True)
    db.session.add(unit)
    db.session.flush()
    return unit


def update_unit(unit, values, is_new=False):
    normalized = validated_unit_update_values(unit, values, is_new=is_new)

    unit.unit_type = normalized["unit_type"]
    unit.name = normalized["name"]
    unit.parent = normalized["parent"]
    unit.display_order = normalized["display_order"]
    unit.active = normalized["active"]
    unit.required_headcount = normalized["required_headcount"]
    return unit


def validated_unit_update_values(unit, values, is_new=False):
    if is_new:
        unit_type = _normalize_choice(values.get("unit_type"), STAFFING_UNIT_TYPES, "unit type")
    else:
        unit_type = unit.unit_type
        if "unit_type" in values and values.get("unit_type") != unit_type:
            raise ValueError("An existing unit's type cannot be changed.")
    name = parse_form_field(values, "name", _required_text, "Unit name")
    parent = parse_form_field(values, "parent_id", _resolve_parent, unit_type)
    try:
        display_order = _parse_int(values.get("display_order"), default=0)
    except ValueError as error:
        raise FormFieldError("display_order", str(error)) from error
    active = _parse_bool(values.get("active"), default=True)
    required_headcount = None
    if unit_type == "work_area":
        try:
            required_headcount = _parse_optional_int(values.get("required_headcount"), minimum=0, label="Planned staffing")
        except ValueError as error:
            raise FormFieldError("required_headcount", str(error)) from error

    if not is_new and parent and parent.id == unit.id:
        raise FormFieldError("parent_id", "A unit cannot be its own parent.")
    if not is_new and parent and _unit_is_descendant(parent, unit):
        raise FormFieldError("parent_id", "A unit cannot move under one of its descendants.")

    return {
        "unit_type": unit_type,
        "name": name,
        "parent": parent,
        "parent_id": parent.id if parent else None,
        "display_order": display_order,
        "active": active,
        "required_headcount": required_headcount,
    }


def delete_unit(unit):
    if unit.children:
        raise ValueError("Remove child units before deleting this unit.")
    if any(assignment.active for assignment in unit.work_assignments):
        raise ValueError("Remove work assignments before deleting this work area.")
    if any(assignment.active for assignment in unit.leadership_assignments):
        raise ValueError("Remove leadership assignments before deleting this unit.")
    parent = unit.parent
    db.session.delete(unit)
    db.session.flush()
    if parent is not None and parent in db.session:
        db.session.expire(parent, ["children"])


def assign_work_area(person, work_area, effective_date=None, *, expected_version=assignment_service.TRUSTED_WRITE):
    _validate_work_assignment(person, work_area)
    parsed_effective_date = _parse_optional_date(effective_date)
    person = StaffingPerson.query.filter_by(id=person.id).populate_existing().with_for_update().one()
    assignment_service.validate_expected_version(person, expected_version)
    rows = StaffingWorkAssignment.query.filter_by(person_id=person.id).populate_existing().all()
    assignment = assignment_service.assignment_for_target(person, work_area, rows)
    if assignment:
        assignment.work_area = work_area
        assignment.active = True
    else:
        assignment = StaffingWorkAssignment(person=person, work_area=work_area, active=True)
        db.session.add(assignment)
    assignment.effective_date = parsed_effective_date
    db.session.flush()
    return assignment


def clear_work_assignment(person, work_area_id=None, *, expected_version=assignment_service.TRUSTED_WRITE):
    person = StaffingPerson.query.filter_by(id=person.id).populate_existing().with_for_update().one()
    assignment_service.validate_expected_version(person, expected_version)
    rows = StaffingWorkAssignment.query.filter_by(person_id=person.id, active=True).populate_existing().all()
    if work_area_id:
        rows = [row for row in rows if row.work_area_unit_id == int(work_area_id)]
    elif len(rows) > 1:
        raise ValueError("Select the Work Assignment to clear; other Sorts are independent.")
    for assignment in rows:
        assignment.active = False
    db.session.flush()
    db.session.expire(person, ["work_assignments"])
    return None


def bulk_update_work_area_assignments(person_ids, action, work_area=None, *, expected_versions=None):
    normalized_action = str(action or "").strip().lower()
    if normalized_action not in {"assign", "move", "clear"}:
        raise ValueError("Choose a valid bulk action.")

    ids = _normalized_person_ids(person_ids)
    if not ids:
        raise ValueError("Select at least one person.")

    if normalized_action in {"assign", "move"}:
        if not work_area or work_area.unit_type != "work_area":
            raise ValueError("Select a valid Work Area.")

    people = (
        StaffingPerson.query.filter(StaffingPerson.id.in_(ids))
        .order_by(StaffingPerson.id).populate_existing().with_for_update()
        .all()
    )
    people_by_id = {person.id: person for person in people}
    result = {"updated": 0, "skipped": [], "missing": []}
    eligible = []
    for person_id in ids:
        person = people_by_id.get(person_id)
        if not person:
            result["missing"].append(str(person_id))
            continue

        if person.classification not in NON_MANAGEMENT_CLASSIFICATIONS:
            result["skipped"].append(person.full_name or person.employee_id)
            continue

        if normalized_action != "clear":
            _validate_work_assignment(person, work_area)
        eligible.append(person)

    if expected_versions is not None:
        for person in eligible:
            assignment_service.validate_expected_version(person, expected_versions.get(str(person.id)))

    # Validate the complete selection before staging any changes. Preload only
    # selected eligible employees; no per-person lookups or flushes.
    assignments = {}
    for row in StaffingWorkAssignment.query.filter(
        StaffingWorkAssignment.person_id.in_([person.id for person in eligible])
    ).options(joinedload(StaffingWorkAssignment.work_area).joinedload(StaffingUnit.parent)
              .joinedload(StaffingUnit.parent).joinedload(StaffingUnit.parent)).populate_existing().all() if eligible else []:
        assignments.setdefault(row.person_id, []).append(row)
    changed = []
    touched_area_ids = set()
    for person in eligible:
        rows = assignments.get(person.id, [])
        if normalized_action == "clear":
            active = [row for row in rows if row.active and (not work_area or row.work_area_unit_id == work_area.id)]
            if len(active) > 1:
                raise ValueError("Select a Work Area before clearing multi-sort assignments.")
            assignment = active[0] if active else None
        else:
            assignment = assignment_service.assignment_for_target(person, work_area, rows)
        if normalized_action == "clear":
            if not assignment or not assignment.active:
                continue
            touched_area_ids.add(assignment.work_area_unit_id)
            assignment.active = False
        else:
            if (assignment and assignment.active
                    and assignment.work_area_unit_id == work_area.id
                    and assignment.effective_date is None):
                continue
            if assignment:
                touched_area_ids.add(assignment.work_area_unit_id)
                assignment.work_area_unit_id = work_area.id
                assignment.active = True
                assignment.effective_date = None
            else:
                assignment = StaffingWorkAssignment(
                    person_id=person.id, work_area_unit_id=work_area.id, active=True
                )
                db.session.add(assignment)
            touched_area_ids.add(work_area.id)
        changed.append((person, assignment))
        result["updated"] += 1

    db.session.info["staffing_assignment_snapshot"] = [row for rows in assignments.values() for row in rows]
    try:
        db.session.flush()
    finally:
        db.session.info.pop("staffing_assignment_snapshot", None)
    # FK batching must not leave already-loaded relationship collections stale.
    for person, assignment in changed:
        db.session.expire(person, ["work_assignments"])
        db.session.expire(assignment, ["work_area"])
    for area_id in touched_area_ids:
        area = db.session.identity_map.get(db.session.identity_key(StaffingUnit, area_id))
        if area is not None:
            db.session.expire(area, ["work_assignments"])
    return result


def create_leadership_assignment(person, unit, leadership_level=None):
    person = StaffingPerson.query.filter_by(id=person.id).populate_existing().with_for_update().one()
    level = leadership_level or default_leadership_level_for(person, unit)
    validate_leadership_assignment(person, unit, level)
    return _persist_leadership_assignment(person, unit, level)


def _persist_leadership_assignment(person, unit, level):
    existing = StaffingLeadershipAssignment.query.filter_by(
        person_id=person.id,
        unit_id=unit.id,
        leadership_level=level,
    ).first()
    if existing and existing.active:
        raise ValueError("This leadership assignment already exists.")
    if existing:
        existing.active = True
        db.session.flush()
        from app.services.neostaffing_vacation import reconcile_management_person_state

        reconcile_management_person_state(person)
        return existing

    assignment = StaffingLeadershipAssignment(
        person=person,
        unit=unit,
        leadership_level=level,
        active=True,
    )
    db.session.add(assignment)
    db.session.flush()
    from app.services.neostaffing_vacation import reconcile_management_person_state

    reconcile_management_person_state(person)
    return assignment


def validate_leadership_assignment(person, unit, leadership_level=None):
    level = leadership_level or default_leadership_level_for(person, unit)
    _validate_leadership_assignment(person, unit, level)
    return level


def create_initial_person_assignments(person, units):
    """Create validated initial assignments without conflating workers and management."""
    units = list(units or ())
    if not units:
        return []
    if len({unit.id for unit in units}) != len(units):
        raise ValueError("Initial assignment units must be unique.")
    if person.classification in NON_MANAGEMENT_CLASSIFICATIONS:
        if len(units) != 1:
            raise ValueError("Hourly employees may have one initial Work Area assignment.")
        return [assign_work_area(person, units[0])]

    validated = []
    for unit in units:
        level = default_leadership_level_for(person, unit)
        _validate_leadership_assignment_scope(person, unit, level)
        validated.append((unit, level))
    result = [
        StaffingLeadershipAssignment(
            person=person,
            unit=unit,
            leadership_level=level,
            active=True,
        )
        for unit, level in validated
    ]
    db.session.add_all(result)
    db.session.flush()
    from app.services.neostaffing_vacation import reconcile_management_person_state

    reconcile_management_person_state(person)
    return result


def delete_leadership_assignment(assignment):
    person = assignment.person
    unit = assignment.unit
    assignment.active = False
    db.session.flush()
    if person in db.session:
        db.session.expire(person, ["leadership_assignments"])
    if unit in db.session:
        db.session.expire(unit, ["leadership_assignments"])
    from app.services.neostaffing_vacation import reconcile_management_person_state

    reconcile_management_person_state(person)


def create_initial_twenty_c_affiliations(person, primary_value, secondary_value=""):
    """Validate Add Management's two supervisors before creating canonical links."""
    if not primary_value:
        raise PersonFieldError("twenty_c_primary", "Primary FT Supervisor is required for 20C.")
    selections = []
    for role, value in (("primary", primary_value), ("secondary", secondary_value)):
        if not value:
            continue
        try:
            sort_id, person_id = (int(part) for part in value.split(":", 1))
        except (TypeError, ValueError):
            raise PersonFieldError(f"twenty_c_{role}", f"Select a valid {role.title()} FT Supervisor.")
        selections.append((role, sort_id, person_id))
    if len(selections) == 2:
        if selections[0][2] == selections[1][2]:
            raise PersonFieldError("twenty_c_secondary", "Primary and Secondary must be different FT Supervisors.")
        if selections[0][1] != selections[1][1]:
            raise PersonFieldError("twenty_c_secondary", "Secondary FT Supervisor must be in the same Sort as Primary.")
    units = {unit.id: unit for unit in StaffingUnit.query.filter_by(active=True).all()}
    supervisors = {row.id: row for row in StaffingPerson.query.filter(
        StaffingPerson.id.in_([selection[2] for selection in selections]),
        StaffingPerson.active.is_(True), StaffingPerson.classification == "full_time_supervisor",
    ).all()}
    assignments = StaffingLeadershipAssignment.query.filter(
        StaffingLeadershipAssignment.person_id.in_(supervisors),
        StaffingLeadershipAssignment.active.is_(True),
        StaffingLeadershipAssignment.leadership_level == "department",
    ).all()
    valid_scopes = set()
    for assignment in assignments:
        department = units.get(assignment.unit_id)
        operation = units.get(department.parent_id) if department else None
        sort_unit = units.get(operation.parent_id) if operation else None
        if sort_unit and sort_unit.unit_type == "sort":
            valid_scopes.add((sort_unit.id, assignment.person_id))
    for role, sort_id, supervisor_id in selections:
        if (sort_id, supervisor_id) not in valid_scopes:
            raise PersonFieldError(f"twenty_c_{role}", f"Select an active {role.title()} FT Supervisor assigned to that Sort.")
    for role, sort_id, supervisor_id in selections:
        create_twenty_c_affiliation(person, supervisors[supervisor_id], units[sort_id], role)
    update_reporting_relationship(person.id, selections[0][2], "none")


def create_twenty_c_affiliation(
    twenty_c_person,
    ft_supervisor_person,
    sort_unit,
    affiliation_type,
    effective_date=None,
):
    """Create one active, history-preserving 20C affiliation."""
    normalized_type = str(affiliation_type or "").strip().lower()
    twenty_c_person, ft_supervisor_person = _lock_affiliation_people(twenty_c_person, ft_supervisor_person)
    _validate_twenty_c_affiliation_people(
        twenty_c_person, ft_supervisor_person, sort_unit, normalized_type
    )
    active_rows = (
        StaffingTwentyCAffiliation.query.filter_by(
            twenty_c_person_id=twenty_c_person.id,
            sort_unit_id=sort_unit.id,
            active=True,
        )
        .order_by(StaffingTwentyCAffiliation.id)
        .with_for_update()
        .all()
    )
    if any(
        row.ft_supervisor_person_id == ft_supervisor_person.id
        for row in active_rows
    ):
        raise ValueError("This 20C FT Supervisor affiliation is already active for the Sort.")
    primary_rows = [row for row in active_rows if row.affiliation_type == "primary"]
    if normalized_type == "primary" and primary_rows:
        raise ValueError("A 20C may have only one active Primary FT Supervisor per Sort.")
    if normalized_type == "secondary" and not primary_rows:
        raise ValueError("Assign the Primary FT Supervisor before adding Secondary affiliations.")
    row = StaffingTwentyCAffiliation(
        twenty_c_person=twenty_c_person,
        ft_supervisor_person=ft_supervisor_person,
        sort_unit=sort_unit,
        affiliation_type=normalized_type,
        active=True,
        effective_start=effective_date or date.today(),
    )
    db.session.add(row)
    db.session.flush()
    return row


def replace_twenty_c_primary_affiliation(
    twenty_c_person,
    ft_supervisor_person,
    sort_unit,
    effective_date=None,
):
    """Explicitly replace Primary affiliation without rewriting formal Reports To."""
    twenty_c_person, ft_supervisor_person = _lock_affiliation_people(twenty_c_person, ft_supervisor_person)
    _validate_twenty_c_affiliation_people(
        twenty_c_person, ft_supervisor_person, sort_unit, "primary"
    )
    as_of = effective_date or date.today()
    active_rows = (
        StaffingTwentyCAffiliation.query.filter_by(
            twenty_c_person_id=twenty_c_person.id,
            sort_unit_id=sort_unit.id,
            active=True,
        )
        .order_by(StaffingTwentyCAffiliation.id)
        .with_for_update()
        .all()
    )
    current = next(
        (row for row in active_rows if row.affiliation_type == "primary"), None
    )
    if current and current.ft_supervisor_person_id == ft_supervisor_person.id:
        return {"affiliation": current, "changed": False, "reports_to_review_required": False}
    duplicate = next(
        (
            row
            for row in active_rows
            if row.ft_supervisor_person_id == ft_supervisor_person.id
        ),
        None,
    )
    if duplicate:
        duplicate.active = False
        duplicate.effective_end = as_of
        duplicate.updated_at = datetime.utcnow()
    if current:
        current.active = False
        current.effective_end = as_of
        current.updated_at = datetime.utcnow()
    replacement = StaffingTwentyCAffiliation(
        twenty_c_person=twenty_c_person,
        ft_supervisor_person=ft_supervisor_person,
        sort_unit=sort_unit,
        affiliation_type="primary",
        active=True,
        effective_start=as_of,
    )
    db.session.add(replacement)
    db.session.flush()
    relationship = StaffingReportingRelationship.query.filter_by(
        person_id=twenty_c_person.id, active=True
    ).first()
    return {
        "affiliation": replacement,
        "changed": True,
        "reports_to_review_required": bool(
            not relationship
            or relationship.reports_to_person_id != ft_supervisor_person.id
        ),
    }


def deactivate_twenty_c_affiliation(affiliation, effective_date=None):
    if not affiliation or not affiliation.active:
        raise ValueError("The selected 20C affiliation is not active.")
    if affiliation.affiliation_type == "primary":
        raise ValueError("Replace the Primary affiliation instead of leaving the Sort without one.")
    _end_affiliation(affiliation, effective_date or date.today())
    db.session.flush()
    return affiliation


def _lock_affiliation_people(twenty_c, supervisor):
    if twenty_c is None or supervisor is None:
        return twenty_c, supervisor
    people = {person.id: person for person in StaffingPerson.query.filter(
        StaffingPerson.id.in_((twenty_c.id, supervisor.id))
    ).order_by(StaffingPerson.id).populate_existing().with_for_update().all()}
    return people.get(twenty_c.id), people.get(supervisor.id)


def _end_affiliation(affiliation, ended_on):
    affiliation.active = False
    affiliation.effective_end = ended_on
    affiliation.updated_at = datetime.utcnow()


def _end_incompatible_affiliations(person, old_classification):
    if old_classification == "twenty_c_full_time_supervisor":
        candidates = StaffingTwentyCAffiliation.query.filter_by(twenty_c_person_id=person.id, active=True)
    elif old_classification == "full_time_supervisor":
        candidates = StaffingTwentyCAffiliation.query.filter_by(ft_supervisor_person_id=person.id, active=True)
    else:
        return
    today = date.today()
    for row in candidates.with_for_update().all():
        _end_affiliation(row, max(today, row.effective_start))


def twenty_c_effective_scope_unit_ids(person, sort_unit=None, *, include_direct=True):
    """Return the deduplicated union of affiliated FT scope and direct leadership."""
    if not person or person.classification != "twenty_c_full_time_supervisor":
        return set()
    units = StaffingUnit.query.filter_by(active=True).order_by(StaffingUnit.id).all()
    units_by_id = {unit.id: unit for unit in units}
    children_by_parent = {}
    for unit in units:
        children_by_parent.setdefault(unit.parent_id, []).append(unit.id)
    affiliation_query = StaffingTwentyCAffiliation.query.filter_by(
        twenty_c_person_id=person.id, active=True
    )
    if sort_unit is not None:
        affiliation_query = affiliation_query.filter_by(sort_unit_id=sort_unit.id)
    affiliations = affiliation_query.order_by(
        StaffingTwentyCAffiliation.affiliation_type,
        StaffingTwentyCAffiliation.id,
    ).all()
    supervisor_ids = {row.ft_supervisor_person_id for row in affiliations}
    leadership_rows = StaffingLeadershipAssignment.query.filter(
        StaffingLeadershipAssignment.active.is_(True),
        StaffingLeadershipAssignment.person_id.in_(supervisor_ids or {-1}),
    ).all()
    allowed_sort_ids = {row.sort_unit_id for row in affiliations}
    root_ids = {
        row.unit_id
        for row in leadership_rows
        if _sort_id_from_unit_id(row.unit_id, units_by_id) in allowed_sort_ids
    }
    if include_direct:
        direct_rows = StaffingLeadershipAssignment.query.filter_by(
            person_id=person.id, active=True
        ).all()
        root_ids.update(
            row.unit_id
            for row in direct_rows
            if sort_unit is None
            or _sort_id_from_unit_id(row.unit_id, units_by_id) == sort_unit.id
        )
    result = set()
    pending = list(root_ids)
    while pending:
        unit_id = pending.pop()
        if unit_id in result:
            continue
        result.add(unit_id)
        pending.extend(children_by_parent.get(unit_id, ()))
    return result


def _sort_id_from_unit_id(unit_id, units_by_id):
    current = units_by_id.get(unit_id)
    seen = set()
    while current and current.id not in seen:
        if current.unit_type == "sort":
            return current.id
        seen.add(current.id)
        current = units_by_id.get(current.parent_id)
    return None


def _validate_twenty_c_affiliation_people(
    twenty_c_person, ft_supervisor_person, sort_unit, affiliation_type
):
    if not twenty_c_person or twenty_c_person.classification != "twenty_c_full_time_supervisor":
        raise ValueError("Select a 20C Full-Time Supervisor.")
    if not twenty_c_person.active:
        raise ValueError("Select an active 20C Full-Time Supervisor.")
    if not ft_supervisor_person or ft_supervisor_person.classification != "full_time_supervisor":
        raise ValueError("A 20C affiliation requires a Full-Time Supervisor.")
    if not ft_supervisor_person.active:
        raise ValueError("A 20C affiliation requires an active Full-Time Supervisor.")
    if not sort_unit or sort_unit.unit_type != "sort":
        raise ValueError("A 20C affiliation requires a Sort.")
    if affiliation_type not in {"primary", "secondary"}:
        raise ValueError("Choose Primary or Secondary affiliation.")


def remove_invalid_assignments_for_person(person):
    with db.session.no_autoflush:
        if person.classification not in NON_MANAGEMENT_CLASSIFICATIONS:
            for row in StaffingWorkAssignment.query.filter_by(person_id=person.id, active=True).all():
                row.active = False

        for assignment in person.leadership_assignments:
            if not assignment.active:
                continue
            try:
                _validate_leadership_assignment(person, assignment.unit, assignment.leadership_level)
            except ValueError:
                assignment.active = False
    db.session.flush()
    if person in db.session:
        db.session.expire(person, ["leadership_assignments"])


def reporting_relationship_revision(relationship):
    if not relationship:
        return "none"
    updated_at = relationship.updated_at or relationship.created_at
    timestamp = updated_at.isoformat(timespec="microseconds") if updated_at else ""
    return f"{relationship.id}:{timestamp}"


def validate_reporting_relationship(person, reports_to_person):
    if not person or not person.active:
        raise ValueError("The selected management person is not active.")
    if person.classification == "division_manager":
        raise ValueError("Division Managers do not have a Reports To assignment.")
    required_classification = REPORTING_TARGET_CLASSIFICATION.get(person.classification)
    if not required_classification:
        raise ValueError("This classification does not have a management Reports To assignment.")
    if not reports_to_person or not reports_to_person.active:
        raise ValueError("Select an active Reports To person.")
    if person.id == reports_to_person.id:
        raise ValueError("A person cannot report to themselves.")
    if reports_to_person.classification != required_classification:
        required_label = CLASSIFICATION_LABELS[required_classification]
        raise ValueError(
            f"{CLASSIFICATION_LABELS[person.classification]} must report to a {required_label}."
        )
    if person.classification == "twenty_c_full_time_supervisor":
        primary = StaffingTwentyCAffiliation.query.filter_by(
            twenty_c_person_id=person.id,
            ft_supervisor_person_id=reports_to_person.id,
            affiliation_type="primary",
            active=True,
        ).first()
        if not primary:
            raise ValueError(
                "A 20C Full-Time Supervisor must formally report to its Primary FT Supervisor."
            )
    return True


def update_reporting_relationship(
    person_id,
    reports_to_person_id,
    expected_revision,
    effective_date=None,
):
    try:
        subject_id = int(person_id)
        target_id = int(reports_to_person_id)
    except (TypeError, ValueError):
        raise ValueError("Select a valid Reports To person.")
    if not str(expected_revision or "").strip():
        raise ValueError("Reporting relationship version is required. Reload Management View.")

    people = (
        StaffingPerson.query.filter(StaffingPerson.id.in_({subject_id, target_id}))
        .order_by(StaffingPerson.id)
        .with_for_update()
        .all()
    )
    people_by_id = {person.id: person for person in people}
    person = people_by_id.get(subject_id)
    reports_to_person = people_by_id.get(target_id)
    if not person:
        raise ValueError("The selected management person was not found.")
    validate_reporting_relationship(person, reports_to_person)

    active_relationships = (
        StaffingReportingRelationship.query.filter_by(
            person_id=person.id,
            active=True,
        )
        .order_by(StaffingReportingRelationship.id)
        .with_for_update()
        .all()
    )
    if len(active_relationships) > 1:
        raise ValueError("Multiple active Reports To records require configuration repair.")
    current_relationship = active_relationships[0] if active_relationships else None
    current_revision = reporting_relationship_revision(current_relationship)
    if str(expected_revision).strip() != current_revision:
        raise ValueError(
            "Reports To changed while you were editing. Latest Management View has been loaded."
        )

    as_of = effective_date or date.today()
    purged = purge_expired_reporting_relationship_history(as_of)
    if (
        current_relationship
        and current_relationship.reports_to_person_id == reports_to_person.id
    ):
        return {
            "relationship": current_relationship,
            "changed": bool(purged),
            "purged": purged,
        }

    now = datetime.utcnow()
    if current_relationship:
        current_relationship.active = False
        current_relationship.effective_end = as_of
        current_relationship.updated_at = now

    relationship = StaffingReportingRelationship(
        person_id=person.id,
        reports_to_person_id=reports_to_person.id,
        active=True,
        effective_start=as_of,
        effective_end=None,
        created_at=now,
        updated_at=now,
    )
    db.session.add(relationship)
    db.session.flush()
    return {
        "relationship": relationship,
        "changed": True,
        "purged": purged,
    }


def purge_expired_reporting_relationship_history(as_of=None):
    cutoff = (as_of or date.today()) - timedelta(
        days=REPORTING_HISTORY_RETENTION_DAYS
    )
    expired_rows = StaffingReportingRelationship.query.filter(
        StaffingReportingRelationship.active.is_(False),
        StaffingReportingRelationship.effective_end < cutoff,
    ).all()
    for relationship in expired_rows:
        db.session.delete(relationship)
    return len(expired_rows)


def end_invalid_reporting_relationships_for_person(person, as_of=None, *, purge_history=True):
    if not person.id:
        return 0
    ended_on = as_of or date.today()
    relationships = StaffingReportingRelationship.query.filter(
        StaffingReportingRelationship.active.is_(True),
        or_(
            StaffingReportingRelationship.person_id == person.id,
            StaffingReportingRelationship.reports_to_person_id == person.id,
        ),
    ).all()
    related_ids = {
        related_id
        for relationship in relationships
        for related_id in (
            relationship.person_id,
            relationship.reports_to_person_id,
        )
    }
    people_by_id = {
        row.id: row
        for row in StaffingPerson.query.filter(StaffingPerson.id.in_(related_ids or {-1})).all()
    }
    changed = 0
    now = datetime.utcnow()
    for relationship in relationships:
        subject = people_by_id.get(relationship.person_id)
        supervisor = people_by_id.get(relationship.reports_to_person_id)
        if _reporting_tiers_are_valid(subject, supervisor):
            continue
        if (
            subject
            and supervisor
            and subject.classification == "twenty_c_full_time_supervisor"
            and supervisor.classification == "full_time_supervisor"
            and subject.id != supervisor.id
        ):
            # Availability/employment status does not dissolve a 20C's formal
            # relationship; classification changes still invalidate the tier.
            continue
        relationship.active = False
        relationship.effective_end = ended_on
        relationship.updated_at = now
        changed += 1
    if purge_history:
        purge_expired_reporting_relationship_history(ended_on)
    if changed:
        db.session.flush()
    return changed


def can_user_directly_edit_reporting_relationship(user, app_role):
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "role", None) == "grandmaster" or app_role == "grandmaster":
        return True
    if app_role == "watcher":
        return False
    person = linked_person(user)
    return bool(
        person
        and person.classification in DIRECT_REPORTING_EDITOR_CLASSIFICATIONS
    )


MANAGEMENT_UNIT_TYPES = {
    "part_time_supervisor": {"work_area"},
    "full_time_supervisor": {"department"},
    "twenty_c_full_time_supervisor": {"work_area", "department"},
    "manager": {"operation"},
    "division_manager": {"sort"},
    "full_time_specialist": {"department", "operation"},
}


def default_leadership_level_for(person, unit):
    if unit.unit_type in MANAGEMENT_UNIT_TYPES.get(person.classification, ()):
        return unit.unit_type
    raise ValueError("This person classification cannot lead the selected unit.")


def staffing_hierarchy_tree():
    units = (
        StaffingUnit.query.order_by(
            StaffingUnit.unit_type,
            StaffingUnit.display_order,
            StaffingUnit.name,
        )
        .all()
    )
    children_by_parent = {}
    for unit in units:
        children_by_parent.setdefault(unit.parent_id, []).append(unit)
    for siblings in children_by_parent.values():
        siblings.sort(key=lambda row: (row.display_order, row.name.lower(), row.id))

    def build(parent_id):
        return [
            {
                "unit": unit,
                "children": build(unit.id),
            }
            for unit in children_by_parent.get(parent_id, [])
        ]

    return build(None)


def dashboard_context(filters=None):
    filters = filters or {}
    selected_sort = _resolve_optional_unit(filters.get("sort_id"), "sort")
    selected_operation = _resolve_optional_unit(filters.get("operation_id"), "operation")
    selected_department = _resolve_optional_unit(filters.get("department_id"), "department")
    selected_work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    if selected_work_area:
        area_department, area_operation, area_sort = parent_chain_for_work_area(selected_work_area)
        selected_department = selected_department or area_department
        selected_operation = selected_operation or area_operation
        selected_sort = selected_sort or area_sort
    if selected_department and selected_operation is None:
        selected_operation = selected_department.parent
    if selected_operation and selected_sort is None:
        selected_sort = selected_operation.parent

    operations = _board_operations(selected_sort)
    departments = _board_departments(selected_operation, operations)
    assigned_by_work_area = _board_assigned_counts()
    leadership_index = _board_leadership_index()
    search = str(filters.get("search") or "").strip().lower()
    understaffed_only = _parse_bool(filters.get("understaffed_only"), default=False)
    missing_leadership_only = _parse_bool(filters.get("missing_leadership_only"), default=False)

    cards = []
    for work_area in StaffingUnit.query.filter_by(unit_type="work_area", active=True).all():
        department, operation, sort = _board_parent_chain(work_area)
        if selected_sort and (not sort or sort.id != selected_sort.id):
            continue
        if selected_operation and (not operation or operation.id != selected_operation.id):
            continue
        if selected_department and (not department or department.id != selected_department.id):
            continue
        if selected_work_area and work_area.id != selected_work_area.id:
            continue
        path = unit_path(work_area)
        if search and search not in f"{work_area.name} {path}".lower():
            continue

        assigned = int(assigned_by_work_area.get(work_area.id, 0) or 0)
        staffing_gap = staffing_gap_for_work_area(work_area, assigned)
        planned = staffing_gap["planned"]
        open_positions = staffing_gap["open_positions"]
        extra_staffing = staffing_gap["extra_staffing"]
        coverage = staffing_gap["coverage"]
        required_configured = staffing_gap["planned_configured"]
        status, status_color = _coverage_status(assigned, planned, open_positions)
        leadership = _board_work_area_leadership_counts(
            leadership_index,
            sort,
            operation,
            department,
            work_area,
        )
        missing_leadership = _board_missing_leadership(leadership)
        if understaffed_only and open_positions <= 0:
            continue
        if missing_leadership_only and not missing_leadership:
            continue

        cards.append(
            {
                "unit": work_area,
                "path": path,
                "sort": sort,
                "operation": operation,
                "department": department,
                "assigned": assigned,
                "required": planned,
                "planned": planned,
                "required_configured": required_configured,
                "planned_configured": required_configured,
                "open": open_positions,
                "open_positions": open_positions,
                "extra": extra_staffing,
                "extra_staffing": extra_staffing,
                "gap": staffing_gap["gap"],
                "coverage": coverage,
                "coverage_bar": min(coverage, 100),
                "status": status,
                "status_color": status_color,
                "leadership": leadership,
                "missing_leadership": missing_leadership,
                "has_missing_leadership": bool(missing_leadership),
            }
        )

    cards.sort(
        key=lambda row: (
            row["sort"].display_order if row["sort"] else 0,
            row["sort"].name.lower() if row["sort"] else "",
            row["operation"].display_order if row["operation"] else 0,
            row["operation"].name.lower() if row["operation"] else "",
            row["department"].display_order if row["department"] else 0,
            row["department"].name.lower() if row["department"] else "",
            row["unit"].display_order,
            row["unit"].name.lower(),
            row["unit"].id,
        )
    )

    rollups = {
        "sorts": _board_rollups(cards, "sort"),
        "operations": _board_rollups(cards, "operation"),
        "departments": _board_rollups(cards, "department"),
    }
    gap_analysis = staffing_gap_analysis(cards)
    summary = {
        "total_employees": db.session.query(func.count(func.distinct(StaffingWorkAssignment.person_id)))
            .join(StaffingPerson, StaffingPerson.id == StaffingWorkAssignment.person_id)
            .filter(StaffingWorkAssignment.active.is_(True), StaffingPerson.active.is_(True),
                    StaffingWorkAssignment.work_area_unit_id.in_([card["unit"].id for card in cards] or {-1})).scalar(),
        "total_assigned": sum(card["assigned"] for card in cards),
        "total_required": sum(card["planned"] for card in cards),
        "total_planned": sum(card["planned"] for card in cards),
        "total_open": sum(card["open_positions"] for card in cards),
        "total_extra": sum(card["extra_staffing"] for card in cards),
        "understaffed_work_areas": sum(1 for card in cards if card["open"] > 0),
        "missing_leadership_work_areas": sum(1 for card in cards if card["has_missing_leadership"]),
        "default_required_work_areas": sum(1 for card in cards if not card["required_configured"]),
        "default_planned_work_areas": sum(1 for card in cards if not card["planned_configured"]),
        "most_understaffed": gap_analysis["most_understaffed"],
        "most_overstaffed": gap_analysis["most_overstaffed"],
        "missing_leadership": gap_analysis["missing_leadership"],
        "default_required": [card for card in cards if not card["required_configured"]][:3],
        "default_planned": [card for card in cards if not card["planned_configured"]][:3],
    }

    return {
        "summary": summary,
        "hierarchy": staffing_hierarchy_tree(),
        "work_area_cards": cards,
        "selected_work_area": cards[0] if cards else None,
        "rollups": rollups,
        "sorts": units_by_type("sort"),
        "operations": operations,
        "departments": departments,
        "work_areas": _required_headcount_work_areas(selected_department, selected_operation),
        "filters": {
            "sort_id": str(selected_sort.id) if selected_sort else "",
            "operation_id": str(selected_operation.id) if selected_operation else "",
            "department_id": str(selected_department.id) if selected_department else "",
            "work_area_id": str(selected_work_area.id) if selected_work_area else "",
            "search": filters.get("search", ""),
            "understaffed_only": "1" if understaffed_only else "",
            "missing_leadership_only": "1" if missing_leadership_only else "",
        },
    }


def _board_operations(selected_sort):
    all_operations = units_by_type("operation")
    if selected_sort:
        return [operation for operation in all_operations if operation.parent_id == selected_sort.id]
    return all_operations


def _board_departments(selected_operation, operations):
    if selected_operation:
        return _departments_under(selected_operation)
    operation_ids = {operation.id for operation in operations}
    return (
        StaffingUnit.query.filter(
            StaffingUnit.unit_type == "department",
            StaffingUnit.parent_id.in_(operation_ids or {-1}),
        )
        .order_by(StaffingUnit.display_order, StaffingUnit.name)
        .all()
    )


def required_headcount_context(filters=None):
    filters = filters or {}
    selected_sort = _resolve_optional_unit(filters.get("sort_id"), "sort")
    selected_operation = _resolve_optional_unit(filters.get("operation_id"), "operation")
    selected_department = _resolve_optional_unit(filters.get("department_id"), "department")
    selected_work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    if selected_work_area:
        area_department, area_operation, area_sort = parent_chain_for_work_area(selected_work_area)
        selected_department = selected_department or area_department
        selected_operation = selected_operation or area_operation
        selected_sort = selected_sort or area_sort
    if selected_department and selected_operation is None:
        selected_operation = selected_department.parent
    if selected_operation and selected_sort is None:
        selected_sort = selected_operation.parent

    operations = _board_operations(selected_sort)
    departments = _board_departments(selected_operation, operations)
    assigned_by_work_area = _board_assigned_counts()
    rows = []
    for work_area in StaffingUnit.query.filter_by(unit_type="work_area", active=True).all():
        department, operation, sort = _board_parent_chain(work_area)
        if selected_sort and (not sort or sort.id != selected_sort.id):
            continue
        if selected_operation and (not operation or operation.id != selected_operation.id):
            continue
        if selected_department and (not department or department.id != selected_department.id):
            continue
        if selected_work_area and work_area.id != selected_work_area.id:
            continue
        assigned = int(assigned_by_work_area.get(work_area.id, 0) or 0)
        staffing_gap = staffing_gap_for_work_area(work_area, assigned)
        configured = staffing_gap["planned_configured"]
        planned = staffing_gap["planned"]
        rows.append(
            {
                "unit": work_area,
                "sort": sort,
                "operation": operation,
                "department": department,
                "path": unit_path(work_area),
                "configured": configured,
                "required": planned,
                "planned": planned,
                "assigned": assigned,
                "difference": assigned - planned,
                "gap": staffing_gap["gap"],
                "open_positions": staffing_gap["open_positions"],
                "extra_staffing": staffing_gap["extra_staffing"],
            }
        )
    rows.sort(
        key=lambda row: (
            row["sort"].display_order if row["sort"] else 0,
            row["sort"].name.lower() if row["sort"] else "",
            row["operation"].display_order if row["operation"] else 0,
            row["operation"].name.lower() if row["operation"] else "",
            row["department"].display_order if row["department"] else 0,
            row["department"].name.lower() if row["department"] else "",
            row["unit"].display_order,
            row["unit"].name.lower(),
            row["unit"].id,
        )
    )
    return {
        "rows": rows,
        "sorts": units_by_type("sort"),
        "operations": operations,
        "departments": departments,
        "work_areas": _required_headcount_work_areas(selected_department, selected_operation),
        "filters": {
            "sort_id": str(selected_sort.id) if selected_sort else "",
            "operation_id": str(selected_operation.id) if selected_operation else "",
            "department_id": str(selected_department.id) if selected_department else "",
            "work_area_id": str(selected_work_area.id) if selected_work_area else "",
        },
    }


def update_required_headcount(work_area, raw_required_headcount):
    if work_area.unit_type != "work_area":
        raise ValueError("Planned staffing can only be set for Work Areas.")
    work_area.required_headcount = _parse_optional_int(
        raw_required_headcount,
        minimum=0,
        label="Planned staffing",
    )
    db.session.flush()
    return work_area


def staffing_gap_for_work_area(work_area, assigned_count):
    assigned = int(assigned_count or 0)
    planned_configured = work_area.required_headcount is not None
    planned = int(work_area.required_headcount if planned_configured else assigned)
    gap = assigned - planned
    open_positions = max(0, planned - assigned)
    extra_staffing = max(0, assigned - planned)
    return {
        "work_area": work_area,
        "assigned": assigned,
        "assigned_staffing": assigned,
        "planned": planned,
        "planned_staffing": planned,
        "planned_configured": planned_configured,
        "open_positions": open_positions,
        "extra_staffing": extra_staffing,
        "gap": gap,
        "coverage": _coverage_percent(assigned, planned),
    }


def staffing_gap_analysis(cards, limit=3):
    understaffed = sorted(
        [card for card in cards if card["open_positions"] > 0],
        key=lambda row: (-row["open_positions"], row["unit"].name.lower(), row["unit"].id),
    )[:limit]
    overstaffed = sorted(
        [card for card in cards if card["extra_staffing"] > 0],
        key=lambda row: (-row["extra_staffing"], row["unit"].name.lower(), row["unit"].id),
    )[:limit]
    missing_leadership = [card for card in cards if card["has_missing_leadership"]][:limit]
    return {
        "most_understaffed": understaffed,
        "most_overstaffed": overstaffed,
        "missing_leadership": missing_leadership,
    }


def _required_headcount_work_areas(selected_department, selected_operation):
    query = StaffingUnit.query.filter_by(unit_type="work_area", active=True)
    if selected_department:
        query = query.filter(StaffingUnit.parent_id == selected_department.id)
    elif selected_operation:
        query = query.filter(StaffingUnit.id.in_(work_area_ids_under(selected_operation) or {-1}))
    return query.order_by(StaffingUnit.display_order, StaffingUnit.name).all()


def _board_assigned_counts():
    return {
        work_area_id: int(count or 0)
        for work_area_id, count in (
            db.session.query(
                StaffingWorkAssignment.work_area_unit_id,
                func.count(StaffingWorkAssignment.id),
            )
            .join(StaffingPerson)
            .filter(
                StaffingPerson.active.is_(True),
                StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS),
                StaffingWorkAssignment.active.is_(True),
            )
            .group_by(StaffingWorkAssignment.work_area_unit_id)
            .all()
        )
    }


def _board_leadership_index():
    index = {}
    counts = (
        db.session.query(
            StaffingLeadershipAssignment.unit_id,
            StaffingPerson.classification,
            func.count(StaffingLeadershipAssignment.id),
        )
        .join(StaffingPerson, StaffingLeadershipAssignment.person_id == StaffingPerson.id)
        .filter(
            StaffingLeadershipAssignment.active.is_(True),
            StaffingPerson.active.is_(True),
        )
        .group_by(StaffingLeadershipAssignment.unit_id, StaffingPerson.classification)
        .all()
    )
    for unit_id, classification, count in counts:
        index.setdefault(unit_id, {})[classification] = int(count)
    return index


def _board_parent_chain(work_area):
    return parent_chain_for_work_area(work_area)


def parent_chain_for_work_area(work_area):
    department = None
    operation = None
    sort = None
    if not work_area:
        return department, operation, sort
    parent = work_area.parent
    if parent and parent.unit_type == "department":
        department = parent
        operation = parent.parent if parent.parent and parent.parent.unit_type == "operation" else None
    elif parent and parent.unit_type == "operation":
        operation = parent
    if operation and operation.parent and operation.parent.unit_type == "sort":
        sort = operation.parent
    return department, operation, sort


def _board_work_area_leadership_counts(index, sort, operation, department, work_area):
    work_area_index = index.get(work_area.id if work_area else None, {})
    department_index = index.get(department.id if department else None, {})
    return {
        "pt_supervisors": int(work_area_index.get("part_time_supervisor", 0))
        + int(work_area_index.get("twenty_c_full_time_supervisor", 0)),
        "ft_supervisors": int(department_index.get("full_time_supervisor", 0))
        + int(department_index.get("twenty_c_full_time_supervisor", 0)),
        "managers": int(index.get(operation.id if operation else None, {}).get("manager", 0)),
        "division_managers": int(index.get(sort.id if sort else None, {}).get("division_manager", 0)),
    }


def _board_missing_leadership(leadership):
    missing = []
    if leadership["pt_supervisors"] <= 0:
        missing.append("PT Supervisor")
    if leadership["ft_supervisors"] <= 0:
        missing.append("FT Supervisor")
    if leadership["managers"] <= 0:
        missing.append("Manager")
    if leadership["division_managers"] <= 0:
        missing.append("Division Manager")
    return missing


def _coverage_percent(assigned, required):
    if required <= 0:
        return 100 if assigned > 0 else 100
    return int(round((assigned / required) * 100))


def _coverage_status(assigned, required, open_positions):
    if required <= 0 or open_positions <= 0 or assigned >= required:
        return "On Track", "green"
    coverage = assigned / required
    if coverage >= STAFFING_NEAR_TARGET_THRESHOLD:
        return "Near Target", "yellow"
    return "Understaffed", "red"


def _board_rollups(cards, key):
    buckets = {}
    for card in cards:
        unit = card.get(key)
        if not unit:
            continue
        bucket = buckets.setdefault(
            unit.id,
            {
                "unit": unit,
                "path": unit_path(unit),
                "assigned": 0,
                "required": 0,
                "planned": 0,
                "open": 0,
                "extra": 0,
                "extra_staffing": 0,
                "coverage": 100,
                "work_area_count": 0,
            },
        )
        bucket["assigned"] += card["assigned"]
        bucket["required"] += card["planned"]
        bucket["planned"] += card["planned"]
        bucket["open"] += card["open_positions"]
        bucket["extra"] += card["extra_staffing"]
        bucket["extra_staffing"] += card["extra_staffing"]
        bucket["work_area_count"] += 1
    for bucket in buckets.values():
        bucket["coverage"] = _coverage_percent(bucket["assigned"], bucket["required"])
    return sorted(
        buckets.values(),
        key=lambda row: (
            row["unit"].display_order,
            row["unit"].name.lower(),
            row["unit"].id,
        ),
    )


def seniority_context(filters=None):
    filters = filters or {}
    sorts = units_by_type("sort")
    all_operations = units_by_type("operation")
    selected_sort = _resolve_optional_unit(filters.get("sort_id"), "sort")
    operations = [
        operation
        for operation in all_operations
        if selected_sort is None or operation.parent_id == selected_sort.id
    ]
    selected_operation = _resolve_selected_operation(filters.get("operation_id"), operations, all_operations)
    if selected_operation and selected_sort is None:
        selected_sort = selected_operation.parent

    include_management = _parse_bool(filters.get("include_management"), default=False)
    rows = []
    if selected_operation:
        allowed_work_area_ids = work_area_ids_under(selected_operation)
        rows.extend(
            _seniority_work_assignment_rows(
                selected_operation,
                allowed_work_area_ids,
                filters,
            )
        )
        if include_management:
            rows.extend(_seniority_management_rows(selected_operation, filters))

    rows.sort(
        key=lambda row: (
            row["person"].seniority_date or date.max,
            str(row["person"].employee_id or ""),
            row["person"].id,
            row["scope_name"],
        )
    )
    for index, row in enumerate(rows, start=1):
        row["rank"] = index

    counts = {
        "total": len(rows),
        "part_time": sum(1 for row in rows if row["person"].classification == "part_time"),
        "combo": sum(1 for row in rows if row["person"].classification == "full_time_combo"),
        "supervisors": sum(1 for row in rows if row["person"].classification in SUPERVISOR_CLASSIFICATIONS),
        "managers": sum(1 for row in rows if row["person"].classification in MANAGER_CLASSIFICATIONS),
    }

    selected_department = _resolve_optional_unit(filters.get("department_id"), "department")
    selected_work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    return {
        "sorts": sorts,
        "operations": operations,
        "departments": _departments_under(selected_operation),
        "work_areas": _work_areas_under(selected_operation),
        "selected_sort": selected_sort,
        "selected_operation": selected_operation,
        "selected_department": selected_department,
        "selected_work_area": selected_work_area,
        "rows": rows,
        "counts": counts,
        "include_management": include_management,
        "filters": {
            "sort_id": str(selected_sort.id) if selected_sort else "",
            "operation_id": str(selected_operation.id) if selected_operation else "",
            "classification": filters.get("classification", ""),
            "employee_status": filters.get("employee_status", ""),
            "department_id": filters.get("department_id", ""),
            "work_area_id": filters.get("work_area_id", ""),
            "search": filters.get("search", ""),
            "active": filters.get("active", "active") or "active",
            "include_management": "1" if include_management else "",
        },
        "hierarchy": staffing_hierarchy_tree(),
    }


def people_context(filters=None, user=None, *, allowed_unit_ids=None):
    filters = filters or {}
    filters = _with_default_management_scope(filters, user)
    sorts = units_by_type("sort")
    all_operations = units_by_type("operation")
    selected_sort = _resolve_optional_unit(filters.get("sort_id"), "sort")
    operations = [
        operation
        for operation in all_operations
        if selected_sort is None or operation.parent_id == selected_sort.id
    ]
    selected_operation = _resolve_optional_unit(filters.get("operation_id"), "operation")
    if selected_operation and selected_sort and selected_operation.parent_id != selected_sort.id:
        selected_operation = None
    if selected_operation and selected_sort is None:
        selected_sort = selected_operation.parent
    selected_department = _resolve_optional_unit(filters.get("department_id"), "department")
    selected_work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    if selected_work_area:
        area_department, area_operation, area_sort = parent_chain_for_work_area(selected_work_area)
        selected_department = selected_department or area_department
        selected_operation = selected_operation or area_operation
        selected_sort = selected_sort or area_sort
    if selected_department and selected_operation is None:
        selected_operation = selected_department.parent
    if selected_operation and selected_sort is None:
        selected_sort = selected_operation.parent
    if selected_sort:
        operations = [
            operation
            for operation in all_operations
            if operation.parent_id == selected_sort.id
        ]

    selected_unit = selected_work_area or selected_department or selected_operation or selected_sort
    detail_query = _filtered_people_query(filters, selected_unit, allowed_unit_ids)
    query = detail_query
    classification = str(filters.get("classification") or "").strip()
    leadership_only = _parse_bool(filters.get("leadership_only"), default=False)
    if selected_unit and not leadership_only and classification not in MANAGEMENT_CLASSIFICATIONS:
        # Scoped People already renders canonical management separately. The roster below
        # is the employee roster and must never duplicate supervisors/managers into it.
        query = query.filter(
            StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS)
        )
    has_work = StaffingPerson.work_assignments.any(StaffingWorkAssignment.active.is_(True))
    count_fields = {
        "active": StaffingPerson.active.is_(True),
        "inactive": StaffingPerson.active.is_(False),
        "supervisors": StaffingPerson.classification.in_(SUPERVISOR_CLASSIFICATIONS),
        "managers": StaffingPerson.classification.in_(MANAGER_CLASSIFICATIONS),
        "assigned": has_work,
        "unassigned": db.and_(~has_work, StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS)),
    }
    totals = query.with_entities(
        func.count(StaffingPerson.id),
        *(func.sum(case((condition, 1), else_=0)) for condition in count_fields.values()),
    ).one()
    total_matches = totals[0]
    counts = dict(zip(count_fields, (int(value or 0) for value in totals[1:])))
    ordered = query.order_by(func.lower(StaffingPerson.last_name),
        func.lower(StaffingPerson.first_name), func.coalesce(StaffingPerson.employee_id, ""), StaffingPerson.id)
    page, per_page = _pagination_from_filters(filters)
    if per_page:
        total_pages = max((total_matches + per_page - 1) // per_page, 1)
        page = min(page, total_pages)
        start = (page - 1) * per_page
        displayed_people = ordered.offset(start).limit(per_page).all()
    else:
        total_pages = 1
        displayed_people = ordered.all()

    # An off-page drawer still obeys the exact same filters/scope, but management
    # remains selectable even though the default scoped roster is employee-only.
    selected_id = _parse_positive_int(filters.get("person_id"), default=0)
    detail_person = None
    if selected_id and selected_id not in {person.id for person in displayed_people}:
        detail_person = detail_query.filter(StaffingPerson.id == selected_id).first()
    rows = _people_rows(displayed_people + ([detail_person] if detail_person else []), selected_unit)
    paginated_rows = rows[:len(displayed_people)]
    selected_person = _resolve_people_detail(filters.get("person_id"), rows)
    if selected_person:
        selected_person["assignment_display"] = _people_detail_assignment_display(
            selected_person
        )

    counts.update(total=total_matches, shown=len(paginated_rows))

    return {
        "sorts": sorts,
        "operations": operations,
        "departments": _departments_under(selected_operation),
        "direct_work_areas": _direct_child_work_areas(selected_operation),
        "department_work_areas": _direct_child_work_areas(selected_department),
        "work_areas": _work_areas_under(selected_operation),
        "selected_sort": selected_sort,
        "selected_operation": selected_operation,
        "selected_department": selected_department,
        "selected_work_area": selected_work_area,
        "selected_unit": selected_unit,
        "selected_unit_leadership": (
            _leadership_assignments_for_unit(selected_unit)
            if selected_unit and (allowed_unit_ids is None or selected_unit.id in allowed_unit_ids) else []
        ),
        "rows": paginated_rows,
        # Reports explicitly request per_page=all; paginated People never keeps
        # an additional full-roster collection behind the visible page.
        "all_rows": paginated_rows,
        "counts": counts,
        "selected_person": selected_person,
        "leadership_only": _parse_bool(filters.get("leadership_only"), default=False),
        "assignment_status": str(filters.get("assignment_status") or "").strip(),
        "pagination": {
            "page": page,
            "per_page": per_page or total_matches or PEOPLE_DEFAULT_PAGE_SIZE,
            "total": total_matches,
            "total_pages": total_pages,
            "has_previous": bool(per_page and page > 1),
            "has_next": bool(per_page and page < total_pages),
        },
        "filters": {
            "sort_id": str(selected_sort.id) if selected_sort else "",
            "operation_id": str(selected_operation.id) if selected_operation else "",
            "classification": filters.get("classification", ""),
            "employee_status": filters.get("employee_status", ""),
            "department_id": filters.get("department_id", ""),
            "work_area_id": filters.get("work_area_id", ""),
            "search": filters.get("search", ""),
            "active": filters.get("active", "active") or "active",
            "assignment_status": filters.get("assignment_status", ""),
            "page": str(page),
            "per_page": str(per_page or "all"),
            "leadership_only": "1" if _parse_bool(filters.get("leadership_only"), default=False) else "",
            "person_id": str(selected_person["person"].id) if selected_person else "",
        },
        "hierarchy": staffing_hierarchy_tree(),
    }


def _people_search_selected_unit(filters):
    """Resolve only the hierarchy scope needed for bounded People typeahead."""
    work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    if work_area:
        return work_area
    department = _resolve_optional_unit(filters.get("department_id"), "department")
    if department:
        return department
    operation = _resolve_optional_unit(filters.get("operation_id"), "operation")
    if operation:
        return operation
    return _resolve_optional_unit(filters.get("sort_id"), "sort")


def people_search_suggestions(filters=None, user=None, limit=8, *, allowed_unit_ids=None):
    """Return a small read-only People search result set without loading the full console."""
    filters = _with_default_management_scope(dict(filters or {}), user)
    search = str(filters.get("search") or "").strip()
    if len(search) < 2:
        return []
    selected_unit = _people_search_selected_unit(filters)
    query = _filtered_people_query(filters, selected_unit, allowed_unit_ids)
    people = (
        query.order_by(
            func.lower(StaffingPerson.last_name),
            func.lower(StaffingPerson.first_name),
            func.coalesce(StaffingPerson.employee_id, ""),
            StaffingPerson.id,
        )
        .limit(max(1, min(int(limit or 8), 12)))
        .all()
    )
    person_ids = [person.id for person in people]
    area_labels = {}
    if person_ids:
        assignments = (
            StaffingWorkAssignment.query
            .filter(
                StaffingWorkAssignment.active.is_(True),
                StaffingWorkAssignment.person_id.in_(person_ids),
            )
            .options(joinedload(StaffingWorkAssignment.work_area))
            .order_by(StaffingWorkAssignment.person_id, StaffingWorkAssignment.id)
            .all()
        )
        for assignment in assignments:
            if assignment.work_area:
                area_labels.setdefault(assignment.person_id, []).append(
                    assignment.work_area.name
                )
    return [
        {
            "id": person.id,
            "name": f"{person.last_name}, {person.first_name}",
            "employee_id": person.employee_id,
            "classification": CLASSIFICATION_LABELS.get(
                person.classification, person.classification
            ),
            "work_area": " / ".join(dict.fromkeys(area_labels.get(person.id, [])))
            or ("Management" if person.classification in MANAGEMENT_CLASSIFICATIONS else "Unassigned"),
        }
        for person in people
    ]


def selectable_parent_units(unit_type):
    expected_parent_type = PARENT_TYPE_BY_UNIT_TYPE.get(unit_type)
    if expected_parent_type is None:
        return []
    if isinstance(expected_parent_type, tuple):
        return (
            StaffingUnit.query.filter(StaffingUnit.unit_type.in_(expected_parent_type))
            .order_by(StaffingUnit.unit_type, StaffingUnit.display_order, StaffingUnit.name)
            .all()
        )
    return (
        StaffingUnit.query.filter_by(unit_type=expected_parent_type)
        .order_by(StaffingUnit.display_order, StaffingUnit.name)
        .all()
    )


def work_area_units():
    return (
        StaffingUnit.query.filter_by(unit_type="work_area")
        .order_by(StaffingUnit.display_order, StaffingUnit.name)
        .all()
    )


def management_candidates_for_unit(unit):
    if not unit:
        return []
    candidates = []
    management_people = (
        StaffingPerson.query
        .filter(
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(MANAGEMENT_CLASSIFICATIONS),
        )
        .order_by(StaffingPerson.last_name, StaffingPerson.first_name, StaffingPerson.employee_id)
        .all()
    )
    for person in management_people:
        try:
            leadership_level = default_leadership_level_for(person, unit)
        except ValueError:
            continue
        candidates.append(
            {
                "person": person,
                "leadership_level": leadership_level,
            }
        )
    return candidates


def units_by_type(unit_type):
    return (
        StaffingUnit.query.filter_by(unit_type=unit_type)
        .order_by(StaffingUnit.display_order, StaffingUnit.name)
        .all()
    )


def unit_ids_under(unit):
    ids = {unit.id}
    for child in unit.children:
        ids.update(unit_ids_under(child))
    return ids


def work_area_ids_under(unit):
    if unit.unit_type == "work_area":
        return {unit.id}
    ids = set()
    for child in unit.children:
        ids.update(work_area_ids_under(child))
    return ids


def _management_scope_labels(assignments, units_by_id):
    """Describe actual leadership scope in hierarchy order without lazy queries."""
    labels = {}
    for assignment in assignments:
        unit = units_by_id.get(assignment.unit_id)
        if not assignment.active or not unit or not unit.active:
            continue
        path, seen, cursor = [], set(), unit
        while cursor and cursor.id not in seen:
            seen.add(cursor.id)
            path.append(cursor)
            cursor = units_by_id.get(cursor.parent_id)
        ancestor_type = "department" if unit.unit_type == "work_area" else "sort"
        ancestor = next((item for item in path[1:] if item.unit_type == ancestor_type), None)
        label = f"{ancestor.name} · {unit.name}" if ancestor else unit.name
        order = tuple((item.display_order or 0, item.name.lower(), item.id) for item in reversed(path))
        labels.setdefault(assignment.person_id, []).append((order, label))
    return {
        person_id: list(dict.fromkeys(label for _, label in sorted(values)))
        for person_id, values in labels.items()
    }


def org_chart_context(selected_unit_id=None):
    selected_unit = None
    if selected_unit_id:
        try:
            selected_unit = db.session.get(StaffingUnit, int(selected_unit_id))
        except (TypeError, ValueError):
            selected_unit = None
    root_units = units_by_type("sort")
    current_children = []
    if selected_unit:
        current_children = sorted(
            selected_unit.children,
            key=lambda row: (row.display_order, row.unit_type, row.name.lower(), row.id),
        )
    else:
        current_children = root_units
    units = StaffingUnit.query.order_by(
        StaffingUnit.unit_type,
        StaffingUnit.display_order,
        StaffingUnit.name,
    ).all()
    unit_card_meta = _org_chart_unit_meta()
    management_scope_labels = _management_scope_labels(
        [assignment for meta in unit_card_meta.values() for assignment in meta["leadership"]],
        {unit.id: unit for unit in units},
    )
    selected_detail = unit_card_meta.get(selected_unit.id) if selected_unit else None
    breadcrumb = unit_breadcrumb(selected_unit)
    selected_sort = next(
        (unit for unit in breadcrumb if unit.unit_type == "sort"),
        None,
    )
    work_area_detail = None
    if selected_unit and selected_unit.unit_type == "work_area":
        assigned_count = StaffingWorkAssignment.query.filter_by(
            work_area_unit_id=selected_unit.id,
            active=True,
        ).count()
        pt_supervisors = [
            assignment
            for assignment in selected_unit.leadership_assignments
            if assignment.active
            and assignment.person.classification == "part_time_supervisor"
        ]
        work_area_detail = {
            "unit": selected_unit,
            "path": unit_path(selected_unit),
            "assigned_count": assigned_count,
            "pt_supervisors": pt_supervisors,
            "required_headcount": selected_unit.required_headcount,
        }
    return {
        "tree": staffing_hierarchy_tree(),
        "selected_unit": selected_unit,
        "selected_sort": selected_sort,
        "breadcrumb": breadcrumb,
        "current_children": current_children,
        "unit_card_meta": unit_card_meta,
        "management_scope_labels": management_scope_labels,
        "selected_detail": selected_detail,
        "work_area_detail": work_area_detail,
        "units": units,
        "sorts": units_by_type("sort"),
        "operations": units_by_type("operation"),
        "departments": units_by_type("department"),
        "parent_units": selectable_parent_units("work_area"),
    }


def management_org_chart_context(selected_person_id=None, selected_unit_id=None):
    people = (
        StaffingPerson.query.filter(
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(MANAGEMENT_CLASSIFICATIONS),
        )
        .order_by(
            StaffingPerson.last_name,
            StaffingPerson.first_name,
            StaffingPerson.employee_id,
        )
        .all()
    )
    person_ids = {person.id for person in people}
    people_by_id = {person.id: person for person in people}
    relationships = StaffingReportingRelationship.query.filter(
        StaffingReportingRelationship.active.is_(True),
        StaffingReportingRelationship.person_id.in_(person_ids or {-1}),
    ).all()
    leadership_assignments = StaffingLeadershipAssignment.query.filter(
        StaffingLeadershipAssignment.active.is_(True),
        StaffingLeadershipAssignment.person_id.in_(person_ids or {-1}),
    ).all()
    affiliations = StaffingTwentyCAffiliation.query.filter(
        StaffingTwentyCAffiliation.active.is_(True),
        StaffingTwentyCAffiliation.twenty_c_person_id.in_(person_ids or {-1}),
        StaffingTwentyCAffiliation.ft_supervisor_person_id.in_(person_ids or {-1}),
    ).order_by(
        StaffingTwentyCAffiliation.affiliation_type,
        StaffingTwentyCAffiliation.id,
    ).all()
    affiliations_by_twenty_c = {}
    secondary_by_supervisor = {}
    for affiliation in affiliations:
        affiliations_by_twenty_c.setdefault(
            affiliation.twenty_c_person_id, []
        ).append(affiliation)
        if affiliation.affiliation_type == "secondary":
            secondary_by_supervisor.setdefault(
                affiliation.ft_supervisor_person_id, []
            ).append(affiliation)
    primary_supervisor_by_twenty_c = {
        row.twenty_c_person_id: row.ft_supervisor_person_id
        for row in affiliations
        if row.affiliation_type == "primary"
    }
    units = StaffingUnit.query.order_by(
        StaffingUnit.display_order,
        StaffingUnit.name,
        StaffingUnit.id,
    ).all()
    units_by_id = {unit.id: unit for unit in units}
    unit_paths = {
        unit.id: _unit_path_from_map(unit, units_by_id)
        for unit in units
    }

    assignments_by_person = {}
    for assignment in leadership_assignments:
        unit = units_by_id.get(assignment.unit_id)
        if not unit:
            continue
        assignments_by_person.setdefault(assignment.person_id, []).append(assignment)
    for assignments in assignments_by_person.values():
        assignments.sort(
            key=lambda row: (
                unit_paths.get(row.unit_id, "").lower(),
                row.leadership_level,
                row.id,
            )
        )

    relationship_by_person = {}
    for relationship in relationships:
        person = people_by_id.get(relationship.person_id)
        reports_to_person = people_by_id.get(relationship.reports_to_person_id)
        if not _reporting_tiers_are_valid(person, reports_to_person):
            continue
        relationship_by_person[person.id] = relationship

    children_by_supervisor = {}
    for person_id, relationship in relationship_by_person.items():
        children_by_supervisor.setdefault(
            relationship.reports_to_person_id,
            [],
        ).append(person_id)
    for child_ids in children_by_supervisor.values():
        child_ids.sort(key=lambda row_id: _management_person_sort_key(people_by_id[row_id]))

    def build_tree(person, ancestors=None, affiliation_type=None):
        ancestors = set(ancestors or ())
        if person.id in ancestors:
            return {"person": person, "children": [], "mismatch": True, "affiliation_type": affiliation_type}
        next_ancestors = ancestors | {person.id}
        relationship = relationship_by_person.get(person.id)
        alignment = None
        if relationship:
            alignment = _operational_reporting_alignment(
                person.id,
                relationship.reports_to_person_id,
                people_by_id,
                assignments_by_person,
                units_by_id,
                primary_supervisor_by_twenty_c,
            )
        if person.classification == "twenty_c_full_time_supervisor" and relationship:
            matching = next(
                (
                    row
                    for row in affiliations_by_twenty_c.get(person.id, ())
                    if row.ft_supervisor_person_id == relationship.reports_to_person_id
                ),
                None,
            )
            affiliation_type = matching.affiliation_type if matching else None
        return {
            "person": person,
            "children": [
                build_tree(people_by_id[child_id], next_ancestors)
                for child_id in children_by_supervisor.get(person.id, [])
            ],
            "affiliation_aliases": [
                {
                    "person": people_by_id[row.twenty_c_person_id],
                    "affiliation_type": "secondary",
                }
                for row in secondary_by_supervisor.get(person.id, ())
                if row.twenty_c_person_id in people_by_id
            ],
            "mismatch": alignment is False,
            "affiliation_type": affiliation_type,
        }

    division_managers = sorted(
        (
            person
            for person in people
            if person.classification == "division_manager"
        ),
        key=_management_person_sort_key,
    )
    unassigned_people = sorted(
        (
            person
            for person in people
            if person.classification in REPORTING_TARGET_CLASSIFICATION
            and person.id not in relationship_by_person
        ),
        key=_management_person_sort_key,
    )
    tree = [build_tree(person) for person in division_managers]
    unassigned_tree = [build_tree(person) for person in unassigned_people]

    selected_person = None
    try:
        selected_person = people_by_id.get(int(selected_person_id))
    except (TypeError, ValueError):
        selected_person = None

    selected_detail = None
    if selected_person:
        relationship = relationship_by_person.get(selected_person.id)
        reports_to_person = (
            people_by_id.get(relationship.reports_to_person_id)
            if relationship
            else None
        )
        alignment = None
        if reports_to_person:
            alignment = _operational_reporting_alignment(
                selected_person.id,
                reports_to_person.id,
                people_by_id,
                assignments_by_person,
                units_by_id,
                primary_supervisor_by_twenty_c,
            )
        target_classification = REPORTING_TARGET_CLASSIFICATION.get(
            selected_person.classification
        )
        candidates = []
        if target_classification:
            for candidate in people:
                if candidate.classification != target_classification:
                    continue
                suggested = _operational_reporting_alignment(
                    selected_person.id,
                    candidate.id,
                    people_by_id,
                    assignments_by_person,
                    units_by_id,
                    primary_supervisor_by_twenty_c,
                )
                candidates.append(
                    {
                        "person": candidate,
                        "suggested": suggested is True,
                    }
                )
            candidates.sort(
                key=lambda row: (
                    not row["suggested"],
                    _management_person_sort_key(row["person"]),
                )
            )

        selected_detail = {
            "person": selected_person,
            "relationship": relationship,
            "relationship_revision": reporting_relationship_revision(relationship),
            "reports_to_person": reports_to_person,
            "operational_assignments": [
                {
                    "assignment": assignment,
                    "unit": units_by_id[assignment.unit_id],
                    "path": unit_paths[assignment.unit_id],
                }
                for assignment in assignments_by_person.get(selected_person.id, [])
                if assignment.unit_id in units_by_id
            ],
            "ft_supervisor_affiliations": [
                {
                    "affiliation": affiliation,
                    "supervisor": people_by_id.get(
                        affiliation.ft_supervisor_person_id
                    ),
                    "sort": units_by_id.get(affiliation.sort_unit_id),
                }
                for affiliation in affiliations_by_twenty_c.get(
                    selected_person.id, ()
                )
            ],
            "mismatch": alignment is False,
            "comparison_available": alignment is not None,
            "target_classification": target_classification,
            "candidates": candidates,
        }

    # Presentation-only projection of the same validated reporting relationships.
    # Operational affiliation is navigation context, never an inferred manager.
    try:
        selected_unit = units_by_id.get(int(selected_unit_id))
    except (TypeError, ValueError):
        selected_unit = None
    selected_sort = None
    cursor = selected_unit
    seen_unit_ids = set()
    while cursor and cursor.id not in seen_unit_ids:
        seen_unit_ids.add(cursor.id)
        if cursor.unit_type == "sort":
            selected_sort = cursor
            break
        cursor = units_by_id.get(cursor.parent_id)
    unit_ancestors = {}
    for unit in units:
        lineage = set()
        cursor = unit
        while cursor and cursor.id not in lineage:
            lineage.add(cursor.id)
            cursor = units_by_id.get(cursor.parent_id)
        unit_ancestors[unit.id] = lineage
    visible_people = [person for person in people if not selected_unit or any(
        selected_unit.id in unit_ancestors.get(assignment.unit_id, set())
        for assignment in assignments_by_person.get(person.id, ())
    )]
    manager_id = (
        relationship_by_person[selected_person.id].reports_to_person_id
        if selected_person and selected_person.id in relationship_by_person else None
    )
    peers = [people_by_id[pid] for pid in children_by_supervisor.get(manager_id, ())
             if not selected_person or pid != selected_person.id]
    path = []
    cursor = selected_person
    seen = set()
    while cursor and cursor.id not in seen:
        seen.add(cursor.id)
        path.append(cursor)
        relationship = relationship_by_person.get(cursor.id)
        cursor = people_by_id.get(relationship.reports_to_person_id) if relationship else None
    # Scope selects roots by direct leadership assignment; descendants use Reports To only.
    root_people = [person for person in people if any(
        assignment.unit_id == selected_unit.id and units_by_id[assignment.unit_id].active
        for assignment in assignments_by_person.get(person.id, ())
    )] if selected_unit else [person for person in people if person.id not in relationship_by_person]
    root_people.sort(key=_management_person_sort_key)
    scope_children = {}
    for unit in units:
        scope_children.setdefault(unit.parent_id, []).append(unit)
    for siblings in scope_children.values():
        siblings.sort(key=lambda unit: (unit.display_order, unit.name.casefold(), unit.id))
    def scope_branch(unit, ancestors=()):
        return {"unit": unit, "children": [scope_branch(child, ancestors + (unit.id,))
            for child in scope_children.get(unit.id, ()) if child.id not in ancestors + (unit.id,)]}
    scope_hierarchy = [scope_branch(unit) for unit in scope_children.get(None, ())]
    return {
        "tree": tree,
        "scope_tree": [build_tree(person) for person in root_people],
        "scope_hierarchy": scope_hierarchy,
        "units": units,
        "management_scope_labels": _management_scope_labels(leadership_assignments, units_by_id),
        "unassigned_tree": unassigned_tree,
        "navigator": [{"unit": unit, "path": unit_paths[unit.id]} for unit in units],
        "selected_unit": selected_unit,
        "selected_sort": selected_sort,
        "visible_people": visible_people,
        "peers": peers,
        "direct_reports": [people_by_id[pid] for pid in children_by_supervisor.get(
            selected_person.id if selected_person else None, ())],
        "reporting_path": list(reversed(path)),
        "unassigned_count": len(unassigned_people),
        "selected_person": selected_person,
        "selected_detail": selected_detail,
        "people_count": len(people),
    }


def _reporting_tiers_are_valid(person, reports_to_person):
    if not person or not reports_to_person or not person.active or not reports_to_person.active:
        return False
    return (
        REPORTING_TARGET_CLASSIFICATION.get(person.classification)
        == reports_to_person.classification
        and person.id != reports_to_person.id
    )


def _management_person_sort_key(person):
    return (
        MANAGEMENT_TREE_CLASSIFICATION_ORDER.get(person.classification, 99),
        person.last_name.lower(),
        person.first_name.lower(),
        person.employee_id.lower(),
        person.id,
    )


def _unit_path_from_map(unit, units_by_id):
    names = []
    visited = set()
    current = unit
    while current and current.id not in visited:
        visited.add(current.id)
        names.append(current.name)
        current = units_by_id.get(current.parent_id)
    return " / ".join(reversed(names))


def _operational_reporting_alignment(
    person_id,
    reports_to_person_id,
    people_by_id,
    assignments_by_person,
    units_by_id,
    primary_supervisor_by_twenty_c=None,
):
    person = people_by_id.get(person_id)
    reports_to_person = people_by_id.get(reports_to_person_id)
    if not _reporting_tiers_are_valid(person, reports_to_person):
        return False
    person_assignments = assignments_by_person.get(person_id, [])
    supervisor_assignments = assignments_by_person.get(reports_to_person_id, [])
    if not person_assignments or not supervisor_assignments:
        return None

    person_units = [
        units_by_id.get(assignment.unit_id)
        for assignment in person_assignments
        if units_by_id.get(assignment.unit_id)
    ]
    supervisor_units = [
        units_by_id.get(assignment.unit_id)
        for assignment in supervisor_assignments
        if units_by_id.get(assignment.unit_id)
    ]
    if person.classification == "part_time_supervisor":
        expected_department_ids = {
            unit.parent_id
            for unit in person_units
            if unit.unit_type == "work_area"
            and units_by_id.get(unit.parent_id)
            and units_by_id[unit.parent_id].unit_type == "department"
        }
        return any(
            unit.unit_type == "department" and unit.id in expected_department_ids
            for unit in supervisor_units
        )
    if person.classification == "full_time_specialist":
        for specialist_unit in person_units:
            for supervisor_unit in supervisor_units:
                if supervisor_unit.unit_type != "department":
                    continue
                if specialist_unit.unit_type == "department" and specialist_unit.id == supervisor_unit.id:
                    return True
                if specialist_unit.unit_type == "operation" and supervisor_unit.parent_id == specialist_unit.id:
                    return True
        return False
    if person.classification == "twenty_c_full_time_supervisor":
        if primary_supervisor_by_twenty_c is None:
            primary = StaffingTwentyCAffiliation.query.filter_by(
                twenty_c_person_id=person.id,
                ft_supervisor_person_id=reports_to_person.id,
                affiliation_type="primary",
                active=True,
            ).first()
            return True if primary else False
        return (
            primary_supervisor_by_twenty_c.get(person.id)
            == reports_to_person.id
        )
    if person.classification == "full_time_supervisor":
        expected_operation_ids = {
            unit.parent_id
            for unit in person_units
            if unit.unit_type == "department"
        }
        return any(
            unit.unit_type == "operation" and unit.id in expected_operation_ids
            for unit in supervisor_units
        )
    if person.classification == "manager":
        expected_sort_ids = {
            unit.parent_id
            for unit in person_units
            if unit.unit_type == "operation"
        }
        return any(
            unit.unit_type == "sort" and unit.id in expected_sort_ids
            for unit in supervisor_units
        )
    return None


def unit_breadcrumb(unit):
    if not unit:
        return []
    breadcrumb = []
    current = unit
    while current:
        breadcrumb.append(current)
        current = current.parent
    return list(reversed(breadcrumb))


def management_attendance_context_for_user(user):
    account_is_management = bool(getattr(user, "is_management", False))
    employee_id = str(getattr(user, "employee_id", "") or "").strip()
    if not employee_id:
        if not account_is_management:
            return {"is_management": False, "person": None, "assignments": [], "message": ""}
        return {
            "is_management": True,
            "person": None,
            "assignments": [],
            "message": "Add an Employee ID to your NeoApps account before assigned staffing scope can resolve.",
        }
    person = linked_person(user)
    staffing_is_management = bool(
        person
        and person.active
        and person.classification in MANAGEMENT_CLASSIFICATIONS
    )
    is_management = account_is_management or staffing_is_management
    if not is_management:
        return {"is_management": False, "person": person, "assignments": [], "message": ""}
    if not person:
        return {
            "is_management": True,
            "person": None,
            "assignments": [],
            "message": "Create a matching PEOPLE record before assigned staffing scope can resolve.",
        }
    assignments = (
        StaffingLeadershipAssignment.query.options(
            joinedload(StaffingLeadershipAssignment.unit)
        )
        .filter_by(person_id=person.id, active=True)
        .order_by(StaffingLeadershipAssignment.id)
        .all()
    )
    scoped_assignments = [(assignment, None) for assignment in assignments]
    if person.classification == "twenty_c_full_time_supervisor":
        affiliations = (
            StaffingTwentyCAffiliation.query.filter_by(
                twenty_c_person_id=person.id,
                active=True,
            )
            .order_by(
                case(
                    (StaffingTwentyCAffiliation.affiliation_type == "primary", 0),
                    else_=1,
                ),
                StaffingTwentyCAffiliation.id,
            )
            .all()
        )
        supervisor_ids = {row.ft_supervisor_person_id for row in affiliations}
        supervisor_assignments = (
            StaffingLeadershipAssignment.query.options(
                joinedload(StaffingLeadershipAssignment.unit)
            )
            .filter(
                StaffingLeadershipAssignment.active.is_(True),
                StaffingLeadershipAssignment.person_id.in_(supervisor_ids or {-1}),
            )
            .order_by(StaffingLeadershipAssignment.id)
            .all()
        )
        assignments_by_supervisor = {}
        for assignment in supervisor_assignments:
            assignments_by_supervisor.setdefault(assignment.person_id, []).append(
                assignment
            )
        scoped_assignments = [
            (assignment, affiliation.affiliation_type)
            for affiliation in affiliations
            for assignment in assignments_by_supervisor.get(
                affiliation.ft_supervisor_person_id, ()
            )
        ] + scoped_assignments
    seen_unit_ids = set()
    cards = [
        {
            "assignment": assignment,
            "unit": assignment.unit,
            "path": unit_path(assignment.unit),
            "label": (
                f"{affiliation_type.title()} FT Affiliation"
                if affiliation_type
                else _attendance_scope_label(assignment)
            ),
            "scope_key": _attendance_scope_key(assignment.unit),
        }
        for assignment, affiliation_type in scoped_assignments
        if assignment.unit
        and assignment.unit.active
        and assignment.unit_id not in seen_unit_ids
        and not seen_unit_ids.add(assignment.unit_id)
    ]
    return {
        "is_management": True,
        "person": person,
        "assignments": cards,
        "message": "" if cards else "No leadership assignment is linked to your PEOPLE record yet.",
    }


def _attendance_scope_label(assignment):
    if assignment.leadership_level == "work_area":
        return "Work Area Attendance"
    if assignment.leadership_level == "department":
        return "Department Attendance"
    if assignment.leadership_level == "operation":
        return "Operation Attendance"
    if assignment.leadership_level == "sort":
        return "Sort Attendance"
    return "Attendance"


def _attendance_scope_key(unit):
    return f"{unit.unit_type}_id"


def create_staffing_group(values):
    name = _validated_staffing_group_name(values.get("name"))
    group = StaffingGroup(
        name=name,
        active=_parse_bool(values.get("active"), default=True),
    )
    db.session.add(group)
    db.session.flush()
    _replace_staffing_group_memberships(
        group,
        _submitted_staffing_group_unit_ids(values),
    )
    return group


def update_staffing_group(group, values):
    if not group:
        raise ValueError("The selected Staffing Group was not found.")
    group.name = _validated_staffing_group_name(values.get("name"), group.id)
    group.active = _parse_bool(values.get("active"), default=False)
    _replace_staffing_group_memberships(
        group,
        _submitted_staffing_group_unit_ids(values),
    )
    db.session.flush()
    return group


def staffing_groups_context():
    all_hierarchy = _daily_attendance_hierarchy(include_inactive=True)
    active_hierarchy = _staffing_hierarchy_from_units(
        unit for unit in all_hierarchy["units"] if unit.active
    )
    definitions = _staffing_group_definitions(
        all_hierarchy,
        active_only=False,
    )
    operation = current_night_attendance_operation()
    ready = False
    message = ATTENDANCE_OPERATION_MISSING_MESSAGE
    staffing_sort = None
    roster_rows = []
    if operation:
        try:
            staffing_sort = _staffing_sort_for_operation(operation, active_hierarchy)
        except ValueError as error:
            message = str(error)
        else:
            assignments = _daily_attendance_assignments(
                staffing_sort,
                staffing_sort,
                active_hierarchy,
            )
            existing = _daily_attendance_records(
                [assignment.person_id for assignment in assignments],
                operation,
                staffing_sort,
            )
            roster_rows = _daily_attendance_rows(
                assignments,
                existing,
                active_hierarchy,
            )
            ready = True
            message = ""

    group_rows = _daily_staffing_group_rollups(
        definitions,
        roster_rows,
        active_hierarchy,
    )
    membership_options = [
        {
            "unit": unit,
            "label": _daily_attendance_unit_path(unit, all_hierarchy),
        }
        for unit in all_hierarchy["units"]
        if unit.unit_type in {"department", "operation"}
    ]
    return {
        "ready": ready,
        "message": message,
        "sort_date_operation": operation,
        "attendance_date": operation.sort_date if operation else None,
        "selected_sort": staffing_sort,
        "groups": group_rows,
        "membership_options": membership_options,
    }


def attendance_context(filters=None, user=None, include_staffing_groups=False, *, authority=None,
                       include_notes=True, allowed_area_ids=None):
    filters = dict(filters or {})
    gateway = _attendance_gateway()
    hierarchy = _daily_attendance_hierarchy()
    from app.services.neostaffing_assignments import sort_of
    selected_unit = next((hierarchy["by_id"].get(_parse_int(filters.get(key), default=0))
                          for key in ("work_area_id", "department_id", "operation_id", "sort_id")
                          if filters.get(key)), None)
    selected_sort = sort_of(selected_unit, hierarchy["by_id"])
    if selected_sort is None:
        selected_sort = next((unit for unit in hierarchy["units"] if unit.unit_type == "sort"
            and _normalize_staffing_sort_name(unit.name) == ATTENDANCE_OPERATION_SORT_NAME), None)
    selected_name = selected_sort.name if selected_sort else ATTENDANCE_OPERATION_SORT_NAME
    operation = current_attendance_operation(gateway, selected_name)
    if not operation:
        return _empty_daily_attendance_context(
            {**filters, "sort_id": str(selected_sort.id) if selected_sort else ""},
            ATTENDANCE_OPERATION_MISSING_MESSAGE if _normalize_staffing_sort_name(selected_name) == ATTENDANCE_OPERATION_SORT_NAME
            else f"No current {selected_name} Sort is available.",
            hierarchy=hierarchy,
        )

    try:
        staffing_sort = _staffing_sort_for_operation(operation, hierarchy)
        selected_scope, selected_work_area_ids = _daily_attendance_selection(
            filters,
            hierarchy,
            staffing_sort,
            user=user,
        )
    except ValueError as error:
        return _empty_daily_attendance_context(
            filters,
            str(error),
            operation=operation,
            hierarchy=hierarchy,
        )

    if allowed_area_ids is not None:
        requested = selected_work_area_ids or _daily_attendance_work_area_ids(selected_scope, hierarchy)
        selected_work_area_ids = requested & allowed_area_ids
        if not selected_work_area_ids:
            return _empty_daily_attendance_context(
                filters, "No attendance areas are available in this scope.", operation=operation, hierarchy=hierarchy,
            )
    group_area_ids = selected_work_area_ids
    loaded_assignments = _daily_attendance_assignments(
        selected_scope,
        staffing_sort,
        hierarchy,
        work_area_ids=selected_work_area_ids,
    )
    existing = _daily_attendance_records(
        [assignment.person_id for assignment in loaded_assignments],
        operation,
        staffing_sort,
    )
    rows = _daily_attendance_rows(loaded_assignments, existing, hierarchy)
    if selected_work_area_ids is None and include_staffing_groups and selected_scope.id != staffing_sort.id:
        selected_work_area_ids = _daily_attendance_work_area_ids(
            selected_scope,
            hierarchy,
        )

    unmarked_ids = [row["person"].id for row in rows if not row["attendance"]]
    unmarked_notes = {note.person_id: note for note in StaffingUnmarkedAttendanceNote.query.filter(
        StaffingUnmarkedAttendanceNote.sort_date_operation_id == operation.id,
        StaffingUnmarkedAttendanceNote.person_id.in_(unmarked_ids),
    ).all()} if unmarked_ids else {}
    for row in rows:
        person_id = row["person"].id
        payload = _attendance_row_payload(person_id, operation, row["attendance"],
                                          unmarked_notes.get(person_id), include_notes=include_notes)
        row.update(note=payload.get("note", ""), original_snapshot=payload["original"])

    staffing_groups = []
    if include_staffing_groups:
        group_definitions = _staffing_group_definitions(
            hierarchy,
            active_only=True,
        )
        staffing_groups = _attendance_group_aggregate_rollups(
            group_definitions,
            operation,
            staffing_sort,
            hierarchy,
            work_area_ids=group_area_ids,
            visible_groups_only=allowed_area_ids is not None,
        )

    summary = _daily_attendance_summary({row["person"].id: row for row in rows}.values())
    filters = _daily_attendance_filters(
        filters,
        staffing_sort,
        selected_scope,
        selected_work_area_ids=selected_work_area_ids,
    )
    return {
        "ready": True,
        "configured_sorts": [unit for unit in hierarchy["units"] if unit.unit_type == "sort"],
        "message": "",
        "sort_date_operation": operation,
        "attendance_date": operation.sort_date,
        "selected_sort": staffing_sort,
        "selected_scope": selected_scope,
        "selected_work_area_ids": sorted(selected_work_area_ids or ()),
        "selected_work_areas": [
            hierarchy["by_id"][unit_id]
            for unit_id in sorted(selected_work_area_ids or ())
        ],
        "scope_tree": _daily_attendance_scope_tree(hierarchy, staffing_sort),
        "scope_here_counts": _daily_attendance_scope_here_counts(
            operation, staffing_sort, hierarchy, authority.work_area_ids,
        ) if authority is not None else {},
        "rows": rows,
        "counts": summary["status_counts"],
        "summary": summary,
        "total_loaded": len(rows),
        "rollups": _daily_attendance_rollups(rows),
        "staffing_groups": staffing_groups,
        "scope_options": _daily_attendance_scope_options(hierarchy, staffing_sort),
        "status_choices": attendance_status_choices(),
        "filters": filters,
    }


def people_creation_context(selected_unit=None):
    """Return bounded hierarchy choices for the global smart Add Person form."""
    units = (
        StaffingUnit.query.filter_by(active=True)
        .order_by(StaffingUnit.display_order, StaffingUnit.name, StaffingUnit.id)
        .all()
    )
    units_by_id = {unit.id: unit for unit in units}
    type_order = {"sort": 0, "operation": 1, "department": 2, "work_area": 3}

    def bounded_path(unit):
        names = []
        current = unit
        seen = set()
        while current and current.id not in seen:
            seen.add(current.id)
            names.append(current.name)
            current = units_by_id.get(current.parent_id)
        return " / ".join(reversed(names))

    unit_rows = [{"unit": unit, "path": bounded_path(unit)} for unit in units]
    unit_rows.sort(
        key=lambda row: (
            type_order[row["unit"].unit_type],
            row["path"].lower(),
            row["unit"].id,
        )
    )

    reporting_people = (
        StaffingPerson.query.filter(
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(
                set(REPORTING_TARGET_CLASSIFICATION.values())
            ),
        )
        .order_by(
            StaffingPerson.classification,
            StaffingPerson.last_name,
            StaffingPerson.first_name,
            StaffingPerson.id,
        )
        .all()
    )
    reporting_options = [
        {
            "person": person,
            "target_classification": person.classification,
        }
        for person in reporting_people
    ]
    management_people = (
        StaffingPerson.query.filter(
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(MANAGEMENT_CLASSIFICATIONS),
        )
        .order_by(
            StaffingPerson.last_name,
            StaffingPerson.first_name,
            StaffingPerson.employee_id,
            StaffingPerson.id,
        )
        .all()
    )

    ft_rows = (
        db.session.query(StaffingPerson, StaffingLeadershipAssignment)
        .join(
            StaffingLeadershipAssignment,
            StaffingLeadershipAssignment.person_id == StaffingPerson.id,
        )
        .filter(
            StaffingPerson.active.is_(True),
            StaffingPerson.classification == "full_time_supervisor",
            StaffingLeadershipAssignment.active.is_(True),
            StaffingLeadershipAssignment.leadership_level == "department",
        )
        .order_by(StaffingPerson.last_name, StaffingPerson.first_name, StaffingPerson.id)
        .all()
    )
    primary_options = []
    seen = set()
    for supervisor, assignment in ft_rows:
        department = units_by_id.get(assignment.unit_id)
        operation = units_by_id.get(department.parent_id) if department else None
        sort_unit = units_by_id.get(operation.parent_id) if operation else None
        key = (supervisor.id, getattr(sort_unit, "id", None))
        if not sort_unit or key in seen:
            continue
        seen.add(key)
        primary_options.append(
            {
                "person": supervisor,
                "sort": sort_unit,
                "value": f"{sort_unit.id}:{supervisor.id}",
            }
        )
    return {
        "units": unit_rows,
        "selected_unit_id": getattr(selected_unit, "id", None),
        "management_people": management_people,
        "reporting_options": reporting_options,
        "twenty_c_primary_options": primary_options,
    }


def _attendance_snapshot_serializer():
    return URLSafeSerializer(current_app.config["SECRET_KEY"], salt="staffing-attendance-form-v1")


def _attendance_original(record, unmarked_note=None):
    source = record or unmarked_note
    return {
        "record_id": record.id if record else None,
        "version": entity_version(source),
        "status": record.status if record else "",
        "note": (source.note or "") if source else "",
    }


def _attendance_snapshot_fields(original, include_notes):
    if include_notes:
        return original
    from hmac import digest

    secret = current_app.config["SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode()

    return {**{key: value for key, value in original.items() if key != "note"},
            "note_digest": digest(secret, b"staffing-note\0" + original["note"].encode(), "sha256").hex()}


def _attendance_row_payload(person_id, operation, record, unmarked_note=None, *, include_notes=True):
    original = _attendance_original(record, unmarked_note)
    return {"person_id": person_id, "status": original["status"],
            **({"note": original["note"]} if include_notes else {}),
            "original": _attendance_snapshot_serializer().dumps({
                "person_id": person_id, "operation_id": operation.id,
                "original": _attendance_snapshot_fields(original, include_notes),
            })}


class AttendanceEditConflict(ValueError):
    def __init__(self, row):
        super().__init__("Attendance changed while you were editing. Review the current values before retrying.")
        self.row = row
        self.scope_here = None


def _changed_attendance_form_rows(values, submitted_ids, operation, *, bulk_status="", include_unchanged=False):
    changed, originals = set(), {}
    for person_id in submitted_ids:
        try:
            snapshot = _attendance_snapshot_serializer().loads(values.get(f"original_{person_id}", ""))
        except BadSignature:
            raise ValueError("Attendance form is outdated. Reload Attendance before saving.") from None
        if snapshot["person_id"] != person_id or snapshot["operation_id"] != operation.id:
            raise ValueError("Attendance form does not match the selected Night Sort.")
        original = snapshot["original"]
        if bulk_status:
            if not original["status"]:
                changed.add(person_id)
                originals[person_id] = original
            continue
        status = str(values.get(f"status_{person_id}") or "").strip()
        note = _optional_text(values.get(f"note_{person_id}", original.get("note"))) or ""
        note_changed = "note" in original and note != original["note"]
        if not include_unchanged and status == original["status"] and not note_changed:
            continue
        changed.add(person_id)
        originals[person_id] = original
    return changed, originals


class _AttendanceRecords(dict):
    """Request-local records and timecards loaded AFTER employee serialization."""
    def __init__(self, records=(), timecards=None, unmarked_notes=None):
        super().__init__(records)
        self.timecards = timecards or {}
        self.unmarked_notes = unmarked_notes or {}


def _locked_attendance_records(person_ids, operation, staffing_sort, *, allow_finalized=False):
    if not person_ids:
        return _AttendanceRecords()
    # Stable ordered parents serialize competing inserts too. Both attendance
    # entry points use this same lock order, including the occurrence projection.
    from app.models import StaffingAttendanceSummary
    finalized = db.session.query(StaffingAttendanceSummary.id).filter(
        StaffingAttendanceSummary.sort_date_operation_id == operation.id).exists()
    parents = db.session.query(StaffingPerson.id, finalized).filter(
        StaffingPerson.id.in_(person_ids)
    ).order_by(StaffingPerson.id).with_for_update().all()
    # This statement starts AFTER the operation lock was acquired. A scalar
    # checked in the lock-taking statement could retain a pre-wait MVCC snapshot.
    if not allow_finalized and any(row[1] for row in parents):
        raise ValueError("This Sort attendance has been finalized. Reload Attendance.")
    from app.models.staffing_timecard import StaffingTimecardSlice
    from sqlalchemy import and_
    # Start from the already-locked parents so an intentionally cleared/missing
    # attendance row can still carry its retained timecard. This statement has
    # a fresh post-lock MVCC snapshot; never hydrate child state in the waiting
    # parent-lock statement above. All attendance/time writers own these parents.
    records = db.session.query(StaffingPerson.id, StaffingDailyAttendance, StaffingTimecardSlice, StaffingUnmarkedAttendanceNote).outerjoin(
        StaffingDailyAttendance, and_(
        StaffingDailyAttendance.person_id == StaffingPerson.id,
        StaffingDailyAttendance.attendance_date == operation.sort_date,
        StaffingDailyAttendance.sort_unit_id == staffing_sort.id,
        or_(StaffingDailyAttendance.sort_date_operation_id == operation.id,
            StaffingDailyAttendance.sort_date_operation_id.is_(None)),
    )).outerjoin(StaffingTimecardSlice, and_(
        StaffingTimecardSlice.person_id == StaffingPerson.id,
        StaffingTimecardSlice.sort_date_operation_id == operation.id,
    )).outerjoin(StaffingUnmarkedAttendanceNote, and_(
        StaffingUnmarkedAttendanceNote.person_id == StaffingPerson.id,
        StaffingUnmarkedAttendanceNote.sort_date_operation_id == operation.id,
    )).filter(StaffingPerson.id.in_(person_ids)).order_by(StaffingPerson.id).populate_existing().all()
    return _AttendanceRecords({person_id: record for person_id, record, _, _ in records if record},
                              {person_id: card for person_id, _, card, _ in records if card},
                              {person_id: note for person_id, _, _, note in records if note})


def _validate_attendance_originals(existing, originals):
    for person_id, original in originals.items():
        if _attendance_original(existing.get(person_id)) != original:
            raise ValueError("Attendance changed while you were editing. Reload Attendance and review before saving.")


def _sync_attendance_accountability(operation, statuses, user_id, assignments, *, hierarchy, timecards, source_rows):
    if not statuses:
        return
    from app.services.gateway_matrix import current_gateway_local_datetime
    from app.services.neostaffing_accountability import sync_attendance_occurrences
    from app.services.neostaffing_timecards import sync_attendance
    from app.services.neostaffing_historical_records import record_attendance_changes

    record_attendance_changes(operation, statuses, source_rows, assignments, timecards, hierarchy["by_id"])

    sync_attendance(operation, statuses, assignments, user_id,
                    as_of=current_gateway_local_datetime().date(), units=hierarchy["by_id"], existing_rows=timecards)

    sync_attendance_occurrences(
        operation, statuses, user_id=user_id,
        as_of=current_gateway_local_datetime().date(),
        workday_people={person_id: assignments[person_id].person for person_id in statuses},
    )
    from app.services.neostaffing_workday_identity import bind_workday_sources
    from app.services.neostaffing_assignments import FT_COMBO
    combo_ids = {person_id for person_id in statuses if assignments[person_id].person.classification in FT_COMBO}
    bind_workday_sources(operation, combo_ids, user_id=user_id,
        qualifying_person_ids={person_id for person_id, status in statuses.items()
                               if status in ("call_in", "no_call")})


def save_attendance(values, user, *, form_submission=False, return_rows=False, deice_operation=None,
                    return_scope_here=False):
    """Apply explicit commands; browser forms must supply signed original rows.

    Internal service callers already supply deliberate mutations, not a displayed
    roster. Both public attendance POST routes require the form safety contract.
    """
    operation, gateway = _submitted_attendance_operation(values.get("sort_date_operation_id"), include_gateway=True)
    if deice_operation is not None:
        from app.services.neosubzero_staffing import permanent_deice_work_area_ids
        from app.services.permission_rules import user_can

        if not user_can("neosubzero.callouts.edit", user):
            raise ValueError("Deice management permission is required.")
        current_operation = deice_operation
    else:
        current_operation = (current_night_attendance_operation(gateway)
            if operation and _normalize_staffing_sort_name(operation.sort_name) == ATTENDANCE_OPERATION_SORT_NAME
            else current_attendance_operation(gateway, operation.sort_name) if operation else None)
    if not current_operation or not operation or operation.id != current_operation.id:
        raise ValueError("The selected Night Sort is no longer current. Reload Attendance.")

    hierarchy = _daily_attendance_hierarchy()
    staffing_sort = _staffing_sort_for_operation(operation, hierarchy)
    if deice_operation is not None:
        selected_scope = None
        selected_work_area_ids = permanent_deice_work_area_ids(hierarchy["by_id"])
        if not selected_work_area_ids:
            raise ValueError("The permanent Deice work area is unavailable.")
    else:
        selected_scope, selected_work_area_ids = _daily_attendance_selection(
            values, hierarchy, staffing_sort, strict=True,
        )
    submitted_person_ids = _submitted_attendance_person_ids(values)
    bulk_status = str(values.get("bulk_status") or "").strip()
    if bulk_status and (bulk_status != "here" or deice_operation is not None):
        raise ValueError("The attendance bulk action is invalid.")
    assignments = _daily_attendance_assignments(
        selected_scope,
        staffing_sort,
        hierarchy,
        work_area_ids=selected_work_area_ids,
        person_ids=submitted_person_ids if return_rows and not bulk_status else None,
    )
    assignments_by_person = {assignment.person_id: assignment for assignment in assignments}
    eligible_person_ids = set(assignments_by_person)
    original_assignment_areas = {a.person_id: a.work_area_unit_id for a in assignments}
    outside_scope_ids = submitted_person_ids - eligible_person_ids
    if outside_scope_ids:
        raise ValueError("Attendance includes an employee outside the selected scope.")

    person_ids = eligible_person_ids if bulk_status else submitted_person_ids

    originals = {}
    if form_submission:
        # ALL HERE applies only to the roster actually seen, not newly assigned
        # employees. Comparing to the original also works without JavaScript.
        person_ids, originals = _changed_attendance_form_rows(
            values, submitted_person_ids, operation, bulk_status=bulk_status, include_unchanged=return_rows,
        )

    existing = _locked_attendance_records(person_ids, operation, staffing_sort)

    # Home may have changed while the parent lock was being acquired.
    refreshed = StaffingWorkAssignment.query.join(StaffingPerson).filter(
        StaffingWorkAssignment.id.in_([assignments_by_person[person_id].id for person_id in person_ids]),
        StaffingWorkAssignment.active.is_(True),
        StaffingPerson.active.is_(True),
    ).populate_existing().all()
    assignments_by_person = {a.person_id: a for a in refreshed}
    if any(person_id not in assignments_by_person or
           assignments_by_person[person_id].work_area_unit_id != original_assignment_areas[person_id]
           for person_id in person_ids):
        raise ValueError("Employee assignment changed while you were editing. Reload Attendance.")
    from app.services.neostaffing_attendance_authority import require_attendance_assignments
    authority = require_attendance_assignments(user, assignments_by_person, person_ids, hierarchy)

    def current_row(person_id):
        return _attendance_row_payload(
            person_id, operation, existing.get(person_id), existing.unmarked_notes.get(person_id),
            include_notes="note_digest" not in originals.get(person_id, {}),
        )

    def scope_here():
        counts = _daily_attendance_scope_here_counts(operation, staffing_sort, hierarchy, authority.work_area_ids)
        # The operation is locked while collecting totals. Label the snapshot in
        # that order so an older HTTP response cannot replace a newer one.
        return {"counts": counts, "revision": str(time_ns())}

    response_ids = person_ids
    stale = {
        person_id for person_id, original in originals.items()
        if _attendance_snapshot_fields(
            _attendance_original(existing.get(person_id), existing.unmarked_notes.get(person_id)),
            include_notes="note" in original,
        ) != original
    }
    if bulk_status:
        # Check under the employee lock, after another supervisor's write can be seen.
        person_ids = person_ids - existing.keys() - stale
    elif stale:
        conflict = AttendanceEditConflict(current_row(min(stale)))
        if return_scope_here:
            conflict.scope_here = scope_here()
        raise conflict

    saved = 0
    user_id = getattr(user, "id", None)
    saved_statuses = {}
    for person_id in sorted(person_ids):
        assignment = assignments_by_person[person_id]
        status_value = "here" if bulk_status else str(
            values.get(f"status_{person_id}") or ""
        ).strip()
        record = existing.get(person_id)
        unmarked_note = existing.unmarked_notes.get(person_id)
        original = _attendance_original(record, unmarked_note)
        note = original["note"] or None
        if not bulk_status and "note_digest" not in originals.get(person_id, {}):
            note = _optional_text(values.get(f"note_{person_id}", note))
        if (form_submission or not status_value) and status_value == original["status"] and (note or "") == original["note"]:
            continue
        if not status_value:
            if record:
                db.session.delete(record)
                existing.pop(person_id)
                saved_statuses[person_id] = ""
            if note:
                if not unmarked_note:
                    unmarked_note = StaffingUnmarkedAttendanceNote(sort_date_operation_id=operation.id, person_id=person_id)
                    db.session.add(unmarked_note)
                    existing.unmarked_notes[person_id] = unmarked_note
                unmarked_note.note = note
                unmarked_note.updated_by_user_id = user_id
            elif unmarked_note:
                db.session.delete(unmarked_note)
                existing.unmarked_notes.pop(person_id)
            saved += 1
            continue

        status = _normalize_choice(
            status_value,
            STAFFING_DAILY_ATTENDANCE_WRITABLE_STATUSES,
            "attendance status",
        )
        work_area = hierarchy["by_id"].get(assignment.work_area_unit_id)
        department, operation_unit, _row_sort = _daily_attendance_placement(
            work_area,
            hierarchy,
        )
        if not record:
            record = StaffingDailyAttendance(
                person=assignment.person,
                attendance_date=operation.sort_date,
                sort_unit_id=staffing_sort.id,
                sort_date_operation_id=operation.id,
                work_area_unit_id=work_area.id if work_area else None,
                department_unit_id=department.id if department else None,
                operation_unit_id=operation_unit.id if operation_unit else None,
                recorded_by_user_id=user_id,
            )
            db.session.add(record)
            existing[person_id] = record
        else:
            # Existing placement snapshots are historical facts. Only fill values
            # absent from legacy rows; ordinary status edits never rewrite them.
            legacy_record = record.sort_date_operation_id is None
            if legacy_record:
                record.sort_date_operation_id = operation.id
                if record.work_area_unit_id is None and work_area:
                    record.work_area_unit_id = work_area.id
                if record.department_unit_id is None and department:
                    record.department_unit_id = department.id
                if record.operation_unit_id is None and operation_unit:
                    record.operation_unit_id = operation_unit.id
        record.status = status
        if not form_submission or status != original["status"]:
            saved_statuses[person_id] = status
        record.note = note
        if unmarked_note:
            db.session.delete(unmarked_note)
            existing.unmarked_notes.pop(person_id)
        record.updated_by_user_id = user_id
        saved += 1
    _sync_attendance_accountability(operation, saved_statuses, user_id, assignments_by_person,
                                   hierarchy=hierarchy, timecards=existing.timecards if saved_statuses else {},
                                   source_rows=existing)
    db.session.flush()
    if return_rows:
        result = {"saved": saved, "rows": [current_row(person_id) for person_id in sorted(response_ids)]}
        if return_scope_here and (saved_statuses or bulk_status):
            result["scope_here"] = scope_here()
        return result
    return saved


def current_night_attendance_operation(gateway=None):
    """Resolve the existing current Night operation without generating one."""
    return current_attendance_operation(gateway, ATTENDANCE_OPERATION_SORT_NAME)


def node_attendance_operations(gateway=None, *, current=None):
    """Active Night first, then completed Nights in this local Sunday–Saturday week."""
    from app.services.gateway_matrix import current_gateway_local_datetime, sort_lookup_window_for_operation
    from app.services.operational_request_policy import operation_read_options
    from app.services.neostaffing_timecards import week_start
    gateway = gateway or _attendance_gateway()
    if not gateway:
        return []
    now = current_gateway_local_datetime(gateway)
    today = now.date()
    completed = SortDateOperation.query.options(*operation_read_options()).filter(
        SortDateOperation.gateway_code == gateway.code,
        func.lower(SortDateOperation.sort_name) == ATTENDANCE_OPERATION_SORT_NAME.lower(),
        SortDateOperation.sort_date.between(week_start(today), today),
    ).order_by(SortDateOperation.sort_date.desc(), SortDateOperation.id.desc()).all()
    completed = [item for item in completed if sort_lookup_window_for_operation(item, gateway)[1] <= now]
    return ([current] if current else []) + [item for item in completed if not current or item.id != current.id]


def current_attendance_operation(gateway=None, sort_name=ATTENDANCE_OPERATION_SORT_NAME):
    """Shared configured-Sort selector; node adapters retain the Night wrapper."""
    gateway = gateway or _attendance_gateway()
    if not gateway:
        return None
    return next(
        (
            operation
            for operation in current_operations_for_gateway(gateway)
            if _normalize_staffing_sort_name(operation.sort_name)
            == _normalize_staffing_sort_name(sort_name)
        ),
        None,
    )


def _attendance_gateway():
    gateway_code = current_app.config.get("DEFAULT_GATEWAY_CODE", "RFD").upper()
    return Gateway.query.filter_by(code=gateway_code, is_active=True).first()


def _submitted_attendance_operation(operation_id, *, include_gateway=False):
    try:
        normalized_id = int(operation_id)
    except (TypeError, ValueError):
        return (None, None) if include_gateway else None
    query = db.session.query(SortDateOperation)
    if include_gateway:
        query = query.add_entity(Gateway).join(Gateway, Gateway.code == SortDateOperation.gateway_code).filter(
            Gateway.code == current_app.config.get("DEFAULT_GATEWAY_CODE", "RFD").upper(),
            Gateway.is_active.is_(True))
    row = query.filter(
        SortDateOperation.id == normalized_id).populate_existing().with_for_update(
            of=SortDateOperation, key_share=True).first()
    if include_gateway:
        return (row[0], row[1]) if row else (None, None)
    return row


def _daily_attendance_hierarchy(include_inactive=False):
    query = StaffingUnit.query
    if not include_inactive:
        query = query.filter_by(active=True)
    units = (
        query
        .order_by(
            StaffingUnit.display_order,
            StaffingUnit.unit_type,
            StaffingUnit.name,
            StaffingUnit.id,
        )
        .all()
    )
    return _staffing_hierarchy_from_units(units)


def _staffing_hierarchy_from_units(units):
    units = list(units)
    by_id = {unit.id: unit for unit in units}
    children_by_parent = {}
    for unit in units:
        children_by_parent.setdefault(unit.parent_id, []).append(unit)
    return {
        "units": units,
        "by_id": by_id,
        "children_by_parent": children_by_parent,
    }


def _validated_staffing_group_name(value, current_group_id=None):
    name = _required_text(value, "Staffing Group name")
    if len(name) > 140:
        raise ValueError("Staffing Group name must be 140 characters or fewer.")
    duplicate_query = StaffingGroup.query.filter(
        func.lower(StaffingGroup.name) == name.lower()
    )
    if current_group_id is not None:
        duplicate_query = duplicate_query.filter(StaffingGroup.id != current_group_id)
    if duplicate_query.first():
        raise ValueError("A Staffing Group with that name already exists.")
    return name


def _submitted_staffing_group_unit_ids(values):
    raw_values = (
        values.getlist("staffing_unit_ids")
        if hasattr(values, "getlist")
        else values.get("staffing_unit_ids", [])
    )
    if isinstance(raw_values, (str, int)):
        raw_values = [raw_values]
    unit_ids = set()
    for raw_value in raw_values or []:
        try:
            unit_ids.add(int(raw_value))
        except (TypeError, ValueError):
            raise ValueError("Select valid Department or Operation members.")
    return unit_ids


def _replace_staffing_group_memberships(group, staffing_unit_ids):
    units = []
    if staffing_unit_ids:
        units = StaffingUnit.query.filter(StaffingUnit.id.in_(staffing_unit_ids)).all()
    units_by_id = {unit.id: unit for unit in units}
    if set(units_by_id) != set(staffing_unit_ids):
        raise ValueError("A selected Staffing Group unit is unavailable.")
    if any(unit.unit_type not in {"department", "operation"} for unit in units):
        raise ValueError("Staffing Groups may contain only Departments and Operations.")

    existing = StaffingGroupMembership.query.filter_by(group_id=group.id).all()
    existing_by_unit_id = {
        membership.staffing_unit_id: membership for membership in existing
    }
    for unit_id, membership in existing_by_unit_id.items():
        if unit_id not in staffing_unit_ids:
            db.session.delete(membership)
    for unit_id in sorted(staffing_unit_ids - set(existing_by_unit_id)):
        db.session.add(
            StaffingGroupMembership(
                group_id=group.id,
                staffing_unit_id=unit_id,
            )
        )
    db.session.flush()


def _staffing_group_definitions(hierarchy, active_only):
    query = (
        db.session.query(StaffingGroup, StaffingGroupMembership)
        .outerjoin(
            StaffingGroupMembership,
            StaffingGroupMembership.group_id == StaffingGroup.id,
        )
    )
    if active_only:
        query = query.filter(StaffingGroup.active.is_(True))
    records = query.order_by(
        StaffingGroup.active.desc(),
        func.lower(StaffingGroup.name),
        StaffingGroup.id,
        StaffingGroupMembership.id,
    ).all()

    definitions_by_id = {}
    for group, membership in records:
        definition = definitions_by_id.setdefault(
            group.id,
            {
                "group": group,
                "memberships": [],
                "member_unit_ids": set(),
            },
        )
        if not membership:
            continue
        unit = hierarchy["by_id"].get(membership.staffing_unit_id)
        if not unit:
            continue
        definition["member_unit_ids"].add(unit.id)
        definition["memberships"].append(
            {
                "membership": membership,
                "unit": unit,
                "label": _daily_attendance_unit_path(unit, hierarchy),
            }
        )
    return list(definitions_by_id.values())


def _attendance_group_aggregate_rollups(definitions, operation, staffing_sort, hierarchy, *,
                                       work_area_ids=None, visible_groups_only=False):
    """Group totals from bounded area/status counts, not sort-wide ORM rows.

    A Work Assignment is unique per person. Unioning each group's member areas
    therefore preserves person deduplication for overlapping memberships.
    Explicit multi-area deep links retain their existing group-total scope.
    """
    allowed_ids = (_daily_attendance_work_area_ids(staffing_sort, hierarchy)
                   if work_area_ids is None else work_area_ids)
    areas_by_group = []
    for definition in definitions:
        area_ids = set()
        for unit_id in definition["member_unit_ids"]:
            unit = hierarchy["by_id"].get(unit_id)
            if unit and unit.unit_type in {"department", "operation"}:
                area_ids.update(_daily_attendance_work_area_ids(unit, hierarchy))
        areas_by_group.append(area_ids & allowed_ids)
    needed_ids = set().union(*areas_by_group) if areas_by_group else set()
    by_area = {}
    if needed_ids:
        counts = db.session.query(
            StaffingWorkAssignment.work_area_unit_id,
            StaffingDailyAttendance.status,
            func.count(StaffingWorkAssignment.person_id),
        ).join(StaffingPerson, StaffingPerson.id == StaffingWorkAssignment.person_id).outerjoin(
            StaffingDailyAttendance, db.and_(
                StaffingDailyAttendance.person_id == StaffingPerson.id,
                StaffingDailyAttendance.attendance_date == operation.sort_date,
                StaffingDailyAttendance.sort_unit_id == staffing_sort.id,
                or_(StaffingDailyAttendance.sort_date_operation_id == operation.id,
                    StaffingDailyAttendance.sort_date_operation_id.is_(None)),
            ),
        ).filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(needed_ids),
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS),
        ).group_by(StaffingWorkAssignment.work_area_unit_id, StaffingDailyAttendance.status).all()
        for area_id, status, count in counts:
            by_area.setdefault(area_id, {})[status] = count
    rollups = []
    for definition, area_ids in zip(definitions, areas_by_group):
        if visible_groups_only and not area_ids:
            continue
        totals = {}
        for area_id in area_ids:
            for status, count in by_area.get(area_id, {}).items():
                totals[status] = totals.get(status, 0) + count
        total_roster = sum(totals.values())
        totals.pop(None, None)
        rollups.append({**definition, **_attendance_status_summary(total_roster, totals)})
    return rollups


def _daily_staffing_group_rollups(definitions, roster_rows, hierarchy):
    rows_by_work_area_id = {}
    for row in roster_rows:
        work_area = row.get("work_area")
        if work_area:
            rows_by_work_area_id.setdefault(work_area.id, []).append(row)

    rows_by_member_unit_id = {}
    member_unit_ids = {
        unit_id
        for definition in definitions
        for unit_id in definition["member_unit_ids"]
    }
    for unit_id in member_unit_ids:
        unit = hierarchy["by_id"].get(unit_id)
        if not unit or unit.unit_type not in {"department", "operation"}:
            rows_by_member_unit_id[unit_id] = []
            continue
        rows_by_member_unit_id[unit_id] = [
            row
            for work_area_id in _daily_attendance_work_area_ids(unit, hierarchy)
            for row in rows_by_work_area_id.get(work_area_id, [])
        ]

    rollups = []
    for definition in definitions:
        rows_by_person_id = {}
        for unit_id in definition["member_unit_ids"]:
            for row in rows_by_member_unit_id.get(unit_id, []):
                rows_by_person_id[row["person"].id] = row
        summary = _daily_attendance_summary(list(rows_by_person_id.values()))
        rollups.append({**definition, **summary})
    return rollups


def _daily_attendance_records(person_ids, operation, staffing_sort):
    if not person_ids:
        return {}
    records = StaffingDailyAttendance.query.filter(
        StaffingDailyAttendance.person_id.in_(set(person_ids)),
        _daily_attendance_record_scope(operation, staffing_sort),
    ).all()
    return {record.person_id: record for record in records}


def _daily_attendance_record_scope(operation, staffing_sort):
    return db.and_(
        StaffingDailyAttendance.attendance_date == operation.sort_date,
        StaffingDailyAttendance.sort_unit_id == staffing_sort.id,
        or_(StaffingDailyAttendance.sort_date_operation_id == operation.id,
            StaffingDailyAttendance.sort_date_operation_id.is_(None)),
    )


def _daily_attendance_scope_here_counts(operation, staffing_sort, hierarchy, allowed_area_ids):
    if _normalize_staffing_sort_name(operation.sort_name) != ATTENDANCE_OPERATION_SORT_NAME:
        return {}
    area_ids = _daily_attendance_work_area_ids(staffing_sort, hierarchy) & allowed_area_ids
    if not area_ids:
        return {}

    # Resolve each authorized work area to its actual ancestors once. Empty
    # sets represent known zeroes, while uncovered nodes remain absent.
    ancestors_by_area = {}
    people_by_unit = {}
    for area_id in area_ids:
        unit = hierarchy["by_id"][area_id]
        ancestors = []
        while unit:
            ancestors.append(unit.id)
            people_by_unit.setdefault(unit.id, set())
            if unit.id == staffing_sort.id:
                break
            unit = hierarchy["by_id"].get(unit.parent_id)
        ancestors_by_area[area_id] = ancestors

    here = db.session.query(StaffingWorkAssignment.work_area_unit_id, StaffingWorkAssignment.person_id).join(
        StaffingPerson, StaffingPerson.id == StaffingWorkAssignment.person_id,
    ).join(
        StaffingDailyAttendance, StaffingDailyAttendance.person_id == StaffingWorkAssignment.person_id,
    ).filter(
        StaffingWorkAssignment.active.is_(True),
        StaffingWorkAssignment.work_area_unit_id.in_(area_ids),
        StaffingPerson.active.is_(True),
        StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS),
        StaffingDailyAttendance.status == "here",
        _daily_attendance_record_scope(operation, staffing_sort),
    ).distinct().all()
    for area_id, person_id in here:
        for unit_id in ancestors_by_area[area_id]:
            people_by_unit[unit_id].add(person_id)
    return {unit_id: len(people) for unit_id, people in people_by_unit.items()}


def _daily_attendance_rows(assignments, existing, hierarchy):
    rows = []
    for assignment in assignments:
        work_area = hierarchy["by_id"].get(assignment.work_area_unit_id)
        department, operation_unit, row_sort = _daily_attendance_placement(
            work_area,
            hierarchy,
        )
        record = existing.get(assignment.person_id)
        rows.append(
            {
                "person": assignment.person,
                "assignment_id": assignment.id,
                "work_area": work_area,
                "department": department,
                "operation": operation_unit,
                "sort": row_sort,
                "attendance": record,
                "status": record.status if record else "",
                "status_label": (
                    ATTENDANCE_STATUS_LABELS.get(record.status, record.status)
                    if record
                    else "Unmarked"
                ),
                "status_writable": bool(
                    not record
                    or record.status in STAFFING_DAILY_ATTENDANCE_WRITABLE_STATUSES
                ),
                "note": (record.note or "") if record else "",
            }
        )
    return rows


def _staffing_sort_for_operation(operation, hierarchy):
    return _staffing_sort_for_name(operation.sort_name, hierarchy)


def _staffing_sort_for_name(sort_name, hierarchy):
    operation_name = _normalize_staffing_sort_name(sort_name)
    matches = [
        unit
        for unit in hierarchy["units"]
        if unit.unit_type == "sort"
        and _normalize_staffing_sort_name(unit.name) == operation_name
    ]
    if not matches:
        raise ValueError(
            f'No active NeoStaffing Sort matches "{sort_name}".'
        )
    if len(matches) > 1:
        raise ValueError(
            f'Multiple active NeoStaffing Sorts match "{sort_name}".'
        )
    return matches[0]


def _normalize_staffing_sort_name(value):
    normalized = re.sub(r"\s+", " ", str(value or "").strip().lower())
    if normalized.endswith(" sort"):
        normalized = normalized[:-5].strip()
    return normalized


def _daily_attendance_scope(
    filters,
    hierarchy,
    staffing_sort,
    *,
    user=None,
    strict=False,
):
    selected = None
    selected_key = None
    for key, unit_type in (
        ("work_area_id", "work_area"),
        ("department_id", "department"),
        ("operation_id", "operation"),
        ("sort_id", "sort"),
    ):
        raw_value = str(filters.get(key) or "").strip()
        if not raw_value:
            continue
        selected_key = key
        try:
            unit_id = int(raw_value)
        except (TypeError, ValueError):
            unit_id = None
        candidate = hierarchy["by_id"].get(unit_id)
        if not candidate or candidate.unit_type != unit_type:
            raise ValueError("The selected attendance area is unavailable.")
        selected = candidate
        break

    if selected is None and user is not None:
        selected = _default_daily_attendance_scope(user, hierarchy, staffing_sort)
    selected = selected or staffing_sort
    if not _unit_belongs_to_staffing_sort(selected, staffing_sort, hierarchy):
        message = "The selected attendance area does not belong to the current Night Sort."
        if strict or selected_key:
            raise ValueError(message)
        selected = staffing_sort
    return selected


def _daily_attendance_selection(
    filters,
    hierarchy,
    staffing_sort,
    *,
    user=None,
    strict=False,
):
    """Resolve the ordinary scope or an explicit, read-only deep-link area set."""
    raw_area_ids = _submitted_attendance_work_area_ids(filters)
    if raw_area_ids is None:
        return (
            _daily_attendance_scope(
                filters,
                hierarchy,
                staffing_sort,
                user=user,
                strict=strict,
            ),
            None,
        )

    work_area_ids = set()
    for raw_value in raw_area_ids:
        try:
            unit_id = int(raw_value)
        except (TypeError, ValueError):
            raise ValueError("The selected attendance area is unavailable.")
        unit = hierarchy["by_id"].get(unit_id)
        if (
            not unit
            or unit.unit_type != "work_area"
            or not _unit_belongs_to_staffing_sort(unit, staffing_sort, hierarchy)
        ):
            raise ValueError("The selected attendance area is unavailable.")
        work_area_ids.add(unit.id)
    if not work_area_ids:
        raise ValueError("The selected attendance area is unavailable.")
    selected_scope = hierarchy["by_id"][min(work_area_ids)]
    return selected_scope, work_area_ids


def _submitted_attendance_work_area_ids(filters):
    """Return an explicit deep-link list, preserving ordinary scope navigation."""
    if "work_area_ids" not in filters:
        return None
    # Form MultiDict values can contain one work_area_ids entry per visible area.
    # .get() silently returns ONLY the first entry; preserve every selected area
    # exactly as request.args.getlist() already does for the GET roster.
    raw_values = (filters.getlist("work_area_ids") if hasattr(filters, "getlist")
                  else filters.get("work_area_ids"))
    if isinstance(raw_values, str):
        raw_values = [value for value in raw_values.split(",") if value.strip()]
    elif raw_values is None:
        raw_values = []
    else:
        raw_values = list(raw_values)
    return raw_values or None


def _default_daily_attendance_scope(user, hierarchy, staffing_sort):
    context = management_attendance_context_for_user(user)
    for card in context.get("assignments") or []:
        unit = hierarchy["by_id"].get(card["unit"].id)
        if unit and _unit_belongs_to_staffing_sort(unit, staffing_sort, hierarchy):
            return unit
    return None


def _unit_belongs_to_staffing_sort(unit, staffing_sort, hierarchy):
    current = unit
    visited = set()
    while current and current.id not in visited:
        if current.id == staffing_sort.id:
            return True
        visited.add(current.id)
        current = hierarchy["by_id"].get(current.parent_id)
    return False


def _daily_attendance_work_area_ids(scope, hierarchy):
    if scope.unit_type == "work_area":
        return {scope.id}
    work_area_ids = set()
    pending = [scope.id]
    while pending:
        parent_id = pending.pop()
        for child in hierarchy["children_by_parent"].get(parent_id, []):
            if child.unit_type == "work_area":
                work_area_ids.add(child.id)
            else:
                pending.append(child.id)
    return work_area_ids


def _daily_attendance_assignments(
    selected_scope,
    staffing_sort,
    hierarchy,
    *,
    work_area_ids=None,
    person_ids=None,
):
    work_area_ids = work_area_ids or _daily_attendance_work_area_ids(
        selected_scope or staffing_sort,
        hierarchy,
    )
    if not work_area_ids:
        return []
    query = (
        StaffingWorkAssignment.query.options(
            joinedload(StaffingWorkAssignment.person),
            joinedload(StaffingWorkAssignment.work_area),
        )
        .join(StaffingPerson)
        .filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(work_area_ids),
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS),
        )
        .order_by(StaffingPerson.last_name, StaffingPerson.first_name, StaffingPerson.id)
    )
    if person_ids is not None:
        query = query.filter(StaffingWorkAssignment.person_id.in_(person_ids))
    return query.all()


def _daily_attendance_placement(work_area, hierarchy):
    department = None
    operation = None
    staffing_sort = None
    current = hierarchy["by_id"].get(work_area.parent_id) if work_area else None
    if current and current.unit_type == "department":
        department = current
        current = hierarchy["by_id"].get(current.parent_id)
    if current and current.unit_type == "operation":
        operation = current
        current = hierarchy["by_id"].get(current.parent_id)
    if current and current.unit_type == "sort":
        staffing_sort = current
    return department, operation, staffing_sort


def _submitted_attendance_person_ids(values):
    person_ids = set()
    for key in values.keys():
        key = str(key)
        if not key.startswith("status_"):
            continue
        try:
            person_ids.add(int(key.split("_", 1)[1]))
        except (TypeError, ValueError):
            continue
    return person_ids


def _daily_attendance_summary(rows):
    status_counts = {}
    for row in rows:
        if row["status"]:
            status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
    return _attendance_status_summary(len(rows), status_counts)


def _attendance_status_summary(total_roster, status_counts):
    here = status_counts.get("here", 0)
    absent = sum(
        count for status, count in status_counts.items() if status != "here"
    )
    unmarked = total_roster - here - absent
    return {
        "total_roster": total_roster,
        "here": here,
        "absent": absent,
        "unmarked": unmarked,
        "status_counts": status_counts,
        "absence_breakdown": [
            {
                "status": status,
                "label": ATTENDANCE_STATUS_LABELS[status],
                "count": status_counts[status],
            }
            for status in STAFFING_DAILY_ATTENDANCE_STATUSES
            if status != "here" and status_counts.get(status, 0)
        ],
    }


def _daily_attendance_rollups(rows):
    rollups = {"work_area": {}, "department": {}, "operation": {}}
    for row in rows:
        for key in rollups:
            unit = row.get(key)
            if not unit:
                continue
            metrics = rollups[key].setdefault(
                unit.id,
                {
                    "unit": unit,
                    "total_roster": 0,
                    "here": 0,
                    "absent": 0,
                    "unmarked": 0,
                },
            )
            metrics["total_roster"] += 1
            if row["status"] == "here":
                metrics["here"] += 1
            elif row["status"]:
                metrics["absent"] += 1
            else:
                metrics["unmarked"] += 1
    return {
        key: sorted(
            values.values(),
            key=lambda item: (
                item["unit"].display_order,
                item["unit"].name.lower(),
                item["unit"].id,
            ),
        )
        for key, values in rollups.items()
    }


def _daily_attendance_scope_options(hierarchy, staffing_sort):
    options = {"sorts": [], "operations": [], "departments": [], "work_areas": []}
    option_key_by_type = {
        "sort": "sorts",
        "operation": "operations",
        "department": "departments",
        "work_area": "work_areas",
    }
    for unit in hierarchy["units"]:
        if not _unit_belongs_to_staffing_sort(unit, staffing_sort, hierarchy):
            continue
        options[option_key_by_type[unit.unit_type]].append(
            {"id": unit.id, "label": _daily_attendance_unit_path(unit, hierarchy)}
        )
    return options


def _daily_attendance_scope_tree(hierarchy, staffing_sort):
    """Build the current Sort's ordered scope tree from the loaded hierarchy."""

    def build(unit):
        return {
            "unit": unit,
            "children": [
                build(child)
                for child in hierarchy["children_by_parent"].get(unit.id, [])
            ],
        }

    return [build(staffing_sort)]


def _daily_attendance_unit_path(unit, hierarchy):
    names = []
    current = unit
    visited = set()
    while current and current.id not in visited:
        visited.add(current.id)
        names.append(current.name)
        current = hierarchy["by_id"].get(current.parent_id)
    return " / ".join(reversed(names))


def _daily_attendance_filters(
    filters,
    staffing_sort,
    selected_scope,
    *,
    selected_work_area_ids=None,
):
    selected = {
        "sort_id": "",
        "operation_id": "",
        "department_id": "",
        "work_area_id": "",
    }
    key = _attendance_scope_key(selected_scope)
    selected[key] = str(selected_scope.id)
    selected["sort_id"] = str(staffing_sort.id)
    return selected


def attendance_deep_link_work_area_ids(area_names, operation=None, *, allow_persistent_roster=False):
    """Resolve current-sort areas; optionally use the persistent Night hierarchy."""
    operation = operation or current_night_attendance_operation()
    if not operation and not allow_persistent_roster:
        return []
    hierarchy = _daily_attendance_hierarchy()
    try:
        staffing_sort = (
            _staffing_sort_for_operation(operation, hierarchy) if operation
            else _staffing_sort_for_name(ATTENDANCE_OPERATION_SORT_NAME, hierarchy)
        )
    except ValueError:
        return []
    areas_by_name = {}
    for unit in hierarchy["units"]:
        if (
            unit.unit_type == "work_area"
            and _unit_belongs_to_staffing_sort(unit, staffing_sort, hierarchy)
        ):
            areas_by_name.setdefault(
                _attendance_work_area_name_key(unit.name), []
            ).append(unit.id)
    resolved_ids = []
    for name in area_names or ():
        for unit_id in areas_by_name.get(_attendance_work_area_name_key(name), []):
            if unit_id not in resolved_ids:
                resolved_ids.append(unit_id)
    return resolved_ids


def _attendance_work_area_name_key(value):
    normalized = re.sub(r"\s+", " ", str(value or "").strip()).casefold()
    door_match = re.fullmatch(r"d(?:oor)?\s*0*(\d+)", normalized)
    if door_match:
        return f"door {int(door_match.group(1))}"
    return normalized


def _empty_daily_attendance_context(filters, message, operation=None, hierarchy=None):
    empty_options = {"sorts": [], "operations": [], "departments": [], "work_areas": []}
    return {
        "ready": False,
        "configured_sorts": [unit for unit in (hierarchy or {}).get("units", []) if unit.unit_type == "sort"],
        "message": message,
        "sort_date_operation": operation,
        "attendance_date": operation.sort_date if operation else None,
        "selected_sort": None,
        "selected_scope": None,
        "selected_work_area_ids": [],
        "selected_work_areas": [],
        "scope_tree": [],
        "scope_here_counts": {},
        "rows": [],
        "counts": {},
        "summary": {
            "total_roster": 0,
            "here": 0,
            "absent": 0,
            "unmarked": 0,
            "status_counts": {},
            "absence_breakdown": [],
        },
        "total_loaded": 0,
        "rollups": {"work_area": [], "department": [], "operation": []},
        "staffing_groups": [],
        "scope_options": empty_options,
        "status_choices": attendance_status_choices(),
        "filters": {
            "sort_id": str(filters.get("sort_id") or ""),
            "operation_id": str(filters.get("operation_id") or ""),
            "department_id": str(filters.get("department_id") or ""),
            "work_area_id": str(filters.get("work_area_id") or ""),
        },
    }


def _attendance_assignments_for_scope(selected_scope, selected_sort):
    work_area_ids = set()
    if selected_scope:
        work_area_ids = work_area_ids_under(selected_scope)
    elif selected_sort:
        work_area_ids = work_area_ids_under(selected_sort)
    if (selected_scope or selected_sort) and not work_area_ids:
        return []
    query = (
        StaffingWorkAssignment.query.join(StaffingPerson)
        .join(StaffingUnit)
        .filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingPerson.active.is_(True),
            StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS),
        )
    )
    if work_area_ids:
        query = query.filter(StaffingWorkAssignment.work_area_unit_id.in_(work_area_ids))
    return query.order_by(StaffingPerson.last_name, StaffingPerson.first_name).all()


def _attendance_work_area_for_person(person):
    assignment = assignment_service.shift_home(person)
    return assignment.work_area if assignment else None


def _resolve_attendance_scope(filters):
    for key, unit_type in (
        ("work_area_id", "work_area"),
        ("department_id", "department"),
        ("operation_id", "operation"),
        ("sort_id", "sort"),
    ):
        unit = _resolve_optional_unit(filters.get(key), unit_type)
        if unit:
            return unit
    return None


def _resolve_attendance_sort(filters, selected_scope):
    explicit_sort = _resolve_optional_unit(filters.get("sort_id"), "sort")
    if explicit_sort:
        return explicit_sort
    current = selected_scope
    while current:
        if current.unit_type == "sort":
            return current
        current = current.parent
    sorts = units_by_type("sort")
    return sorts[0] if len(sorts) == 1 else None


def _reports_scope(filters):
    """Normalize the cascading rail from one hierarchy read, without roster queries."""
    units = StaffingUnit.query.order_by(
        StaffingUnit.display_order, StaffingUnit.name, StaffingUnit.id
    ).all()
    by_id = {unit.id: unit for unit in units}
    kinds = ("sort", "operation", "department", "work_area")
    selected = {}
    for kind in kinds:
        unit = by_id.get(_parse_positive_int(filters.get(kind + "_id"), default=0))
        selected[kind] = unit if unit and unit.unit_type == kind else None
    # A deep link supplies its ancestors; an explicit incompatible ancestor wins.
    for kind in reversed(kinds):
        unit = selected[kind]
        current = by_id.get(unit.parent_id) if unit else None
        ancestors = {}
        while current:
            ancestors[current.unit_type] = current
            current = by_id.get(current.parent_id)
        if any(
            selected.get(key) and selected[key].id != ancestor.id
            for key, ancestor in ancestors.items()
        ):
            selected[kind] = None
        else:
            for key, ancestor in ancestors.items():
                selected[key] = selected[key] or ancestor
    normalized = dict(filters)
    normalized.update({
        kind + "_id": str(unit.id) if unit else ""
        for kind, unit in selected.items()
    })
    options = {kind + "s": [] for kind in kinds}
    for unit in units:
        ancestors = {}
        current = by_id.get(unit.parent_id)
        while current:
            ancestors[current.unit_type] = str(current.id)
            current = by_id.get(current.parent_id)
        options[unit.unit_type + "s"].append({"id": unit.id, "name": unit.name, "ancestors": ancestors})
    labels = [selected[kind].name for kind in kinds if selected[kind]]
    if not selected["work_area"]:
        labels.append("All Work Areas")
    return normalized, {"options": options, "breadcrumb": " › ".join(labels)}


def reports_context(filters=None, user=None):
    filters = _with_default_management_scope(filters or {}, user)
    report_type = str(filters.get("report_type") or "staffing").strip().lower()
    if report_type not in {"staffing", "seniority", "attendance"}:
        report_type = "staffing"
    filters, scope = _reports_scope(filters)
    staffing = seniority = None
    attendance_rows = []
    attendance_counts = {}
    if report_type == "staffing":
        staffing = people_context(dict(filters, per_page="all"))
    elif report_type == "seniority":
        seniority = seniority_context({key: filters.get(key, "active" if key == "active" else "") for key in (
            "sort_id", "operation_id", "department_id", "work_area_id",
            "classification", "employee_status", "active",
        )})
        # Preserve the existing single-operation auto-selection in Seniority.
        filters.update({key: seniority["filters"][key] for key in ("sort_id", "operation_id")})
        labels = [seniority.get("selected_" + kind) for kind in (
            "sort", "operation", "department", "work_area"
        )]
        scope["breadcrumb"] = " › ".join(
            [unit.name for unit in labels if unit]
            + ([] if labels[-1] else ["All Work Areas"])
        )
    else:
        attendance_date = _parse_optional_date(filters.get("attendance_date"))
        if not attendance_date:
            from app.services.gateway_matrix import current_gateway_local_datetime
            local_now = current_gateway_local_datetime()
            attendance_date = local_now.date() - timedelta(days=1 if local_now.hour < 5 else 0)
        filters["attendance_date"] = attendance_date.isoformat()
        query = StaffingDailyAttendance.query.join(StaffingPerson).options(
            joinedload(StaffingDailyAttendance.person),
            joinedload(StaffingDailyAttendance.work_area),
        )
        query = query.filter(StaffingDailyAttendance.attendance_date == attendance_date)
        attendance_status = str(filters.get("attendance_status") or "").strip()
        if attendance_status in STAFFING_DAILY_ATTENDANCE_STATUSES:
            query = query.filter(StaffingDailyAttendance.status == attendance_status)
        selected_scope = _resolve_attendance_scope(filters)
        if selected_scope:
            query = query.filter(StaffingDailyAttendance.work_area_unit_id.in_(
                work_area_ids_under(selected_scope) or {-1}
            ))
        # Employee filters operate on recorded outcomes, never reconstruct a roster.
        classification = filters.get("classification", "")
        if classification in STAFFING_CLASSIFICATIONS:
            query = query.filter(StaffingPerson.classification == classification)
        if filters.get("active") in {"active", "inactive"}:
            query = query.filter(StaffingPerson.active.is_(filters["active"] == "active"))
        attendance_rows = query.order_by(
            StaffingDailyAttendance.attendance_date.desc(),
            StaffingPerson.last_name, StaffingPerson.first_name,
        ).all()
        for record in attendance_rows:
            attendance_counts[record.status] = attendance_counts.get(record.status, 0) + 1
    filter_keys = (
        "sort_id", "operation_id", "department_id", "work_area_id", "classification",
        "employee_status", "assignment_status", "attendance_date", "attendance_status",
        "active", "search", "include_management",
    )
    return {
        "report_type": report_type,
        "scope": scope,
        "staffing": staffing,
        "seniority": seniority,
        "attendance_rows": attendance_rows,
        "attendance_counts": attendance_counts,
        "staffing_classification_counts": _people_count_by(staffing["all_rows"], "classification") if staffing else {},
        "staffing_employee_status_counts": _people_count_by(staffing["all_rows"], "employee_status") if staffing else {},
        "attendance_status_choices": attendance_status_choices(),
        "classification_choices": classification_choices(),
        "employee_status_choices": employee_status_choices(),
        "filters": dict({key: filters.get(key, "") for key in filter_keys}, report_type=report_type),
    }


def linked_user_for_person(person):
    if not person or not person.active:
        return None
    return User.query.join(Identity, Identity.user_id == User.id).filter(
        User.is_active.is_(True), Identity.state == "linked", Identity.person_id == person.id,
    ).one_or_none()


def people_query(search=None, classification=None, active=None, employee_status=None):
    query = StaffingPerson.query
    if search:
        pattern = f"%{search.strip()}%"
        query = query.filter(
            db.or_(
                StaffingPerson.employee_id.ilike(pattern),
                StaffingPerson.first_name.ilike(pattern),
                StaffingPerson.last_name.ilike(pattern),
            )
        )
    if classification:
        query = query.filter_by(classification=classification)
    if employee_status:
        query = query.filter_by(employee_status=employee_status)
    if active in {"active", "inactive"}:
        query = query.filter_by(active=(active == "active"))
    return query.order_by(StaffingPerson.seniority_date.asc().nullslast(), StaffingPerson.last_name, StaffingPerson.first_name)


def _work_assignment_in_scope(assignment, scope):
    if scope is None:
        return True
    area = assignment.work_area
    while area:
        if area.id == scope.id:
            return True
        if area.unit_type == "sort":
            break
        area = area.parent  # Eager-loaded with the displayed assignments.
    return False


def _people_rows(people, selected_scope=None):
    person_ids = [person.id for person in people]
    if not person_ids:
        return []
    active_work_assignments = {}
    for assignment in (
            StaffingWorkAssignment.query.filter_by(active=True)
            .filter(StaffingWorkAssignment.person_id.in_(person_ids))
            .options(
                joinedload(StaffingWorkAssignment.work_area)
                .joinedload(StaffingUnit.parent)
                .joinedload(StaffingUnit.parent)
                .joinedload(StaffingUnit.parent)
            )
            .all()
        ):
        active_work_assignments.setdefault(assignment.person_id, []).append(assignment)
    active_leadership = {}
    for assignment in (
        StaffingLeadershipAssignment.query.filter_by(active=True)
        .filter(StaffingLeadershipAssignment.person_id.in_(person_ids))
        .options(
            joinedload(StaffingLeadershipAssignment.unit)
            .joinedload(StaffingUnit.parent)
            .joinedload(StaffingUnit.parent)
            .joinedload(StaffingUnit.parent)
        )
        .all()
    ):
        active_leadership.setdefault(assignment.person_id, []).append(assignment)

    rows = []
    for person in people:
        assignments = active_work_assignments.get(person.id, [])
        scoped = [row for row in assignments if _work_assignment_in_scope(row, selected_scope)]
        work_assignment = scoped[0] if len(scoped) == 1 else None
        work_area = work_assignment.work_area if work_assignment else None
        department, operation, sort = parent_chain_for_work_area(work_area)
        leadership_assignments = sorted(
            active_leadership.get(person.id, []),
            key=lambda row: (row.unit.unit_type, unit_path(row.unit), row.id),
        )
        rows.append(
            {
                "person": person,
                "work_assignment": work_assignment,
                "work_assignments": assignments,
                "work_area_label": " / ".join(row.work_area.name for row in scoped) or "-",
                "work_area": work_area,
                "department": department,
                "operation": operation,
                "sort": sort,
                "leadership_assignments": leadership_assignments,
                "leadership_labels": _leadership_labels(person, leadership_assignments),
                "seniority_operation": _people_seniority_operation(work_area, leadership_assignments),
            }
        )
    return rows


def _filtered_people_query(filters, selected_scope, allowed_unit_ids=None):
    active = filters.get("active", "active")
    classification = str(filters.get("classification") or "").strip()
    employee_status = str(filters.get("employee_status") or "").strip()
    search = str(filters.get("search") or "").strip().lower()
    leadership_only = _parse_bool(filters.get("leadership_only"), default=False)
    assignment_status = str(filters.get("assignment_status") or "").strip()
    query = StaffingPerson.query
    if active in {"active", "inactive"}:
        query = query.filter(StaffingPerson.active.is_(active == "active"))
    if classification in STAFFING_CLASSIFICATIONS:
        query = query.filter(StaffingPerson.classification == classification)
    if employee_status in STAFFING_EMPLOYEE_STATUSES:
        query = query.filter(StaffingPerson.employee_status == employee_status)
    has_work = StaffingPerson.work_assignments.any(StaffingWorkAssignment.active.is_(True))
    if leadership_only:
        query = query.filter(StaffingPerson.leadership_assignments.any(StaffingLeadershipAssignment.active.is_(True)))
    if assignment_status == "assigned":
        query = query.filter(has_work)
    elif assignment_status == "unassigned":
        query = query.filter(~has_work, StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS))
    if search:
        first = func.coalesce(StaffingPerson.first_name, "")
        last = func.coalesce(StaffingPerson.last_name, "")
        searchable = (func.coalesce(StaffingPerson.employee_id, "") + " " + first + " " + last
                      + " " + func.trim(first + " " + last))
        # Match literal substring behavior, including user-entered % and _.
        query = query.filter(func.lower(searchable).contains(search, autoescape=True))
    if selected_scope:
        descendants = db.select(StaffingUnit.id).where(
            StaffingUnit.id == selected_scope.id
        ).cte("people_scope", recursive=True)
        descendants = descendants.union_all(db.select(StaffingUnit.id).join(
            descendants, StaffingUnit.parent_id == descendants.c.id
        ))
        scope_ids = db.select(descendants.c.id)
        if allowed_unit_ids is not None:
            scope_ids = scope_ids.where(descendants.c.id.in_(allowed_unit_ids))
    else:
        scope_ids = allowed_unit_ids
    if scope_ids is not None:
        query = query.filter(or_(
            StaffingPerson.work_assignments.any(db.and_(
                StaffingWorkAssignment.active.is_(True),
                StaffingWorkAssignment.work_area_unit_id.in_(scope_ids),
            )),
            StaffingPerson.leadership_assignments.any(db.and_(
                StaffingLeadershipAssignment.active.is_(True),
                StaffingLeadershipAssignment.unit_id.in_(scope_ids),
            )),
        ))
    return query


def _leadership_labels(person, assignments):
    labels = []
    for assignment in assignments:
        if person.classification == "part_time_supervisor" and assignment.unit.unit_type == "work_area":
            label = "Work Area Supervisor"
        elif person.classification == "full_time_supervisor" and assignment.unit.unit_type == "department":
            label = "Department Supervisor"
        elif person.classification == "manager" and assignment.unit.unit_type == "operation":
            label = "Manager"
        elif person.classification == "division_manager" and assignment.unit.unit_type == "sort":
            label = "Division Manager"
        elif person.classification == "full_time_specialist":
            label = "Specialist Assignment"
        else:
            label = LEADERSHIP_LEVEL_LABELS.get(assignment.leadership_level, "Leadership")
        labels.append(
            {
                "label": label,
                "unit": assignment.unit,
                "path": unit_path(assignment.unit),
            }
        )
    return labels


def _people_detail_assignment_display(row):
    """Return the canonical active assignment display for the People drawer."""
    person = row["person"]
    if is_management_classification(person.classification):
        return {
            "heading": "Active Management Assignments",
            "is_management": True,
            "items": [
                {"label": label["label"], "path": label["path"]}
                for label in row["leadership_labels"]
            ],
        }

    work_area = row.get("work_area")
    return {
        "heading": "Current Work Assignments",
        "is_management": False,
        "items": [{"label": "Work Area", "path": unit_path(assignment.work_area)}
                  for assignment in row.get("work_assignments", [])],
    }


def _people_seniority_operation(work_area, leadership_assignments):
    _department, operation, _sort = parent_chain_for_work_area(work_area)
    if operation:
        return operation
    for assignment in leadership_assignments:
        unit = assignment.unit
        if unit.unit_type == "operation":
            return unit
        if unit.unit_type == "department" and unit.parent:
            return unit.parent
        if unit.unit_type == "work_area":
            _department, operation, _sort = parent_chain_for_work_area(unit)
            if operation:
                return operation
    return None


def _resolve_people_detail(person_id, rows):
    if not person_id:
        return None
    try:
        selected_id = int(person_id)
    except (TypeError, ValueError):
        return None
    for row in rows:
        if row["person"].id == selected_id:
            return row
    return None


def _pagination_from_filters(filters):
    page = _parse_positive_int(filters.get("page"), default=1)
    per_page_value = str(filters.get("per_page") or "").strip().lower()
    if per_page_value == "all":
        return page, None
    per_page = _parse_positive_int(per_page_value, default=PEOPLE_DEFAULT_PAGE_SIZE)
    per_page = min(per_page, PEOPLE_MAX_PAGE_SIZE)
    return page, per_page


def _parse_positive_int(value, default=1):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _with_default_management_scope(filters, user):
    if not user or _has_explicit_scope(filters):
        return filters
    context = management_attendance_context_for_user(user)
    assignments = context.get("assignments") or []
    if not assignments:
        return filters
    first = assignments[0]
    scoped = dict(filters)
    scoped[first["scope_key"]] = str(first["unit"].id)
    return scoped


def _has_explicit_scope(filters):
    return any(str(filters.get(key) or "").strip() for key in ("work_area_id", "department_id", "operation_id", "sort_id"))


def _org_chart_unit_meta():
    assigned_counts = _board_assigned_counts()
    active_leadership = {}
    for assignment in StaffingLeadershipAssignment.query.join(StaffingPerson).filter(
        StaffingLeadershipAssignment.active.is_(True),
        StaffingPerson.active.is_(True),
        StaffingPerson.classification.in_(MANAGEMENT_CLASSIFICATIONS),
    ).options(joinedload(StaffingLeadershipAssignment.person)).all():
        if assignment.unit_id:
            active_leadership.setdefault(assignment.unit_id, []).append(assignment)
    meta = {}
    for unit in StaffingUnit.query.all():
        child_count = len([child for child in unit.children if child.active])
        work_area_ids = work_area_ids_under(unit)
        assigned_count = sum(int(assigned_counts.get(work_area_id, 0) or 0) for work_area_id in work_area_ids)
        leadership = sorted(
            active_leadership.get(unit.id, []),
            key=lambda row: (row.person.last_name.lower(), row.person.first_name.lower(), row.id),
        )
        meta[unit.id] = {
            "child_count": child_count,
            "assigned_count": assigned_count,
            "leadership": leadership,
            "leadership_names": [assignment.person.full_name for assignment in leadership],
            "required_headcount": unit.required_headcount,
        }
    return meta


def _people_count_by(rows, field):
    counts = {}
    for row in rows:
        person = row["person"]
        key = getattr(person, field, None)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _unit_is_descendant(candidate_parent, unit):
    current = candidate_parent
    while current:
        if current.id == unit.id:
            return True
        current = current.parent
    return False


def _seniority_work_assignment_rows(operation, allowed_work_area_ids, filters):
    query = (
        StaffingWorkAssignment.query.join(StaffingPerson)
        .join(StaffingUnit, StaffingWorkAssignment.work_area)
        .options(joinedload(StaffingWorkAssignment.person), joinedload(StaffingWorkAssignment.work_area))
        .filter(
            StaffingWorkAssignment.active.is_(True),
            StaffingWorkAssignment.work_area_unit_id.in_(allowed_work_area_ids or {-1}),
        )
    )
    query = _apply_seniority_person_filters(query, filters)
    department = _resolve_optional_unit(filters.get("department_id"), "department")
    if department:
        query = query.filter(StaffingWorkAssignment.work_area_unit_id.in_(work_area_ids_under(department) or {-1}))
    work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    if work_area:
        query = query.filter(StaffingWorkAssignment.work_area_unit_id == work_area.id)

    rows = []
    for assignment in query.all():
        work_area = assignment.work_area
        rows.append(
            {
                "person": assignment.person,
                "work_area": work_area,
                "scope": work_area,
                "scope_name": work_area.name,
                "scope_path": unit_path(work_area),
                "source": "work_assignment",
            }
        )
    return rows


def _seniority_management_rows(operation, filters):
    allowed_unit_ids = unit_ids_under(operation)
    query = (
        StaffingLeadershipAssignment.query.join(StaffingPerson)
        .join(StaffingUnit)
        .options(joinedload(StaffingLeadershipAssignment.person), joinedload(StaffingLeadershipAssignment.unit))
        .filter(
            StaffingLeadershipAssignment.active.is_(True),
            StaffingLeadershipAssignment.unit_id.in_(allowed_unit_ids or {-1}),
        )
    )
    query = _apply_seniority_person_filters(query, filters, management_only=True)
    department = _resolve_optional_unit(filters.get("department_id"), "department")
    if department:
        query = query.filter(StaffingLeadershipAssignment.unit_id.in_(unit_ids_under(department) or {-1}))
    work_area = _resolve_optional_unit(filters.get("work_area_id"), "work_area")
    if work_area:
        query = query.filter(StaffingLeadershipAssignment.unit_id == work_area.id)

    rows = []
    seen = set()
    for assignment in query.all():
        key = (assignment.person_id, assignment.unit_id, assignment.leadership_level)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "person": assignment.person,
                "work_area": assignment.unit if assignment.unit.unit_type == "work_area" else None,
                "scope": assignment.unit,
                "scope_name": assignment.unit.name,
                "scope_path": unit_path(assignment.unit),
                "source": "leadership_assignment",
            }
        )
    return rows


def _apply_seniority_person_filters(query, filters, management_only=False):
    active = filters.get("active", "active")
    if active in {"active", "inactive"}:
        query = query.filter(StaffingPerson.active.is_(active == "active"))
    classification = str(filters.get("classification") or "").strip()
    if classification in STAFFING_CLASSIFICATIONS:
        query = query.filter(StaffingPerson.classification == classification)
    elif management_only:
        query = query.filter(StaffingPerson.classification.in_(MANAGEMENT_CLASSIFICATIONS))
    else:
        query = query.filter(StaffingPerson.classification.in_(NON_MANAGEMENT_CLASSIFICATIONS))
    employee_status = str(filters.get("employee_status") or "").strip()
    if employee_status in STAFFING_EMPLOYEE_STATUSES:
        query = query.filter(StaffingPerson.employee_status == employee_status)

    search = str(filters.get("search") or "").strip()
    if search:
        pattern = f"%{search}%"
        query = query.filter(
            db.or_(
                StaffingPerson.employee_id.ilike(pattern),
                StaffingPerson.first_name.ilike(pattern),
                StaffingPerson.last_name.ilike(pattern),
            )
        )
    return query


def _resolve_selected_operation(operation_id, operations, all_operations):
    selected_operation = _resolve_optional_unit(operation_id, "operation")
    if selected_operation and selected_operation in operations:
        return selected_operation
    if not operation_id and len(operations) == 1:
        return operations[0]
    if not operation_id and not operations and len(all_operations) == 1:
        return all_operations[0]
    return None


def _resolve_optional_unit(unit_id, unit_type):
    if not unit_id:
        return None
    try:
        unit = db.session.get(StaffingUnit, int(unit_id))
    except (TypeError, ValueError):
        return None
    if not unit or unit.unit_type != unit_type:
        return None
    return unit


def _departments_under(operation):
    if not operation:
        return []
    return sorted(
        [child for child in operation.children if child.unit_type == "department"],
        key=lambda row: (row.display_order, row.name.lower(), row.id),
    )


def _work_areas_under(operation):
    if not operation:
        return []
    return (
        StaffingUnit.query.filter(
            StaffingUnit.unit_type == "work_area",
            StaffingUnit.id.in_(work_area_ids_under(operation) or {-1}),
        )
        .order_by(StaffingUnit.display_order, StaffingUnit.name)
        .all()
    )


def _direct_child_work_areas(parent):
    if not parent:
        return []
    return (
        StaffingUnit.query.filter_by(unit_type="work_area", parent_id=parent.id, active=True)
        .order_by(StaffingUnit.display_order, StaffingUnit.name)
        .all()
    )


def _leadership_assignments_for_unit(unit):
    if not unit:
        return []
    return (
        StaffingLeadershipAssignment.query.filter_by(unit_id=unit.id, active=True)
        .join(StaffingPerson)
        .options(joinedload(StaffingLeadershipAssignment.person))
        .order_by(StaffingPerson.last_name, StaffingPerson.first_name, StaffingPerson.employee_id)
        .all()
    )


def unit_path(unit):
    path = []
    current = unit
    while current:
        path.append(current.name)
        current = current.parent
    return " / ".join(reversed(path))


def _validate_work_assignment(person, work_area):
    if person.classification not in NON_MANAGEMENT_CLASSIFICATIONS:
        raise ValueError("Only part time and full time combo employees can be assigned to work areas.")
    if work_area.unit_type != "work_area":
        raise ValueError("Employees can only be assigned to Work Area units.")


def _validate_leadership_assignment(person, unit, leadership_level):
    _validate_leadership_assignment_scope(person, unit, leadership_level)


def _validate_leadership_assignment_scope(person, unit, leadership_level):
    _normalize_choice(leadership_level, STAFFING_LEADERSHIP_LEVELS, "leadership level")
    if leadership_level != unit.unit_type:
        raise ValueError("Leadership level must match the selected unit scope.")
    expected_level = default_leadership_level_for(person, unit)
    if leadership_level != expected_level:
        raise ValueError("Leadership level does not match this classification and unit scope.")


def _resolve_parent(parent_id, unit_type):
    expected_parent_type = PARENT_TYPE_BY_UNIT_TYPE.get(unit_type)
    if expected_parent_type is None:
        if parent_id:
            raise ValueError("Sort units cannot have a parent.")
        return None

    if not parent_id:
        raise ValueError(f"{UNIT_TYPE_LABELS[unit_type]} units require a parent.")
    parent = db.session.get(StaffingUnit, int(parent_id))
    if not parent:
        raise ValueError("Selected parent unit was not found.")
    if isinstance(expected_parent_type, tuple):
        if parent.unit_type not in expected_parent_type:
            allowed = " or ".join(UNIT_TYPE_LABELS[value] for value in expected_parent_type)
            raise ValueError(f"{UNIT_TYPE_LABELS[unit_type]} parent must be a {allowed}.")
        return parent
    if parent.unit_type != expected_parent_type:
        raise ValueError(
            f"{UNIT_TYPE_LABELS[unit_type]} parent must be a {UNIT_TYPE_LABELS[expected_parent_type]}."
        )
    return parent


def _required_text(value, label):
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} is required.")
    return text


def _optional_text(value):
    text = str(value or "").strip()
    return text or None


def _normalize_person_name(value, label):
    text = _required_text(value, label)
    return text[:1].upper() + text[1:].lower()


def _normalize_phone_number(value):
    text = _optional_text(value)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) != 10:
        raise ValueError("Phone number must contain exactly 10 digits.")
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"


def _normalize_choice(value, allowed, label):
    normalized = str(value or "").strip().lower()
    if label == "classification" and normalized in {"pre-seniority", "pre seniority"}:
        normalized = "pre_seniority"
    if normalized not in allowed:
        raise ValueError(f"Unsupported {label}.")
    return normalized


def parse_seniority_date(value, *, current_year=None):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{2}", text):
        # Use the most recent year ending in those digits, in the server's UTC calendar year.
        if current_year is None:
            current_year = datetime.utcnow().year
        year = current_year - (current_year - int(text[-2:])) % 100
        text = f"{text[:6]}{year:04d}"
    return _parse_date(text, "Seniority date")


def _parse_date(value, label):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} is required.")
    formats = (
        (r"\d{2}/\d{2}/\d{4}", "%m/%d/%Y"),
        (r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d"),
    )
    for pattern, value_format in formats:
        if not re.fullmatch(pattern, text):
            continue
        try:
            return datetime.strptime(text, value_format).date()
        except ValueError:
            break
    raise ValueError(f"{label} must be a valid date in MM/DD/YYYY format.")


def _parse_optional_date(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("Effective date must be a valid date.") from exc


def _parse_int(value, default=0):
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Display order must be a number.") from exc


def _parse_optional_int(value, minimum=None, label="Value"):
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a number.") from exc
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{label} cannot be negative.")
    return parsed


def _normalized_person_ids(values):
    normalized = []
    seen = set()
    for value in values or []:
        try:
            person_id = int(value)
        except (TypeError, ValueError):
            continue
        if person_id <= 0 or person_id in seen:
            continue
        normalized.append(person_id)
        seen.add(person_id)
    return normalized


def _parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "on", "yes", "active"}
