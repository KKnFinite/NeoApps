"""Remove one unused Sort mission and retain its automatic-import identities."""
from datetime import datetime

from sqlalchemy import exists, select

from app.extensions import db
from app.models import (
    FlightApiReviewItem, FrostHistoryTask, NeoErmacDoorPull, NeoSubZeroPretreatState, SortDateCrewAssignment,
    SortDateGoogleMissionLink, SortDateMission, SortDateOperation,
)
from app.services.live_collaboration import entity_version
from app.services.mission_identity import flight_identity
from app.services.neoscorpion_assets import lock_nightly_asset_scope_for_mutation, record_nightly_operational_change


class MissionRemovalConflict(ValueError):
    pass


def has_removal_permission(actor, gateway, direction):
    from app.services.access_control import user_can_access_node
    from app.services.permission_rules import user_can
    return (direction in ("arrival", "departure")
            and user_can_access_node(actor, gateway.code, "motherbrain", minimum_role="master")
            and user_can("neomotherbrain.manage_sort.edit", user=actor)
            and user_can(f"neomotherbrain.{direction}_planning.edit", user=actor))


def current_removal_scope(operation, gateway):
    from app.services.operation_lifecycle import current_existing_operational_sort_operations
    return (not operation.locked_at_utc and not operation.archived_at_utc
            and operation.gateway_id in (None, gateway.id) and operation.gateway_code == gateway.code
            and any(op.id == operation.id for op in current_existing_operational_sort_operations(gateway)))


def lock_removals(operation):
    """Read the current receipts under the same parent lock used by removal."""
    return db.session.execute(select(SortDateOperation.mission_removals)
        .where(SortDateOperation.id == operation.id).with_for_update()).scalar_one() or []


def removed_master(receipts, master):
    if not receipts:
        return False
    airport = master.origin if master.mission_type == "arrival" else master.destination
    identity = [master.mission_type, flight_identity(master.flight_number), airport.strip().upper()]
    return any(r["master_id"] == master.id and r["master_identity"] == identity for r in receipts) or removed_flight(
        receipts, master.mission_type, master.flight_number, airport)


def removed_flight(receipts, direction, flight_number, airport, *, google=False):
    if not receipts:
        return False
    key = flight_identity(flight_number)
    if not key:
        return False
    airport = (airport or "").strip().upper()
    return any(r["direction"] == direction and (
        ((not airport or airport == r["airport"]) and
         (key == r["flight_key"] or google and key in r["google_aliases"]))
        or any(key == old and (not airport or airport == route)
               for old, route in r.get("superseded_flights", ()))
    ) for r in receipts)


def _protect_history(mission, gateway_id, *, allow_cancelled=False):
    status = mission.arrival_status if mission.mission_type == "arrival" else mission.departure_status
    # Only explicit, confirmed removal may discard an unused cancelled plan.
    allowed = (None, "scheduled", "cancelled") if allow_cancelled else (None, "scheduled")
    actuals = (mission.actual_block_in_datetime_utc, mission.actual_block_out_datetime_utc,
               mission.api_runway_time_utc, mission.api_assumed_arrived_time_utc,
               mission.actual_pure_pull_time_local, mission.actual_mix_pull_time_local,
               mission.fuel_completed_at_utc, mission.last_uld_enroute_at_utc, mission.elmac_completed_at_utc,
               mission.ramp_load_completed_at_utc, mission.crew_load_completed_at_utc)
    if (mission.master_retirement or status not in allowed or any(actuals)
            or mission.fuel_status not in (None, "waiting")
            or (mission.api_status or "").lower() not in ("", "scheduled")
            or mission.load_planner_person_id is not None or mission.planned_fuel_load is not None
            or mission.planned_fuel_updated_at is not None):
        raise MissionRemovalConflict("This mission has operational status, staffing or actuals. Use the owning node’s correction workflow.")

    # One bounded query, including CASCADE and nullable foreign keys. New
    # operational dependencies default to protected. Parent FOR UPDATE fences
    # concurrent PostgreSQL FK inserts until this transaction finishes.
    cleaned = {SortDateCrewAssignment.__table__, SortDateGoogleMissionLink.__table__, FlightApiReviewItem.__table__}
    checks = {}
    for table in db.metadata.tables.values():
        if table in cleaned:
            continue
        references = [fk.parent == mission.id for fk in table.foreign_keys
                      if fk.target_fullname == "sort_date_missions.id"]
        if references:
            checks[table.name] = exists().where(db.or_(*references))
    if mission.mission_type == "departure":
        checks["retained departure history"] = exists().where(
            FrostHistoryTask.kind == "departure_index", FrostHistoryTask.identity == str(mission.id),
            FrostHistoryTask.gateway_id == gateway_id)
        if mission.assigned_tail_number:
            checks["unlinked pretreatment work"] = exists().where(
                NeoSubZeroPretreatState.sort_date_operation_id == mission.sort_date_operation_id,
                NeoSubZeroPretreatState.original_mission_id.is_(None),
                NeoSubZeroPretreatState.tail_number == mission.assigned_tail_number,
                db.or_(NeoSubZeroPretreatState.flight_number_snapshot.is_(None),
                       NeoSubZeroPretreatState.flight_number_snapshot == mission.flight_number),
                db.or_(NeoSubZeroPretreatState.pass1_started_at_utc.isnot(None),
                       NeoSubZeroPretreatState.pass1_ended_at_utc.isnot(None),
                       NeoSubZeroPretreatState.pass2_started_at_utc.isnot(None),
                       NeoSubZeroPretreatState.pass2_ended_at_utc.isnot(None)),
            )
        # Removing one of two departures can otherwise reattribute an old
        # destination-only pull to its surviving namesake.
        checks["unlinked door pulls"] = exists().where(
            NeoErmacDoorPull.sort_date_operation_id == mission.sort_date_operation_id,
            NeoErmacDoorPull.destination == mission.destination, NeoErmacDoorPull.sort_date_mission_id.is_(None))
    elif mission.assigned_tail_number:
        # A retained HERE observation can outlive its original inbound row.
        checks["unlinked Google arrival evidence"] = exists().where(
            SortDateGoogleMissionLink.sort_date_operation_id == mission.sort_date_operation_id,
            SortDateGoogleMissionLink.mission_type == "arrival", SortDateGoogleMissionLink.sort_date_mission_id.is_(None),
            SortDateGoogleMissionLink.last_tail_number == mission.assigned_tail_number,
            SortDateGoogleMissionLink.last_status_raw == "HERE")
    found = db.session.execute(select(*(expr.label(name) for name, expr in checks.items()))).mappings().one()
    for name, present in found.items():
        if present:
            raise MissionRemovalConflict(f"Removal blocked by {name.replace('_', ' ')}. Review the record in its owning node.")


