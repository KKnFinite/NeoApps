from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, literal, or_, select, union_all

from app.extensions import db
from app.models import (
    Gateway,
    NeoRainMissionOverride,
    NeoSubZeroAuditEntry,
    NeoSubZeroDepartureDeiceEvent,
    NeoSubZeroPretreatState,
    NeoSubZeroSetting,
    NeoSubZeroSprayRecord,
    NeoSubZeroUccTruckAssignment,
    SortDateMission,
    SortDateParkingAssignment,
    SortDateTailState,
    NeoSubZeroUccAssignment,
    NeoSubZeroOperationContext,
)
from app.neonodes.neosubzero.services import (
    SURFACE_LABELS,
    NeoSubZeroPretreatError,
    _parse_hhmm,
    _tail,
)
from app.services.live_collaboration import entity_version
from app.services.neosubzero_constants import RAMP_ORDER
from app.services.parking_plan import (
    tail_operational_status,
    tail_operational_status_label,
)
from app.services.sort_date_operations import mission_display_timing_data
from app.services.time_display import format_local_hhmm
from app.services.neosubzero_radio import pilot_readback, radio_pending, radio_complete


OUTBOUND_REFRESH_KEY = "neosubzero.outbound"
COORDINATOR_REFRESH_KEY = "neosubzero.coordinator"
PLAN_LABELS = {
    "one_type_i": "1x Type I",
    "two_type_i": "2x Type I",
    "type_i_type_iv": "Type I + Type IV",
}
PLAN_PASS_TYPES = {
    "one_type_i": ("Type I",),
    "two_type_i": ("Type I", "Type I"),
    "type_i_type_iv": ("Type I", "Type IV"),
}
TERMINAL_STATUSES = {"cleared", "negative", "not_sprayed"}
MOBILE_OBSERVATIONS = {
    "frost_present": "present",
    "nervous_captain": "absent",
}
MOBILE_DEPARTURE_AUDITS = ("departure_frost_present", "departure_nervous_captain", "departure_save_notes")
NERVOUS_CAPTAIN_REASON = "Nervous Captain"
DEFAULT_TYPE_I_FLUID = "Type I"
DEFAULT_TYPE_I_CONCENTRATION = 50
DEFAULT_TYPE_IV_FLUID = "Type IV"


class NeoSubZeroDepartureDeiceError(ValueError):
    """Safe operator-facing departure-deice validation error."""

    def __init__(self, message, *, field=None, confirm_pad=None):
        super().__init__(message)
        self.field = field
        self.confirm_pad = confirm_pad


@dataclass(frozen=True)
class NeoSubZeroFluidSettings:
    type_i_fluid_name: str
    type_i_concentration_percent: int
    type_iv_fluid_name: str
    persisted: NeoSubZeroSetting | None = None


def neosubzero_fluid_settings(gateway):
    row = NeoSubZeroSetting.query.filter_by(gateway_id=gateway.id).one_or_none()
    return NeoSubZeroFluidSettings(
        type_i_fluid_name=(row.type_i_fluid_name if row else DEFAULT_TYPE_I_FLUID),
        type_i_concentration_percent=(
            row.type_i_concentration_percent
            if row
            else DEFAULT_TYPE_I_CONCENTRATION
        ),
        type_iv_fluid_name=(row.type_iv_fluid_name if row else DEFAULT_TYPE_IV_FLUID),
        persisted=row,
    )


def set_neosubzero_fluid_settings(
    gateway,
    type_i_fluid_name,
    type_i_concentration_percent,
    type_iv_fluid_name,
):
    names = {}
    for field, value, label in (
        ("type_i_fluid_name", type_i_fluid_name, "Type I fluid name"),
        ("type_iv_fluid_name", type_iv_fluid_name, "Type IV fluid name"),
    ):
        try:
            names[field] = _required_short_text(value, label)
        except NeoSubZeroDepartureDeiceError as error:
            raise NeoSubZeroDepartureDeiceError(str(error), field=field) from error
    try:
        concentration = int(str(type_i_concentration_percent).strip())
    except (TypeError, ValueError) as exc:
        raise NeoSubZeroDepartureDeiceError(
            "Type I concentration must be a whole percentage.", field="type_i_concentration_percent"
        ) from exc
    if concentration < 1 or concentration > 100:
        raise NeoSubZeroDepartureDeiceError(
            "Type I concentration must be between 1 and 100 percent.", field="type_i_concentration_percent"
        )
    locked_gateway = Gateway.query.filter_by(id=gateway.id).with_for_update().one_or_none()
    if locked_gateway is None:
        raise NeoSubZeroDepartureDeiceError("Choose an existing gateway.")
    row = (
        NeoSubZeroSetting.query.filter_by(gateway_id=locked_gateway.id)
        .with_for_update()
        .one_or_none()
    )
    if row is None:
        row = NeoSubZeroSetting(gateway_id=locked_gateway.id)
        db.session.add(row)
    row.type_i_fluid_name = names["type_i_fluid_name"]
    row.type_i_concentration_percent = concentration
    row.type_iv_fluid_name = names["type_iv_fluid_name"]
    return row


