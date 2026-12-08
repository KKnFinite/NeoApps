"""Assignment choices and scope checks for the shared employee editor."""

from dataclasses import dataclass

from sqlalchemy import select

from app.extensions import db
from app.models import StaffingLeadershipAssignment, StaffingUnit
from app.services import neostaffing as staffing
from app.services import neostaffing_assignments as assignments
from app.services.access_control import user_can_access_app
from app.services.neostaffing_attendance_authority import attendance_authority
from app.services.permission_rules import user_can


FIELD = "editor_work_area_id"
MANAGEMENT_PERMISSION = "neostaffing.management.assign"


def scope_for(actor, hierarchy):
    if actor is None or user_can_access_app(actor, "neostaffing", minimum_role="master"):
        return None
    authority = attendance_authority(actor, hierarchy)
    return authority.scope_unit_ids if authority.linked_person_id is not None else None


def in_scope(unit, scope, hierarchy):
    if scope is None:
        return True
    units = hierarchy["by_id"]
    node, visited = units.get(unit.id), set()
    while node and node.id not in visited:
        if node.id in scope:
            return True
        visited.add(node.id)
        node = units.get(node.parent_id)
    return False


def _allowed_destination(unit, hierarchy):
    units = hierarchy["by_id"]
    if not assignments.sort_of(unit, units):
        return False
    return (not assignments.is_shift(unit, units)
            or staffing.shift_work_area_type(unit) in {"Door", "Ballmat", "Discharge"})


def _sources(work, leadership):
    return ([(f"work:{row.id}", row, row.work_area) for row in work]
            + [(f"management:{row.id}", row, row.unit) for row in leadership])


def _version(person, leadership):
    versions = (f"{row.id}:{staffing.entity_version(row)}" for row in sorted(leadership, key=lambda row: row.id))
    return "|".join((assignments.version(person), *versions))


def editor_context(person, work, leadership, actor, hierarchy, scope):
    sources = _sources(work, leadership)
    if scope is not None and not any(in_scope(unit, scope, hierarchy) for _, _, unit in sources):
        raise PermissionError("Employee is outside your authorized Staffing scope.")
    can_assign_management = user_can(MANAGEMENT_PERMISSION, actor)
    options = []
    for unit in hierarchy["units"]:
        if not in_scope(unit, scope, hierarchy) or not _allowed_destination(unit, hierarchy):
            continue
        classifications = [key for key, levels in staffing.MANAGEMENT_UNIT_TYPES.items()
                           if can_assign_management and unit.unit_type in levels]
        if unit.unit_type == "work_area":
            classifications.extend(staffing.NON_MANAGEMENT_CLASSIFICATIONS)
        if classifications:
            options.append((unit.id, staffing._daily_attendance_unit_path(unit, hierarchy), sorted(classifications)))
    allowed_sources = [(key, unit.id, staffing.unit_path(unit)) for key, _, unit in sources
                       if in_scope(unit, scope, hierarchy)]
    return {
        "sources": allowed_sources,
        "selected": allowed_sources[0] if len(sources) == len(allowed_sources) == 1 else None,
        "options": sorted(options, key=lambda item: item[1].casefold()),
        "version": _version(person, leadership),
        "scoped": scope is not None,
    }


@dataclass(frozen=True)
class Placement:
    source: object
    unit: StaffingUnit
    management: bool

    def apply(self, person):
        if self.management:
            level = staffing.validate_leadership_assignment(person, self.unit)
            if self.source is not None:
                self.source.active = False
            staffing._persist_leadership_assignment(person, self.unit, level)
        else:
            from app.services.neostaffing_transfers import save_work_placement

            save_work_placement(person, self.source, self.unit)


