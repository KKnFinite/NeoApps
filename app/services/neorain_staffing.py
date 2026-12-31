"""Staffing inputs and their Hub/Ramp report projection for one physical Sort."""
from collections import defaultdict
from datetime import timedelta

from flask import current_app
from sqlalchemy import inspect
from sqlalchemy.orm import aliased, joinedload

from app.extensions import db
from app.models import NeoRainStaffingPlan, StaffingAttendanceSummary, StaffingDailyAttendance, StaffingUnit
from app.services import google_ramp_staffing
from app.services.gateway_matrix import current_gateway_local_datetime, sort_lookup_window_for_operation
from app.services.neostaffing import attendance_operation_department_counts, _normalize_staffing_sort_name


AREAS = (
    ("Hub", "hub_actual_payroll", "briefing_hub_staffing_planned", "briefing_hub_staffing_actual"),
    ("Shift", "shift_on_payroll", "shift_planned_to_work", "shift_actual_worked"),
    ("Load/Unload", "load_unload_on_payroll", "load_unload_planned_to_work", "load_unload_actual_worked"),
)
COMPONENTS = {
    key: (f"{area} {metric}", "number")
    for area, payroll, planned, worked in AREAS
    for key, metric in ((payroll, "On Payroll"), (planned, "Planned to Work"), (worked, "Actual Worked"))
}
PLAN_KEYS = frozenset(planned for _, _, planned, _ in AREAS)
RAMP_PLAN = "briefing_ramp_staffing_planned"
COMBINED_ACTUALS = {"briefing_ramp_staffing_actual", "ramp_actual_working", "ramp_actual_payroll"}
LEGACY = {
    f"briefing_{side}_staffing_{period}": f"{side}_{period}_working"
    for side in ("hub", "ramp") for period in ("planned", "actual")
}


def effective_plans(operation, gateway_id, keys):
    """One indexed latest-revision lookup per area, in a single SQL statement."""
    plan = NeoRainStaffingPlan
    inherited = [plan.carries_forward.is_(True), plan.sort_date < operation.sort_date]
    if operation.archived_at_utc:
        inherited.append(plan.created_at <= operation.archived_at_utc)
    eligible = db.or_(plan.sort_date_operation_id == operation.id, db.and_(*inherited))
    latest = [db.select(plan.id).where(
        plan.gateway_id == gateway_id, plan.sort_name == operation.sort_name.casefold(),
        plan.field_name == key, plan.sort_date <= operation.sort_date, eligible,
    ).order_by(plan.sort_date.desc(), plan.id.desc()).limit(1).correlate(None).scalar_subquery()
        for key in sorted(keys)]
    return {row.field_name: row for row in plan.query.filter(plan.id.in_(latest))}


def plan_carries_forward(operation, current, archived_at):
    if archived_at:
        return False
    if current:
        return True
    now = current_gateway_local_datetime(operation.gateway)
    if operation.sort_date != now.date():
        return operation.sort_date > now.date()
    opening, _ = sort_lookup_window_for_operation(operation)
    return now < opening


def adopt_existing_hub_plans(connection):
    """One-time additive migration on the DDL connection, including pre-created Sorts."""
    from app.models import NeoRainReportEntry, SortDateOperation, SortTimelineSortSetting
    from app.services.gateway_matrix import _sort_window_for_date

    entry, op, hours = NeoRainReportEntry, SortDateOperation, SortTimelineSortSetting
    catalog = inspect(connection)
    if not catalog.has_table(entry.__tablename__) or not catalog.has_table(hours.__tablename__):
        return
    now = current_gateway_local_datetime()
    candidates = db.select(entry.gateway_id, entry.sort_date, entry.sort_name, entry.sort_date_operation_id,
        entry.value, entry.updated_by_user_id, hours.sort_window_start_local, hours.sort_window_end_local
    ).join_from(entry, op, op.id == entry.sort_date_operation_id).outerjoin(hours, db.and_(
        hours.gateway_id == entry.gateway_id, hours.sort_name == db.func.lower(entry.sort_name)
    )).where(entry.field_name == "briefing_hub_staffing_planned", entry.data_source == "manual",
             entry.updated_by_user_id.is_not(None), entry.sort_date >= now.date() - timedelta(days=1),
             op.archived_at_utc.is_(None), entry.gateway_id == op.gateway_id, entry.sort_date == op.sort_date,
             db.func.lower(entry.sort_name) == db.func.lower(op.sort_name))
    seeds = []
    for row in connection.execute(candidates):
        if not (row.value.isascii() and row.value.isdecimal() and len(row.value) <= 9):
            continue
        if row.sort_date <= now.date():
            if row.sort_window_start_local is None or row.sort_window_end_local is None:
                continue
            _, close = _sort_window_for_date(row.sort_date, row.sort_window_start_local, row.sort_window_end_local)
            if now >= close:
                continue
        seeds.append(dict(gateway_id=row.gateway_id, sort_name=row.sort_name.casefold(), sort_date=row.sort_date,
                          sort_date_operation_id=row.sort_date_operation_id, field_name="briefing_hub_staffing_planned",
                          quantity=int(row.value), carries_forward=True, updated_by_user_id=row.updated_by_user_id))
    if seeds:
        connection.execute(NeoRainStaffingPlan.__table__.insert(), seeds)