def departure_deice_context(gateway, operation, *, now_utc=None):
    settings = neosubzero_fluid_settings(gateway)
    from app.services.neosubzero_spray import departure_reason_options
    reason_options = departure_reason_options()
    if operation is None:
        return {"operation": None, "rows": [], "fluid_settings": settings, "reason_options": reason_options}

    mission_rows = (
        SortDateMission.query.filter_by(
            sort_date_operation_id=operation.id,
            mission_type="departure", master_retirement=None,
        )
        .filter(
            or_(
                SortDateMission.departure_status.is_(None),
                SortDateMission.departure_status != "cancelled",
            )
        )
        .add_columns(_no_return_override().label('no_return'))
        .all()
    )
    missions = [mission for mission, _ in mission_rows]
    parking_rows = SortDateParkingAssignment.query.filter_by(
        sort_date_operation_id=operation.id
    ).all()
    parking_by_tail = {
        _tail(row.tail_number): row for row in parking_rows if _tail(row.tail_number)
    }
    tail_states = {
        _tail(row.tail_number): row
        for row in SortDateTailState.query.filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
        ).all()
    }
    pretreat_states = {
        _tail(row.tail_number): row
        for row in NeoSubZeroPretreatState.query.filter_by(
            sort_date_operation_id=operation.id
        ).all()
    }
    from collections import Counter
    from app.services.neosubzero_evidence import SHARED_TAIL_REVIEW, select_tail_event
    events, reviews = {}, {}
    for event in NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_operation_id=operation.id).all():
        events.setdefault(_tail(event.tail_number), []).append(event)
    for tail, candidates in events.items():
        events[tail], reviews[tail] = select_tail_event(candidates)
    tail_counts = Counter(_tail(mission.assigned_tail_number) for mission in missions)
    current_tails = set(tail_counts)
    foreign_events = set()
    for mission in missions:
        tail = _tail(mission.assigned_tail_number)
        event = events.get(tail)
        if tail_counts[tail] > 1 and event and event.sort_date_mission_id != mission.id:
            foreign_events.add(mission.id)
    detached_radio=tuple(event for tail,event in events.items() if event and radio_pending(event) and tail not in current_tails)
    detached_source_ids={event.sort_date_mission_id for event in detached_radio}
    from app.services.departure_labels import departure_occurrences, destination_label
    ranks = departure_occurrences(missions, operation)
    now_utc = now_utc or datetime.utcnow()
    rows = [
        _departure_row(
            mission,
            operation,
            parking_by_tail.get(_tail(mission.assigned_tail_number)),
            tail_states.get(_tail(mission.assigned_tail_number)),
            pretreat_states.get(_tail(mission.assigned_tail_number)),
            None if mission.id in foreign_events else events.get(_tail(mission.assigned_tail_number)),
            settings,
            now_utc,
            display_destination=destination_label(mission.destination, ranks.get(mission.id)),
            flight_departed=flight_departure_confirmed(mission, no_return=no_return),
        )
        for mission, no_return in mission_rows
    ]
    recorded_sprays = db.session.query(
        NeoSubZeroSprayRecord.departure_deice_event_id,
        NeoSubZeroSprayRecord.sort_date_mission_id,
        NeoSubZeroSprayRecord.tail_number_snapshot,
        NeoSubZeroSprayRecord.started_at_utc,
    ).join(NeoSubZeroDepartureDeiceEvent, NeoSubZeroDepartureDeiceEvent.id == NeoSubZeroSprayRecord.departure_deice_event_id).filter(
        NeoSubZeroSprayRecord.sort_date_operation_id == operation.id,
        NeoSubZeroDepartureDeiceEvent.reset_at_utc.is_(None),
        or_(NeoSubZeroSprayRecord.started_at_utc.is_not(None),NeoSubZeroSprayRecord.ended_at_utc.is_not(None)),
    ).distinct().all()
    sprayed_tails = {_tail(record.tail_number_snapshot) for record in recorded_sprays if record.tail_number_snapshot}
    spray_starts = {}
    for record in recorded_sprays:
        if record.started_at_utc is not None:
            spray_starts.setdefault(record.departure_deice_event_id, []).append(record)
    actual_event_ids = {record.departure_deice_event_id for record in recorded_sprays}
    detached_spraying = tuple(
        event for tail, event in events.items()
        if event and tail not in current_tails and not radio_pending(event) and not radio_complete(event)
        and (event.pass1_started_at_utc or event.pass2_started_at_utc or event.status == "finished"
             or event.clear_outcome == "sprayed" or event.id in spray_starts)
    )
    for row in rows:
        row['ownership_review'] = SHARED_TAIL_REVIEW if row['mission_id'] in foreign_events else reviews.get(row['tail'])
        row["event_ownership_conflict"] = bool(row["ownership_review"])
        if row['mission_id'] in detached_source_ids:
            row['ownership_review']='A former physical tail is still RADIO PENDING. Resolve the canonical mission/tail identity before continuing.'
        if not row['ownership_review'] and row['gone_without_deice'] and row['tail'] in sprayed_tails:
            row['ownership_review']='Recorded departure spray requires physical-tail evidence review.'
        if row['ownership_review']:
            row.update(gone_without_deice=False,terminal=False,collapse_state='active')
        row['can_add_deice'] = _can_add_deice(
            operation, row, tail_counts[row['tail']], tail_states.get(row['tail'])
        )
    for row in rows:
        event = row['event']
        row['has_actual_spray'] = _has_pass_milestones(event) or bool(event and event.id in actual_event_ids)
    rows.sort(
        key=lambda row: (
            row["sort_time"] is None,
            row["sort_time"] or datetime.max,
            row["flight"],
            row["mission_id"],
        )
    )
    from app.services.neosubzero_spray import decorate_departure_rows_with_spray

    decorate_departure_rows_with_spray(operation, rows)
    from app.services.frost_inspections import decorate as decorate_inspections
    decorate_inspections(operation, rows)
    from app.services.frost_treatment_observation import decorate as decorate_treatment_observation
    decorate_treatment_observation(operation, rows)
    # Coordinator uses the same read-only aircraft presentation as Operations.
    from app.services.neosubzero_operations import departure_presentation
    for row in rows:
        row['visual_state'], row['visual_label'] = departure_presentation(row, tail_states.get(row['tail']))
    return {"operation": operation, "rows": rows, "fluid_settings": settings, "reason_options": reason_options, "detached_radio": detached_radio,
            "detached_spraying": detached_spraying, "spray_starts": spray_starts}


def mobile_departure_evidence(operation, event_id=None):
    evidence = {}
    entries = NeoSubZeroAuditEntry.query.filter(
        NeoSubZeroAuditEntry.sort_date_operation_id == operation.id,
        NeoSubZeroAuditEntry.action.in_(MOBILE_DEPARTURE_AUDITS),
    )
    if event_id is not None:
        entries = entries.filter_by(event_id=event_id)
    for entry in entries.order_by(NeoSubZeroAuditEntry.id):
        evidence.setdefault(entry.event_id, {}).update(entry.after_values or {})
    return evidence


def _has_pass_milestones(event):
    return bool(event and any(
        getattr(event, f'pass{number}_{milestone}_at_utc')
        for number in (1, 2) for milestone in ('started', 'ended')
    ))