def remove_unused_mission(operation, mission_id, actor, gateway, *, confirmed_id, expected_version):
    """The authorized handler commits or rolls back the whole removal."""
    operation, state = lock_nightly_asset_scope_for_mutation(operation)
    mission = SortDateMission.query.filter_by(id=mission_id, sort_date_operation_id=operation.id,
        gateway_code=operation.gateway_code, sort_date=operation.sort_date, sort_name=operation.sort_name
    ).populate_existing().with_for_update().one_or_none()
    if mission is None:
        raise MissionRemovalConflict("This mission is no longer in this Sort. Reload planning.")
    if not has_removal_permission(actor, gateway, mission.mission_type):
        raise PermissionError("Master access to this Gateway’s MotherBrain planning screen is required.")
    if not current_removal_scope(operation, gateway):
        raise MissionRemovalConflict("Missions can only be removed from the current unlocked Sort.")
    if confirmed_id != str(mission.id) or not expected_version or expected_version != entity_version(mission):
        raise MissionRemovalConflict("Review the current mission and Sort and confirm removal again.")
    _protect_history(mission, gateway.id, allow_cancelled=True)
    crew = SortDateCrewAssignment.query.filter_by(sort_date_mission_id=mission.id).populate_existing().with_for_update().all()
    if any(c.crew_id or c.assigned_at_utc or c.marked_not_required_at_utc for c in crew):
        raise MissionRemovalConflict("This mission has recorded crew assignments. Review them in Crew Planning.")
    links = SortDateGoogleMissionLink.query.filter_by(sort_date_mission_id=mission.id).populate_existing().with_for_update().all()
    if any(link.sort_date_operation_id != operation.id or link.mission_type != mission.mission_type
           or (link.last_status_raw or "").strip().upper() in {"HERE", "DEP", "ON", "ARR", "ARRIVED", "UNLOADED"}
           for link in links):
        raise MissionRemovalConflict("This mission has recorded arrival evidence or a conflicting Google link. Review it in MotherBrain.")
    if any(link.pending_tail_number or link.pending_swap_acknowledgment for link in links):
        raise MissionRemovalConflict("Resolve the linked tail swap before removing this mission.")
    airport = mission.origin if mission.mission_type == "arrival" else mission.destination
    template = mission.master_template or {}
    source_direction = template.get("mission_type", mission.mission_type)
    source_airport = template.get("origin" if source_direction == "arrival" else "destination") or airport
    source_identity = [source_direction, flight_identity(template.get("flight_number") or mission.flight_number),
                       source_airport.strip().upper()]
    receipt = dict(master_identity=source_identity, mission_id=mission.id, master_id=mission.master_flight_schedule_id,
                   direction=mission.mission_type, flight_key=flight_identity(mission.flight_number),
                   airport=airport.strip().upper(), tail=mission.assigned_tail_number, actor_id=actor.id,
                   removed_at=datetime.utcnow().isoformat(), google_aliases=sorted({
                       flight_identity(link.last_flight_number) for link in links if link.last_flight_number}))
    if (mission.arrival_status if mission.mission_type == "arrival" else mission.departure_status) == "cancelled":
        receipt["was_cancelled"] = True
    if template.get("superseded_flights"):
        receipt["superseded_flights"] = template["superseded_flights"]
    operation.mission_removals = [*(operation.mission_removals or ()), receipt]
    for link in links:
        link.sort_date_mission_id = None
    reviews = FlightApiReviewItem.query.filter_by(accepted_mission_id=mission.id).populate_existing().with_for_update().all()
    for review in reviews:
        alp_plan = (mission.mission_type == "arrival" and review.api_status == "ALP"
                    and review.review_status == "accepted" and review.review_key.startswith("alp:arrival:"))
        if (review.sort_date_operation_id != operation.id or review.mission_type != mission.mission_type
                or review.runway_time_utc is not None
                or (not alp_plan and (review.api_status or "").lower() not in ("", "scheduled"))):
            raise MissionRemovalConflict("Review the retained flight API evidence in MotherBrain before removing this mission.")
        review.accepted_mission_id = None
        review.review_status = "ignored"
    # Core DELETE avoids ORM relationship cascades/nulling. Only blank crew
    # slots are disposable. Native FK constraints remain a last line of defense.
    SortDateCrewAssignment.query.filter_by(sort_date_mission_id=mission.id).delete(synchronize_session=False)
    db.session.flush()
    SortDateMission.query.filter_by(id=mission.id, sort_date_operation_id=operation.id).delete(synchronize_session="fetch")
    record_nightly_operational_change(state, operation.id)
    db.session.flush()
