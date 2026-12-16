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


def _presentation(path):
    return (path.startswith((b"tests/", b"docs/"))
            or path.startswith(b"app/templates/") and path.endswith(b".html")
            or path.startswith(b"app/static/") and path.endswith((b".css", b".js"))
            or path == b"app/static/css/sequence.json")


def bootstrap_digest(sha):
    # Keep full Git object identity (including mode and path) for all other inputs.
    # Changing this contract forces one protected bootstrap on adoption.
    digest = hashlib.sha256(b"neoapps-release-v2\0")
    for entry in git("ls-tree", "-r", "-z", sha).split(b"\0"):
        if entry:
            path = entry.split(b"\t", 1)[1]
            if not (entry.startswith(b"100644 blob ") and _presentation(path)):
                digest.update(entry + b"\0")
    return digest.hexdigest()


def runtime_change_only(previous, sha):
    """Prove a narrow request-only edit against the actual last committed receipt."""
    from scripts.release_ci import presentation_function_changes

    # No folder-wide Python exemptions. Changes to imports, decorators, signatures,
    # new call targets, models, permissions, helpers and dependencies default to sync.
    allowed = {
        "app/services/arrival_variance.py": {"arrival_variance_minutes", "overnight_arrival_sta", "utc_instant"},
        "app/services/neosubzero_operations.py": {"departure_presentation", "outbound_quick_actions"},
        "app/neonodes/neoraiden/routes.py": {"index", "state", "_board", "_revision"},
        "app/neonodes/neoermac/routes.py": {"door_view_state", "view_outbound_state"},
        "app/neonodes/neoscorpion/routes.py": {"fuel_dispatch_revision", "fuel_dispatch_live_panel"},
        "app/services/neoscorpion_dispatch_fragments.py": {"template_context", "panel_content"},
    }
    if Path.cwd().resolve() != ROOT or bootstrap_digest(previous.sha) != previous.digest:
        return False
    changes = git("diff", "--no-renames", "--raw", "-z", previous.sha, sha, "--").split(b"\0")
    reviewed = False
    for info, path in zip(changes[:-1:2], changes[1::2], strict=True):
        old_mode, new_mode, _, _, status = info.split()
        if _presentation(path) and old_mode in (b":100644", b":000000") and new_mode in (b"100644", b"000000"):
            continue
        if (old_mode, new_mode, status) != (b":100644", b"100644", b"M"):
            return False
        name = path.decode("utf-8")
        if name not in allowed or not presentation_function_changes(previous.sha, sha, name, allowed[name]):
            return False
        reviewed = True
    return reviewed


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


def verify_bootstrap_inputs(connection, app, *, lock=False):
    from app.models import Gateway, User
    from sqlalchemy import select, true

    # Only retained columns are available before an upgrade. Read both identities
    # from one snapshot. A pin is the row identity AND its bootstrap attributes.
    query = (select(Gateway.id.label("gateway_id"), Gateway.code, Gateway.name, Gateway.is_active,
                    User.id.label("admin_id"), User.username, User.email)
             .select_from(Gateway).join(User, true())
             .where(Gateway.code == app.config["DEFAULT_GATEWAY_CODE"],
                    User.username == os.environ["BOOTSTRAP_ADMIN_USERNAME"],
                    User.email == os.environ["BOOTSTRAP_ADMIN_EMAIL"],
                    User.is_active.is_(True), User.role == "grandmaster"))
    if lock:
        # Stabilize both rows through commit. An operator already writing wins:
        # abort this release rather than queue behind them holding another lock.
        query = query.with_for_update(read=True, nowait=True)
    return connection.execute(query).one()


def migrate_existing(connection, app):
    from app.extensions import db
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
        retained = verify_bootstrap_inputs(connection, app)
        # Existing installations own the Gateway name. Never reapply an earlier
        # name over an edit made while schema reflection was in progress.
        saved_name = app.config.pop("DEFAULT_GATEWAY_NAME", None)
        try:
            _bootstrap_database_once(app, retained.username, retained.email, None, False, retained=retained)
        finally:
            if saved_name is not None:
                app.config["DEFAULT_GATEWAY_NAME"] = saved_name
        return retained
    finally:
        try:
            db.session.remove()
        finally:
            db.engines[None] = original
            event.remove(connection, "commit", premature_end)
            event.remove(connection, "rollback", premature_end)


def apply(sha, digest, app):
    from app.extensions import db
    from scripts.neoermac_database_roles import prepare, configure_login, configure_operational_login, PILOT_ARCHIVE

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
        migrate_schema = changed and not (previous and runtime_change_only(previous, sha))
        if migrate_schema:
            retained = migrate_existing(connection, app)
        elif changed:
            verify_bootstrap_inputs(connection, app)
        if changed:
            # Normal releases never install or activate the pilot. For an already
            # commissioned policy, reconcile only the reviewed manifest.
            if connection.scalar(text("SELECT to_regprocedure('ermac_writer_policy()')")):
                group = connection.scalar(text("SELECT ermac_writer_policy()"))
                if group:
                    writer, archive = os.environ["RELEASE_WRITER"], os.environ["RELEASE_ARCHIVER"]
                    if group != os.environ["RELEASE_COORDINATOR"]:
                        raise ValueError("Unexpected coordinator binding")
                    schema = os.environ["RELEASE_SCHEMA"]
                    if migrate_schema:
                        configure_operational_login(connection, schema, writer, apply=True)
                        configure_login(connection, schema, archive, PILOT_ARCHIVE, {}, apply=True)
                    # Recheck both effective manifests even for reviewed Python-only changes.
                    prepare(connection, writer, archive, group)
        # No operational row lock across schema/seed work or role verification.
        # A change of binding (including replacement with a new ID) rolls all of
        # that work back. Keep ONLY the receipt and commit after the final check.
        if migrate_schema and verify_bootstrap_inputs(connection, app, lock=True) != retained:
            raise ValueError("Bootstrap identity changed during synchronization")
        connection.execute(text(f"INSERT INTO {LEDGER} (sha,digest,migrated) VALUES (:sha,:digest,:changed)"),
                           dict(sha=sha, digest=digest, changed=migrate_schema))
    return "bootstrap verified" if migrate_schema else "schema reused"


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