def _save_mobile_departure_evidence(operation, mission, event, action, values, actor_id):
    from app.services.neosubzero_evidence import audit_change

    if not event or not actor_id or mission.departure_status == 'cancelled':
        raise NeoSubZeroDepartureDeiceError('Choose a current departure event.')
    prior = mobile_departure_evidence(operation, event.id).get(event.id, {})
    if action == 'save_notes':
        notes = str(values.get('notes') or '').strip()
        if len(notes) > 2000:
            raise NeoSubZeroDepartureDeiceError('Notes must be 2,000 characters or fewer.')
        after = {'notes': notes}
        if notes == prior.get('notes', ''):
            return event
    else:
        if event.status in TERMINAL_STATUSES | {'finished'}:
            raise NeoSubZeroDepartureDeiceError('This treatment is closed to new observations.')
        observation = MOBILE_OBSERVATIONS[action]
        if prior.get('frost_observation') == observation:
            return event
        if prior.get('frost_observation'):
            raise NeoSubZeroDepartureDeiceError('A different frost observation is already recorded. Coordinator review is required.')
        from app.services.frost_treatment_observation import latest, project
        legacy_observation = project(latest(operation, event))
        if legacy_observation and legacy_observation.get('state') == 'absent' and observation == 'present':
            raise NeoSubZeroDepartureDeiceError('A no-frost observation already exists. Review it before recording a conflicting observation.')
        if action == 'nervous_captain':
            has_position_evidence = NeoSubZeroSprayRecord.query.filter_by(
                departure_deice_event_id=event.id,
            ).filter(or_(NeoSubZeroSprayRecord.started_at_utc.is_not(None),
                         NeoSubZeroSprayRecord.ended_at_utc.is_not(None))).first()
            if _has_pass_milestones(event) or has_position_evidence:
                raise NeoSubZeroDepartureDeiceError('The reason is locked by recorded spray evidence.')
            event.reason_for_application = NERVOUS_CAPTAIN_REASON
        after = {'frost_observation': observation, 'captain_requested_treatment': action == 'nervous_captain',
                 'reason_for_application': event.reason_for_application}
    now = datetime.utcnow()
    event.updated_at = max(now, event.updated_at + timedelta(microseconds=1))
    audit_change(operation, 'departure_' + action, actor_id=actor_id, mission=mission, event=event,
                 before=prior, after=after)
    return event


def _no_return_override():
    return db.exists().where(
        SortDateMission.departure_status == 'departed',
        NeoRainMissionOverride.sort_date_mission_id == SortDateMission.id,
        NeoRainMissionOverride.field == 'no_return', NeoRainMissionOverride.active.is_(True),
        NeoRainMissionOverride.value['departure_status'].as_string() == 'departed',
    )


def flight_departure_confirmed(mission, *, no_return=False):
    # MotherBrain may publish `departed` from Block-Out alone. A separate
    # No Return or airborne report, or a departure without Block-Out, still closes entry.
    return mission.api_status == 'In Air' or (
        mission.departure_status == 'departed' and (
            mission.actual_block_out_datetime_utc is None
            or no_return or mission.departure_status_source == 'google_rain'
            or (mission.departure_status_source == 'neorain' and mission.actual_block_out_source != 'google_motherbrain')
        )
    )


def outbound_work_open(mission, event, *, flight_departed, required):
    if mission.departure_status == 'cancelled':
        return False
    if event and event.status == 'cleared':
        return radio_pending(event)
    return not flight_departed and bool(
        event or required or mission.actual_block_out_datetime_utc is None
    )


def _can_add_deice(operation, row, tail_count, state):
    """A push from the gate alone does not establish takeoff."""
    return bool(
        row['gone_without_deice'] and row['block_out_at_utc'] and not row['flight_departure_confirmed']
        and not row['event'] and not row['ownership_review'] and row['tail'] != '-' and tail_count == 1
        and not operation.locked_at_utc and not operation.archived_at_utc
        and (state is None or (state.deice_status in (None, 'unknown') and not state.deice_completed_at_utc))
    )


def _validate_add_deice(operation, mission, event, values, actor_id):
    if (not actor_id or event is not None or not mission.actual_block_out_datetime_utc
            or values.get('expected_block_out') != mission.actual_block_out_datetime_utc.isoformat()):
        raise NeoSubZeroDepartureDeiceError('Departure changed. Reload the aircraft before adding deice.')
    # Recheck the same tail, spray evidence, No Return and ownership rules under the Sort lock.
    gateway = db.session.get(Gateway, operation.gateway_id)
    rows = departure_deice_context(gateway, operation)['rows']
    if not any(row['mission_id'] == mission.id and row['can_add_deice'] for row in rows):
        raise NeoSubZeroDepartureDeiceError('This aircraft is no longer eligible for deice entry.')


def _validate_departure_action(operation, mission, event, action):
    if mission.departure_status == 'cancelled':
        raise NeoSubZeroDepartureDeiceError('This flight is cancelled. Refresh the aircraft list.')
    confirmed = flight_departure_confirmed(mission)
    if not (mission.actual_block_out_datetime_utc or confirmed):
        return
    if not confirmed and mission.departure_status == 'departed':
        confirmed = db.session.query(_no_return_override()).filter(SortDateMission.id == mission.id).scalar()
    required = False
    if event is None and not confirmed:
        required = db.session.query(SortDateTailState.id).filter_by(
            sort_date=operation.sort_date, gateway_code=operation.gateway_code,
            sort_name=operation.sort_name, tail_number=_tail(mission.assigned_tail_number),
        ).filter(SortDateTailState.deice_status.in_(('required', 'configured'))).first() is not None
    if outbound_work_open(mission, event, flight_departed=confirmed, required=required):
        return
    if event and (action in {'reset', 'save_notes'} or (
        event.status in {'finished', 'cleared'} and action in {'clear', 'save_treatment', 'radio_complete', 'undo_clear'}
    )):
        return  # Existing closeout and audited correction paths still validate their evidence below.
    raise NeoSubZeroDepartureDeiceError('This aircraft is closed to new deicing activity.')