def prepare(person, values, classification, actor):
    """Validate against the locked employee and current active hierarchy."""
    hierarchy = staffing._daily_attendance_hierarchy()
    scope = scope_for(actor, hierarchy)
    work = assignments.flow_assignments(person, active_only=True)
    leadership = StaffingLeadershipAssignment.query.filter_by(
        person_id=person.id, active=True
    ).populate_existing().all()
    sources = _sources(work, leadership)
    changing = classification != person.classification
    if scope is not None:
        accessible = [unit for _, _, unit in sources if in_scope(unit, scope, hierarchy)]
        if not accessible or (changing and len(accessible) != len(sources)):
            raise PermissionError("Employee or assignment is outside your authorized Staffing scope.")
        if values.get("expected_version"):
            home = next((row.work_area for row in work if assignments.is_shift(row.work_area, hierarchy["by_id"])), None)
            plan = person.shift_flow_plan if home else None
            flow_units = (home, plan.setup_work_area, plan.final_door_work_area) if plan else (home,)
            if any(unit and not in_scope(unit, scope, hierarchy) for unit in flow_units):
                raise PermissionError("Shift Flow is outside your authorized Staffing scope.")
            for field in ("shift_flow_setup_work_area_id", "shift_flow_sort_start_work_area_id",
                          "shift_flow_final_door_work_area_id"):
                choice = values.get(field)
                if choice and not any(str(unit.id) == choice and in_scope(unit, scope, hierarchy)
                                      for unit in hierarchy["units"]):
                    raise staffing.PersonFieldError(field, "Choose a Work Area in your authorized Staffing scope.")
    raw = str(values.get(FIELD) or "").strip()
    version = values.get("expected_placement_version")
    if (raw or (changing and version is not None)) and version != _version(person, leadership):
        raise staffing.PersonFieldError(FIELD, "Assignment changed while you were editing. Reopen the editor.")
    if not raw:
        if changing and scope is not None:
            raise staffing.PersonFieldError(FIELD, "Choose an authorized assignment before changing classification.")
        return None
    if not person.active:
        raise staffing.PersonFieldError(FIELD, "Only active employees can change assignments.")
    source_key = values.get("editor_assignment_source") or ""
    source = next(((row, unit) for key, row, unit in sources if key == source_key), None)
    if source_key and (source is None or not in_scope(source[1], scope, hierarchy)):
        raise staffing.PersonFieldError(FIELD, "Select an authorized current assignment.")
    unit = hierarchy["by_id"].get(int(raw)) if raw.isascii() and raw.isdecimal() and len(raw) <= 10 else None
    if unit is None or not in_scope(unit, scope, hierarchy) or not _allowed_destination(unit, hierarchy):
        raise staffing.PersonFieldError(FIELD, "Select an active Work Area or management unit in your scope.")
    management = classification in staffing.MANAGEMENT_CLASSIFICATIONS
    converting = management != staffing.is_management_classification(person.classification)
    if source and unit.id == source[1].id and not changing:
        return None
    if management:
        if not user_can(MANAGEMENT_PERMISSION, actor):
            raise PermissionError("You do not have permission to assign management.")
        if unit.unit_type not in staffing.MANAGEMENT_UNIT_TYPES[classification]:
            raise staffing.PersonFieldError(FIELD, "Choose a management unit allowed for this classification.")
        if any(row.unit_id == unit.id and (not source or row.id != source[0].id) for row in leadership):
            raise staffing.PersonFieldError(FIELD, "This employee already leads the selected unit.")
        if source and unit.id == source[1].id and not converting:
            return None
    else:
        if unit.unit_type != "work_area":
            raise staffing.PersonFieldError(FIELD, "Choose an active Work Area for this classification.")
        remaining = [row for row in work if not source or row is not source[0]]
        target_sort = assignments.sort_of(unit, hierarchy["by_id"])
        if remaining and (classification not in assignments.FT_COMBO or any(
                assignments.sort_of(row.work_area, hierarchy["by_id"]) == target_sort for row in remaining)):
            raise staffing.PersonFieldError(FIELD, "Choose the existing assignment to move. Other Sort assignments stay in place.")
    # Protect the paths whose authorization or placement may change in this save.
    chain = {}
    touched = [item[2] for item in sources] if changing else [source[1]] if source else []
    for parent in [unit, *touched]:
        while parent and parent.id not in chain:
            chain[parent.id] = (parent.parent_id, parent.active, parent.unit_type)
            parent = hierarchy["by_id"].get(parent.parent_id)
    locked = db.session.scalars(select(StaffingUnit).where(StaffingUnit.id.in_(chain))
        .order_by(StaffingUnit.id).execution_options(populate_existing=True).with_for_update(read=True)).all()
    if len(locked) != len(chain) or any(chain[row.id] != (row.parent_id, row.active, row.unit_type) for row in locked):
        raise staffing.PersonFieldError(FIELD, "The Work Area changed. Reopen the editor and choose it again.")
    return Placement(source[0] if source and not converting else None, unit, management)
