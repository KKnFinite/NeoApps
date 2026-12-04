"""Opt-in PostgreSQL migration for the Ermac pilot. Never part of web startup."""

from sqlalchemy import func, inspect, text
from sqlalchemy.orm import with_expression

from app.models import SortDateOperation
from app.services.data_delivery_settings import rebuild_interval_expression
from app.services.node_finalization import SCHEMA


# Positive keys belong to a single operation; negative keys cover shared gateway inputs.
BY_OPERATION = (
    "sort_date_missions", "sort_date_google_mission_links", "sort_date_parking_assignments",
    "neorain_mission_overrides", "node_finalization_pilot_state",
)
BY_GATEWAY = (
    "master_flight_schedules", "neoermac_building_lineups", "sort_date_tail_states",
    "gateway_sort_matrix", "sort_timeline_settings", "sort_timeline_sort_settings", "gateways",
)
WITH_OPTIONAL_OPERATION = ("neoermac_door_pulls", "neoermac_uld_requests", "neosektor_uld_on_the_way_events")
SOURCES = (*BY_OPERATION, *BY_GATEWAY, *WITH_OPTIONAL_OPERATION, "sort_date_operations")
QUALIFICATION = frozenset(("sort_date_missions", "sort_date_operations", "master_flight_schedules",
                           "neoermac_building_lineups", "gateway_sort_matrix", "sort_timeline_sort_settings"))
MISSION_QUALIFIERS = ("id", "sort_date_operation_id", "gateway_code", "mission_type", "master_flight_schedule_id",
                      "ramp_load_completed_at_utc", "master_retirement::jsonb")


def bind_coordinator(connection, role):
    """Explicit migration step. Never create a login or grant role membership."""
    group = connection.execute(text("""SELECT quote_literal(rolname) FROM pg_roles
        WHERE rolname=:role AND NOT (rolcanlogin OR rolsuper OR rolcreaterole OR rolcreatedb
            OR rolreplication OR rolbypassrls) AND left(rolname, 3) <> 'pg_'"""), {"role": role}).scalar_one()
    schema = connection.dialect.identifier_preparer.quote_identifier(connection.scalar(text("SELECT current_schema()")))
    body = connection.scalar(text("SELECT quote_literal(:body)"), {"body": f"SELECT {group}::name"})
    connection.exec_driver_sql(f"CREATE OR REPLACE FUNCTION {schema}.ermac_writer_policy() RETURNS name "
                               f"LANGUAGE sql STABLE SET search_path=pg_catalog AS {body}")


def unbind_coordinator(connection, expected_role):
    """Explicit database-contract rollback after all coordinated writers drain."""
    if connection.scalar(text("SELECT ermac_writer_policy()")) != expected_role:
        raise ValueError("Current Ermac binding differs from the reviewed rollback target")
    schema = connection.dialect.identifier_preparer.quote_identifier(
        connection.scalar(text("SELECT current_schema()")))
    connection.exec_driver_sql(f"CREATE OR REPLACE FUNCTION {schema}.ermac_writer_policy() RETURNS name "
                               "LANGUAGE sql STABLE SET search_path=pg_catalog AS 'SELECT NULL::name'")


def seal_coordinated_write(connection):
    connection.execute(text("SELECT set_config('neoapps.ermac_commit_guard','sealed',true)")
                       .execution_options(ermac_internal=True))


def stamp_expression(gateway_id, operation_id):
    # Keep the SQL sent on every authorized scope lookup compact.
    return func.ermac_publication_stamp(gateway_id, operation_id)


def delivery_options(gateway_id):
    return (
        with_expression(SortDateOperation.ermac_publication_stamp, stamp_expression(gateway_id, SortDateOperation.id)),
        with_expression(SortDateOperation.ermac_minimum_rebuild_seconds, rebuild_interval_expression(gateway_id)),
    )