def mutate_departure_deice(operation, mission, action, values, *, event=None, actor_id=None):
    _validate_mission(operation, mission)
    from app.services.neosubzero_evidence import audit_change, evidence_values, departure_event_for_tail, require_event_mission
    from app.models import SortDateOperation
    SortDateOperation.query.filter_by(id=operation.id).with_for_update().one()
    db.session.refresh(mission, attribute_names=['master_retirement', 'assigned_tail_number', 'departure_status',
        'departure_status_source', 'actual_block_out_datetime_utc', 'actual_block_out_source', 'api_status'])
    if mission.master_retirement:
        raise NeoSubZeroDepartureDeiceError('This departure was retired from the current Sort. Refresh the aircraft list.')
    if event is not None and event.id is not None:
        event = NeoSubZeroDepartureDeiceEvent.query.filter_by(id=event.id,
            sort_date_operation_id=operation.id).populate_existing().with_for_update().one()
        require_event_mission(operation, mission, event)
    else:
        event = departure_event_for_tail(operation,mission,lock=True)
    if event and _tail(event.tail_number) != _tail(mission.assigned_tail_number):
        raise NeoSubZeroDepartureDeiceError('Treatment belongs to another physical tail. Reload current aircraft.')
    if event and event.reset_at_utc:
        raise NeoSubZeroDepartureDeiceError('This initiation was already reset. Reload current aircraft.')
    before=evidence_values(event)
    pad_confirmation = None
    action = str(action or "").strip().lower()
    if action == 'add_deice':
        db.session.refresh(operation, attribute_names=['locked_at_utc', 'archived_at_utc'])
        _validate_add_deice(operation, mission, event, values, actor_id)
    else:
        _validate_departure_action(operation, mission, event, action)
    if action in MOBILE_OBSERVATIONS or action == 'save_notes':
        return _save_mobile_departure_evidence(operation, mission, event, action, values, actor_id)
    if radio_pending(event) and action in {'initial_contact','move_to_planned'}:
        raise NeoSubZeroDepartureDeiceError('RADIO PENDING: complete the pilot readback before starting another departure event.')
    if event and event.status=='cleared' and action not in {'initial_contact','move_to_planned','clear','save_treatment','radio_complete','undo_clear','reset'}:
        raise NeoSubZeroDepartureDeiceError('CLEARED evidence cannot be reset. Start an explicit new event or use audited corrections.')
    from app.models import NeoSubZeroSprayRecord
    has_actual = _has_pass_milestones(event) or bool(event and NeoSubZeroSprayRecord.query.filter_by(
        departure_deice_event_id=event.id,
    ).filter(or_(NeoSubZeroSprayRecord.started_at_utc.is_not(None),
                 NeoSubZeroSprayRecord.ended_at_utc.is_not(None))).first())
    if action == 'reset':
        if not event or event.sort_date_mission_id != mission.id:
            raise NeoSubZeroDepartureDeiceError('This aircraft has no matching departure event to reset.')
        if not actor_id or values.get('confirm_reset') != '1':
            raise NeoSubZeroDepartureDeiceError('Confirm RESET before superseding this event.')
        # Keep original times, participation, queue position and readback for audit.
        event.reset_at_utc = datetime.utcnow()
    elif action == 'add_deice':
        event = _new_event(operation, mission)
    elif action in {"initial_contact", "move_to_planned"}:
        if event and event.status == 'cleared': event=None
        if event and has_actual:
            raise NeoSubZeroDepartureDeiceError('Actual treatment cannot be reset. Use the audited correction controls.')
        event = event or _new_event(operation, mission)
        _reset_for_new_departure_event(event)
        event.ucc_queue_order = None
        event.status = "deice_planned"
    elif action == "set_negative":
        event = event or _new_event(operation, mission)
        if has_actual: raise NeoSubZeroDepartureDeiceError('Actual spray evidence cannot become NEGATIVE DEICE.')
        _clear_treatment(event)
        event.configured_at_utc = None
        event.status = "negative"
    elif action == "manual_not_sprayed":
        event = event or _new_event(operation, mission)
        if has_actual: raise NeoSubZeroDepartureDeiceError('Actual spray evidence cannot become NOT SPRAYED.')
        _clear_treatment(event)
        event.configured_at_utc = None
        event.status = "not_sprayed"
    elif action == 'undo_clear':
        if not actor_id:
            raise NeoSubZeroDepartureDeiceError('An identified operator is required for UNDO CLEAR.')
        if not radio_pending(event) or event.radio_completed_at_utc or event.radio_completed_by_user_id:
            raise NeoSubZeroDepartureDeiceError('UNDO CLEAR is available only before RADIO COMPLETE. A completed readback requires a separate controlled correction.')
        final_pass = len(PLAN_PASS_TYPES.get(event.treatment_plan, ()))
        if not final_pass or not getattr(event, f'pass{final_pass}_started_at_utc') or not getattr(event, f'pass{final_pass}_ended_at_utc'):
            raise NeoSubZeroDepartureDeiceError('Verify the completed spray evidence before UNDO CLEAR.')
        event.status = 'finished'
        event.radio_state = None
        event.cleared_at_utc = None
        event.clear_outcome = None
    elif action == 'radio_complete':
        if event and radio_complete(event): return event
        if not radio_pending(event) or not actor_id:
            raise NeoSubZeroDepartureDeiceError('Only a current sprayed, CLEARED · RADIO PENDING event can be radio-confirmed.')
        # An explicit confirmation never invents a missing or retracted pass.
        final_pass=len(PLAN_PASS_TYPES.get(event.treatment_plan,()))
        if (not final_pass or not getattr(event,f'pass{final_pass}_started_at_utc')
                or not getattr(event,f'pass{final_pass}_ended_at_utc')):
            raise NeoSubZeroDepartureDeiceError('Recorded final spray evidence must be verified before RADIO COMPLETE.')
        gateway=db.session.get(Gateway,operation.gateway_id) if operation.gateway_id else Gateway.query.filter_by(code=operation.gateway_code).one()
        readback=_departure_row(mission,operation,None,None,None,event,neosubzero_fluid_settings(gateway),datetime.utcnow())['script']
        if not readback:
            raise NeoSubZeroDepartureDeiceError('Final fluid/concentration evidence is unavailable. Resolve the audited readback evidence before RADIO COMPLETE.')
        event.radio_state='complete'
        event.radio_completed_at_utc=datetime.utcnow()
        event.radio_completed_by_user_id=actor_id
    elif action == 'clear':
        event=event or _new_event(operation,mission)
        if event.status == 'cleared': return event
        if has_actual or event.status == 'finished':
            final_pass = len(PLAN_PASS_TYPES.get(event.treatment_plan, ()))
            if (event.status != 'finished' or not final_pass
                    or not getattr(event, f'pass{final_pass}_started_at_utc')
                    or not getattr(event, f'pass{final_pass}_ended_at_utc')):
                raise NeoSubZeroDepartureDeiceError('Complete the final required pass before CLEAR. Recorded spray evidence must be preserved.')
        prior=event.status
        event.clear_outcome = 'sprayed' if prior == 'finished' else prior if prior in {'negative','not_sprayed'} else 'not_sprayed' if event.treatment_plan else 'no_deice'
        if prior not in {'negative','not_sprayed'} and not event.pass1_started_at_utc and NeoSubZeroPretreatState.query.filter_by(sort_date_operation_id=operation.id,tail_number=event.tail_number).first():
            state=SortDateTailState.query.filter_by(sort_date=operation.sort_date,gateway_code=operation.gateway_code,sort_name=operation.sort_name,tail_number=event.tail_number).first()
            if state and state.pretreat_status: event.clear_outcome='pretreated'
        event.status='cleared';event.cleared_at_utc=datetime.utcnow()
        event.radio_state='pending' if has_actual else None
    else:
        if event is None:
            raise NeoSubZeroDepartureDeiceError(
                "Record Initial Contact before editing departure deice."
            )
        if action == "toggle_configured":
            if event.status in TERMINAL_STATUSES:
                raise NeoSubZeroDepartureDeiceError(
                    "Move this mission to Deice Planned before configuring it."
                )
            # CONFIGURED is aircraft readiness, not physical pad occupancy.
            # Actual START still takes the operation lock and validates the
            # authoritative pad/queue projection independently below.
            event.configured_at_utc = (
                None
                if event.configured_at_utc
                else datetime.utcnow().replace(second=0, microsecond=0)
            )
            _derive_active_status(event)
        elif action == "save_treatment":
            if event.status in {"negative", "not_sprayed"}:
                raise NeoSubZeroDepartureDeiceError(
                    "Move this mission to Deice Planned before entering treatment."
                )
            previous_status=event.status
            previous_types=PLAN_PASS_TYPES.get(event.treatment_plan,())
            proposed_types=PLAN_PASS_TYPES.get(values.get('treatment_plan'),())
            for number in (1,2):
                if getattr(event,f'pass{number}_started_at_utc') and (len(proposed_types)<number or len(previous_types)<number or proposed_types[number-1]!=previous_types[number-1]):
                    raise NeoSubZeroDepartureDeiceError('An actual pass fluid type cannot be changed by editing the treatment plan. Preserve its reporting evidence.')
            if event.pass2_started_at_utc and values.get('treatment_plan') == 'one_type_i':
                raise NeoSubZeroDepartureDeiceError('Recorded Pass 2 evidence cannot be removed.')
            if values.get('pass1_start') and not event.pass1_started_at_utc:
                pad_confirmation = _validate_throat_start(operation, mission, values.get('confirm_pad'))
            _save_treatment(operation, mission, event, values)
            for milestone in ('pass1_started_at_utc', 'pass1_ended_at_utc', 'pass2_started_at_utc', 'pass2_ended_at_utc'):
                if before.get(milestone) and getattr(event, milestone) is None:
                    raise NeoSubZeroDepartureDeiceError('Correct the recorded time or use RESET to supersede the treatment.')
            if previous_status in {'finished','cleared'}:
                if event.status != 'finished': raise NeoSubZeroDepartureDeiceError('Completed pass evidence cannot be erased.')
                event.status=previous_status
            from app.services.neosubzero_participation import snapshot_treatment_passes
            gateway=db.session.get(Gateway,operation.gateway_id) if operation.gateway_id else Gateway.query.filter_by(code=operation.gateway_code).one()
            snapshot_treatment_passes(operation,mission,event,neosubzero_fluid_settings(gateway),actor_id=actor_id,previous=before,correction_reason=values.get('correction_reason'))
        else:
            raise NeoSubZeroDepartureDeiceError("Choose a valid departure-deice action.")

    _sync_tail_deice_status(operation, mission, event)
    after=evidence_values(event)
    if pad_confirmation:
        after['confirmed_pad'] = pad_confirmation
    if action in {'manual_not_sprayed','clear'}:
        from app.services.frost_operational_evidence import capture
        observation=capture(operation,mission,event,actor_id=actor_id,action=action,previous=before)
        if observation:after['frost_learning']=observation
    audit_change(operation,'departure_'+action,actor_id=actor_id,mission=mission,event=event,
        reason=values.get('correction_reason'),before=before,after=after)
    return event


