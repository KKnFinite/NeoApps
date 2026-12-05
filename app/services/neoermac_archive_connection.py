"""Dedicated identity for guarded Ermac final-capsule transactions."""

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool


def configure_archive_connection(app):
    archive = app.config.get("NEOERMAC_ARCHIVE_DATABASE_URL")
    expected_role = app.config.get("NEOERMAC_ARCHIVE_DATABASE_ROLE")
    app.config["NEOERMAC_REQUIRE_ARCHIVE_IDENTITY"] = (
        app.config.get("NEOAPPS_ENV") in {"production", "prod"} or bool(archive or expected_role)
    )
    if not archive or not expected_role:
        return
    try:
        primary = make_url(app.config["SQLALCHEMY_DATABASE_URI"])
        archive = make_url(archive)
    except (ArgumentError, TypeError, ValueError):
        raise ValueError("Invalid Ermac archive connection configuration") from None
    if (archive.get_backend_name() != "postgresql"
            or (archive.host, archive.port, archive.database) != (primary.host, primary.port, primary.database)
            or archive.username != expected_role or archive.username == primary.username):
        raise ValueError("Ermac archive must use a separate login on the operational database")
    # Engine creation is lazy. NullPool releases the connection immediately
    # after each bounded capture instead of holding Neon awake with a second pool.
    engine_args = app.config.get("SQLALCHEMY_ENGINE_OPTIONS", {}).get("connect_args", {})
    archive_engine = create_engine(archive, poolclass=NullPool, hide_parameters=True,
                                   connect_args={"connect_timeout": 5, **engine_args})

    @event.listens_for(archive_engine, "connect")
    def check_identity(connection, _):
        with connection.cursor() as cursor:
            cursor.execute("""SELECT session_user, current_user,
                NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
                FROM pg_roles WHERE rolname = current_user""")
            if cursor.fetchone() != (expected_role, expected_role, True):
                raise RuntimeError("Unexpected Ermac archive database identity")
        connection.rollback()

    app.extensions["ermac_archive_engine"] = archive_engine
