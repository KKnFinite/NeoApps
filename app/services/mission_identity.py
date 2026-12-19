"""One flight identity per canonical sort, across arrival and departure."""
import re
from app.services.postgres_schema_guards import ensure_trigger
from sqlalchemy import select, text
from app.extensions import db
from app.models import SortDateMission, SortDateOperation
from app.services.form_feedback import FormFieldError


def flight_identity(value):
    value = re.sub(r"\s+", "", str(value or "").upper())
    match = re.fullmatch(r"(?:UPS|5X)?([0-9]+)", value)
    return "UPS" + str(int(match[1])) if match else value


def superseded_flights(missions):
    """Index former numbers and routes of linked missions in this one Sort."""
    former_routes = {}
    for mission in missions:
        for number, airport in (mission.master_template or {}).get("superseded_flights", ()):
            former_routes.setdefault((mission.mission_type, number), set()).add(airport)
    if not former_routes:
        return {}
    # A separate, explicitly registered flight can subsequently reuse the number
    # on a distinguishable route. Uncorrelated external rows cannot establish it.
    independent_routes = {key: set() for key in former_routes}
    for mission in missions:
        key = (mission.mission_type, flight_identity(mission.flight_number))
        if key in former_routes:
            airport = mission.origin if mission.mission_type == "arrival" else mission.destination
            if airport not in former_routes[key]:
                independent_routes[key].add(airport)
    return independent_routes


def superseded_source(index, direction, number, airport):
    independent_routes = index.get((direction, flight_identity(number)))
    return independent_routes is not None and (airport or "").upper() not in independent_routes


def reject_duplicate_flight(operation, mission, *, sort_locked=False):
    # Lock the parent BEFORE checking either direction. Hold through commit.
    with db.session.no_autoflush:
        if not sort_locked:
            db.session.execute(select(SortDateOperation.id).where(
                SortDateOperation.id == operation.id).with_for_update()).scalar_one()
        rows = db.session.execute(select(SortDateMission.id, SortDateMission.flight_number)
            .where(SortDateMission.sort_date_operation_id == operation.id)).all()
        if any(mid != mission.id and flight_identity(number) == flight_identity(mission.flight_number)
               for mid, number in rows):
            raise FormFieldError("flight_number", "A mission with this flight number already exists in this operation.")


def sync_mission_identity_schema(connection):
    """Add a transaction-level invariant without rewriting historical collisions.

    Only INSERT or identity changes are checked. Other historical record updates
    remain possible. Parent UPDATE serializes even repeatable-read writers (the
    loser must retry/reject rather than validate from an obsolete snapshot).
    """
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text("SET LOCAL lock_timeout = '5s'"))
    connection.execute(text(r"""
      CREATE OR REPLACE FUNCTION neo_mission_flight_key(input text)
      RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
        SELECT CASE WHEN v ~ '^(UPS|5X)?[0-9]+$'
          THEN 'UPS' || COALESCE(NULLIF(ltrim(regexp_replace(v, '^(UPS|5X)', ''), '0'), ''), '0')
          ELSE v END FROM (SELECT regexp_replace(upper(input), '\s+', '', 'g') v) q
      $$
    """))
    connection.execute(text("""
      CREATE OR REPLACE FUNCTION neo_mission_identity_validate()
      RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF TG_OP = 'UPDATE' THEN
          IF NEW.sort_date_operation_id = OLD.sort_date_operation_id
             AND NEW.flight_number = OLD.flight_number THEN RETURN NEW; END IF;
        END IF;
        UPDATE sort_date_operations SET id = id WHERE id = NEW.sort_date_operation_id;
        IF EXISTS (SELECT 1 FROM sort_date_missions m
          WHERE m.sort_date_operation_id = NEW.sort_date_operation_id
            AND m.id IS DISTINCT FROM NEW.id
            AND neo_mission_flight_key(m.flight_number) = neo_mission_flight_key(NEW.flight_number)) THEN
          RAISE EXCEPTION 'A mission with this flight number already exists in this operation.'
            USING ERRCODE = '23505', CONSTRAINT = 'neo_mission_identity';
        END IF;
        RETURN NEW;
      END $$
    """))
    ensure_trigger(connection, """CREATE TRIGGER neo_mission_identity
      BEFORE INSERT OR UPDATE OF flight_number, sort_date_operation_id ON sort_date_missions
      FOR EACH ROW EXECUTE FUNCTION neo_mission_identity_validate()""")
