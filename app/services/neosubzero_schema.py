from sqlalchemy import inspect, text

from app.extensions import db
from app.models.neosubzero_ucc_assignment import UCC_CREW_SLOT_RULE
from app.models import (
    NeoSubZeroDepartureDeiceEvent,
    NeoSubZeroCalloutAssignment,
    NeoSubZeroUccAssignment,
    NeoSubZeroUccTruckAssignment,
    NeoSubZeroTruck,
    NeoSubZeroPretreatState,
    NeoSubZeroSprayRecord,
    NeoSubZeroSetting,
    NeoSubZeroUserPreference,
    StaffingPersonQualification,
    NeoSubZeroOperationContext,
    NeoSubZeroAuditEntry,
    NeoSubZeroArchiveDelivery,
    FrostDocument,
    FrostDocumentAudit,
    FrostHistoryTask,
    FrostModelArtifact,
    FrostModelRelease,
)

LOCK_KEY = 7_483_327_341_930
NEOSUBZERO_OPTIONAL_COLUMNS = {
    NeoSubZeroTruck.__tablename__: {"archived_at_utc": "TIMESTAMP"},
    StaffingPersonQualification.__tablename__: {"change_history": "JSON"},
    NeoSubZeroUserPreference.__tablename__: {
        "frost_risk_explanations_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
        "operations_mode": "VARCHAR(16)",
        "operations_layout": "VARCHAR(16)",
        "operations_ramp": "VARCHAR(24)",
        "operations_sort_id": "INTEGER",
    },
    NeoSubZeroDepartureDeiceEvent.__tablename__: {
        "reset_at_utc": "TIMESTAMP",
        "reason_for_application": "VARCHAR(120)",
        "ucc_queue_order": "INTEGER",
        "ucc_queue_history": "TEXT",
        "flight_number_snapshot": "VARCHAR(32)",
        "cleared_at_utc": "TIMESTAMP",
        "clear_outcome": "VARCHAR(32)",
        "radio_state": "VARCHAR(16)",
        "radio_completed_at_utc": "TIMESTAMP",
        "radio_completed_by_user_id": "INTEGER REFERENCES users(id)",
        "pass_evidence": "JSON",
    },
    NeoSubZeroPretreatState.__tablename__: {
        "pass2_plan": "VARCHAR(16)",
        "reason_for_application": "VARCHAR(120)",
        "original_mission_id": "INTEGER REFERENCES sort_date_missions(id)",
        "flight_number_snapshot": "VARCHAR(32)",
        "pass_evidence": "JSON",
    },
    NeoSubZeroSprayRecord.__tablename__: {
        "pretreat_state_id": "INTEGER REFERENCES neosubzero_pretreat_states(id)",
        "tail_number_snapshot": "VARCHAR(32)",
        "flight_number_snapshot": "VARCHAR(32)",
        "timezone_snapshot": "VARCHAR(64)",
        "ramp_snapshot": "VARCHAR(16)",
        "parking_snapshot": "VARCHAR(32)",
        "official_at_utc": "TIMESTAMP",
        "participation_selected": "BOOLEAN NOT NULL DEFAULT TRUE",
        "crew_override": "BOOLEAN NOT NULL DEFAULT FALSE",
        "excluded_at_utc": "TIMESTAMP",
    },
}
NEOSUBZERO_TABLES = (
    NeoSubZeroPretreatState.__table__,
    NeoSubZeroDepartureDeiceEvent.__table__,
    NeoSubZeroSetting.__table__,
    StaffingPersonQualification.__table__,
    NeoSubZeroCalloutAssignment.__table__,
    NeoSubZeroUccAssignment.__table__,
    NeoSubZeroUccTruckAssignment.__table__,
    NeoSubZeroTruck.__table__,
    NeoSubZeroSprayRecord.__table__,
    NeoSubZeroUserPreference.__table__,
    NeoSubZeroOperationContext.__table__,
    NeoSubZeroAuditEntry.__table__,
    NeoSubZeroArchiveDelivery.__table__,
    FrostDocument.__table__,
    FrostDocumentAudit.__table__,
    FrostHistoryTask.__table__,
    FrostModelArtifact.__table__,
    FrostModelRelease.__table__,
)