def departure_deice_revision(gateway, operation):
    operation_id = operation.id if operation else None
    mission_ids = select(SortDateMission.id).where(
        SortDateMission.sort_date_operation_id == operation_id,
        SortDateMission.mission_type == "departure",
    )
    aggregates = (
        revision_aggregate(
            "missions",
            SortDateMission,
            SortDateMission.updated_at,
            SortDateMission.id.in_(mission_ids),
        ),
        revision_aggregate(
            "parking",
            SortDateParkingAssignment,
            SortDateParkingAssignment.updated_at,
            SortDateParkingAssignment.sort_date_operation_id == operation_id,
        ),
        revision_aggregate(
            "tails",
            SortDateTailState,
            SortDateTailState.updated_at,
            SortDateTailState.sort_date == (operation.sort_date if operation else None),
            SortDateTailState.gateway_code == gateway.code,
            SortDateTailState.sort_name
            == (operation.sort_name if operation else "night"),
        ),
        revision_aggregate(
            "pretreat",
            NeoSubZeroPretreatState,
            NeoSubZeroPretreatState.updated_at,
            NeoSubZeroPretreatState.sort_date_operation_id == operation_id,
        ),
        revision_aggregate(
            "departure_deice",
            NeoSubZeroDepartureDeiceEvent,
            NeoSubZeroDepartureDeiceEvent.updated_at,
            NeoSubZeroDepartureDeiceEvent.sort_date_operation_id == operation_id,
        ),
        revision_aggregate(
            "settings",
            NeoSubZeroSetting,
            NeoSubZeroSetting.updated_at,
            NeoSubZeroSetting.gateway_id == gateway.id,
        ),
        revision_aggregate(
            "ucc_trucks",
            NeoSubZeroUccTruckAssignment,
            NeoSubZeroUccTruckAssignment.updated_at,
            NeoSubZeroUccTruckAssignment.sort_date_operation_id == operation_id,
        ),
        revision_aggregate(
            "spray_records",
            NeoSubZeroSprayRecord,
            NeoSubZeroSprayRecord.updated_at,
            NeoSubZeroSprayRecord.sort_date_operation_id == operation_id,
        ),
        revision_aggregate('ucc_people',NeoSubZeroUccAssignment,NeoSubZeroUccAssignment.updated_at,NeoSubZeroUccAssignment.sort_date_operation_id==operation_id),
        revision_aggregate('application_context',NeoSubZeroOperationContext,NeoSubZeroOperationContext.updated_at,NeoSubZeroOperationContext.sort_date_operation_id==operation_id),
        revision_aggregate('frost_inspections',NeoSubZeroAuditEntry,NeoSubZeroAuditEntry.recorded_at_utc,
            NeoSubZeroAuditEntry.sort_date_operation_id==operation_id,NeoSubZeroAuditEntry.action=='frost_physical_inspection'),
    )
    values = db.session.execute(union_all(*aggregates)).all()
    payload = [
        (row.source, int(row.row_count or 0), int(row.max_id or 0), str(row.latest or ""))
        for row in values
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _departure_row(
    mission,
    operation,
    parking,
    tail_state,
    pretreat,
    event,
    settings,
    now_utc,
    display_destination=None,
    flight_departed=False,
):
    from app.neonodes.neosubzero.services import pretreat_complete as has_complete_pretreat

    timing = mission_display_timing_data(mission, operation)
    adjusted = timing.get("adjusted_planned_departure_time")
    base_local = timing.get("base_planned_departure_time")
    display_time = adjusted or base_local
    time_label = "ETD" if adjusted and base_local and adjusted != base_local else "STD"
    # Same read-only ETD source as Operations; never changes schedule authority.
    estimated_departure = mission.eta_datetime_utc or (mission.planned_datetime_utc + timedelta(minutes=timing.get('effective_window_minutes') or 0) if mission.planned_datetime_utc else None)
    tail = _tail(mission.assigned_tail_number)
    pretreat_complete = bool(tail_state and tail_state.pretreat_status)
    collapse_state = _collapse_state(
        mission,
        event,
        tail_state=tail_state,
        pretreat_complete=pretreat_complete,
        now_utc=now_utc,
    )
    plan_types = PLAN_PASS_TYPES.get(getattr(event, "treatment_plan", None), ())
    final_pass_index = len(plan_types)
    final_type = plan_types[-1] if plan_types else ""
    final_start = (
        event.pass2_started_at_utc
        if event and final_pass_index == 2
        else getattr(event, "pass1_started_at_utc", None)
    )
    final_end = (
        event.pass2_ended_at_utc
        if event and final_pass_index == 2
        else getattr(event, "pass1_ended_at_utc", None)
    )
    fluid = _fluid_reference(final_type, settings)
    final_evidence=(getattr(event,'pass_evidence',None) or {}).get(str(final_pass_index))
    expected_type = final_type.lower().replace(' ', '_')
    if final_evidence:
        expected_evidence = {
            "pass_type": expected_type, "tail": _tail(event.tail_number), "operation_id": operation.id,
            "start": final_start.isoformat() if final_start else None,
            "end": final_end.isoformat() if final_end else None,
        }
        matches_pass = all(final_evidence.get(key, value) == value for key, value in expected_evidence.items())
        fluid = {"name": final_evidence.get("fluid"), "concentration": final_evidence.get("concentration"),
                 "type": final_type if matches_pass else None}
    elif final_pass_index and final_end:
        from app.models import NeoSubZeroSprayRecord
        records = NeoSubZeroSprayRecord.query.filter_by(
            departure_deice_event_id=event.id, pass_number=final_pass_index).all()
        recorded = {(r.fluid_name_snapshot, r.concentration_percent_snapshot, r.pass_type)
                    for r in records if r.ended_at_utc and not r.excluded_at_utc}
        if any(r.ended_at_utc and not r.excluded_at_utc and (
                r.started_at_utc != final_start or r.ended_at_utc != final_end
                or (r.tail_number_snapshot and _tail(r.tail_number_snapshot) != _tail(event.tail_number))
                or r.sort_date_operation_id != operation.id) for r in records):
            recorded.clear()
        product,concentration,record_type=next(iter(recorded)) if len(recorded)==1 else ('PRODUCT NOT RECORDED',None,None)
        fluid={'name':product,'concentration':concentration,'type':final_type if record_type == expected_type else None}
    pretreat_reference = _pretreat_reference(pretreat, mission, settings)
    pretreat_status = "-"
    if pretreat_complete:
        pretreat_status = "PRETREATED"
    elif pretreat and (
        pretreat.pass1_started_at_utc
        or pretreat.pass1_ended_at_utc
        or pretreat.pass2_started_at_utc
        or pretreat.pass2_ended_at_utc
    ):
        pretreat_status = "PRETREAT IN PROGRESS"
    elif pretreat and pretreat.pretreat_planned:
        pretreat_status = "PRETREAT PLANNED"
    script = None
    first_pass_valid = final_pass_index != 2 or (
        event.pass1_started_at_utc and event.pass1_ended_at_utc and final_start
        and event.pass1_started_at_utc <= event.pass1_ended_at_utc <= final_start
    )
    if (event and event.status == "cleared" and event.clear_outcome in (None, "sprayed")
            and first_pass_valid and final_start and final_end and final_start <= final_end):
        script = pilot_readback(
            gateway_code=operation.gateway_code, flight=mission.flight_number, tail=tail, fluid=fluid,
            local_start=format_local_hhmm(final_start, mission.timezone or None),
        )
    block_out = mission.actual_block_out_datetime_utc
    return {
        "mission_id": mission.id,
        "flight": str(mission.flight_number or "").strip(),
        "tail": tail or "-",
        "destination": display_destination or mission.destination or "-",
        "parking": str(getattr(parking, "position_code", "") or "").strip() or "TBD",
        "ramp": _ramp_name(getattr(parking, "ramp_code", None)),
        "departure_time": _format_local_time_value(display_time, mission.timezone),
        "departure_time_label": time_label,
        "etd": format_local_hhmm(estimated_departure, mission.timezone or None) or '—',
        "tail_status": tail_operational_status_label(
            tail_operational_status(tail_state, assignment=parking)
        )
        or "NORMAL",
        "ramp_load_complete": format_local_hhmm(
            mission.ramp_load_completed_at_utc, mission.timezone or None
        ),
        "crew_load_complete": format_local_hhmm(
            mission.crew_load_completed_at_utc, mission.timezone or None
        ),
        "block_out": format_local_hhmm(block_out, mission.timezone or None),
        "block_out_at_utc": block_out,
        "flight_departure_confirmed": flight_departed,
        "block_out_variance": _variance(mission.planned_datetime_utc, block_out),
        "pretreat_complete": pretreat_complete,
        "pretreat_milestones_complete": has_complete_pretreat(pretreat),
        "pretreat_configured": bool(
            pretreat and getattr(pretreat, "configured_at_utc", None)
        ),
        "pretreat_status": pretreat_status,
        "pretreat_reference": pretreat_reference,
        "deice_status": ('CLEARED · RADIO PENDING' if radio_pending(event) else
            'GONE · RADIO COMPLETE' if radio_complete(event) else _status_label(event, collapse_state, tail_state)),
        "event": event,
        "event_version": entity_version(event),
        "configured": format_local_hhmm(
            getattr(event, "configured_at_utc", None), mission.timezone or None
        ),
        "plan": getattr(event, "treatment_plan", None),
        "plan_label": PLAN_LABELS.get(getattr(event, "treatment_plan", None), ""),
        "pass_types": plan_types,
        "pass1_surface": getattr(event, "pass1_surface_area", None),
        "pass2_surface": getattr(event, "pass2_surface_area", None),
        "pass1_start": _event_time(event, "pass1_started_at_utc", mission),
        "pass1_end": _event_time(event, "pass1_ended_at_utc", mission),
        "pass2_start": _event_time(event, "pass2_started_at_utc", mission),
        "pass2_end": _event_time(event, "pass2_ended_at_utc", mission),
        "deice_minutes": _duration_minutes(
            getattr(event, "pass1_started_at_utc", None), final_end
        ),
        "final_fluid": fluid,
        "final_start": format_local_hhmm(final_start, mission.timezone or None),
        "collapse_state": collapse_state,
        "terminal": bool(event and event.status == 'cleared' and not radio_pending(event)) or collapse_state=='gone',
        "radio_pending": radio_pending(event),
        "radio_complete": radio_complete(event),
        "gone_without_deice": collapse_state=='gone',
        "canonical_departure_required": bool(tail_state and tail_state.deice_status in {'required','configured'}),
        "script": script,
        "sort_time": mission.planned_datetime_utc,
    }


def _validate_throat_start(operation, mission, confirmation=None):
    """The operation lock held by the caller serializes throat admission."""
    from app.services.neosubzero_ucc import neosubzero_ucc_context, _is_active_throat, _is_unverified_finish
    gateway = db.session.get(Gateway, operation.gateway_id) if operation.gateway_id else Gateway.query.filter_by(code=operation.gateway_code).one()
    context = neosubzero_ucc_context(gateway, operation)
    if confirmation and not any(ramp['queue_version'] == confirmation and ramp['name'] != 'Remote'
                                and any(row['mission_id'] == mission.id for row in ramp['waiting_queue'])
                                for ramp in context['ramps']):
        raise NeoSubZeroDepartureDeiceError('Pad or queue changed. Review the current aircraft before START.')
    if any(_is_active_throat(row) or _is_unverified_finish(row) or row.get('pad_evidence_review')
           for row in context['unlocated_aircraft']):
        raise NeoSubZeroDepartureDeiceError('Treatment or RADIO PENDING aircraft location requires canonical identity/parking review before another throat START.')
    for ramp in context['ramps']:
        if ramp['name'] == 'Remote':
            if any(row['mission_id'] == mission.id for row in ramp['aircraft']):
                return  # Remote retains its established physical treatment layout.
            continue
        if any(row['mission_id'] == mission.id for row in ramp['aircraft']):
            occupant = ramp['pad']
            def matches(row):
                return row['mission_id'] == mission.id and row['tail'] == _tail(mission.assigned_tail_number)

            if ramp['active_conflicts'] or ramp['unverified_finishes'] or (
                    occupant and not ramp['pad_is_planned'] and not matches(occupant)):
                raise NeoSubZeroDepartureDeiceError(
                    'Another aircraft occupies this throat/deice pad. Complete its treatment, CLEAR and RADIO COMPLETE before START.')
            out_of_order = occupant and not matches(occupant)
            if not mission.actual_block_out_datetime_utc:
                if out_of_order:
                    raise NeoSubZeroDepartureDeiceError('Review the planned pad and aircraft location before START.')
                return  # Preserve parked START; the same operation lock protects its pad.
            conflict = next((row for row in ramp['parking_exceptions']
                             if str(row['parking']).upper().endswith('10')
                             or (len(ramp['waiting_queue']) == 4 and str(row['parking']).upper().endswith('09'))), None)
            if conflict:
                raise NeoSubZeroDepartureDeiceError(
                    f"Position {int(str(conflict['parking'])[-2:])} also has a parked aircraft recorded. Resolve its MotherBrain parking before START.")
            if out_of_order and any(matches(row) for row in ramp['waiting_queue']):
                if confirmation:
                    return {'ramp': ramp['name'], 'queue_version': confirmation,
                            'projected_mission_id': occupant['mission_id']}
                raise NeoSubZeroDepartureDeiceError(
                    f"{ramp['name']} projects {occupant['flight']} first. Confirm the deice pad is clear of other aircraft "
                    f"and {mission.flight_number} ({mission.assigned_tail_number}) is physically on the pad for START.",
                    confirm_pad=ramp['queue_version'])
            if not occupant or not matches(occupant):
                raise NeoSubZeroDepartureDeiceError(
                    'Only the aircraft selected for the DEICE PAD may START. Correct the throat queue first.')
            return
    if not mission.actual_block_out_datetime_utc:
        return  # Preserve existing off-ramp treatment eligibility.
    raise NeoSubZeroDepartureDeiceError('Aircraft is not in a verified ramp deice position. Review its physical location before START.')


def _save_treatment(operation, mission, event, values):
    plan = str(values.get("treatment_plan") or "").strip().lower()
    pass_types = PLAN_PASS_TYPES.get(plan)
    if not pass_types:
        raise NeoSubZeroDepartureDeiceError("Choose a valid treatment plan.", field="treatment_plan")
    event.treatment_plan = plan
    event.pass1_surface_area = _surface(values.get("pass1_surface_area"), "Pass 1")
    event.pass1_started_at_utc = _departure_hhmm(
        values.get("pass1_start"), operation, mission, field="pass1_start"
    )
    event.pass1_ended_at_utc = _departure_hhmm(
        values.get("pass1_end"), operation, mission, field="pass1_end"
    )
    if len(pass_types) == 2:
        event.pass2_surface_area = _surface(
            values.get("pass2_surface_area"), "Pass 2"
        )
        event.pass2_started_at_utc = _departure_hhmm(
            values.get("pass2_start"), operation, mission, field="pass2_start"
        )
        event.pass2_ended_at_utc = _departure_hhmm(
            values.get("pass2_end"), operation, mission, field="pass2_end"
        )
    else:
        event.pass2_surface_area = None
        event.pass2_started_at_utc = None
        event.pass2_ended_at_utc = None
    _validate_chronology(event, len(pass_types))
    _derive_active_status(event)


def _derive_active_status(event):
    pass_count = len(PLAN_PASS_TYPES.get(event.treatment_plan, ()))
    final_end = event.pass1_ended_at_utc if pass_count == 1 else event.pass2_ended_at_utc
    if final_end:
        event.status = "finished"
    elif event.configured_at_utc:
        event.status = "configured"
    else:
        event.status = "deice_planned"


def _validate_chronology(event, pass_count):
    fields = ("pass1_start", "pass1_end", "pass2_start", "pass2_end")
    values = [event.pass1_started_at_utc, event.pass1_ended_at_utc]
    if pass_count == 2:
        values.extend([event.pass2_started_at_utc, event.pass2_ended_at_utc])
    for index in range(1, len(values)):
        if values[index] is not None and values[index - 1] is None:
            raise NeoSubZeroDepartureDeiceError(
                "Complete departure treatment milestones in pass order.", field=fields[index]
            )
        if values[index] is not None and values[index] < values[index - 1]:
            raise NeoSubZeroDepartureDeiceError(
                "Departure treatment times must remain chronological.", field=fields[index]
            )


def _sync_tail_deice_status(operation, mission, event):
    tail = _tail(event.tail_number)
    row = (
        SortDateTailState.query.filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number=tail,
        )
        .with_for_update()
        .one_or_none()
    )
    if event.reset_at_utc:
        from app.services.neosubzero_evidence import departure_event_for_tail
        db.session.flush()
        event = departure_event_for_tail(operation, mission, lock=True)
    _apply_tail_deice_status(operation, tail, row, event)


