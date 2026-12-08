"""Neo-owned, sort-specific briefing inputs and canonical flight performance.

No Google reads or writes. Existing recap manual facts are reused; new narrative
fields live alongside them in the existing versioned report-entry table.
"""
from decimal import Decimal

from app.extensions import db
from app.services.form_feedback import FormFieldError
from app.models import Gateway, NeoRainReportEntry, NeoRainStaffingPlan, SortDateOperation
from app.services.mission_identity import flight_identity
from app.services.neorain_delay_info import format_delay_details, mission_delay_entries
from app.services.neorain_reports import report_facts, _mission_rows, _report_gateway_id, normalize_report_value
from app.services import neorain_staffing as staffing
from app.services.neorain_performance import completed_actual, completed_variance_minutes, eligible_for_performance, mission_cancelled


LEGACY_INPUTS = {
    key: (f"{label} {metric}", "number")
    for side, label in (("ramp", "Ramp"), ("hub", "Hub"))
    for key, metric in ((f"{side}_planned_payroll", "Payroll Planned"),
                        (f"{side}_actual_payroll", "Payroll Actual"),
                        (f"briefing_{side}_staffing_planned", "Worked Planned"),
                        (f"briefing_{side}_staffing_actual", "Worked Actual"))
}
STAFFING_GROUPS = (("Staffing", tuple((key, *spec) for key, spec in staffing.COMPONENTS.items())),)
VOLUME_INPUTS = (
    ("planned_volume", "HPS Volume", "number"), ("actual_volume", "Actual Volume", "number"),
    ("smalls_percent", "Smalls Processed", "percent"), ("planned_fph", "Planned FPH", "number"),
    ("actual_fph", "Actual FPH", "number"),
)

INPUT_GROUPS = (
    ('Safety / Incident', (
        ('briefing_safety', 'Safety', 'note'),
        ('briefing_incident', 'Incident', 'note'),
    )),
    ('Volume & Performance', VOLUME_INPUTS),
    *STAFFING_GROUPS,
    ('Service issues', (
        ('briefing_inbound_missorts', 'Inbound missorts', 'number'),
        ('briefing_libs', 'LIBs', 'number'),
    )),
    ('Service / Operational notes', (
        ('briefing_service', 'Service failures and details', 'note'),
        ('briefing_operational_notes', 'Operational notes', 'note'),
    )),
)
INPUTS = LEGACY_INPUTS | {key: (label, kind) for _, fields in INPUT_GROUPS for key, label, kind in fields}


class BriefingConflict(ValueError):
    def __init__(self, message, *, field=None):
        super().__init__(message)
        self.field = field


def _normalize(key, raw, specs=None):
    specs = specs or INPUTS
    if not isinstance(raw, str):
        raise ValueError('Enter text or a whole-number count.')
    if specs[key][1] in ('number', 'percent'):
        if len(raw) > 32:
            raise ValueError('Enter a whole-number count of at most 999,999,999.')
        # All briefing counts use the established count validation; field names
        # remain separate from unrelated Rainrock metrics.
        return normalize_report_value(key if key in ('smalls_percent',) else 'planned_volume', raw)
    text = raw.replace('\r\n', '\n').replace('\r', '\n').strip()
    if '\x00' in text or len(text) > 2000:
        raise ValueError('Each note must contain at most 2,000 characters and no null characters.')
    return text or None


