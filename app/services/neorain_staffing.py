"""Staffing inputs and their Hub/Ramp report projection for one physical Sort."""
from collections import defaultdict

from flask import current_app
from sqlalchemy.orm import aliased, joinedload

from app.extensions import db
from app.models import StaffingAttendanceSummary, StaffingDailyAttendance, StaffingUnit
from app.services import google_ramp_staffing
from app.services.neostaffing import attendance_operation_department_counts, _normalize_staffing_sort_name


AREAS = (
    ("Hub", "hub_actual_payroll", "briefing_hub_staffing_actual"),
    ("Shift", "shift_on_payroll", "shift_actual_worked"),
    ("Load/Unload", "load_unload_on_payroll", "load_unload_actual_worked"),
)
COMPONENTS = {
    key: (f"{area} {metric}", "number")
    for area, payroll, worked in AREAS
    for key, metric in ((payroll, "On Payroll"), (worked, "Actual Worked"))
}
COMBINED_ACTUALS = {"briefing_ramp_staffing_actual", "ramp_actual_working", "ramp_actual_payroll"}
LEGACY = {
    f"briefing_{side}_staffing_{period}": f"{side}_{period}_working"
    for side in ("hub", "ramp") for period in ("planned", "actual")
}


def _area(unit, sort_name, *, finalized=False):
    name = unit.name.strip().casefold()
    parent = unit.parent
    if unit.unit_type == "operation" and name == "hub":
        # Older finalized operation-level summaries predate the Sort hierarchy.
        if parent is None and finalized:
            return "Hub"
        area, sort = "Hub", parent
    elif (unit.unit_type == "department" and parent and parent.unit_type == "operation"
          and parent.name.strip().casefold() == "ramp"):
        area = {"shift": "Shift", "unload/load": "Load/Unload"}.get(name)
        sort = parent.parent
    else:
        return None
    if sort and sort.unit_type == "sort" and _normalize_staffing_sort_name(sort.name) == _normalize_staffing_sort_name(sort_name):
        return area
    return None


def recorded_ramp_departments(operation, *names):
    """Require the recorded department, operation and Sort to agree."""
    mark = StaffingDailyAttendance
    department, ramp, sort = (aliased(StaffingUnit) for _ in range(3))
    sort_name = _normalize_staffing_sort_name(operation.sort_name)
    return db.select(department.id).join(ramp, department.parent_id == ramp.id).join(
        sort, ramp.parent_id == sort.id).where(
        department.unit_type == "department", db.func.lower(db.func.trim(department.name)).in_(names),
        ramp.unit_type == "operation", db.func.lower(db.func.trim(ramp.name)) == "ramp",
        sort.unit_type == "sort", db.func.lower(db.func.trim(sort.name)).in_((sort_name, sort_name + " sort")),
        sort.id == mark.sort_unit_id, ramp.id == mark.operation_unit_id,
    ).correlate(mark)


def native_counts(operation, *, current):
    result = {}
    summary = StaffingAttendanceSummary
    rows = summary.query.options(joinedload(summary.scope_unit).joinedload(StaffingUnit.parent)
        .joinedload(StaffingUnit.parent)).filter_by(sort_date_operation_id=operation.id,
        attendance_date=operation.sort_date).all()
    sources = defaultdict(list)
    for row in rows:
        if row.scope_type == row.scope_unit.unit_type:
            sources[_area(row.scope_unit, operation.sort_name, finalized=True)].append(row)
    live = defaultdict(list)
    roster_applies = (current and not operation.archived_at_utc
                      and operation.gateway_code.upper() == current_app.config["DEFAULT_GATEWAY_CODE"].upper())
    if roster_applies and any(not sources[area] for area, _, _ in AREAS):
        try:
            live_counts = attendance_operation_department_counts(operation)
        except ValueError:
            live_counts = {"scopes": ()}
        for row in live_counts["scopes"]:
            live[_area(row["scope"], operation.sort_name)].append(row)
    for area, payroll, worked in AREAS:
        if len(sources[area]) == 1:
            row = sources[area][0]
            # Finalization emits a 0/0 row even for departments with no
            # registered roster. Keep independent inputs for untracked departments.
            if area == "Hub" or row.on_payroll_count or row.worked_count:
                result.update({payroll: row.on_payroll_count, worked: row.worked_count})
        elif not sources[area] and len(live[area]) == 1:
            row = live[area][0]
            if row["on_payroll"]:
                result[payroll] = row["on_payroll"]
                if row["unmarked"] == 0 or (area != "Hub" and row["unmarked"] < row["on_payroll"]):
                    result[worked] = row["working"]
    # Until rollover finalizes a Sort, recorded placement can still establish
    # worked counts. Never reconstruct historical payroll from today's roster.
    departments = {"shift": "shift_actual_worked", "unload/load": "load_unload_actual_worked"}
    missing = [name for name, key in departments.items() if key not in result]
    if missing:
        mark = StaffingDailyAttendance
        name = db.func.lower(db.func.trim(StaffingUnit.name))
        marks = db.session.query(name, db.func.count(db.case((mark.status == "here", mark.id)))).select_from(
            mark).join(StaffingUnit, StaffingUnit.id == mark.department_unit_id).filter(
                mark.sort_date_operation_id == operation.id, mark.attendance_date == operation.sort_date,
                mark.department_unit_id.in_(recorded_ramp_departments(operation, *missing))).group_by(name)
        for department, here in marks:
            result[departments[department]] = here
    return result


def project(operation, fields, counts, setting, *, current):
    """Apply authority once to the shared report facts. Never add to a saved total."""
    for key, value in counts.items():
        fields[key].update(value=str(value), editable=False, source="NeoStaffing")
    authorized = bool(setting and setting.gateway_code == operation.gateway_code
                      and setting.live_polling_enabled and setting.ramp_staffing_reads_enabled)
    for key in ("load_unload_actual_worked", "load_unload_on_payroll"):
        field = fields[key]
        if field["value"] is None:
            receipt = google_ramp_staffing.projection(operation, authorized=authorized, payroll=key == "load_unload_on_payroll",
                                                      current=current)
            field.update(value=str(receipt["value"]) if receipt["value"] is not None else None,
                         source=receipt["source"], notice=receipt.get("notice"))
    for key, shift_key, load_key in (
        ("ramp_actual_payroll", "shift_on_payroll", "load_unload_on_payroll"),
        ("briefing_ramp_staffing_actual", "shift_actual_worked", "load_unload_actual_worked"),
    ):
        total, shift, load = fields[key], fields[shift_key], fields[load_key]
        total["editable"] = False
        if not current and total["value"] is not None:
            continue
        if shift["value"] is not None and load["value"] is not None:
            total.update(value=str(int(shift["value"]) + int(load["value"])),
                         source=f"Shift ({shift['source']}) + Load/Unload ({load['source']})",
                         notice=load.get("notice"))
        else:
            total.update(value=None, source="Both Shift and Load/Unload are required", notice=load.get("notice"))