def plan_fact(operation, row, legacy):
    # Only a manual area-specific plan is trustworthy. Never split a Ramp
    # total or substitute planned payroll or the old Hub / Shift recap field.
    if (legacy and (not row or row.sort_date_operation_id != operation.id)
            and legacy.value.isascii() and legacy.value.isdecimal() and len(legacy.value) <= 9):
        return str(int(legacy.value)), "Saved Sort plan", 0
    if row:
        source = "NeoRain entry" if row.sort_date_operation_id == operation.id else "Carried forward"
        return str(row.quantity) if row.quantity is not None else None, source, row.id
    return None, "Unavailable", 0


def project_plans(operation, gateway_id, fields, manual):
    revisions = effective_plans(operation, gateway_id, PLAN_KEYS)
    for key in PLAN_KEYS:
        value, source, version = plan_fact(operation, revisions.get(key), manual.get(key))
        fields[key].update(value=value, manual_value=value or "", source=source, version=version)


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
    counted_elsewhere = set()
    roster_applies = (current and not operation.archived_at_utc
                      and operation.gateway_code.upper() == current_app.config["DEFAULT_GATEWAY_CODE"].upper())
    if roster_applies and any(not sources[area] for area, *_ in AREAS):
        try:
            live_counts = attendance_operation_department_counts(operation, include_moved_marks=True)
        except ValueError:
            live_counts = {"scopes": ()}
        for row in live_counts["scopes"]:
            live[_area(row["scope"], operation.sort_name)].append(row)
    for area, payroll, _, worked in AREAS:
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
                    counted_elsewhere.update(row.get("moved_marks", ()))
    # Until rollover finalizes a Sort, recorded placement can still establish
    # worked counts. Never reconstruct historical payroll from today's roster.
    departments = {"shift": "shift_actual_worked", "unload/load": "load_unload_actual_worked"}
    missing = [name for name, key in departments.items() if key not in result]
    if missing:
        mark = StaffingDailyAttendance
        name = db.func.lower(db.func.trim(StaffingUnit.name))
        here_mark = mark.status == "here"
        if counted_elsewhere:
            # Keep the recorded department's zero even if its last person moved.
            here_mark = here_mark & mark.id.notin_(counted_elsewhere)
        marks = db.session.query(name, db.func.count(db.case((here_mark, mark.id)))).select_from(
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
        (RAMP_PLAN, "shift_planned_to_work", "load_unload_planned_to_work"),
        ("briefing_ramp_staffing_actual", "shift_actual_worked", "load_unload_actual_worked"),
    ):
        total, shift, load = fields[key], fields[shift_key], fields[load_key]
        total["editable"] = False
        if key != RAMP_PLAN and not current and total["value"] is not None:
            continue  # Preserve historical payroll/worked totals captured before the split.
        if shift["value"] is not None and load["value"] is not None:
            total.update(value=str(int(shift["value"]) + int(load["value"])),
                         source=f"Shift ({shift['source']}) + Load/Unload ({load['source']})",
                         notice=load.get("notice"))
        else:
            total.update(value=None, source="Both Shift and Load/Unload are required", notice=load.get("notice"))