def _apply_tail_deice_status(operation, tail, row, event):
    if row is None:
        from app.services.sort_date_operations import new_sort_tail_state
        row = new_sort_tail_state(operation, tail)
    row.deice_status = 'unknown' if event is None else {
        "deice_planned": "required",
        "configured": "configured",
        "finished": "configured",
        "cleared": "cleared",
        "negative": "negative",
        "not_sprayed": "unknown",
    }[event.status]
    row.deice_completed_at_utc = None if event is None else (
        event.pass2_ended_at_utc or event.pass1_ended_at_utc
        if event.status == "cleared"
        else None
    )


def _collapse_state(mission, event, *, tail_state, pretreat_complete, now_utc):
    if radio_pending(event): return 'radio_pending'
    if event and event.status in {"cleared", "negative", "not_sprayed"}:
        return event.status
    if event:
        return "active"
    canonical_deice = str(
        getattr(tail_state, "deice_status", "unknown") or "unknown"
    ).strip().lower()
    if canonical_deice == "negative":
        return "negative"
    if canonical_deice in {"required", "configured", "cleared"}:
        return "active"
    block_out = mission.actual_block_out_datetime_utc
    if block_out or mission.departure_status == 'departed':
        return "gone"  # Display only: no spray event or negative evidence is made.
    if pretreat_complete:
        return "pretreated"
    return "active"


