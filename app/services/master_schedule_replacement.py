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
            or mission.pull_time_source not in (None, "master", "unknown", "google_motherbrain")
            or mission.tail_source not in ("master", "unknown", "google_motherbrain", None)):
        return "an independent field override"
    if db.session.scalar(select(FlightApiReviewItem.id).filter_by(accepted_mission_id=mission.id).limit(1)):
        return "an accepted flight API record"
    return None


def _verify_replacement(imported, operation, master, conflict, *, original=None):
    # The scope and both identities are checked after the caller locks the Sort
    # and missions. Editing a Google-created row can change its mission_source
    # to manual. Its existing exact-flight-and-tail link is the provenance.
    missions = (imported, original) if original is not None else (imported,)
    for row in missions:
        if ((row.sort_date_operation_id, row.gateway_code, row.sort_name, row.sort_date) !=
                (operation.id, operation.gateway_code, operation.sort_name, operation.sort_date)
                or row.master_retirement or "cancelled" in (row.arrival_status, row.departure_status)):
            conflict("the Sort or cancellation history differs")
    if (imported.mission_source not in ("google_motherbrain", "manual")
            or imported.master_flight_schedule_id is not None or imported.master_template
            or flight_identity(imported.flight_number) != flight_identity(master.flight_number)):
        conflict("the other flight has an independent identity")
    if not imported.assigned_tail_number or (original is not None and
            original.assigned_tail_number not in (None, "", imported.assigned_tail_number)):
        conflict("the aircraft identity is missing or conflicts")

    ids = (original.id, imported.id) if original is not None else (imported.id,)
    links = SortDateGoogleMissionLink.query.filter(SortDateGoogleMissionLink.sort_date_mission_id.in_(ids)
        ).order_by(SortDateGoogleMissionLink.id).populate_existing().with_for_update().all()
    sheet = "Outbound" if master.mission_type == "departure" else "Inbound"
    if (len(links) != 1 or links[0].sort_date_mission_id != imported.id or links[0].source_sheet != sheet
            or links[0].sort_date_operation_id != operation.id or links[0].mission_type != imported.mission_type
            or flight_identity(links[0].last_flight_number) != flight_identity(master.flight_number)
            or links[0].last_tail_number != imported.assigned_tail_number):
        conflict("the Google row does not uniquely confirm the requested flight and tail")
    link = links[0]
    if any((link.pending_tail_number, link.pending_swap_acknowledgment,
            link.pending_swap_flight_number, link.pending_swap_destination)):
        conflict("resolve the pending Google tail swap first")
    return link


def _check_schedule_fields(imported, schedule, conflict):
    for field, value in schedule.items():
        if getattr(imported, field) not in (None, value):
            conflict(f"the existing mission has a different {field.replace('_', ' ')}")


def adopt_google_replacement(imported, operation, master, previous):
    """Attach an independently verified visit without recreating the old plan."""
    from app.services.master_schedule_sync import MasterScheduleConflict, master_template
    from app.services.sort_date_operations import _planned_datetime_local, _planned_datetime_utc, normalize_wave

    def conflict(reason):
        raise MasterScheduleConflict(f"Review mission {imported.id} in Planning: {reason}.")

    # This path has no old current-Sort mission to corroborate the schedule.
    # Require the same durable route, times and direction before and after.
    schedule = ("sort_name", "mission_type", "origin", "destination", "timezone",
                "planned_time_local", "pure_pull_time_local", "mix_pull_time_local")
    proposed = master_template(master)
    if any(previous[key] != proposed[key] for key in schedule):
        conflict("keep the original route and scheduled times for the flight-number correction")
    local = _planned_datetime_local(operation.sort_date, operation.sort_name, master.planned_time_local)
    expected = (master.mission_type, master.origin, master.destination, master.timezone,
                local, _planned_datetime_utc(local, master.timezone))
    actual = (imported.mission_type, imported.origin, imported.destination, imported.timezone,
              imported.planned_datetime_local, imported.planned_datetime_utc)
    if actual != expected:
        conflict("the routes or scheduled times differ")
    link = _verify_replacement(imported, operation, master, conflict)
    plan = dict(wave=normalize_wave(master.wave), pure_pull_time_local=master.pure_pull_time_local,
                mix_pull_time_local=master.mix_pull_time_local)
    _check_schedule_fields(imported, plan, conflict)
    imported.master_flight_schedule_id = master.id
    for field, value in plan.items():
        if getattr(imported, field) is None and value is not None:
            setattr(imported, field, value)
    if not imported.pull_time_source and (master.pure_pull_time_local or master.mix_pull_time_local):
        imported.pull_time_source = "master"
    return {"retained_id": imported.id, "google_link_id": link.id}


def reconcile_google_replacement(original, imported, operation, master):
    from app.services.master_schedule_sync import MasterScheduleConflict

    def conflict(reason):
        raise MasterScheduleConflict(f"Review missions {original.id} and {imported.id} in Planning: {reason}.")

    if original.master_flight_schedule_id != master.id or original.mission_source != "master":
        conflict("the original mission has an independent identity")
    schedule = ("mission_type", "origin", "destination", "planned_datetime_local", "planned_datetime_utc", "timezone")
    if (not original.planned_datetime_utc or any(getattr(original, f) != getattr(imported, f) for f in schedule)
            or (master.mission_type, master.origin, master.destination) !=
                (original.mission_type, original.origin, original.destination)):
        conflict("the routes or scheduled times differ")

    link = _verify_replacement(imported, operation, master, conflict, original=original)
    ids = (original.id, imported.id)
    crew = SortDateCrewAssignment.query.filter(SortDateCrewAssignment.sort_date_mission_id.in_(ids)
        ).order_by(SortDateCrewAssignment.id).populate_existing().with_for_update().all()
    original_crew = [c for c in crew if c.sort_date_mission_id == original.id]
    imported_crew = [c for c in crew if c.sort_date_mission_id == imported.id]
    imported_work = _retained_work(imported, imported_crew, operation.gateway_id)
    if imported.mission_source == "manual":
        imported_work = "authorized mission edits"
    if (link.last_status_raw or "").strip().upper() in {"HERE", "DEP", "ON", "ARR", "ARRIVED", "UNLOADED"}:
        imported_work = "recorded Google flight activity"
    # Schedule fields belong to the durable master. Never discard a separate plan.
    plan = {field: getattr(original, field) for field in ("wave", "pure_pull_time_local", "mix_pull_time_local")}
    _check_schedule_fields(imported, plan, conflict)

    if imported_work:
        original_work = _retained_work(original, original_crew, operation.gateway_id)
        if original_work:
            conflict(f"both missions carry protected records ({original_work}, {imported_work})")
        keeper, unused = imported, original
        keeper.master_flight_schedule_id = master.id
        for field, value in plan.items():
            if getattr(keeper, field) is None and value is not None:
                setattr(keeper, field, value)
        if not keeper.pull_time_source:
            keeper.pull_time_source = original.pull_time_source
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