def save_inputs(operation, values, versions, user_id, *, current=False, specs=None):
    """Validate every changed field before an atomic, version-checked update."""
    specs = specs or INPUTS
    if not isinstance(values, dict) or not values or set(values) - specs.keys():
        raise ValueError('Choose valid briefing inputs.')
    if values.keys() & (staffing.COMBINED_ACTUALS | {staffing.RAMP_PLAN, "ramp_planned_working"}):
        raise ValueError("Ramp totals are calculated from Shift and Load/Unload.")
    if not isinstance(versions, dict) or set(versions) != set(values):
        raise ValueError('Provide the saved version of each changed input.')
    normalized = {}
    for key, raw in values.items():
        try:
            normalized[key] = _normalize(key, raw, specs)
        except ValueError as error:
            raise FormFieldError(key, str(error)) from error
    plan_keys = values.keys() & staffing.PLAN_KEYS
    for key in values:
        if key in plan_keys and normalized[key] is None and values[key].strip():
            raise FormFieldError(key, "Enter a nonnegative whole-number plan or clear the field.")
    if any(type(value) is not int or value < 0 for value in versions.values()):
        raise ValueError('Input versions must be nonnegative integers.')
    gateway_id = _report_gateway_id(operation)
    if gateway_id is None:
        raise ValueError('This sort does not have a valid gateway.')
    if plan_keys:
        # Different operations can edit the same inherited plan concurrently.
        # FOR NO KEY UPDATE allows other nodes to insert rows referencing this gateway.
        db.session.execute(db.select(Gateway.id).where(Gateway.id == gateway_id)
                           .with_for_update(key_share=True)).one()
    archived_at = db.session.execute(db.select(SortDateOperation.archived_at_utc).where(
        SortDateOperation.id == operation.id).with_for_update()).scalar_one()
    if values.keys() & (staffing.COMPONENTS.keys() - staffing.PLAN_KEYS):
        owned = staffing.native_counts(operation, current=current).keys() & values.keys()
        if owned:
            key = next(key for key in values if key in owned)
            raise BriefingConflict(f"NeoStaffing owns {specs[key][0]}. Reload the saved inputs.", field=key)
    # Only Hub can have a manual plan in the pre-component report table.
    entry_keys = values.keys() - (staffing.PLAN_KEYS - {"briefing_hub_staffing_planned"})
    rows = {row.field_name: row for row in NeoRainReportEntry.query.filter_by(
        sort_date_operation_id=operation.id, data_source='manual')
        .filter(NeoRainReportEntry.field_name.in_(entry_keys)).populate_existing().with_for_update().all()} if entry_keys else {}
    revisions = staffing.effective_plans(operation, gateway_id, plan_keys) if plan_keys else {}
    carries_forward = bool(plan_keys and staffing.plan_carries_forward(operation, current, archived_at))
    for key in values:
        row = rows.get(key)
        version = row.version if row else 0
        if key in plan_keys:
            _, _, version = staffing.plan_fact(operation, revisions.get(key), row)
        if version != versions[key]:
            raise BriefingConflict(f'{specs[key][0]} changed. Reload the saved inputs before retrying.', field=key)
    for key, value in normalized.items():
        row = rows.get(key)
        if key in plan_keys:
            previous = revisions.get(key)
            quantity = int(value) if value is not None else None
            if previous and previous.sort_date_operation_id == operation.id and previous.quantity == quantity:
                continue
            db.session.add(NeoRainStaffingPlan(
                gateway_id=gateway_id, sort_date_operation_id=operation.id, sort_date=operation.sort_date,
                sort_name=operation.sort_name.casefold(), field_name=key, updated_by_user_id=user_id,
                quantity=quantity,
                carries_forward=carries_forward))
            continue
        value = value or ''  # Numeric zero is normalized to the nonempty string "0".
        if row is None:
            if not value:
                continue
            db.session.add(NeoRainReportEntry(gateway_id=gateway_id,
                sort_date_operation_id=operation.id, sort_date=operation.sort_date,
                sort_name=operation.sort_name, field_name=key, data_source='manual',
                value=value, updated_by_user_id=user_id))
        elif row.value != value:
            row.value = value
            row.version += 1
            row.updated_by_user_id = user_id
    db.session.flush()


def _performance(missions, *, arrival):
    from app.neonodes.neorain.services import _inbound_late_summary, _outbound_late_summary
    eligible = [mission for mission in missions if eligible_for_performance(mission)]
    eligible_ids = {mission.id for mission in eligible}
    summary = (_inbound_late_summary if arrival else _outbound_late_summary)(eligible)['total']
    recorded = sum(completed_actual(mission) is not None for mission in eligible)
    details, other, cancelled = [], [], []
    for mission in missions:
        entries = mission_delay_entries(mission)
        if mission_cancelled(mission):
            cancelled.append(dict(flight=mission.flight_number,
                                  cancellation_notes=format_delay_details(entries, notes_only=True)))
            continue
        row = dict(mission_id=mission.id, flight=flight_identity(mission.flight_number),
                   delay_details=format_delay_details(entries),
                   codes="/".join(dict.fromkeys(entry.code for entry in entries if entry.code)))
        minutes = completed_variance_minutes(mission) if mission.id in eligible_ids else None
        if minutes is not None and minutes > 0:
            details.append(dict(row, origin=mission.origin, destination=mission.destination,
                tail=mission.assigned_tail_number, late_minutes=minutes))
        elif row['delay_details']:
            other.append(row)
    return dict(eligible=len(eligible) if missions else None, recorded=recorded,
        late_count=summary['aircraft_late'] if recorded else None,
        late_minutes=summary['late_minutes'] if recorded else None,
        average=summary['average'] if recorded else None, incomplete=recorded < len(eligible),
        details=details, other=other, cancelled=cancelled)