def _missing_tables(connection):
    inspector = inspect(connection)
    return tuple(table for table in NEOSUBZERO_TABLES if not inspector.has_table(table.name))


def _missing_optional_columns(connection):
    inspector = inspect(connection)
    missing = []
    for table_name, optional_columns in NEOSUBZERO_OPTIONAL_COLUMNS.items():
        if not inspector.has_table(table_name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        missing.extend(
            (table_name, column_name, column_type)
            for column_name, column_type in optional_columns.items()
            if column_name not in existing
        )
    return tuple(missing)



def verify_neosubzero_schema_contract(connection):
    """Fail a pre-deploy bootstrap if the live SubZero model columns are absent."""
    inspector = inspect(connection)
    if not inspector.has_table(NeoSubZeroTruck.__tablename__) or set(NeoSubZeroTruck.__table__.columns.keys()) - {column['name'] for column in inspector.get_columns(NeoSubZeroTruck.__tablename__)}:
        raise RuntimeError('NeoSubZero permanent truck registry schema is missing.')
    for table in (NeoSubZeroOperationContext.__table__,NeoSubZeroAuditEntry.__table__,NeoSubZeroArchiveDelivery.__table__,FrostDocument.__table__,FrostDocumentAudit.__table__,FrostHistoryTask.__table__,FrostModelArtifact.__table__,FrostModelRelease.__table__):
        if not inspector.has_table(table.name) or set(table.columns.keys()) - {column['name'] for column in inspector.get_columns(table.name)}:
            raise RuntimeError('NeoSubZero schema missing required table/columns: '+table.name)
    for table_name, required_columns in NEOSUBZERO_OPTIONAL_COLUMNS.items():
        if not inspector.has_table(table_name):
            raise RuntimeError(f"NeoSubZero schema missing table: {table_name}")
        available = {column["name"] for column in inspector.get_columns(table_name)}
        missing = sorted(set(required_columns) - available)
        if missing:
            raise RuntimeError(
                f"NeoSubZero schema missing columns in {table_name}: "
                + ", ".join(missing)
            )
    from app.services.neosubzero_release2_schema import verify_release2_contract
    verify_release2_contract(connection)
    _verify_ucc_early_out(connection)
    if not _has_ucc_marshaller_slot(inspector):
        raise RuntimeError("NeoSubZero UCC Marshaller slot constraint is missing.")
    from app.services.frost_schema import verify
    verify(connection)


def _verify_ucc_early_out(connection):
    inspector = inspect(connection)
    for table, name in (
        ("neosubzero_ucc_assignments", "ck_neosubzero_ucc_assignment_ramp"),
        ("neosubzero_ucc_truck_assignments", "ck_neosubzero_ucc_truck_ramp"),
    ):
        if not any(check["name"] == name and "Early Out" in check["sqltext"]
                   for check in inspector.get_check_constraints(table)):
            raise RuntimeError("NeoSubZero UCC Early Out slot constraint is missing.")
    table = "neosubzero_ucc_assignments"
    indexes = {index["name"] for index in inspector.get_indexes(table) if index["unique"]}
    required = {"uq_neosubzero_ucc_regular_person", "uq_neosubzero_ucc_early_out_person"}
    if not required <= indexes or any(
        constraint["name"] == "uq_neosubzero_ucc_operation_person"
        for constraint in inspector.get_unique_constraints(table)
    ):
        raise RuntimeError("NeoSubZero UCC staffing uniqueness requires upgrade.")


def _upgrade_ucc_early_out(connection):
    try:
        _verify_ucc_early_out(connection)
        return
    except RuntimeError:
        pass
    rule = "CHECK (ramp IN ('Remote', 'Alpha', 'Bravo', 'Charlie', 'Delta', 'Echo', 'Early Out'))"
    for table, name in (
        ("neosubzero_ucc_assignments", "ck_neosubzero_ucc_assignment_ramp"),
        ("neosubzero_ucc_truck_assignments", "ck_neosubzero_ucc_truck_ramp"),
    ):
        connection.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}, ADD CONSTRAINT {name} {rule}"))
    connection.execute(text("""CREATE UNIQUE INDEX IF NOT EXISTS uq_neosubzero_ucc_regular_person
        ON neosubzero_ucc_assignments (sort_date_operation_id, person_id) WHERE ramp <> 'Early Out'"""))
    connection.execute(text("""CREATE UNIQUE INDEX IF NOT EXISTS uq_neosubzero_ucc_early_out_person
        ON neosubzero_ucc_assignments (sort_date_operation_id, person_id) WHERE ramp = 'Early Out'"""))
    connection.execute(text("ALTER TABLE neosubzero_ucc_assignments DROP CONSTRAINT IF EXISTS uq_neosubzero_ucc_operation_person"))
    _verify_ucc_early_out(connection)


