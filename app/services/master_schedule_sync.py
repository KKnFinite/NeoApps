"""Reconcile one master edit with current operations in its caller's transaction."""
from datetime import time

from app.extensions import db
from app.models import Gateway, SortDateGoogleMissionLink, SortDateMission, SortDateOperation
from app.services.gateway_matrix import (
    current_gateway_local_datetime, current_operations_for_gateway, sort_lookup_window_for_operation,
)
from app.services.mission_identity import flight_identity


class MasterScheduleConflict(Exception):
    """A live or concurrent decision prevents applying the complete master edit."""


def lock_schedule_gateway(gateway_code):
    db.session.query(Gateway.id).filter_by(code=gateway_code).with_for_update().first()


def lock_master_editor(gateway, *, for_board=False):
    # Other editors (including Rain Load Planner) lock the operation before its master.
    lock_schedule_gateway(gateway.code)
    ids = [op.id for op in current_operations_for_gateway(gateway)]
    if ids:
        locked = SortDateOperation.query.filter(SortDateOperation.id.in_(ids)).order_by(SortDateOperation.id)
        if for_board:
            operations = locked.populate_existing().with_for_update().all()
            now = current_gateway_local_datetime(gateway)
            return [op for op in operations if op.archived_at_utc is None
                    and now < sort_lookup_window_for_operation(op, gateway)[1]]
        locked.with_entities(SortDateOperation.id).with_for_update().all()
    return []


def master_template(master):
    fields = ("sort_name", "mission_type", "flight_number", "origin", "destination", "wave", "aircraft_type",
              "timezone", "planned_time_local", "pure_pull_time_local", "mix_pull_time_local")
    values = {field: getattr(master, field) for field in fields}
    return {key: value.isoformat() if isinstance(value, time) else value for key, value in values.items()}


def _sync_planned_crew(mission, master):
    if mission.assigned_tail_number:
        return
    from app.services.sort_date_operations import CrewSectionConflict, sync_crew_sections_for_aircraft
    try:
        sync_crew_sections_for_aircraft(mission, master.aircraft_type)
    except CrewSectionConflict as error:
        raise MasterScheduleConflict(f"{mission.flight_number}: {error}") from error


def _check_value(mission, field, previous, desired, source=None):
    value = getattr(mission, field)
    if value == desired:
        return
    if value != previous or (source and source not in ("master", "unknown", "google_motherbrain")):
        raise MasterScheduleConflict(
            f"{mission.flight_number} has a current-Sort override for {field.replace('_', ' ')}. "
            "Review the field in Planning before retrying the schedule edit."
        )
    setattr(mission, field, desired)