def _scopes(table, rows):
    if table == "gateways":
        return f"SELECT -r.id AS scope, r.id AS gateway FROM {rows} r"
    if table == "sort_date_operations":
        return f"SELECT r.id AS scope, g.id AS gateway FROM {rows} r JOIN gateways g ON g.code=r.gateway_code"
    if table in BY_OPERATION:
        fk = "operation_id" if table == "node_finalization_pilot_state" else "sort_date_operation_id"
        return (f"SELECT o.id AS scope, g.id AS gateway FROM {rows} r JOIN sort_date_operations o "
                f"ON o.id=r.{fk} JOIN gateways g ON g.code=o.gateway_code")
    if table in WITH_OPTIONAL_OPERATION:
        return f"SELECT coalesce(r.sort_date_operation_id, -r.gateway_id) AS scope, r.gateway_id AS gateway FROM {rows} r"
    if table == "master_flight_schedules":
        return (f"SELECT -g.id AS scope, g.id AS gateway FROM {rows} r JOIN gateways g "
                "ON g.id=r.gateway_id OR (r.gateway_id IS NULL AND g.code=r.gateway_code)")
    if table == "sort_date_tail_states":
        return f"SELECT -g.id AS scope, g.id AS gateway FROM {rows} r JOIN gateways g ON g.code=r.gateway_code"
    return f"SELECT -r.gateway_id AS scope, r.gateway_id AS gateway FROM {rows} r"


