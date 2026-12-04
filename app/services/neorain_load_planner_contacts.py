"""Gateway-scoped operational contacts for canonical NeoRain Load Planners."""

from sqlalchemy import inspect, select
from sqlalchemy.orm.attributes import NO_VALUE

from app.extensions import db
from app.models import MasterFlightSchedule, NeoRainLoadPlannerContact, StaffingPerson
from app.services.form_feedback import FormFieldError


NEORAIN_LOAD_PLANNER_CONTACT_MAX_LENGTH = 64


def neorain_load_planner_contacts(gateway, planners=()):
    """Return bounded planner contacts keyed by canonical StaffingPerson id."""
    if gateway is None or gateway.id is None:
        return {}
    planner_ids = {
        planner.id
        for planner in planners or ()
        if isinstance(planner, StaffingPerson) and planner.id is not None
    }
    if not planner_ids:
        return {}
    rows = NeoRainLoadPlannerContact.query.filter(
        NeoRainLoadPlannerContact.gateway_id == gateway.id,
        NeoRainLoadPlannerContact.staffing_person_id.in_(planner_ids),
    ).all()
    return {row.staffing_person_id: row for row in rows}


def neorain_load_planner_contact(gateway, planner, *, contacts=None):
    """Read one planner contact without creating persistence."""
    if planner is None or planner.id is None:
        return None
    if contacts is not None:
        return contacts.get(planner.id)
    return neorain_load_planner_contacts(gateway, (planner,)).get(planner.id)


def effective_load_planner_assignment(mission, master):
    """Resolve the authoritative assignment record for a current departure."""
    if mission is None or mission.mission_type != "departure":
        return None
    return master if mission.master_flight_schedule_id is not None else mission


def planner_contacts_by_mission(gateway, operation, missions, *, eligible_planners=None):
    """Project contacts for missions already authorized by the consuming screen.

    Enforce the exact operation and Gateway before resolving planner identity.
    The consumer owns the permission to disclose contact details. This service
    is never exposed as a standalone read endpoint.
    """
    if (gateway is None or operation is None or operation.gateway_code != gateway.code
            or operation.gateway_id not in (None, gateway.id)):
        return {}
    departures = [mission for mission in missions
                  if mission.sort_date_operation_id == operation.id
                  and mission.gateway_code == gateway.code and mission.sort_name == operation.sort_name
                  and mission.mission_type == "departure" and not mission.master_retirement]
    if not departures:
        return {}
    if eligible_planners is None:
        from app.neonodes.neorain.services import eligible_neorain_load_planners
        eligible_planners = eligible_neorain_load_planners()
    people = {person.id: person for person in eligible_planners}

    masters = {}
    missing = set()
    for mission in departures:
        master_id = mission.master_flight_schedule_id
        if master_id is None:
            continue
        loaded = inspect(mission).attrs.master_flight_schedule.loaded_value
        if loaded is not NO_VALUE and loaded is not None and loaded.id == master_id:
            masters[master_id] = loaded
        else:
            missing.add(master_id)
    missing.difference_update(masters)
    if missing:
        masters.update((master.id, master) for master in db.session.scalars(
            select(MasterFlightSchedule).where(MasterFlightSchedule.id.in_(missing))))
    assigned = {}
    for mission in departures:
        master = masters.get(mission.master_flight_schedule_id)
        if master is not None and (
            not master.active or master.mission_type != "departure" or master.sort_name != operation.sort_name
            or master.gateway_code != gateway.code or master.gateway_id not in (None, gateway.id)
        ):
            continue
        source = effective_load_planner_assignment(mission, master)
        if source is not None and source.load_planner_person_id in people:
            assigned[mission.id] = people[source.load_planner_person_id]
    contacts = neorain_load_planner_contacts(gateway, assigned.values())
    return {mission_id: {
        "planner_person_id": planner.id,
        "planner_name": planner.full_name,
        **neorain_load_planner_contact_values(contacts.get(planner.id)),
    } for mission_id, planner in assigned.items()}


def set_neorain_load_planner_contact(
    gateway,
    planner,
    *,
    extension,
    radio_channel,
    contact=None,
):
    """Stage one validated per-planner contact; callers own the commit."""
    if gateway is None or gateway.id is None:
        raise ValueError("A gateway is required.")
    if not isinstance(planner, StaffingPerson) or planner.id is None:
        raise ValueError("Choose a valid Load Planner.")
    if contact is None:
        contact = NeoRainLoadPlannerContact.query.filter_by(
            gateway_id=gateway.id,
            staffing_person_id=planner.id,
        ).one_or_none()
    if contact is None:
        contact = NeoRainLoadPlannerContact(
            gateway_id=gateway.id,
            staffing_person_id=planner.id,
        )
        db.session.add(contact)
    contact.extension = _contact_text(extension, "Extension", "extension")
    contact.radio_channel = _contact_text(radio_channel, "Radio Channel", "radio_channel")
    return contact


def neorain_load_planner_contact_values(contact):
    """Return template/row-safe display values without a second query."""
    return {
        "extension": contact.extension if contact and contact.extension else "",
        "radio_channel": (
            contact.radio_channel if contact and contact.radio_channel else ""
        ),
    }


def _contact_text(value, label, field):
    text = "" if value is None else str(value).strip()
    if len(text) > NEORAIN_LOAD_PLANNER_CONTACT_MAX_LENGTH:
        raise FormFieldError(field,
            f"{label} must be {NEORAIN_LOAD_PLANNER_CONTACT_MAX_LENGTH} characters or fewer."
        )
    return text