def briefing_context(operation, *, current=False, missions=None, facts=None):
    resolved, rows, _ = facts or report_facts(operation, current=current)
    fields = {}
    for key, (label, kind) in INPUTS.items():
        if key in resolved and key != "actual_fph":
            fields[key] = dict(resolved[key], label=label)
        else:
            row = rows.get(key)
            fields[key] = dict(label=label, kind=kind, version=row.version if row else 0,
                manual_value=row.value if row else "", editable=True,
                value=row.value if row and row.value else None, source="NeoRain entry")
    inbound, outbound = missions if missions is not None else _mission_rows(operation)
    return dict(operation=operation, fields=fields,
        inbound=_performance(inbound, arrival=True), outbound=_performance(outbound, arrival=False),
        legacy_notes=[rows[f'note_{n}'].value for n in range(1, 6)
                      if f'note_{n}' in rows and rows[f'note_{n}'].value])


def briefing_payload(context):
    reports = dict(briefing=format_briefing(context),
        briefing_detailed=format_briefing(context, include_delay_details=True), fields=context['fields'])
    if any(context[side].get('cancelled') for side in ('inbound', 'outbound')):
        reports['briefing_active'] = format_briefing(context, hide_cancelled=True)
        reports['briefing_active_detailed'] = format_briefing(context, include_delay_details=True, hide_cancelled=True)
    return reports


def format_briefing(context, *, include_delay_details=False, hide_cancelled=False):
    """Plain-text report projection; the default preserves the concise format."""
    operation, fields = context['operation'], context['fields']
    def value(key):
        raw = fields[key]['value']
        if raw is None:
            return 'UNAVAILABLE'
        return f'{int(Decimal(raw)):,}' if fields[key]['kind'] == 'number' else raw

    def performance(label, data):
        count = data['late_count'] if data['late_count'] is not None else 'UNAVAILABLE'
        total = data['eligible'] if data['eligible'] is not None else 'UNAVAILABLE'
        average = data['average'] if data['average'] is not None else 'UNAVAILABLE'
        result = [label, f"{count} out of {total} late for {average}-minutes avg"]
        if data['incomplete']:
            result.append(f"IN PROGRESS — actual timings recorded for {data['recorded']} of {data['eligible']} eligible flights")
        def details(row):
            return " — " + row["delay_details"] if row["delay_details"] else ""

        for row in data['details']:
            line = f"{row['origin'] or 'UNAVAILABLE'}-{row['destination'] or 'UNAVAILABLE'} {row['flight'] or 'UNAVAILABLE'} {row['tail'] or 'UNAVAILABLE'} +{row['late_minutes']}"
            if include_delay_details:
                result.append(line + details(row))
            else:
                result.append(line + (' ' + row['codes'] if row['codes'] else ''))
        if not hide_cancelled:
            for row in data.get('cancelled', []):
                suffix = f" — {row['cancellation_notes']}" if row["cancellation_notes"] else ""
                result.append(f"{row['flight']} — CANCELLED" + suffix)
        if include_delay_details:
            for row in data.get('other', []):
                result.append(row['flight'] + details(row))
        return result

    counts = [fields[key]['value'] for key in ('briefing_inbound_missorts', 'briefing_libs')]
    issues = f'{sum(int(item) for item in counts):,}' if all(item is not None for item in counts) else 'UNAVAILABLE'
    notes = ([value('briefing_operational_notes')] if fields['briefing_operational_notes']['value'] is not None else []) + context['legacy_notes']
    notes = '\n'.join(notes) if notes else 'UNAVAILABLE'
    if not notes.casefold().startswith(operation.gateway_code.casefold() + ':'):
        notes = f'{operation.gateway_code}: {notes}'
    ramp_notice = fields['briefing_ramp_staffing_actual'].get('notice')
    ramp_suffix = f' ({ramp_notice})' if ramp_notice else ''
    sections = [
        ['********************', operation.sort_date.strftime('%m/%d/%Y'),
         f'{operation.gateway_code} {operation.sort_name.title()} Update', '********************',
         f"Safety: {value('briefing_safety')}", f"Incident: {value('briefing_incident')}",
         f"Volume Plan: {value('planned_volume')}", f"Volume Actual: {value('actual_volume')}",
         f"Ramp Staffing: {value('briefing_ramp_staffing_planned')}/{value('briefing_ramp_staffing_actual')}{ramp_suffix}",
         f"Hub Staffing: {value('briefing_hub_staffing_planned')}/{value('briefing_hub_staffing_actual')}"],
        performance('INBOUND PERFORMANCE', context['inbound']),
        [f'SERVICE ISSUES: {issues}', f"Inbound missorts: {value('briefing_inbound_missorts')}", f"LIB's: {value('briefing_libs')}"],
        performance('OUTBOUND PERFORMANCE', context['outbound']),
        ['SERVICE:', value('briefing_service')],
        [notes],
    ]
    return '\n\n'.join('\n'.join(section) for section in sections)