def install(connection):
    """Caller supplies a single migration transaction with the application's schema selected."""
    if connection.dialect.name != "postgresql":
        raise ValueError("The Ermac pilot fence requires PostgreSQL.")
    connection.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
    schema = connection.exec_driver_sql("SELECT current_schema()").scalar_one()
    quoted = connection.dialect.identifier_preparer.quote_identifier(schema)
    # Reapplying the schema must never remove an existing coordinator binding.
    if not connection.scalar(text("SELECT to_regprocedure(:fn)"), {"fn": f"{quoted}.ermac_writer_policy()"}):
        connection.exec_driver_sql(f"CREATE FUNCTION {quoted}.ermac_writer_policy() RETURNS name "
                                   "LANGUAGE sql STABLE SET search_path=pg_catalog AS 'SELECT NULL::name'")
    SCHEMA.create_all(connection)
    connection.exec_driver_sql(f"ALTER TABLE {quoted}.node_finalization_pilot_state ADD COLUMN IF NOT EXISTS "
                               "continuity_broken boolean NOT NULL DEFAULT false")
    inspector = inspect(connection)
    for table in SCHEMA.sorted_tables:
        columns = {c["name"]: c for c in inspector.get_columns(table.name, schema=schema)}
        keys = inspector.get_pk_constraint(table.name, schema=schema)["constrained_columns"]
        if (keys != [c.name for c in table.primary_key] or set(columns) != set(table.c.keys())
                or any(columns[c.name]["nullable"] != c.nullable
                       or str(columns[c.name]["type"].compile(connection.dialect))
                       != str(c.type.compile(connection.dialect)) for c in table.c)):
            raise ValueError(f"Incompatible pilot schema for {table.name}. Roll back migration.")
    connection.exec_driver_sql(f"""
        CREATE OR REPLACE FUNCTION {quoted}.ermac_publication_stamp(integer, integer) RETURNS text
        LANGUAGE sql STABLE STRICT SET search_path = pg_catalog, {quoted} AS $body$
        SELECT concat(CASE WHEN ermac_writer_policy() IS NULL THEN 'unbound:' END,
                      coalesce((SELECT revision FROM node_finalization_pilot_epochs WHERE scope=-$1::bigint), 0),
                      '/', coalesce((SELECT revision FROM node_finalization_pilot_epochs WHERE scope=$2), 0),
                      (SELECT concat('/direct:', extract(epoch FROM deadline)::text)
                         FROM node_finalization_pilot_state
                        WHERE operation_id=$2 AND node='ermac' AND gateway_id=$1 AND phase='suspended'))
        $body$""")
    for table in sorted(SOURCES):
        for action, relations in (("INSERT", ("new_rows",)), ("DELETE", ("old_rows",)),
                                  ("UPDATE", ("old_rows", "new_rows")), ("TRUNCATE", ())):
            transitions = " ".join(("OLD" if r == "old_rows" else "NEW") + " TABLE AS " + r for r in relations)
            targets = " UNION ".join(_scopes(table, r) for r in relations)
            if not relations:
                targets = "SELECT -id AS scope, id AS gateway FROM gateways"
            # Statement transition relations include both sides of rekeys and cascade deletes.
            # Lock each affected gateway in a stable order. An opaque xid coalesces repeated
            # writes in the same transaction; readers compare equality, never xid ordering.
            name = f"ermac_mark_{SOURCES.index(table)}_{action.lower()}"
            qualification = "true" if table in QUALIFICATION else "false"
            if table == "sort_date_missions" and action == "UPDATE":
                # A fuel, tail, pull-time or flight-display edit dirties delivery, but cannot
                # change this node's lineup/R-LC predicate. Compare actual transition rows,
                # including the cancellation boundary and both sides of a changed identity.
                def qualifiers(alias):
                    fields = [f"{alias}.{column}" for column in MISSION_QUALIFIERS]
                    fields.append(f"({alias}.departure_status='cancelled')")
                    return "ROW(" + ", ".join(fields) + ")"
                qualification = ("EXISTS (SELECT 1 FROM old_rows o FULL JOIN new_rows n ON o.id=n.id WHERE "
                                 + qualifiers("o") + " IS DISTINCT FROM " + qualifiers("n") + ")")
            priority = f"CASE WHEN {qualification} THEN 1 ELSE 0 END"
            if table in {"gateways", "gateway_sort_matrix", "sort_timeline_settings", "sort_timeline_sort_settings"}:
                priority = "2"
            if table == "sort_date_operations":
                priority = "2"
                if action == "UPDATE":
                    fields = ("id", "gateway_id", "gateway_code", "sort_date", "sort_name", "archived_at_utc", "locked_at_utc")
                    old, new = (", ".join(f"{alias}.{f}" for f in fields) for alias in ("o", "n"))
                    priority = (f"coalesce((SELECT max(CASE WHEN ROW({old}) IS DISTINCT FROM ROW({new}) THEN 2 "
                                "WHEN o.mission_removals::jsonb IS DISTINCT FROM n.mission_removals::jsonb THEN 1 "
                                "ELSE 0 END) FROM old_rows o FULL JOIN new_rows n ON o.id=n.id),0)")
            if action == "UPDATE" and table in (
                    "gateways", "gateway_sort_matrix", "sort_timeline_settings", "sort_timeline_sort_settings",
                    "master_flight_schedules", "neoermac_building_lineups"):
                from app.services.neoermac_building_lineup import DESTINATION_FIELDS
                fields = {
                    "gateways": ("id", "code", "is_active"),
                    "gateway_sort_matrix": ("id", "gateway_id", "gateway_code", "day_of_week", "sort_name", "is_active"),
                    "sort_timeline_settings": ("id", "gateway_id", "gateway_code"),
                    "sort_timeline_sort_settings": ("id", "settings_id", "gateway_id", "gateway_code", "sort_name",
                                                   "sort_window_start_local", "sort_window_end_local"),
                    "master_flight_schedules": ("id", "gateway_id", "gateway_code", "sort_name", "mission_type",
                                               "flight_number", "origin", "destination", "active", "active_days"),
                    "neoermac_building_lineups": ("id", "gateway_id", "runout_key", *DESTINATION_FIELDS,
                                                 "flight_assignments::jsonb"),
                }[table]
                old, new = (", ".join(f"{alias}.{f}" for f in fields) for alias in ("o", "n"))
                level = 1 if table in ("master_flight_schedules", "neoermac_building_lineups") else 2
                priority = (f"CASE WHEN EXISTS (SELECT 1 FROM old_rows o FULL JOIN new_rows n ON o.id=n.id "
                            f"WHERE ROW({old}) IS DISTINCT FROM ROW({new})) THEN {level} ELSE 0 END")
            mark = "" if table == "node_finalization_pilot_state" else f"""
                        IF priority > coalesce((marks ->> (target.gateway::text))::integer, -1) THEN
                            marks := marks || jsonb_build_object(target.gateway::text, priority);
                            PERFORM set_config('neoapps.ermac_writes', marks::text, true);
                        END IF;"""
            if table == "neoermac_building_lineups":
                mark += """
                        PERFORM set_config('neoapps.ermac_lineup_edits',
                            (coalesce(nullif(current_setting('neoapps.ermac_lineup_edits', true), ''), '{}')::jsonb
                             || jsonb_build_object(target.gateway::text, true))::text, true);"""
            connection.exec_driver_sql(f"""
                CREATE OR REPLACE FUNCTION {quoted}.{name}() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
                SET search_path = pg_catalog, {quoted}, pg_temp AS $body$
                DECLARE target record; xid bigint := txid_current(); priority integer := {priority}; writer_group name;
                        marks jsonb := coalesce(nullif(current_setting('neoapps.ermac_writes', true), ''), '{{}}')::jsonb;
                BEGIN
                    FOR target IN SELECT DISTINCT gateway, scope FROM ({targets}) s
                                  WHERE gateway IS NOT NULL AND scope IS NOT NULL ORDER BY gateway, scope LOOP
                        IF priority > 0 THEN
                            writer_group := ermac_writer_policy();
                            IF writer_group IS NOT NULL THEN
                                IF NOT pg_has_role(session_user, writer_group, 'MEMBER') THEN
                                    RAISE insufficient_privilege USING MESSAGE='Use the coordinated lifecycle writer';
                                END IF;
                                PERFORM set_config('neoapps.ermac_commit_guard','pending',true);
                            END IF;
                        END IF;
                        PERFORM pg_advisory_xact_lock(hashtext('node-finalization:ermac'), target.gateway);
                        INSERT INTO node_finalization_pilot_epochs AS e (scope, revision) VALUES (target.scope, xid)
                        ON CONFLICT (scope) DO UPDATE SET revision = excluded.revision WHERE e.revision <> excluded.revision;
                        {mark}
                    END LOOP;
                    RETURN NULL;
                END $body$""")
            connection.exec_driver_sql(f"REVOKE ALL ON FUNCTION {quoted}.{name}() FROM PUBLIC")
            trigger = f"ermac_publication_{action.lower()}"
            connection.exec_driver_sql(f"CREATE OR REPLACE TRIGGER {trigger} AFTER {action} ON {quoted}.{table} "
                + (f"REFERENCING {transitions} " if relations else "")
                + f"FOR EACH STATEMENT EXECUTE FUNCTION {quoted}.{name}()")
    connection.exec_driver_sql(f"""CREATE OR REPLACE FUNCTION {quoted}.ermac_retain_receipt() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'Retained Ermac evidence is append-only'; END $$""")
    for table in ("node_finalization_pilot_capsules", "node_finalization_pilot_audit"):
        connection.exec_driver_sql(f"CREATE OR REPLACE TRIGGER ermac_retain BEFORE UPDATE OR DELETE OR TRUNCATE "
            f"ON {quoted}.{table} FOR EACH STATEMENT EXECUTE FUNCTION {quoted}.ermac_retain_receipt()")
    # A writer outside the application may clear and later restore the exact same
    # R-LC before a deadline callback. Check the final rows at transaction end.
    connection.exec_driver_sql(f"""
        CREATE OR REPLACE FUNCTION {quoted}.ermac_remember_lost_rlc() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, {quoted} AS $body$
        BEGIN
            UPDATE node_finalization_pilot_state s SET continuity_broken=true
            FROM sort_date_missions m WHERE m.id=NEW.id AND m.sort_date_operation_id=s.operation_id
                AND s.node='ermac' AND s.phase IN ('grace','finalized') AND NOT s.continuity_broken
                AND (s.evidence::jsonb->'required') ? m.id::text
                AND m.ramp_load_completed_at_utc IS NULL AND m.departure_status <> 'cancelled'
                AND m.master_retirement IS NULL;
            RETURN NULL;
        END $body$""")
    # PostgreSQL does not support CREATE OR REPLACE for constraint triggers.
    connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS ermac_verify_rlc ON {quoted}.sort_date_missions")
    connection.exec_driver_sql(f"""CREATE CONSTRAINT TRIGGER ermac_verify_rlc AFTER UPDATE
        ON {quoted}.sort_date_missions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (OLD.ramp_load_completed_at_utc IS NOT NULL AND NEW.ramp_load_completed_at_utc IS NULL)
        EXECUTE FUNCTION {quoted}.ermac_remember_lost_rlc()""")
    _install_lineup_continuity(connection, quoted)
    connection.exec_driver_sql(f"""CREATE OR REPLACE FUNCTION {quoted}.ermac_verify_write_handoff() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog AS $$ BEGIN
            IF current_setting('neoapps.ermac_commit_guard',true)='pending' THEN
                RAISE EXCEPTION 'Lifecycle write reached commit without a handoff or canonical fallback';
            END IF;
            RETURN NULL;
        END $$""")
    connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS ermac_verify_handoff ON {quoted}.node_finalization_pilot_epochs")
    connection.exec_driver_sql(f"""CREATE CONSTRAINT TRIGGER ermac_verify_handoff AFTER INSERT OR UPDATE
        ON {quoted}.node_finalization_pilot_epochs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION {quoted}.ermac_verify_write_handoff()""")


