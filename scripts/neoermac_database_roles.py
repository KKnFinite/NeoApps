"""Prepare and verify #87 database capabilities inside a DBA-owned transaction.

This module does not create, rotate, or authenticate production credentials and
is not imported by Render bootstrap. A caller must explicitly pass apply=True.
"""

import json
from pathlib import Path

from sqlalchemy import text

from app.services.data_delivery_settings import DELIVERY_SETTINGS
from app.services.node_finalization import AUDIT, CAPSULE, EPOCH, SETTINGS, STATE
from app.services.neoermac_publication_fence import bind_coordinator


OPERATIONS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE"})
# Direct invoker calls, including functions invoked by table triggers and indexes.
# Trigger entry points themselves need no EXECUTE grant on the runtime login.
WRITER_FUNCTIONS = {
    "ermac_writer_policy()": "name",
    "ermac_publication_stamp(integer,integer)": "text",
    "neo_mission_flight_key(text)": "text",
    "neoscorpion_row_pending(text)": "boolean",
    "staffing_employee_id_key(text)": "text",
}
ARCHIVE_READS = frozenset({
    "gateway_sort_matrix", "gateways", "sort_timeline_settings", "sort_timeline_sort_settings",
    "sort_date_operations", "sort_date_missions", "sort_date_parking_assignments",
    "sort_date_google_mission_links", "sort_date_tail_states", "master_flight_schedules",
    "neoermac_building_lineups", "neoermac_door_pulls", "neoermac_uld_requests",
    "neosektor_uld_on_the_way_events", "neorain_mission_overrides",
})
PILOT_WRITER = {
    STATE.name: {"SELECT", "INSERT", "UPDATE"}, EPOCH.name: {"SELECT"},
    AUDIT.name: {"SELECT", "INSERT"}, CAPSULE.name: {"SELECT"},
    SETTINGS.name: {"SELECT", "INSERT", "UPDATE"},
    DELIVERY_SETTINGS.name: {"SELECT", "INSERT", "UPDATE"},
}
PILOT_ARCHIVE = {
    **{name: {"SELECT"} for name in ARCHIVE_READS},
    STATE.name: {"SELECT", "INSERT", "UPDATE"}, EPOCH.name: {"SELECT"},
    SETTINGS.name: {"SELECT"}, AUDIT.name: {"INSERT"}, CAPSULE.name: {"INSERT"},
}


def reviewed_grants():
    from app.extensions import db
    from app import models  # Register the complete application metadata before checking its disposition.

    directory = Path(__file__).parent
    tables = json.loads((directory / "neoermac_runtime_grants.json").read_text())
    columns = json.loads((directory / "neoermac_runtime_update_columns.json").read_text())
    if set(tables) != set(db.metadata.tables) or set(columns) - tables.keys():
        raise ValueError("Every mapped application relation requires a reviewed operational disposition")
    return ({name: set(grants.split()) for name, grants in tables.items()} | PILOT_WRITER,
            {name: frozenset(fields.split()) for name, fields in columns.items()})


def check_login(connection, schema, role):
    valid = connection.scalar(text("""
        SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
            AND NOT has_database_privilege(oid, current_database(), 'CREATE')
            AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspowner=r.oid
                             OR has_schema_privilege(r.oid, pg_namespace.oid, 'CREATE'))
            AND NOT EXISTS (SELECT FROM pg_shdepend WHERE refclassid='pg_authid'::regclass
                             AND refobjid=r.oid AND deptype='o')
            AND NOT EXISTS (SELECT FROM pg_proc p WHERE p.prosecdef
                             AND has_function_privilege(r.oid, p.oid, 'EXECUTE')
                             AND p.pronamespace = to_regnamespace(:schema))
        FROM pg_roles r WHERE rolname=:role
    """), {"schema": schema, "role": role})
    if valid is not True:
        raise ValueError("Commissioning requires a non-owning login without elevated database privileges")


