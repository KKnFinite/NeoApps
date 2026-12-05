"""Automatic main-branch release and read-only Render pre-deploy gate."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

import psycopg2
from psycopg2.extensions import parse_dsn
from sqlalchemy import event, text
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
LEDGER = "neoapps_release.receipts"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def revision(value):
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("Invalid release SHA")
    return value


def bootstrap_digest(sha):
    # Conservative dependency set: new helpers, dependencies and data are included
    # automatically. CSS/templates/docs-only changes need no schema/seed work.
    entries = git("ls-tree", "-r", "-z", sha).split(b"\0")
    digest = hashlib.sha256()
    for entry in filter(None, entries):
        path = entry.split(b"\t", 1)[1]
        if not path.startswith((b"app/static/", b"app/templates/", b"docs/", b"tests/", b".github/")):
            digest.update(entry + b"\0")
    return digest.hexdigest()


def target(dsn, login):
    from psycopg2.extensions import make_dsn
    config = parse_dsn(dsn)
    if (config.get("user") != login or config.get("dbname") != os.environ["RELEASE_DATABASE"]
            or not config.get("host") or "hostaddr" in config):
        raise ValueError("Unexpected release connection target")
    local = config["host"] in {"127.0.0.1", "localhost"} and config["dbname"].startswith("neoermac_test_")
    if not local and config.get("sslmode") != "verify-full":
        raise ValueError("A remote release connection requires verified TLS")
    return make_dsn(dsn, connect_timeout="5")


def verify_identity(cursor, expected):
    cursor.execute("SELECT current_user, session_user, current_database(), current_schema()")
    if cursor.fetchone() != (expected, expected, os.environ["RELEASE_DATABASE"], os.environ["RELEASE_SCHEMA"]):
        raise ValueError("Unexpected database identity or schema")


def check_reader(cursor):
    writer, migrator = os.environ["RELEASE_WRITER"], os.environ["RELEASE_MIGRATOR"]
    cursor.execute("""SELECT n.nspowner = m.oid AND c.relowner = m.oid AND c.relkind = 'r'
        AND NOT pg_has_role(w.oid, m.oid, 'MEMBER')
        AND NOT EXISTS (SELECT FROM pg_roles p WHERE pg_has_role(w.oid,p.oid,'MEMBER')
            AND (p.rolsuper OR p.rolcreaterole OR p.rolcreatedb OR p.rolbypassrls OR p.rolreplication
                 OR has_schema_privilege(p.oid,n.oid,'CREATE')
                 OR has_schema_privilege(p.oid,current_schema(),'CREATE')
                 OR has_table_privilege(p.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
                 OR has_any_column_privilege(p.oid,c.oid,'INSERT,UPDATE,REFERENCES')))
        AND has_table_privilege(w.oid,c.oid,'SELECT')
        FROM pg_roles w, pg_roles m, pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
        WHERE w.rolname=%s AND m.rolname=%s AND c.oid='neoapps_release.receipts'::regclass""",
        (writer, migrator))
    if cursor.fetchone() != (True,):
        raise ValueError("Unsafe release ledger or runtime identity")


def verify():
    if any(os.getenv(key) for key in ("MIGRATION_DATABASE_URL", "BOOTSTRAP_ADMIN_PASSWORD", "DEPLOYMENT_DATABASE_URL")):
        raise ValueError("Privileged credential present in runtime environment")
    sha = revision(os.environ["RENDER_GIT_COMMIT"])
    writer = os.environ["RELEASE_WRITER"]
    conn = psycopg2.connect(target(os.environ["DATABASE_URL"], writer))
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout='10s'")
            verify_identity(cursor, writer)
            check_reader(cursor)
            cursor.execute(f"SELECT sha FROM {LEDGER} ORDER BY sequence DESC LIMIT 1")
            if cursor.fetchone() != (sha,):
                raise ValueError("Missing or superseded release receipt")
    finally:
        conn.close()


def migrate_existing(connection, app):
    from app.extensions import db
    from app.models import Gateway, User
    from app.services.database_bootstrap import _bootstrap_database_once

    # An isolated CLI app, never a serving process. Both ORM commits and explicit
    # schema operations use the outer release transaction on this connection.
    original = db.engines[None]
    db.engines[None] = connection

    def premature_end(_connection):
        raise RuntimeError("Bootstrap attempted to end the enclosing release transaction")

    event.listen(connection, "commit", premature_end)
    event.listen(connection, "rollback", premature_end)
    try:
        # These checks precede schema sync. Hydrating a current ORM object here
        # would require columns that this very release may need to add.
        app.config["DEFAULT_GATEWAY_NAME"] = db.session.query(Gateway.name).filter_by(
            code=app.config["DEFAULT_GATEWAY_CODE"]).with_for_update().one().name
        user = db.session.query(User.username, User.email).filter_by(
            username=os.environ["BOOTSTRAP_ADMIN_USERNAME"], email=os.environ["BOOTSTRAP_ADMIN_EMAIL"],
            is_active=True, role="grandmaster").with_for_update().one()
        _bootstrap_database_once(app, user.username, user.email, None, False)
    finally:
        try:
            db.session.remove()
        finally:
            db.engines[None] = original
            event.remove(connection, "commit", premature_end)
            event.remove(connection, "rollback", premature_end)


def apply(sha, digest, app):
    from app.extensions import db
    from scripts.neoermac_database_roles import prepare, configure_login, reviewed_grants, PILOT_ARCHIVE

    with app.app_context(), db.engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout='45s'")
        with connection.connection.cursor() as cursor:
            verify_identity(cursor, os.environ["RELEASE_MIGRATOR"])
            check_reader(cursor)
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(87002171)")
        previous = connection.execute(text(f"SELECT sha, digest FROM {LEDGER} ORDER BY sequence DESC LIMIT 1")).first()
        if previous:
            git("merge-base", "--is-ancestor", revision(previous.sha), sha)
            if previous.sha == sha:
                if previous.digest != digest:
                    raise ValueError("Release digest changed for the same commit")
                return "already verified"
        changed = not previous or previous.digest != digest
        if changed:
            migrate_existing(connection, app)
            # Normal releases never install or activate the pilot. For an already
            # commissioned policy, reconcile only the reviewed manifest.
            if connection.scalar(text("SELECT to_regprocedure('ermac_writer_policy()')")):
                group = connection.scalar(text("SELECT ermac_writer_policy()"))
                if group:
                    writer, archive = os.environ["RELEASE_WRITER"], os.environ["RELEASE_ARCHIVER"]
                    if group != os.environ["RELEASE_COORDINATOR"]:
                        raise ValueError("Unexpected coordinator binding")
                    tables, columns = reviewed_grants()
                    if set(db.metadata.tables) - tables.keys():
                        raise ValueError("Missing operational grant disposition for a mapped table")
                    schema = os.environ["RELEASE_SCHEMA"]
                    configure_login(connection, schema, writer, tables, columns, apply=True)
                    configure_login(connection, schema, archive, PILOT_ARCHIVE, {}, apply=True)
                    prepare(connection, writer, archive, group)
        connection.execute(text(f"INSERT INTO {LEDGER} (sha,digest,migrated) VALUES (:sha,:digest,:changed)"),
                           dict(sha=sha, digest=digest, changed=changed))
    return "bootstrap verified" if changed else "schema reused"


def migrate():
    if (os.environ["GITHUB_REPOSITORY"] != "KKnFinite/NeoApps" or os.environ["GITHUB_EVENT_NAME"] != "push"
            or os.environ["GITHUB_REF"] != "refs/heads/main"):
        raise ValueError("Main push required")
    sha = revision(os.environ["GITHUB_SHA"])
    if git("rev-parse", "HEAD").decode().strip() != sha or git("status", "--porcelain"):
        raise ValueError("Exact clean checkout required")
    dsn = os.environ["MIGRATION_DATABASE_URL"]
    target(dsn, os.environ["RELEASE_MIGRATOR"])
    if not os.environ.get("DEFAULT_GATEWAY_CODE"):
        raise ValueError("Pin the existing bootstrap gateway")
    from app import create_app
    config = type("ReleaseConfig", (), dict(SECRET_KEY=secrets.token_urlsafe(48),
        SQLALCHEMY_DATABASE_URI=dsn, SQLALCHEMY_ENGINE_OPTIONS={"poolclass": NullPool,
                                                               "connect_args": {"connect_timeout": 5}}))
    return apply(sha, bootstrap_digest(sha), create_app(config, auto_bootstrap=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("migrate", "verify"))
    action = parser.parse_args().action
    try:
        outcome = verify() if action == "verify" else migrate()
    except Exception as error:
        # SQL errors may contain operational records, SQL parameters or endpoints.
        sys.exit(f"Database release {action} failed ({type(error).__name__}).")
    print(outcome or "Verified exact release receipt with the operational login.")