def _install_lineup_continuity(connection, quoted):
    from app.services.neoermac_building_lineup import BUILDING_LINEUP_BELT_GROUPS, DESTINATION_FIELDS
    # Use the same registered runouts and slots as the in-application lineup.
    runouts = ", ".join(f"'{group[0]}'" for group in BUILDING_LINEUP_BELT_GROUPS)
    slots = ", ".join(f"(l.{field}, l.flight_assignments->>'{field}')" for field in DESTINATION_FIELDS)
    connection.exec_driver_sql(f"""
        CREATE OR REPLACE FUNCTION {quoted}.ermac_remember_lost_lineup() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, {quoted} AS $body$
        DECLARE gateway integer := -NEW.scope;
        BEGIN
            IF NOT (coalesce(nullif(current_setting('neoapps.ermac_lineup_edits', true), ''), '{{}}')::jsonb
                    ? gateway::text) THEN RETURN NULL; END IF;
            UPDATE node_finalization_pilot_state s SET continuity_broken=true
            WHERE s.gateway_id=gateway AND s.node='ermac' AND s.phase IN ('grace','finalized') AND NOT s.continuity_broken
            AND (SELECT count(*) FILTER (WHERE v.master_id IS NOT NULL AND v.master_id NOT IN ('','0'))=0 OR
                        bool_or(nullif(trim(v.destination),'') IS NOT NULL AND
                                (v.master_id IS NULL OR v.master_id IN ('','0')))
                 FROM neoermac_building_lineups l CROSS JOIN LATERAL (VALUES {slots}) v(destination,master_id)
                 WHERE l.gateway_id=gateway AND l.runout_key IN ({runouts}));
            RETURN NULL;
        END $body$""")
    connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS ermac_verify_lineup ON {quoted}.node_finalization_pilot_epochs")
    connection.exec_driver_sql(f"""CREATE CONSTRAINT TRIGGER ermac_verify_lineup AFTER INSERT OR UPDATE
        ON {quoted}.node_finalization_pilot_epochs DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (NEW.scope < 0) EXECUTE FUNCTION {quoted}.ermac_remember_lost_lineup()""")