def configure_functions(connection, schema, role, functions, *, apply, require_all):
    quote = connection.dialect.identifier_preparer.quote_identifier
    # Extension objects belong to their extension. The application's trigger
    # entry points execute through their bound triggers, not as direct SQL calls.
    routines = set(connection.scalars(text("""
        SELECT p.proname || '(' || replace(oidvectortypes(p.proargtypes), ', ', ',') || ')'
          FROM pg_proc p WHERE p.pronamespace=to_regnamespace(:schema)
           AND NOT (p.prokind='f' AND p.prorettype='pg_catalog.trigger'::regtype)
           AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_proc'::regclass
               AND d.objid=p.oid AND d.deptype='e')
    """), {"schema": schema}))
    unknown = routines - functions.keys()
    if unknown:
        raise ValueError("Unreviewed application routines: " + ", ".join(sorted(unknown)))
    for signature, result_type in functions.items():
        if WRITER_FUNCTIONS.get(signature) != result_type:
            raise ValueError("Unreviewed executable function")
        name, args = signature.split("(", 1)
        qualified = f"{quote(schema)}.{quote(name)}({args}"
        params = {"function": qualified, "role": role}
        row = connection.execute(text("""
            SELECT p.prosecdef, p.prokind, p.prorettype::regtype::text,
                   has_function_privilege(:role,p.oid,'EXECUTE'),
                   has_function_privilege(:role,p.oid,'EXECUTE WITH GRANT OPTION')
              FROM pg_proc p WHERE p.oid=to_regprocedure(:function)
        """), params).one_or_none()
        if row is None and not require_all:
            continue  # Some isolated node fixtures install only that node's schema.
        if row is None or row[:3] != (False, "f", result_type) or row[4]:
            raise ValueError(f"Unexpected application function: {signature}")
        if not row[3]:
            if not apply:
                raise ValueError(f"Missing EXECUTE on {signature}")
            connection.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {qualified} TO {quote(role)}")


def configure_login(connection, schema, role, grants, columns, *, apply=False,
                    functions=None, require_all_functions=True):
    check_login(connection, schema, role)
    quote = connection.dialect.identifier_preparer.quote_identifier
    prefix, principal = quote(schema), quote(role)
    params = {"schema": schema, "role": role}
    if any(actions - OPERATIONS for actions in grants.values()):
        raise ValueError("The reviewed manifest contains an unsupported privilege")
    if functions is not None:
        configure_functions(connection, schema, role, functions, apply=apply, require_all=require_all_functions)

    relations = {name: oid for name, oid in connection.execute(text("""
        SELECT c.relname, c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname=:schema AND c.relkind IN ('r','p','v','m','f')
    """), params)}
    if set(grants) - relations.keys():
        raise ValueError("Reviewed relations missing: " + ", ".join(sorted(set(grants) - relations.keys())))
    sequences = {sequence for sequence, table in connection.execute(text("""
        SELECT s.relname,t.relname FROM pg_depend d
        JOIN pg_class s ON s.oid=d.objid AND s.relkind='S'
        JOIN pg_class t ON t.oid=d.refobjid AND t.relnamespace=s.relnamespace
        JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass
          AND d.deptype IN ('a','i') AND n.nspname=:schema
    """), params) if "INSERT" in grants.get(table, ())}

    if apply:
        connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {prefix} TO {principal}")
        # Group only identical dispositions. Never use ALL TABLES or default privileges.
        groups = {}
        for table, actions in grants.items():
            if actions:
                groups.setdefault(tuple(sorted(actions)), []).append(f"{prefix}.{quote(table)}")
        for actions, tables in groups.items():
            connection.exec_driver_sql(f"GRANT {', '.join(actions)} ON {', '.join(tables)} TO {principal}")
        for table, names in columns.items():
            fields = ", ".join(quote(name) for name in sorted(names))
            connection.exec_driver_sql(f"GRANT UPDATE ({fields}) ON {prefix}.{quote(table)} TO {principal}")
        if sequences:
            targets = ", ".join(f"{prefix}.{quote(seq)}" for seq in sorted(sequences))
            connection.exec_driver_sql(f"GRANT USAGE ON SEQUENCE {targets} TO {principal}")
    if not connection.scalar(text("SELECT has_schema_privilege(:role,to_regnamespace(:schema),'USAGE')"), params):
        raise ValueError("Operational schema is inaccessible")

    for table, privilege, actual, delegable, any_column, column_delegable in connection.execute(text("""
        SELECT c.relname, p, has_table_privilege(:role,c.oid,p),
            has_table_privilege(:role,c.oid,p || ' WITH GRANT OPTION'),
            CASE WHEN p IN ('SELECT','INSERT','UPDATE','REFERENCES')
                 THEN has_any_column_privilege(:role,c.oid,p) ELSE false END,
            CASE WHEN p IN ('SELECT','INSERT','UPDATE','REFERENCES')
                 THEN has_any_column_privilege(:role,c.oid,p || ' WITH GRANT OPTION') ELSE false END
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','TRIGGER','REFERENCES'] ||
            CASE WHEN current_setting('server_version_num')::integer >= 170000
                 THEN ARRAY['MAINTAIN'] ELSE ARRAY[]::text[] END) p
        WHERE n.nspname=:schema AND c.relkind IN ('r','p','v','m','f')
    """), params):
        allowed = privilege in grants.get(table, ())
        if (actual != allowed or delegable or column_delegable
                or (any_column and not (allowed or (privilege == "UPDATE" and table in columns)))):
            raise ValueError(f"Unexpected effective privilege on {table}: {privilege}")
    if columns:
        updates = {table: set() for table in columns}
        for table, field in connection.execute(text("""
            SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
            WHERE c.relnamespace=to_regnamespace(:schema) AND c.relname=ANY(:tables)
              AND a.attnum>0 AND NOT a.attisdropped
              AND has_column_privilege(:role, a.attrelid, a.attnum, 'UPDATE')
        """), dict(params, tables=list(columns))):
            updates[table].add(field)
        for table, names in columns.items():
            if table not in relations or updates[table] != names:
                raise ValueError("Unexpected column privileges on " + table)
    for name, privilege, actual, delegable in connection.execute(text("""
        SELECT c.relname,p,has_sequence_privilege(:role,c.oid,p),
            has_sequence_privilege(:role,c.oid,p || ' WITH GRANT OPTION')
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN unnest(ARRAY['USAGE','SELECT','UPDATE']) p
        WHERE n.nspname=:schema AND c.relkind='S'
    """), params):
        if actual != (name in sequences and privilege == "USAGE") or delegable:
            raise ValueError(f"Unexpected effective sequence privilege on {name}: {privilege}")
    return {"relations": len(grants), "sequences": len(sequences)}


