"""Independent authoritative fuel values for NeoRain outbound missions."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from math import ceil

from sqlalchemy import event as orm_event, func, inspect, select, or_
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import (
    MotherBrainGoogleIntegrationSetting,
    MasterFlightSchedule,
    NeoRainFuelReviewAcknowledgement,
    NeoRainFuelPublication,
    NeoRainGoogleFuelValue,
    NeoScorpionFuelAssignment,
    NeoScorpionFuelingEvent,
    NeoScorpionDirectEntry,
    NeoScorpionFuelWorkState,
    SortDateMission,
)
from app.services.google_rain_integration_mode import (
    DEFAULT_RAIN_SORT,
    NATIVE_MODES,
    ensure_rain_integration_setting,
)


RAIN_FUEL_SOURCE_GOOGLE = "google"
RAIN_FUEL_SOURCE_NEO = "neo"
RAIN_FUEL_SOURCES = (RAIN_FUEL_SOURCE_GOOGLE, RAIN_FUEL_SOURCE_NEO)


def rain_fuel_data_source(gateway, sort_name=DEFAULT_RAIN_SORT, *, configured=False):
    if gateway is None:
        return RAIN_FUEL_SOURCE_GOOGLE
    row = MotherBrainGoogleIntegrationSetting.query.filter_by(
        gateway_id=gateway.id, sort_name=_sort_name(sort_name)
    ).first()
    if not configured and row and row.rain_integration_mode in NATIVE_MODES:
        return RAIN_FUEL_SOURCE_NEO
    return _source(getattr(row, "rain_fuel_data_source", None))


def rain_fuel_data_source_status(gateway, sort_name=DEFAULT_RAIN_SORT):
    source = rain_fuel_data_source(gateway, sort_name, configured=True)
    return {
        "source": source,
        "source_label": source.upper(),
        "sources": (
            {"value": RAIN_FUEL_SOURCE_GOOGLE, "label": "GOOGLE"},
            {"value": RAIN_FUEL_SOURCE_NEO, "label": "NEO"},
        ),
    }


def set_rain_fuel_data_source(gateway, sort_name, source):
    normalized = _source(source, strict=True)
    setting = ensure_rain_integration_setting(gateway, sort_name)
    setting.rain_fuel_data_source = normalized
    db.session.flush()
    return setting


def completed_scorpion_fuel_by_mission(operation, *, include_identity=False, mission_ids=None):
    """Return final fuel snapshots keyed only by canonical mission id.

    A Scorpion event is publishable only when its exact assignment is complete;
    fueler OFF alone deliberately cannot pass this boundary.
    """
    if operation is None:
        return {}
    if mission_ids is not None and not mission_ids:
        return {}
    mission = NeoScorpionFuelAssignment.sort_date_mission_id
    event = NeoScorpionFuelingEvent
    newest = (event.cycle_number.desc(), event.sequence_number.desc(), event.id.desc())
    columns = [mission, event.neo_fuel_lbs, event.center_fuel_lbs]
    if include_identity:
        columns.extend((event.id, event.tail_number, event.cycle_number))
    rows = db.session.query(*columns).join(
        event, event.fuel_assignment_id == NeoScorpionFuelAssignment.id,
    ).filter(
        NeoScorpionFuelAssignment.sort_date_operation_id == operation.id,
        NeoScorpionFuelAssignment.completed_at_utc.isnot(None),
    )
    publication = NeoRainFuelPublication
    publications_query = db.session.query(
        publication.sort_date_mission_id, publication.change_number,
        publication.neo_fuel_lbs, publication.center_fuel_lbs,
    ).filter(publication.sort_date_operation_id == operation.id)
    if mission_ids is not None:
        rows = rows.filter(mission.in_(mission_ids))
        publications_query = publications_query.filter(publication.sort_date_mission_id.in_(mission_ids))

    # A newer empty event must not displace the last usable quantities, but
    # it still makes that older event ineligible as the latest evidence.
    empty = event.neo_fuel_lbs.is_(None) & event.center_fuel_lbs.is_(None)
    if include_identity:
        rows = rows.add_columns(
            (func.first_value(event.id).over(partition_by=mission, order_by=newest) == event.id).label("latest"),
        )
    else:
        rows = rows.filter(~empty)
    if db.session.get_bind().dialect.name == "postgresql":
        rows = rows.distinct(mission).order_by(mission, *([empty] if include_identity else []), *newest)
    else:
        rows = rows.order_by(mission, *newest)
    publications = {
        row.sort_date_mission_id: row
        for row in publications_query.populate_existing().all()
    }

    values = {}
    for event in rows:
        mission_id = event.sort_date_mission_id
        if mission_id in values:
            continue
        if event.neo_fuel_lbs is None and event.center_fuel_lbs is None:
            continue

        publication = publications.get(mission_id)
        change_number = int(publication.change_number) if publication else 0
        # Read-only fallback for a legacy/raw writer. The normal ORM write path
        # persists every value change atomically. Never infer a change from time.
        if publication and (event.neo_fuel_lbs, event.center_fuel_lbs) != (
                publication.neo_fuel_lbs, publication.center_fuel_lbs):
            change_number += 1
        revision = _fuel_revision(mission_id, change_number, event.neo_fuel_lbs, event.center_fuel_lbs)
        values[mission_id] = {
            "neo_fuel": _fuel_value(event.neo_fuel_lbs),
            "center_fuel": _fuel_value(event.center_fuel_lbs),
            "revision": revision,
            "is_correction": change_number > 0,
            **({"tail": event.tail_number, "cycle": event.cycle_number, "event_id": event.id,
                "latest_event": event.latest} if include_identity else {}),
        }
    # Direct-entry attestations are a canonical completed source, but never a
    # physical fueling event or inventory transfer. Unknown APU stays unknown.
    from app.services.neoscorpion_direct_entry import completed_values
    direct_entries = db.session.query(
        NeoScorpionDirectEntry.sort_date_mission_id, NeoScorpionDirectEntry.tail_number,
        NeoScorpionDirectEntry.snapshot, NeoScorpionDirectEntry.aircraft_type,
        SortDateMission.assigned_tail_number,
    ).join(
            SortDateMission,SortDateMission.id==NeoScorpionDirectEntry.sort_date_mission_id).filter(
            NeoScorpionDirectEntry.sort_date_operation_id==operation.id,
            NeoScorpionDirectEntry.gateway_id==operation.gateway_id,
            SortDateMission.fuel_status=='complete')
    if mission_ids is not None:
        direct_entries = direct_entries.filter(SortDateMission.id.in_(mission_ids))
    for record in direct_entries:
        if record.tail_number != str(record.assigned_tail_number or '').strip().upper():
            continue
        neo,center=completed_values(record)
        values.setdefault(record.sort_date_mission_id,dict(neo_fuel=_fuel_value(neo),center_fuel=_fuel_value(center),
            revision=_fuel_revision(record.sort_date_mission_id,0,neo,center),is_correction=False,
            **({'tail':record.tail_number,'cycle':1,'source':'dispatcher_direct_entry'} if include_identity else {})))
    return values


def scorpion_board_fuel_by_mission(operation, missions, *, finals=None, include_evidence=False,
                                  departure_ranks=None, parking_assignments=None, status_only=False):
    """Read-only board display; canonical Scorpion states, never tail-only joins.

    Keep Rain's source-selected Center, review/publication and reporting data
    independent. Only an administratively completed current aircraft/cycle may
    display a final Neo quantity; an in-progress uplift cannot reuse old fuel.
    """
    if operation is None or not missions:
        return {}
    missions = tuple(m for m in missions if m.sort_date_operation_id == operation.id and m.mission_type == 'departure')
    if not missions:
        return {}
    from app.models import NeoScorpionSettings
    from app.services import neoscorpion as scorpion
    from app.services.neoscorpion_fueling_status import urgency_boundary

    assignments = scorpion._assignments_by_mission(operation, mission_ids=[m.id for m in missions])
    works = scorpion._fuel_work_states_by_assignment_tail(assignments.values())
    settings = NeoScorpionSettings.query.filter_by(gateway_id=operation.gateway_id).first()
    rates, limits = scorpion._effective_aircraft_fuel_configuration(operation.gateway_id)
    # Raiden already has its own positions and occurrence labels. Keep Scorpion's
    # wider arrival evidence (including retired rows), but only its timing fields.
    rows = scorpion._fuel_rows(operation, missions, assignments_by_mission=assignments,
        departure_ranks=departure_ranks,
        parking_by_tail=(scorpion._parking_by_tail(operation, assignments=parking_assignments)
                         if parking_assignments is not None else None),
        include_tail_notes=not status_only,
        arrival_missions=scorpion._fuel_arrival_missions(operation, compact=True) if status_only else None,
        fuel_work_states_by_assignment_tail=works, status_settings=settings,
        apu_rates_by_aircraft_type=rates, lateral_imbalance_limits_by_aircraft_type=limits,
        tail_swap_sources=scorpion._tail_swap_sources_by_work(operation, works))
    if finals is None:
        finals = completed_scorpion_fuel_by_mission(operation, include_identity=True)
    result = {}
    for row in rows:
        mission = row['mission']; assignment = assignments.get(mission.id)
        final = finals.get(mission.id, {})
        verified = bool(row['administratively_complete'] and assignment and final.get('neo_fuel')
            and scorpion._normalize_tail(final.get('tail')) == scorpion._normalize_tail(mission.assigned_tail_number)
            and int(final.get('cycle') or 1) == int(assignment.current_cycle_number or 1))
        quantity = scorpion.format_display_thousands(str(final['neo_fuel']).replace(',', '')) if verified else None
        # No-truck FOB has no physical transfer event. Use only Scorpion's
        # completed, verified measured/inherited assessment, never its estimate.
        if row['fuel_on_board_complete'] and row['fob_verified'] and row['fob_projected_neo_lbs'] is not None:
            verified = True
            quantity = scorpion.format_display_thousands(row['fob_projected_neo_lbs'])
        if row.get('direct_entry_record') and row['administratively_complete'] and row['neo_fuel_lbs'] is not None:
            verified=True
            quantity=scorpion.format_display_thousands(row['neo_fuel_lbs'])
        stage = row['dispatch_status_key']
        predicted = row['fuel_status_predicted_finish_utc']
        red_at = urgency_boundary(stage, mission.eta_datetime_utc or mission.planned_datetime_utc,
            threshold=row['fuel_status_threshold'],
            predicted_finish=datetime.fromisoformat(predicted.rstrip("Z")) if predicted else None)
        result[mission.id] = dict(
            fuel_status_color=row['fuel_status_color'],
            fuel_status_red_at_ms=ceil(red_at.replace(tzinfo=timezone.utc).timestamp() * 1000) if red_at else None,
            scorpion_fuel_display=quantity if verified else row['dispatch_status_label'],
            scorpion_fuel_status=row['dispatch_status_key'], scorpion_fuel_final=verified,
            fueling_status=row['dispatch_status_label'],
            scorpion_fuel_detail=row.get('mission_data_summary') or row.get('dispatch_status_detail') or '')
        if include_evidence and verified and not row.get('effective_hold'):
            evidence = None
            tail = scorpion._normalize_tail(mission.assigned_tail_number)
            direct = row.get('direct_entry_record')
            if direct and direct.tail_number == tail and row['administratively_complete']:
                evidence = dict(source='direct', record=direct.id, fingerprint=direct.request_fingerprint,
                                neo=row['neo_fuel_lbs'])
            elif assignment and row['fuel_on_board_complete'] and row['fob_verified'] and tail and not row.get('tail_mismatch'):
                work = row.get('fuel_work_state')
                evidence = dict(source='fob', assignment=assignment.id, cycle=assignment.current_cycle_number,
                    verified_at=str(assignment.fuel_on_board_at_utc), neo=row['fob_projected_neo_lbs'],
                    work=work.id if work else None, inherited_event=row.get('tail_swap_inherited_event_id'),
                    apu=row.get('apu_allowance_lbs'), work_version=work.rain_fob_evidence_version if work else None,
                    tanks=sorted([t.id, str(t.updated_at)] for t in work.tank_states) if work else [])
            elif assignment and final.get('latest_event') and tail and scorpion._normalize_tail(final.get('tail')) == tail and (
                    final['cycle'] == assignment.current_cycle_number):
                evidence = dict(source=assignment.current_cycle_type, assignment=assignment.id,
                    cycle=final['cycle'], event=final['event_id'], publication=final['revision'],
                    neo=final['neo_fuel'], center=final['center_fuel'])
            if evidence:
                evidence.update(operation=operation.id, gateway=operation.gateway_id, mission=mission.id, tail=tail)
                result[mission.id]['fuel_evidence'] = evidence
    return result


@orm_event.listens_for(SortDateMission, 'before_update')
@orm_event.listens_for(MasterFlightSchedule, 'before_update')
def _mark_assignment_change(mapper, connection, target):
    fields = ['load_planner_person_id']
    if isinstance(target, SortDateMission):
        fields.extend(('assigned_tail_number', 'master_flight_schedule_id'))
    if any(inspect(target).attrs[field].history.has_changes() for field in fields):
        target.planner_assignment_version = (target.planner_assignment_version or 0) + 1


@orm_event.listens_for(NeoScorpionFuelWorkState, 'before_update')
def _mark_fob_measurement_change(mapper, connection, work):
    fields = ('apu_running', 'apu_source_tank_code', 'apu_override_allowance_lbs',
              'automatic_apu_allowance_lbs', 'apu_override_enabled', 'physical_finalized_at_utc')
    if any(inspect(work).attrs[field].history.has_changes() for field in fields):
        work.rain_fob_evidence_version = (work.rain_fob_evidence_version or 0) + 1


@orm_event.listens_for(NeoRainGoogleFuelValue, 'before_update')
def _mark_center_change(mapper, connection, row):
    if inspect(row).attrs.center_fuel.history.has_changes():
        row.center_version = (row.center_version or 0) + 1


def planner_ack_token(evidence, previous_receipt_id):
    payload = json.dumps([evidence, previous_receipt_id], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def planner_fuel_states(operation, missions, board_fuel, center_values, fuel_source, eligible_ids):
    """Bind the display, receipt and form token to the same evidence and assignment."""
    from app.models.staffing_account_identity import StaffingAccountIdentity as Identity
    from app.neonodes.neorain.services import effective_neorain_load_planner
    ack = NeoRainFuelReviewAcknowledgement
    ids = [m.id for m in missions if board_fuel.get(m.id, {}).get('fuel_evidence')]
    latest = {}
    if ids:
        last = db.select(db.func.max(ack.id)).where(ack.sort_date_operation_id == operation.id,
            ack.sort_date_mission_id.in_(ids)).group_by(ack.sort_date_mission_id)
        for receipt, person_id in db.session.query(ack, Identity.person_id).outerjoin(Identity,
                db.and_(Identity.user_id == ack.reviewed_by_user_id, Identity.state == 'linked')
                ).filter(ack.id.in_(last)).all():
            latest[receipt.sort_date_mission_id] = (receipt, person_id)
    result = {}
    for mission in missions:
        projection = dict(board_fuel.get(mission.id, {}))
        evidence = projection.pop('fuel_evidence', None)
        planner = effective_neorain_load_planner(mission, eligible_person_ids=eligible_ids)
        master = mission.master_flight_schedule
        if master and (not master.active or master.mission_type != 'departure' or master.gateway_code != operation.gateway_code
                       or master.gateway_id not in (None, operation.gateway_id) or master.sort_name != operation.sort_name):
            planner = None
        token, acknowledged = '', False
        if evidence and planner:
            evidence = dict(evidence, planner=planner.id, mission_assignment=mission.planner_assignment_version,
                master=mission.master_flight_schedule_id, master_assignment=master.planner_assignment_version if master else None,
                center_source=fuel_source, center_version=center_values.get(mission.id, {}).get('center_version'),
                displayed_center=center_values.get(mission.id, {}).get('center_fuel', ''))
            receipt, linked_person_id = latest.get(mission.id, (None, None))
            previous = receipt.evidence if receipt and receipt.evidence else {}
            acknowledged = bool(linked_person_id == planner.id and previous.get('acknowledged')
                                and previous.get('fuel') == evidence)
            token = planner_ack_token(evidence, receipt.id if receipt else None)
        projection.update(fuel_revision=token, fuel_acknowledged=acknowledged,
            fuel_review_pending=bool(evidence and not acknowledged),
            fuel_ack_label='Acknowledged' if acknowledged else 'Pending' if evidence else '—')
        result[mission.id] = (projection, evidence)
    return result


def google_rain_fuel_by_mission(operation, *, mission_ids=None, include_version=False):
    if operation is None or mission_ids is not None and not mission_ids:
        return {}
    query = NeoRainGoogleFuelValue.query.filter_by(sort_date_operation_id=operation.id)
    if mission_ids is not None:
        query = query.filter(NeoRainGoogleFuelValue.sort_date_mission_id.in_(mission_ids))
    return {
        row.sort_date_mission_id: {
            "neo_fuel": row.neo_fuel or "",
            "center_fuel": row.center_fuel or "",
            **({"center_version": row.center_version} if include_version else {}),
            "revision": "",
        }
        for row in query
    }


def record_google_rain_fuel_value(operation, mission, neo_fuel, center_fuel):
    """Stage Google-owned display values; callers retain the commit boundary."""
    row = NeoRainGoogleFuelValue.query.filter_by(
        sort_date_mission_id=mission.id
    ).first()
    if row is None:
        row = NeoRainGoogleFuelValue(
            sort_date_operation_id=operation.id,
            sort_date_mission_id=mission.id,
        )
        db.session.add(row)
    row.neo_fuel = _display_text(neo_fuel)
    row.center_fuel = _display_text(center_fuel)
    db.session.flush()
    return row


def fuel_review_pending_by_mission(operation, fuel_by_mission):
    if operation is None or not fuel_by_mission:
        return {}
    acknowledgements = {
        (row.sort_date_mission_id, row.fuel_revision)
        for row in NeoRainFuelReviewAcknowledgement.query.filter(
            NeoRainFuelReviewAcknowledgement.sort_date_operation_id == operation.id,
            NeoRainFuelReviewAcknowledgement.sort_date_mission_id.in_(fuel_by_mission),
        ).all()
    }
    # Never demand review for a first publication or an unchanged later cycle.
    # An acknowledged correction stays acknowledged until a NEW fuel revision.
    return {
        mission_id: bool(
            value.get("is_correction")
            and (mission_id, value["revision"]) not in acknowledgements
        )
        for mission_id, value in fuel_by_mission.items()
    }


def acknowledge_fuel_review(operation, mission_id, fuel_revision, user, *, acknowledged=True):
    from app.neonodes.neorain.services import assigned_planner_missions, board_fuel_states, linked_load_planner
    from app.services.neoscorpion_assets import lock_nightly_asset_scope_for_mutation
    from app.services.permission_rules import user_can
    from app.services.access_control import user_can_access_node

    if operation is None or not user_can_access_node(user, operation.gateway_code, 'rain') or not (
            user_can('neorain.load_planner.view', user=user) and user_can('neorain.load_planner.acknowledge', user=user)):
        raise PermissionError
    operation, _ = lock_nightly_asset_scope_for_mutation(operation)
    if operation.archived_at_utc or operation.locked_at_utc:
        raise ValueError("The Sort is closed.")
    person = linked_load_planner(user, lock=True)
    if person is None:
        raise PermissionError
    mission = assigned_planner_missions(operation, person.id).filter(SortDateMission.id == mission_id
        ).populate_existing().with_for_update(of=SortDateMission).one_or_none()
    if mission is None:
        raise PermissionError
    if mission.master_flight_schedule_id:
        master = MasterFlightSchedule.query.filter_by(id=mission.master_flight_schedule_id).populate_existing().with_for_update().one()
        if master.load_planner_person_id != person.id or not master.active:
            raise PermissionError
    _, _, states = board_fuel_states(operation, [mission], {person.id})
    state, evidence = states[mission.id]
    if not evidence or not fuel_revision or state['fuel_revision'] != fuel_revision:
        raise ValueError("Fuel or assignment changed. Check the current values.")
    if state['fuel_acknowledged'] == acknowledged:
        raise ValueError("Acknowledgment changed. Check the current state.")
    receipt = NeoRainFuelReviewAcknowledgement(sort_date_operation_id=operation.id,
        sort_date_mission_id=mission.id, fuel_revision=fuel_revision, reviewed_by_user_id=user.id,
        evidence={'fuel': evidence, 'acknowledged': acknowledged})
    db.session.add(receipt)
    db.session.flush()
    return receipt


def _fuel_revision(mission_id, change_number, neo_fuel_lbs, center_fuel_lbs):
    # Missing and zero are distinct. A change back to an acknowledged amount
    # receives a new generation, so an earlier ACK cannot acknowledge it.
    payload = repr(('rain-fuel-values-v1', mission_id, change_number, neo_fuel_lbs, center_fuel_lbs))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _capture_completed_publication(connection, assignment_id, initial_missions, *, first_publication=False):
    """Observe stored final values within the original fueling transaction.

    No calculations, commits or changes to physical fueling state. A legacy
    completed event without a captured baseline starts from its known values;
    its original, unrecorded publication is never reconstructed from timestamps.
    """
    assignment = NeoScorpionFuelAssignment.__table__
    fuel = NeoScorpionFuelingEvent.__table__
    publication = NeoRainFuelPublication.__table__
    row = connection.execute(select(assignment.c.sort_date_mission_id,
        assignment.c.sort_date_operation_id, fuel.c.neo_fuel_lbs, fuel.c.center_fuel_lbs)
        .join(fuel, fuel.c.fuel_assignment_id == assignment.c.id)
        .where(assignment.c.id == assignment_id, assignment.c.completed_at_utc.isnot(None),
            or_(fuel.c.neo_fuel_lbs.isnot(None), fuel.c.center_fuel_lbs.isnot(None)))
        .order_by(fuel.c.cycle_number.desc(), fuel.c.sequence_number.desc(), fuel.c.id.desc()).limit(1)).first()
    if row is None:
        return
    if connection.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    statement = insert(publication).values(sort_date_mission_id=row.sort_date_mission_id,
        sort_date_operation_id=row.sort_date_operation_id,
        baseline_neo_fuel_lbs=row.neo_fuel_lbs, baseline_center_fuel_lbs=row.center_fuel_lbs,
        neo_fuel_lbs=row.neo_fuel_lbs, center_fuel_lbs=row.center_fuel_lbs, change_number=0)
    inserted = connection.execute(statement.on_conflict_do_nothing(
        index_elements=['sort_date_mission_id']).returning(publication.c.sort_date_mission_id)).scalar()
    if inserted is not None:
        if first_publication:
            initial_missions.add(inserted)
        return
    changes = dict(neo_fuel_lbs=row.neo_fuel_lbs, center_fuel_lbs=row.center_fuel_lbs)
    if row.sort_date_mission_id in initial_missions:
        # Multiple flushes in the first publication transaction still constitute
        # ONE first published value, not a correction to an uncommitted amount.
        changes.update(baseline_neo_fuel_lbs=row.neo_fuel_lbs,
            baseline_center_fuel_lbs=row.center_fuel_lbs, change_number=0)
    else:
        changes['change_number'] = publication.c.change_number + 1
    connection.execute(publication.update().where(
        publication.c.sort_date_mission_id == row.sort_date_mission_id,
        or_(publication.c.neo_fuel_lbs.is_distinct_from(row.neo_fuel_lbs),
            publication.c.center_fuel_lbs.is_distinct_from(row.center_fuel_lbs))).values(**changes))


@orm_event.listens_for(Session, 'before_flush')
def _before_publication_flush(session, flush_context, instances):
    touched = []
    for target in session.new.union(session.dirty):
        if isinstance(target, NeoScorpionFuelingEvent):
            if target in session.new or any(inspect(target).attrs[name].history.has_changes()
                    for name in ('neo_fuel_lbs', 'center_fuel_lbs')):
                touched.append(target)
        elif isinstance(target, NeoScorpionFuelAssignment):
            history = inspect(target).attrs.completed_at_utc.history
            if (target.completed_at_utc is not None or any(value is not None for value in history.deleted)) and (
                    target in session.new or history.has_changes()):
                touched.append(target)
    if not touched:
        return
    initial = session.info.setdefault('rain_initial_publications', set())
    # Read old committed snapshots before ANY assignment/event updates in this
    # flush. This also captures a legacy baseline before its first correction.
    ids = {item.id if isinstance(item, NeoScorpionFuelAssignment) else item.fuel_assignment_id
        for item in touched}
    for assignment_id in sorted(ids - {None}):
        _capture_completed_publication(session.connection(), assignment_id, initial)
    session.info['rain_publication_flush'] = touched


@orm_event.listens_for(Session, 'after_flush_postexec')
def _after_publication_flush(session, flush_context):
    touched = session.info.pop('rain_publication_flush', ())
    ids = {item.id if isinstance(item, NeoScorpionFuelAssignment) else item.fuel_assignment_id
        for item in touched}
    for assignment_id in sorted(ids - {None}):
        _capture_completed_publication(session.connection(), assignment_id,
            session.info.setdefault('rain_initial_publications', set()), first_publication=True)


@orm_event.listens_for(Session, 'after_commit')
@orm_event.listens_for(Session, 'after_rollback')
def _clear_publication_transaction(session):
    if session.in_nested_transaction():
        return
    session.info.pop('rain_initial_publications', None)
    session.info.pop('rain_publication_flush', None)


def _fuel_value(value):
    return f"{int(value):,}" if value is not None else ""


def _display_text(value):
    return str(value or "").strip() or None


def _source(value, *, strict=False):
    normalized = str(value or RAIN_FUEL_SOURCE_GOOGLE).strip().lower()
    if normalized in RAIN_FUEL_SOURCES:
        return normalized
    if strict:
        raise ValueError("Choose GOOGLE or NEO for Rain Fuel Data Source.")
    return RAIN_FUEL_SOURCE_GOOGLE


def _sort_name(value):
    return str(value or DEFAULT_RAIN_SORT).strip().lower() or DEFAULT_RAIN_SORT
