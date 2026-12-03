"""Preview and commit gateway-wide Outbound planning changes."""
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime

from app.extensions import db
from app.models import (
    NeoSubZeroAuditEntry, NeoSubZeroDepartureDeiceEvent as Event, NeoSubZeroSprayRecord,
    SortDateMission, SortDateTailState,
)
from app.services.live_collaboration import entity_version
from app.services.neosubzero_departure_deice import (
    _apply_tail_deice_status, _clear_treatment, _has_pass_milestones, _new_event, _no_return_override,
    _save_treatment, flight_departure_confirmed, outbound_work_open,
)
from app.services.neosubzero_evidence import audit_change, evidence_values, normalized_tail, select_tail_event


DEFAULT_PLAN = dict(treatment_plan='type_i_type_iv', pass1_surface_area='wings_tail', pass2_surface_area='wings_tail')


def _skip_reason(mission, event, state, no_return, has_evidence):
    if state and (state.deice_status in {'negative', 'configured', 'cleared'} or state.deice_completed_at_utc):
        return 'Existing aircraft deice status: ' + state.deice_status
    if event and event.status != 'deice_planned':
        return 'Existing event: ' + event.status.replace('_', ' ')
    confirmed = flight_departure_confirmed(mission, no_return=no_return)
    if not outbound_work_open(mission, event, flight_departed=confirmed, required=state and state.deice_status == 'required'):
        return 'Departed or closed to new deicing'
    if event:
        if (has_evidence or _has_pass_milestones(event) or event.configured_at_utc or event.pass_evidence
                or event.clear_outcome or event.cleared_at_utc or event.radio_state or event.radio_completed_at_utc
                or event.radio_completed_by_user_id or event.reason_for_application):
            return 'Recorded treatment or operational evidence'
        if any(getattr(event, key) not in (None, '', value) for key, value in DEFAULT_PLAN.items()):
            return 'Existing treatment selection'
        if all(getattr(event, key) == value for key, value in DEFAULT_PLAN.items()):
            return 'Already planned'
    return None


def _unplan_skip_reason(mission, event, state, has_evidence):
    if event is None:
        return 'No active planned event'
    if event.status != 'deice_planned':
        return 'Existing event: ' + event.status.replace('_', ' ')
    if state and (state.deice_status not in (None, 'unknown', 'required') or state.deice_completed_at_utc):
        return 'Existing aircraft deice status: ' + str(state.deice_status)
    if (mission.actual_block_out_datetime_utc or mission.departure_status == 'departed'
            or flight_departure_confirmed(mission)):
        return 'Departed or closed to new deicing'
    if (has_evidence or _has_pass_milestones(event) or event.configured_at_utc or event.pass_evidence
            or event.clear_outcome or event.cleared_at_utc or event.radio_state or event.radio_completed_at_utc
            or event.radio_completed_by_user_id
            or event.ucc_queue_order is not None or event.ucc_queue_history):
        return 'Recorded treatment or operational evidence'
    return None