def update_linked_template(mission, master, previous, operation, *, explicit_renumber=False):
    from app.services.sort_date_operations import _planned_datetime_local, _planned_datetime_utc, normalize_wave
    desired = master_template(master)
    reconciliations = list(previous.get("reconciled_missions", ()))
    history = {tuple(entry) for entry in previous.get("superseded_flights", ())}
    if all(previous.get(key) == value for key, value in desired.items()):
        return False
    if mission.mission_type != master.mission_type:
        raise MasterScheduleConflict(f"{mission.flight_number} already exists as a {mission.mission_type} in this Sort.")
    old_key, new_key = flight_identity(previous["flight_number"]), flight_identity(master.flight_number)
    if old_key != new_key:
        if (mission.master_flight_schedule_id != master.id or mission.sort_date_operation_id != operation.id
                or flight_identity(mission.flight_number) != old_key):
            raise MasterScheduleConflict("The linked mission identity changed. Review the current Sort before renumbering.")
        others = db.session.query(SortDateMission.id, SortDateMission.flight_number).filter(
            SortDateMission.sort_date_operation_id == operation.id, SortDateMission.id != mission.id)
        conflicts = [(mid, flight_identity(number)) for mid, number in others
                     if flight_identity(number) in (old_key, new_key)]
        if conflicts:
            if not explicit_renumber or len(conflicts) != 1 or conflicts[0][1] != new_key:
                raise MasterScheduleConflict("Another mission uses the previous or requested flight number. Review both missions in Planning.")
            from app.services.master_schedule_replacement import reconcile_google_replacement
            candidate = SortDateMission.query.filter_by(id=conflicts[0][0], sort_date_operation_id=operation.id
                ).populate_existing().with_for_update().one_or_none()
            if candidate is None:
                raise MasterScheduleConflict("The matching Google mission changed. Reload the board and retry.")
            mission, receipt = reconcile_google_replacement(mission, candidate, operation, master)
            reconciliations.append(receipt)
        verified_keys = {old_key, new_key, *(key for key, _ in history)}
        links = db.session.query(SortDateGoogleMissionLink.last_flight_number,
                                 SortDateGoogleMissionLink.mission_type,
                                 SortDateGoogleMissionLink.sort_date_operation_id).filter_by(sort_date_mission_id=mission.id)
        if any(direction != mission.mission_type or operation_id != operation.id
               or (number and flight_identity(number) not in verified_keys)
               for number, direction, operation_id in links):
            raise MasterScheduleConflict("A Google row linked to this mission has a conflicting identity. Review its source association in MotherBrain.")
        airport = "origin" if mission.mission_type == "arrival" else "destination"
        history.add((old_key, previous[airport]))
        history = {entry for entry in history if entry[0] != new_key}
    if history:
        desired["superseded_flights"] = sorted(history)
    if reconciliations:
        desired["reconciled_missions"] = reconciliations
    for field in ("flight_number", "origin", "destination", "wave", "timezone"):
        if desired[field] != previous[field]:
            old, new = previous[field], desired[field]
            if field == "wave":
                old, new = normalize_wave(old), normalize_wave(new)
            if field == "flight_number" and flight_identity(mission.flight_number) in (old_key, new_key):
                old = mission.flight_number
            _check_value(mission, field, old, new)
    if any(previous[key] != desired[key] for key in ("planned_time_local", "timezone")):
        def planned(template):
            local = _planned_datetime_local(operation.sort_date, operation.sort_name, time.fromisoformat(template["planned_time_local"]))
            return local, _planned_datetime_utc(local, template["timezone"])
        old, new = planned(previous), planned(desired)
        for field, prior, updated in zip(("planned_datetime_local", "planned_datetime_utc"), old, new):
            _check_value(mission, field, prior, updated, mission.planned_source)
        if mission.planned_source in (None, "unknown", "google_motherbrain"):
            mission.planned_source = "master"
    for field in ("pure_pull_time_local", "mix_pull_time_local"):
        if previous[field] != desired[field]:
            old = time.fromisoformat(previous[field]) if previous[field] else None
            _check_value(mission, field, old, getattr(master, field), mission.pull_time_source)
    if any(previous[field] != desired[field] for field in ("pure_pull_time_local", "mix_pull_time_local")):
        if mission.pull_time_source in (None, "master", "unknown"):
            mission.pull_time_source = "master" if mission.pure_pull_time_local or mission.mix_pull_time_local else None
    if "aircraft_type" in previous and previous["aircraft_type"] != master.aircraft_type:
        _sync_planned_crew(mission, master)
    mission.master_template = desired
    return True


def _protect_work_in_progress(mission):
    from app.models import NeoScorpionFuelAssignment as Assignment, NeoScorpionFuelWorkState as Work
    from app.models import NeoSubZeroDepartureDeiceEvent as Spray, NeoSubZeroSprayRecord as Record
    if mission.mission_type != "departure":
        return
    fueling = (db.session.query(Work.id).join(Assignment, Assignment.id == Work.fuel_assignment_id)
               .filter(Assignment.sort_date_mission_id == mission.id, Work.physical_finalized_at_utc.is_(None),
                       db.or_(Work.on_at_utc.isnot(None), Work.confirmed_on_at_utc.isnot(None),
                              Work.manual_on_at_utc.isnot(None))).first())
    if fueling:
        raise MasterScheduleConflict(f"{mission.flight_number} has an open fueling visit. Finish or resolve it before retirement.")
    truck_spray = db.session.query(Record.id).filter(
        Record.departure_deice_event_id == Spray.id,
        db.or_(Record.started_at_utc.isnot(None), Record.ended_at_utc.isnot(None)),
    ).exists()
    spraying = Spray.query.filter_by(sort_date_operation_id=mission.sort_date_operation_id, reset_at_utc=None,
                                     radio_completed_at_utc=None).filter(
        db.or_(Spray.sort_date_mission_id == mission.id, Spray.tail_number == mission.assigned_tail_number),
        db.or_(Spray.radio_state == "pending", Spray.status == "finished", truck_spray,
               Spray.pass1_started_at_utc.isnot(None), Spray.pass1_ended_at_utc.isnot(None),
               Spray.pass2_started_at_utc.isnot(None), Spray.pass2_ended_at_utc.isnot(None))).first()
    if spraying:
        raise MasterScheduleConflict(f"{mission.flight_number} has open treatment or radio work. Resolve it before retirement.")


