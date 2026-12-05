"""Opt-in commissioning exercises using disposable PostgreSQL, no provider I/O."""

from datetime import timedelta, timezone
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app.extensions import db
from app.models import AccountSecurityEvent, Gateway, SortDateMission, SortDateOperation
from app.services.data_delivery_settings import DEFAULT_REBUILD_SECONDS, rebuild_setting
from app.services.neoermac_archive_connection import configure_archive_connection
from app.services.neoermac_deadline_handoff import DeadlinePeers
from app.services.neoermac_snapshot_pilot import deadline_callback, open_physical_window, qualification, utc_interval
from app.services.node_finalization import AUDIT, CAPSULE, STATE, current_state
from scripts.neoermac_database_roles import prepare, reviewed_grants, WRITER_FUNCTIONS
from tests.test_neoermac_snapshot_pilot import OPEN, URI, disposable_fixture, make_app, set_session


SETTINGS_PATH = "/motherbrain/system-settings/data-delivery"


@unittest.skipUnless(URI, "Requires disposable loopback PostgreSQL")
class DataDeliverySettingsTest(unittest.TestCase):
    def test_dark_settings_survive_migration_without_a_pilot_query(self):
        with disposable_fixture(install_pilot=False) as (app, _, _, _):
            client = app.test_client()
            set_session(app, client)
            requests = []
            with app.app_context():
                engine = db.engine
            def inspect_sql(_connection, _cursor, statement, *args):
                if "node_finalization_pilot" in statement:
                    requests.append(statement)
            event.listen(engine, "before_cursor_execute", inspect_sql)
            try:
                page = client.get(SETTINGS_PATH)
                self.assertEqual(page.status_code, 200)
                self.assertIn(b"Canonical direct reads", page.data)
                self.assertEqual(requests, [])
            finally:
                event.remove(engine, "before_cursor_execute", inspect_sql)

    def test_versioned_interval_and_unchanged_screen_cadence(self):
        with disposable_fixture(roles=("grandmaster", "master", "watcher")) as (app, _, directory, _):
            app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_SNAPSHOT_PILOT_DIR=directory,
                              WTF_CSRF_ENABLED=False, CSRF_PROTECT_TESTING=False)
            client = app.test_client()
            set_session(app, client)
            form = client.get(SETTINGS_PATH)
            self.assertEqual(form.status_code, 200)
            self.assertIn(b"Current setting", form.data)
            invalid = client.post(SETTINGS_PATH, data={"minimum_rebuild_seconds": "2", "version": "0"})
            self.assertEqual(invalid.status_code, 400)
            self.assertIn(b'id="rebuild-error"', invalid.data)
            saved = client.post(SETTINGS_PATH, data={"minimum_rebuild_seconds": "10", "version": "0"},
                                follow_redirects=True)
            self.assertEqual(saved.status_code, 200)
            self.assertIn(b"Snapshot rebuild interval saved.", saved.data)
            self.assertEqual(client.post(SETTINGS_PATH, data={
                "minimum_rebuild_seconds": "15", "version": "0"}).status_code, 409)
            with app.app_context():
                gateway = Gateway.query.one()
                self.assertEqual(rebuild_setting(gateway.id), (10, 1))
                self.assertEqual(rebuild_setting(gateway.id + 1), (DEFAULT_REBUILD_SECONDS, 0))
                self.assertEqual(AccountSecurityEvent.query.filter_by(action="data_delivery_rebuild_interval_changed").count(), 1)
            view_only = app.test_client()
            set_session(app, view_only, 1)
            self.assertEqual(view_only.post(SETTINGS_PATH, data={
                "minimum_rebuild_seconds": "15", "version": "1"}).status_code, 403)


