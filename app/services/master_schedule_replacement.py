"""Resolve a verified Google replacement during an explicit Master Schedule edit."""
from sqlalchemy import select

from app.extensions import db
from app.models import FlightApiReviewItem, SortDateCrewAssignment, SortDateGoogleMissionLink, SortDateMission
from app.services.mission_identity import flight_identity
from app.services.mission_removal import MissionRemovalConflict, _protect_history


def _retained_work(mission, crew, gateway_id):
    # The removal guard checks mission actuals, foreign keys (including
    # cascading ones), and operational history that predates mission FKs.
    try:
        _protect_history(mission, gateway_id)
    except MissionRemovalConflict as error:
        return str(error)
    if any(c.crew_id or c.assigned_at_utc or c.marked_not_required_at_utc or not c.required for c in crew):
        return "recorded crew decisions"
    if any((mission.eta_datetime_utc, mission.api_last_seen_at_utc, mission.api_aircraft_model,
            mission.api_status_raw, mission.planner_assignment_version, mission.api_added_current_sort_only,
            mission.late_metrics_included_override is not None)):
        return "operational observations or overrides"
    if any(getattr(mission, name) not in (None, "unknown") for name in (
            "actual_block_in_source", "actual_block_out_source", "ramp_load_completed_source",
            "crew_load_completed_source", "elmac_completed_source")):
        return "a recorded milestone source"
    if (mission.eta_source not in (None, "unknown", "google_motherbrain")
            or mission.departure_status_source not in (None, "unknown", "google_motherbrain")
            or mission.planned_source not in ("master", "google_motherbrain")
            or mission.tail_source not in ("master", "unknown", "google_motherbrain", None)):
        return "an independent field override"
    if db.session.scalar(select(FlightApiReviewItem.id).filter_by(accepted_mission_id=mission.id).limit(1)):
        return "an accepted flight API record"
    return None


def reconcile_google_replacement(original, imported, operation, master):
    from app.services.master_schedule_sync import MasterScheduleConflict

    def conflict(reason):
        raise MasterScheduleConflict(
            f"Review missions {original.id} and {imported.id} in Planning: {reason}."
        )

    # The caller holds the parent operation and both mission row locks. Require
    # the explicit requested number and independent source evidence for this visit.
    for row in (original, imported):
        if ((row.sort_date_operation_id, row.gateway_code, row.sort_name, row.sort_date) !=
                (operation.id, operation.gateway_code, operation.sort_name, operation.sort_date)
                or row.master_retirement or "cancelled" in (row.arrival_status, row.departure_status)):
            conflict("the Sort or cancellation history differs")
    if (original.mission_source != "master" or imported.mission_source != "google_motherbrain"
            or imported.master_flight_schedule_id is not None or imported.master_template
            or flight_identity(imported.flight_number) != flight_identity(master.flight_number)):
        conflict("the other flight has an independent identity")
    schedule = ("mission_type", "origin", "destination", "planned_datetime_local", "planned_datetime_utc", "timezone")
    if (not original.planned_datetime_utc or any(getattr(original, f) != getattr(imported, f) for f in schedule)
            or (master.origin, master.destination) != (original.origin, original.destination)
            or imported.planned_source != "google_motherbrain"):
        conflict("the routes or scheduled times differ")
    if (not imported.assigned_tail_number or imported.tail_source != "google_motherbrain"
            or original.assigned_tail_number not in (None, "", imported.assigned_tail_number)):
        conflict("the aircraft identity is missing or conflicts")

    ids = (original.id, imported.id)
    links = SortDateGoogleMissionLink.query.filter(SortDateGoogleMissionLink.sort_date_mission_id.in_(ids)
        ).order_by(SortDateGoogleMissionLink.id).populate_existing().with_for_update().all()
    sheet = "Outbound" if original.mission_type == "departure" else "Inbound"
    if (len(links) != 1 or links[0].sort_date_mission_id != imported.id or links[0].source_sheet != sheet
            or links[0].sort_date_operation_id != operation.id or links[0].mission_type != imported.mission_type
            or flight_identity(links[0].last_flight_number) != flight_identity(master.flight_number)
            or links[0].last_tail_number != imported.assigned_tail_number):
        conflict("the Google row does not uniquely confirm the requested flight and tail")
    link = links[0]
    if link.pending_tail_number or link.pending_swap_acknowledgment:
        conflict("resolve the pending Google tail swap first")

    crew = SortDateCrewAssignment.query.filter(SortDateCrewAssignment.sort_date_mission_id.in_(ids)
        ).order_by(SortDateCrewAssignment.id).populate_existing().with_for_update().all()
    original_crew = [c for c in crew if c.sort_date_mission_id == original.id]
    imported_crew = [c for c in crew if c.sort_date_mission_id == imported.id]
    imported_work = _retained_work(imported, imported_crew, operation.gateway_id)
    if (link.last_status_raw or "").strip().upper() in {"HERE", "DEP", "ON", "ARR", "ARRIVED", "UNLOADED"}:
        imported_work = "recorded Google flight activity"
    # Schedule fields belong to the durable master. Never discard a separate plan.
    for field in ("wave", "pure_pull_time_local", "mix_pull_time_local", "pull_time_source"):
        if getattr(imported, field) not in (None, getattr(original, field)):
            conflict(f"the Google mission has a different {field.replace('_', ' ')}")

    if imported_work:
        original_work = _retained_work(original, original_crew, operation.gateway_id)
        if original_work:
            conflict(f"both missions carry protected records ({original_work}, {imported_work})")
        keeper, unused = imported, original
        keeper.master_flight_schedule_id = master.id
        keeper.mission_source = "master"
        for field in ("wave", "pure_pull_time_local", "mix_pull_time_local", "pull_time_source"):
            setattr(keeper, field, getattr(original, field))
        discard_slots = original_crew
    else:
        keeper, unused = original, imported
        link.sort_date_mission_id = original.id
        if not original.assigned_tail_number:
            original_work = _retained_work(original, original_crew, operation.gateway_id)
            if original_work:
                conflict(f"assigning the Google tail could reattribute {original_work}")
            keeper.assigned_tail_number = imported.assigned_tail_number
            keeper.tail_source = imported.tail_source
            keeper.tail_updated_at = imported.tail_updated_at
        # Retain original crew IDs for overlapping sections. Add sections for
        # the physical tail, replacing only unused aircraft-type placeholders.
        sections = {c.aircraft_section for c in original_crew}
        imported_sections = {c.aircraft_section for c in imported_crew}
        discard_slots = [c for c in original_crew if c.aircraft_section not in imported_sections]
        if any(c.crew_id or c.assigned_at_utc or c.marked_not_required_at_utc or not c.required for c in discard_slots):
            conflict("the aircraft crew sections have recorded decisions")
        for slot in imported_crew:
            if slot.aircraft_section in sections:
                discard_slots.append(slot)
            else:
                slot.sort_date_mission_id = keeper.id
    for slot in discard_slots:
        db.session.delete(slot)
    db.session.flush()
    # Core DELETE avoids ORM cascades. The locked row was verified unused;
    # the retained row and every operational FK on it keep their original ID.
    SortDateMission.query.filter_by(id=unused.id, sort_date_operation_id=operation.id).delete(synchronize_session="fetch")
    return keeper, {"retained_id": keeper.id, "removed_id": unused.id, "google_link_id": link.id}