def configure_operational_login(connection, schema, writer, *, apply=False, require_all_functions=True):
    tables, columns = reviewed_grants()
    return configure_login(connection, schema, writer, tables, columns, apply=apply,
                           functions=WRITER_FUNCTIONS, require_all_functions=require_all_functions)


def prepare(connection, writer, archiver, coordinator, *, apply=False):
    """The application schema must already be installed and the named roles pre-created."""
    if len({writer, archiver, coordinator}) != 3:
        raise ValueError("The writer, archive login and non-login group must be distinct")
    schema = connection.scalar(text("SELECT current_schema()"))
    members = connection.execute(text("""
        SELECT pg_has_role(:writer,:coordinator,'MEMBER'), pg_has_role(:archive,:coordinator,'MEMBER'),
            pg_has_role(:writer,:archive,'MEMBER'), pg_has_role(:archive,:writer,'MEMBER')
    """), {"writer": writer, "archive": archiver, "coordinator": coordinator}).one()
    if tuple(members) != (True, False, False, False):
        raise ValueError("Unreviewed Ermac writer or archiver membership")
    memberships = set(connection.execute(text("""
        SELECT child.rolname, parent.rolname, m.admin_option
        FROM pg_auth_members m JOIN pg_roles child ON child.oid=m.member
        JOIN pg_roles parent ON parent.oid=m.roleid
        WHERE child.rolname IN (:writer, :archive, :coordinator)
    """), {"writer": writer, "archive": archiver, "coordinator": coordinator}).tuples())
    if memberships != {(writer, coordinator, False)}:
        raise ValueError("An Ermac principal has a role grant outside the reviewed group")
    writer_receipt = configure_operational_login(connection, schema, writer, apply=apply)
    archive_receipt = configure_login(connection, schema, archiver, PILOT_ARCHIVE, {}, apply=apply)
    if apply:
        bind_coordinator(connection, coordinator)
    if connection.scalar(text("SELECT ermac_writer_policy()")) != coordinator:
        raise ValueError("The reviewed coordinator group is not bound")
    return {"writer": writer_receipt, "archive": archive_receipt}