@unittest.skipUnless(URI and sys.platform == "linux", "Requires disposable PostgreSQL and private Linux storage")
class CommissionedIdentityTest(unittest.TestCase):
    def test_operational_and_archive_roles_run_real_paths_with_distinct_connections(self):
        suffix = uuid4().hex
        writer, archive, coordinator = (f"writer_{suffix}", f"archive_{suffix}", f"coord_{suffix}")
        test_passwords = {role: uuid4().hex for role in (writer, archive)}
        admin = create_engine(URI)
        try:
            with disposable_fixture() as (app, operation_id, directory, schema):
                with admin.begin() as conn:
                    for role in (writer, archive):
                        conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %s",
                                             (test_passwords[role],))
                    conn.exec_driver_sql(f"CREATE ROLE {coordinator} NOLOGIN")
                    conn.exec_driver_sql(f"GRANT {coordinator} TO {writer}")
                now = OPEN.astimezone(timezone.utc).replace(tzinfo=None)
                with app.app_context():
                    from app.services.schema_sync import sync_database_schema
                    sync_database_schema(app)
                    operation = db.session.get(SortDateOperation, operation_id)
                    gateway = Gateway.query.one()
                    gateway_id = gateway.id
                    opening, closing = utc_interval(open_physical_window(gateway, operation))
                    db.session.execute(update(SortDateMission).where(SortDateMission.sort_date_operation_id == operation_id)
                                       .values(ramp_load_completed_at_utc=now - timedelta(minutes=20)))
                    row = dict(gateway_id=gateway_id, operation_id=operation_id, node="ermac",
                               phase="grace", generation=1, deadline=now - timedelta(seconds=1),
                               qualified_at=now - timedelta(minutes=15), opens_at=opening, closes_at=closing,
                               final_generation=None, evidence=qualification(gateway, operation))
                    db.session.execute(STATE.update().where(
                        STATE.c.operation_id == operation_id, STATE.c.node == "ermac").values(**row))
                    db.session.commit()
                    audit_count = db.session.scalar(select(func.count()).select_from(AUDIT))
                    db.session.remove()
                    with db.engine.begin() as conn:
                        grants, _ = reviewed_grants()
                        self.assertEqual(set(db.metadata.tables) - grants.keys(), set())
                        for signature in WRITER_FUNCTIONS:
                            conn.exec_driver_sql(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
                        applied = prepare(conn, writer, archive, coordinator, apply=True)
                        self.assertEqual(prepare(conn, writer, archive, coordinator), applied)
                        for signature in WRITER_FUNCTIONS:
                            self.assertTrue(conn.scalar(text("SELECT has_function_privilege(:role,:sig,'EXECUTE')"),
                                                        {"role": writer, "sig": signature}))
                        conn.exec_driver_sql(f"REVOKE EXECUTE ON FUNCTION ermac_publication_stamp(integer,integer) FROM {writer}")
                        with self.assertRaisesRegex(ValueError, "Missing EXECUTE"):
                            prepare(conn, writer, archive, coordinator)
                        prepare(conn, writer, archive, coordinator, apply=True)
                        with conn.begin_nested() as trial:
                            conn.exec_driver_sql("CREATE FUNCTION unreviewed_fixture() RETURNS integer LANGUAGE sql AS 'SELECT 1'")
                            with self.assertRaisesRegex(ValueError, "Unreviewed application routines"):
                                prepare(conn, writer, archive, coordinator)
                            trial.rollback()

                writer_url = make_url(URI).set(username=writer, password=test_passwords[writer])
                archive_url = make_url(URI).set(username=archive, password=test_passwords[archive])
                runtime = make_app(writer_url, schema, pilot=directory, commissioned=True)
                runtime.config.update(NEOERMAC_ARCHIVE_DATABASE_URL=archive_url,
                                      NEOERMAC_ARCHIVE_DATABASE_ROLE=archive)
                configure_archive_connection(runtime)
                (Path(directory) / ".snapshot-enabled").touch()
                peer = DeadlinePeers(runtime)
                peer.first_window(gateway_id, operation_id, (opening, closing))
                peer.confirm_commit(gateway_id, operation_id, 1, row["deadline"], row["deadline"])
                runtime.extensions["ermac_physical_admission"] = peer.admission
                client = runtime.test_client()
                set_session(runtime, client)

                # The writer can view every enabled node and perform ordinary work.
                for path in ("/accounts", "/neostaffing/people", "/neosektor/tunnel-conductor",
                             "/neoscorpion/fuel-dispatch", "/neosubzero/operations",
                             "/neoermac/view-outbound", "/neorain/inbound",
                             "/motherbrain", "/neoraiden"):
                    with self.subTest(path=path), patch("requests.sessions.Session.request",
                                                        side_effect=AssertionError("Provider I/O prohibited")):
                        self.assertEqual(client.get(path, follow_redirects=True).status_code, 200)

                for path, form, receipt in (
                    ("/neorain/settings", {"action": "save_ground_time_threshold", "ground_time_threshold_minutes": "50"},
                     b"GROUND TIME THRESHOLD SAVED."),
                    ("/neosubzero/settings", {"action": "save_fluids", "type_i_fluid_name": "Fluid One",
                      "type_i_concentration_percent": "55", "type_iv_fluid_name": "Fluid Four"},
                     b"DEICE FLUID SETTINGS SAVED."),
                    (SETTINGS_PATH, {"minimum_rebuild_seconds": "10", "version": "0"},
                     b"Snapshot rebuild interval saved."),
                ):
                    page = client.get(path)
                    token = re.search(rb'name="csrf-token" content="([^"]+)"', page.data).group(1).decode()
                    saved = client.post(path, data={**form, "csrf_token": token}, follow_redirects=True)
                    self.assertEqual(saved.status_code, 200, path)
                    self.assertIn(receipt, saved.data)

                writers_checked_out = []
                archive_checked_out = []
                with runtime.app_context():
                    self.assertEqual(db.session.scalar(text("SELECT session_user")), writer)
                    db.session.remove()
                    event.listen(db.engine, "checkout", lambda *_: writers_checked_out.append(1))
                    event.listen(runtime.extensions["ermac_archive_engine"], "checkout",
                                 lambda *_: archive_checked_out.append(1))
                    callback = deadline_callback(gateway_id, operation_id, row, expected_generation=1)
                from app.services import background_deadlines
                with patch.object(background_deadlines, "utcnow", return_value=now):
                    callback()
                    callback()
                self.assertEqual(writers_checked_out, [])
                self.assertEqual(len(archive_checked_out), 2)
                with app.app_context():
                    self.assertEqual(current_state(operation_id, "ermac")["phase"], "finalized")
                    self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 1)
                    self.assertEqual(db.session.scalar(select(func.count()).select_from(AUDIT)), audit_count + 1)

                # The authorized import applies an isolated source row under the actual
                # writer grants. No Google client is instantiated by this path.
                from app.services.google_motherbrain_live_missions import apply_google_motherbrain_live_rows
                with runtime.app_context():
                    result = apply_google_motherbrain_live_rows(
                        db.session.get(SortDateOperation, operation_id),
                        inbound_rows=[{"sheet_row": 4, "P": "8888", "Q": "N994UP", "R": "SDF",
                                       "T": "12/2 22:20", "U": "12/3 0:04", "W": "DEP"}], now=now,
                    )
                    self.assertEqual(result["applied_count"], 1, result)
                    db.session.commit()
                    self.assertEqual(SortDateMission.query.filter_by(
                        sort_date_operation_id=operation_id, flight_number="UPS8888", mission_type="arrival").count(), 1)
                    db.session.remove()

                with runtime.app_context():
                    engine = db.engine
                    archive_engine = runtime.extensions["ermac_archive_engine"]
                    for connection, sql in (
                        (engine, "INSERT INTO node_finalization_pilot_capsules DEFAULT VALUES"),
                        (engine, "UPDATE node_finalization_pilot_epochs SET revision=0"),
                        (engine, "CREATE TABLE forbidden_fixture (id integer)"),
                        (engine, "UPDATE sort_date_crew_assignments SET id=id WHERE false"),
                        (engine, "UPDATE fuel_vendor_companies SET name=name WHERE false"),
                        (engine, "DELETE FROM account_security_events WHERE false"),
                        (archive_engine, "SELECT * FROM users"),
                        (archive_engine, "UPDATE sort_date_missions SET departure_status='cancelled'"),
                        (archive_engine, "DELETE FROM node_finalization_pilot_capsules"),
                    ):
                        with self.subTest(sql=sql), self.assertRaises(DBAPIError) as denied, connection.begin() as conn:
                            conn.exec_driver_sql(sql)
                        self.assertEqual(denied.exception.orig.pgcode, "42501")
                    engine.dispose()
                    archive_engine.dispose()

                from app.services.neoermac_publication_fence import unbind_coordinator
                with app.app_context(), db.engine.begin() as conn:
                    with self.assertRaises(ValueError):
                        unbind_coordinator(conn, "wrong_group")
                    unbind_coordinator(conn, coordinator)
                    self.assertIsNone(conn.scalar(text("SELECT ermac_writer_policy()")))
                    self.assertEqual(conn.scalar(select(func.count()).select_from(CAPSULE)), 1)
                # An older canonical worker can resume against the additive schema.
                old = make_app(URI, schema, testing=False)
                old_client = old.test_client()
                set_session(old, old_client)
                self.assertEqual(old_client.get("/neoermac/view-outbound").status_code, 200)
                with old.app_context():
                    db.session.execute(update(SortDateMission).where(SortDateMission.sort_date_operation_id == operation_id)
                                       .values(ramp_load_completed_at_utc=None))
                    db.session.commit()
                    self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 1)
                    db.session.remove()
                    db.engine.dispose()
        finally:
            with admin.begin() as conn:
                for role in (writer, archive, coordinator):
                    conn.exec_driver_sql(f"DROP ROLE IF EXISTS {role}")
            admin.dispose()