def _pretreat_reference(pretreat, mission, settings):
    if pretreat is None:
        return None
    pass2 = bool(pretreat.pass2_started_at_utc)
    start = pretreat.pass2_started_at_utc or pretreat.pass1_started_at_utc
    if not start:
        return None
    evidence=(pretreat.pass_evidence or {}).get('2' if pass2 else '1')
    return {
        "fluid": evidence['fluid'] if evidence else 'PRODUCT NOT RECORDED' if pretreat.pass2_ended_at_utc else (
            settings.type_iv_fluid_name if pass2 else settings.type_i_fluid_name
        ),
        "concentration": evidence['concentration'] if evidence else None if pretreat.pass2_ended_at_utc else (
            100 if pass2 else settings.type_i_concentration_percent
        ),
        "surface": SURFACE_LABELS.get(
            pretreat.pass2_surface_area if pass2 else pretreat.pass1_surface_area,
            "",
        ),
        "start": format_local_hhmm(start, mission.timezone or None),
    }


def _fluid_reference(pass_type, settings):
    if pass_type == "Type IV":
        return {
            "name": settings.type_iv_fluid_name,
            "concentration": 100,
            "type": "Type IV",
        }
    if pass_type == "Type I":
        return {
            "name": settings.type_i_fluid_name,
            "concentration": settings.type_i_concentration_percent,
            "type": "Type I",
        }
    return {"name": "", "concentration": None, "type": ""}