def review_plans(operation, *, actor_id, lock=False, unplan=False):
    """Read the whole Sort in three queries. Apply holds the operation lock first."""
    def rows(query, model):
        query = query.order_by(model.id)
        if lock:
            query = query.populate_existing().with_for_update(of=model)
        return query.all()

    missions = rows(SortDateMission.query.filter_by(sort_date_operation_id=operation.id,
        mission_type='departure').add_columns(_no_return_override()), SortDateMission)
    active_tails = Counter(normalized_tail(m.assigned_tail_number) for m, _ in missions
                           if m.master_retirement is None and m.departure_status != 'cancelled')
    states = defaultdict(list)
    for state in rows(SortDateTailState.query.filter_by(gateway_code=operation.gateway_code,
            sort_date=operation.sort_date, sort_name=operation.sort_name), SortDateTailState):
        states[normalized_tail(state.tail_number)].append(state)

    audit_query = db.exists().where(NeoSubZeroAuditEntry.event_id == Event.id)
    if unplan:
        # Any audit beyond contact or plan selection can record work that no
        # longer appears in the current status, including undone configuration.
        audit_query = audit_query.where(NeoSubZeroAuditEntry.action.not_in((
            'departure_plan_all', 'departure_initial_contact', 'departure_move_to_planned',
            'departure_save_treatment', 'application_reason',
        )))
    else:
        audit_query = audit_query.where(NeoSubZeroAuditEntry.action.in_((
            'frost_treatment_observation', 'departure_frost_present', 'departure_nervous_captain',
        )))
    event_query = Event.query.filter_by(sort_date_operation_id=operation.id, reset_at_utc=None).add_columns(
        db.exists().where(NeoSubZeroSprayRecord.departure_deice_event_id == Event.id),
        audit_query)
    events = defaultdict(list)
    recorded = set()
    mission_tails = defaultdict(set)
    for event, spray, observation in rows(event_query, Event):
        tail = normalized_tail(event.tail_number)
        events[tail].append(event)
        if spray or observation:
            recorded.add(event.id)
        mission_tails[event.sort_date_mission_id].add(tail)
    current_events = {tail: select_tail_event(candidates) for tail, candidates in events.items()}

    eligible, skipped, identities = [], [], []
    previous_events = {}
    for mission, no_return in missions:
        tail = normalized_tail(mission.assigned_tail_number)
        event, identity_review = current_events.get(tail, (None, None))
        state = states[tail][0] if states[tail] else None
        if mission.master_retirement is not None or mission.departure_status == 'cancelled':
            reason = 'Retired' if mission.master_retirement is not None else 'Cancelled'
        elif not tail or tail in {'-', '—'}:
            reason = 'No assigned physical tail'
        elif (active_tails[tail] > 1 or len(states[tail]) > 1 or identity_review
                or mission_tails[mission.id] - {tail} or (event and event.sort_date_mission_id != mission.id)):
            reason = 'Mission or physical tail needs identity review'
        elif unplan:
            reason = _unplan_skip_reason(mission, event, state, event and event.id in recorded)
        else:
            reason = _skip_reason(mission, event, state, no_return, event and event.id in recorded)
        if reason:
            skipped.append(dict(mission_id=mission.id, flight=mission.flight_number, tail=tail, reason=reason))
        else:
            eligible.append((mission, tail, event, state))
            if unplan:
                previous, _ = select_tail_event([candidate for candidate in events[tail] if candidate is not event])
                previous_events[event.id] = previous
            else:
                previous = None
            identities.append((mission.id, mission.flight_number, tail, entity_version(mission),
                               getattr(event, 'id', None), entity_version(event), entity_version(state),
                               getattr(previous, 'id', None), entity_version(previous)))
    scope = f'{operation.gateway_code} · {operation.sort_name.upper()} · {operation.sort_date.isoformat()}'
    revision = hashlib.sha256(json.dumps([operation.id, scope, actor_id, unplan, DEFAULT_PLAN, identities, skipped],
                                         sort_keys=True).encode()).hexdigest()
    preview = dict(scope=scope, count=len(eligible), skipped=skipped, revision=revision)
    if unplan:
        return (eligible, previous_events), preview
    return eligible, preview


def persist_plans(operation, eligible, actor_id):
    audits = []
    for mission, tail, event, state in eligible:
        before = evidence_values(event)
        event = event or _new_event(operation, mission)
        _save_treatment(operation, mission, event, DEFAULT_PLAN)
        _apply_tail_deice_status(operation, tail, state, event)
        audits.append((mission, event, before))
    db.session.flush()
    for mission, event, before in audits:
        audit_change(operation, 'departure_plan_all', actor_id=actor_id, mission=mission, event=event,
                     before=before, after=evidence_values(event), parents_flushed=True)


def persist_unplans(operation, selection, actor_id):
    eligible, previous_events = selection
    superseded_at = datetime.utcnow()
    audits = []
    for mission, tail, event, state in eligible:
        before = evidence_values(event)
        _clear_treatment(event)
        event.reason_for_application = None
        event.reset_at_utc = superseded_at
        previous = previous_events[event.id]
        if state is not None or previous is not None:
            _apply_tail_deice_status(operation, tail, state, previous)
        audits.append((mission, event, before))
    db.session.flush()
    for mission, event, before in audits:
        audit_change(operation, 'departure_unplan_all', actor_id=actor_id, mission=mission, event=event,
                     before=before, after=evidence_values(event), parents_flushed=True)