def _link_new_master(candidate, operation, master):
    """Attach the template without replacing live data or moving any work."""
    from app.services.sort_date_operations import normalize_wave

    if (candidate.master_flight_schedule_id is not None or candidate.master_template
            or candidate.master_retirement or candidate.mission_source not in ("manual", "google_motherbrain", "api")
            or "cancelled" in (candidate.arrival_status, candidate.departure_status)):
        raise MasterScheduleConflict(
            f"{master.flight_number} cannot be linked automatically. Review its current Sort record in Planning."
        )
    if ((candidate.gateway_code, candidate.sort_date, candidate.sort_name) !=
            (operation.gateway_code, operation.sort_date, operation.sort_name)
            or (candidate.mission_type, candidate.origin, candidate.destination) !=
            (master.mission_type, master.origin, master.destination)):
        raise MasterScheduleConflict(
            f"{master.flight_number} is a {candidate.mission_type} from {candidate.origin} to "
            f"{candidate.destination} in this Sort. Check the direction and route in Planning."
        )

    if master.aircraft_type:
        _sync_planned_crew(candidate, master)
    candidate.master_flight_schedule_id = master.id
    candidate.master_template = master_template(master)
    if candidate.wave is None:
        candidate.wave = normalize_wave(master.wave)
    if (candidate.mission_type == "departure" and not candidate.pull_time_source
            and candidate.pure_pull_time_local is None and candidate.mix_pull_time_local is None
            and (master.pure_pull_time_local or master.mix_pull_time_local)):
        candidate.pure_pull_time_local = master.pure_pull_time_local
        candidate.mix_pull_time_local = master.mix_pull_time_local
        candidate.pull_time_source = "master"