def _has_ucc_marshaller_slot(inspector):
    checks = inspector.get_check_constraints(NeoSubZeroUccAssignment.__tablename__)
    names = {check["name"] for check in checks}
    return ("ck_neosubzero_ucc_assignment_slot" in names
            and not names.intersection({"ck_neosubzero_ucc_assignment_position", "ck_neosubzero_ucc_assignment_role"}))


def upgrade_ucc_staffing_slots(connection):
    _upgrade_ucc_early_out(connection)
    if _has_ucc_marshaller_slot(inspect(connection)):
        return
    connection.execute(text(
        "ALTER TABLE neosubzero_ucc_assignments "
        "DROP CONSTRAINT IF EXISTS ck_neosubzero_ucc_assignment_position, "
        "DROP CONSTRAINT IF EXISTS ck_neosubzero_ucc_assignment_role, "
        f"ADD CONSTRAINT ck_neosubzero_ucc_assignment_slot CHECK ({UCC_CREW_SLOT_RULE})"
    ))


def sync_sqlite_ucc_early_out():
    """Preserve existing local rows while updating SQLite's inline constraints."""
    from app.services.neosubzero_release2_schema import _sqlite_rebuild

    connection = db.session.connection()
    tables = ("neosubzero_ucc_assignments", "neosubzero_ucc_truck_assignments")
    inspector = inspect(connection)
    if not all(inspector.has_table(table) for table in tables):
        return
    legacy_tables = [
        table for table in tables
        if any("Early Out" not in check["sqltext"] for check in inspector.get_check_constraints(table)
               if check["name"] in {"ck_neosubzero_ucc_assignment_ramp", "ck_neosubzero_ucc_truck_ramp"})
    ]
    if tables[0] not in legacy_tables and not _has_ucc_marshaller_slot(inspector):
        legacy_tables.append(tables[0])
    if legacy_tables:
        db.session.commit()
        _sqlite_rebuild(legacy_tables)
        connection = db.session.connection()
    for name, condition in (("regular", "<>"), ("early_out", "=")):
        connection.execute(text(f"""CREATE UNIQUE INDEX IF NOT EXISTS uq_neosubzero_ucc_{name}_person
            ON neosubzero_ucc_assignments (sort_date_operation_id, person_id) WHERE ramp {condition} 'Early Out'"""))
    _verify_ucc_early_out(connection)


def ensure_neosubzero_pretreat_table(app):
    uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", "")).lower()
    if app.config.get("TESTING") or not uri.startswith(("postgresql:", "postgresql+", "postgres:", "postgres+")):
        return False
    with app.app_context():
        try:
            with db.engine.connect() as read_connection:
                if (
                    not _missing_tables(read_connection)
                    and not _missing_optional_columns(read_connection)
                ):
                    try:
                        verify_neosubzero_schema_contract(read_connection)
                        return True
                    except RuntimeError:
                        pass  # Columns alone are not the Release 2 constraint contract.
            connection = db.session.connection()
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
            missing = _missing_tables(connection)
            if missing:
                for table in missing:
                    table.create(bind=connection, checkfirst=False)
            missing_columns = _missing_optional_columns(connection)
            for table_name, column_name, column_type in missing_columns:
                connection.execute(
                    text(
                        f"ALTER TABLE {table_name} "
                        f"ADD COLUMN {column_name} {column_type}"
                    )
                )
            upgrade_ucc_staffing_slots(connection)
            db.session.commit()
            from app.services.neosubzero_release2_schema import sync_release2_schema
            sync_release2_schema()
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
    return True