def _new_event(operation, mission):
    event = NeoSubZeroDepartureDeiceEvent(
        sort_date_operation_id=operation.id,
        sort_date_mission_id=mission.id,
        tail_number=_tail(mission.assigned_tail_number),
        flight_number_snapshot=mission.flight_number,
        status="deice_planned",
    )
    db.session.add(event)
    return event


def _reset_for_new_departure_event(event):
    _clear_treatment(event)
    event.configured_at_utc = None


def _clear_treatment(event):
    event.treatment_plan = None
    event.pass1_surface_area = None
    event.pass1_started_at_utc = None
    event.pass1_ended_at_utc = None
    event.pass2_surface_area = None
    event.pass2_started_at_utc = None
    event.pass2_ended_at_utc = None


def _validate_mission(operation, mission):
    if operation is None or mission is None:
        raise NeoSubZeroDepartureDeiceError("Choose a current departure mission.")
    if (
        mission.sort_date_operation_id != operation.id
        or mission.mission_type != "departure"
        or not _tail(mission.assigned_tail_number)
    ):
        raise NeoSubZeroDepartureDeiceError(
            "Departure deice applies only to a current mission with an assigned tail."
        )


def _surface(value, label):
    normalized = str(value or "").strip().lower()
    if normalized not in SURFACE_LABELS:
        raise NeoSubZeroDepartureDeiceError(f"Choose a valid {label} Surface Area.",
                                          field="pass1_surface_area" if label == "Pass 1" else "pass2_surface_area")
    return normalized


def _event_time(event, attribute, mission):
    return (
        format_local_hhmm(getattr(event, attribute, None), mission.timezone or None)
        if event
        else ""
    )


def _variance(scheduled, actual):
    if not scheduled or not actual:
        return "-"
    minutes = int((actual - scheduled).total_seconds() / 60)
    return f"+{minutes}" if minutes > 0 else str(minutes)


def _duration_minutes(start, end):
    if not start or not end or end < start:
        return None
    return int((end - start).total_seconds() / 60)


def _format_local_time_value(value, timezone_name):
    if value is None:
        return "-"
    if isinstance(value, datetime):
        return value.strftime("%H:%M")
    if hasattr(value, "strftime"):
        return value.strftime("%H:%M")
    return "-"


def _status_label(event, collapse_state, tail_state):
    if collapse_state == 'gone': return 'GONE · NO DEICE PLANNED'
    if collapse_state == "pretreated":
        return "PRETREATED"
    if collapse_state == "not_sprayed":
        return "NOT SPRAYED"
    if event is None:
        canonical = str(getattr(tail_state, "deice_status", "") or "").strip()
        if canonical and canonical != "unknown":
            return canonical.replace("_", " ").upper()
        return "UNTREATED"
    if event.status == "finished":
        return "FINISHED / AWAITING CLEARANCE"
    return event.status.replace("_", " ").upper()


def _ramp_name(value):
    normalized = str(value or "").strip().upper()
    mapping = {
        "R": "Remote",
        "REMOTE": "Remote",
        "A": "Alpha",
        "ALPHA": "Alpha",
        "B": "Bravo",
        "BRAVO": "Bravo",
        "C": "Charlie",
        "CHARLIE": "Charlie",
        "D": "Delta",
        "DELTA": "Delta",
        "E": "Echo",
        "ECHO": "Echo",
    }
    return mapping.get(normalized, "")


def _required_short_text(value, label):
    normalized = str(value or "").strip()
    if not normalized:
        raise NeoSubZeroDepartureDeiceError(f"{label} is required.")
    if len(normalized) > 80:
        raise NeoSubZeroDepartureDeiceError(f"{label} must be 80 characters or fewer.")
    return normalized


def _departure_hhmm(value, operation, mission, *, field=None):
    try:
        return _parse_hhmm(value, operation, mission)
    except NeoSubZeroPretreatError as exc:
        raise NeoSubZeroDepartureDeiceError(str(exc), field=field) from exc


def revision_aggregate(source, model, timestamp, *criteria):
    return select(
        literal(source).label("source"),
        func.count(model.id).label("row_count"),
        func.max(model.id).label("max_id"),
        func.max(timestamp).label("latest"),
    ).where(*criteria)