def _reconcile_operation(master, previous, operation, *, linked=None):
    from app.services.sort_date_operations import (
        _build_mission_from_master, create_default_crew_assignments_for_mission,
        ensure_tail_state_for_mission, master_schedule_runs_on_date,
    )
    eligible = master.active and master.sort_name == operation.sort_name and master_schedule_runs_on_date(master, operation.sort_date)
    if linked is None:
        linked = (SortDateMission.query.filter_by(sort_date_operation_id=operation.id, master_flight_schedule_id=master.id)
                  .populate_existing().with_for_update().all())
    if len(linked) > 1:
        raise MasterScheduleConflict(f"{master.flight_number} has multiple linked missions. Review this Sort before editing.")
    mission = next(iter(linked), None)
    from app.services.mission_removal import removed_master
    if not mission and removed_master(operation.mission_removals or (), master):
        return False
    if not eligible and not mission:
        return False
    if operation.locked_at_utc:
        raise MasterScheduleConflict(f"The current {operation.sort_name} Sort is locked.")
    if mission:
        status_field = "departure_status" if mission.mission_type == "departure" else "arrival_status"
        status = getattr(mission, status_field)
        if not eligible:
            if status != "cancelled":
                _protect_work_in_progress(mission)
                mission.master_retirement = {"status": status}
                mission.master_template = mission.master_template or previous
                setattr(mission, status_field, "cancelled")
                return True
            return False
        restoring = bool(mission.master_retirement)
        if restoring:
            if status != "cancelled":
                raise MasterScheduleConflict(f"{mission.flight_number} changed after retirement. Review its operational status.")
            setattr(mission, status_field, mission.master_retirement["status"])
            mission.master_retirement = None
        elif status == "cancelled":
            return False  # Only the original cancellation authority can restore this mission.
        prior = mission.master_template or previous
        if prior and "aircraft_type" not in prior and previous and "aircraft_type" in previous:
            prior = {**prior, "aircraft_type": previous["aircraft_type"]}
        updated = update_linked_template(mission, master, prior, operation,
            explicit_renumber=bool(previous and not restoring and flight_identity(previous["flight_number"]) == flight_identity(mission.flight_number)
                                   and flight_identity(master.flight_number) != flight_identity(mission.flight_number)))
        if not mission.master_template:
            mission.master_template = master_template(master)
        return restoring or updated

    identity = flight_identity(master.flight_number)
    numbers = db.session.query(SortDateMission.id, SortDateMission.flight_number).filter_by(sort_date_operation_id=operation.id)
    previous_identity = flight_identity(previous["flight_number"]) if previous else identity
    existing = [(mid, flight_identity(number)) for mid, number in numbers
                if flight_identity(number) in (identity, previous_identity)]
    if any(key == identity for _, key in existing):
        # Only explicit creation or an actual renumber can claim an existing flight.
        if len(existing) != 1 or (previous is not None and previous_identity == identity):
            raise MasterScheduleConflict(f"{master.flight_number} already belongs to a different mission in this Sort.")
        candidate = SortDateMission.query.filter_by(id=existing[0][0], sort_date_operation_id=operation.id
            ).populate_existing().with_for_update().one_or_none()
        if candidate is None or flight_identity(candidate.flight_number) != identity:
            raise MasterScheduleConflict("The current Sort has a conflicting flight identity. Review both flight numbers in Planning.")
        if previous is None:
            _link_new_master(candidate, operation, master)
            return True
        from app.services.master_schedule_replacement import adopt_google_replacement
        receipt = adopt_google_replacement(candidate, operation, master, previous)
        airport = "origin" if candidate.mission_type == "arrival" else "destination"
        candidate.master_template = {
            **master_template(master),
            "superseded_flights": [[previous_identity, previous[airport]]],
            "reconciled_missions": [receipt],
        }
        return True
    mission = _build_mission_from_master(operation, master, operation.sort_date)
    db.session.add(mission)
    db.session.flush()
    tail = ensure_tail_state_for_mission(mission, operation=operation)
    create_default_crew_assignments_for_mission(mission, tail.aircraft_type if tail else master.aircraft_type)
    return True


def reconcile_board_changes(changes, locked_operations):
    """The board holds the gateway and operation locks until its single commit."""
    from app.services.neoscorpion_assets import lock_nightly_asset_scope_for_mutation, record_nightly_operational_change
    for operation in locked_operations:
        rows = [(m, old) for m, old in changes
                if m.sort_name == operation.sort_name or (old and old["sort_name"] == operation.sort_name)]
        if not rows:
            continue
        linked = {}
        missions = SortDateMission.query.filter_by(sort_date_operation_id=operation.id).filter(
            SortDateMission.master_flight_schedule_id.in_([m.id for m, _ in rows])
        ).order_by(SortDateMission.id).populate_existing().with_for_update()
        for mission in missions:
            linked.setdefault(mission.master_flight_schedule_id, []).append(mission)
        changed = 0
        for master, previous in rows:
            if _reconcile_operation(master, previous, operation, linked=linked.get(master.id, [])):
                changed += 1
        if changed:
            _, state = lock_nightly_asset_scope_for_mutation(operation)
            for _ in range(changed):
                state = record_nightly_operational_change(state, operation.id)


def reconcile_current_sort(master, gateway, previous):
    if not gateway:
        return
    db.session.add(master)
    db.session.flush()
    now = current_gateway_local_datetime(gateway)
    names = {master.sort_name}
    if previous:
        names.add(previous["sort_name"])
    candidates = [op.id for op in current_operations_for_gateway(gateway)
                  if op.sort_name in names and now < sort_lookup_window_for_operation(op, gateway)[1]]
    for operation in (SortDateOperation.query.filter(SortDateOperation.id.in_(candidates))
                      .filter_by(archived_at_utc=None).order_by(SortDateOperation.id)
                      .populate_existing().with_for_update()):
        if _reconcile_operation(master, previous, operation):
            from app.services.neoscorpion_assets import lock_nightly_asset_scope_for_mutation, record_nightly_operational_change
            _, state = lock_nightly_asset_scope_for_mutation(operation)
            record_nightly_operational_change(state, operation.id)
