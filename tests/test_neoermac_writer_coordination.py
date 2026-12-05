"""Disposable #87 contract trial. No coordinator, listener, roles or grants are installed at app startup."""

from contextlib import contextmanager, nullcontext
from datetime import time, timedelta, timezone
import multiprocessing
import os
from pathlib import Path
import sys
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from sqlalchemy import create_engine, event, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app.extensions import db
from app.models import SortDateMission, SortTimelineSortSetting
from app.services import background_deadlines
from app.services.neoermac_deadline_handoff import DeadlinePeers, atomic_json, file_gate
from app.services.neoermac_snapshot_pilot import deadline_callback
from app.services.node_finalization import AUDIT, CAPSULE, current_state
from tests.test_neoermac_snapshot_pilot import (
    OPEN, URI, assert_disposable, disposable_fixture, disposable_writer_binding, make_app, set_session, state_path,
)


START = OPEN.astimezone(timezone.utc).replace(tzinfo=None)


def read_pipe(pipe):
    if not pipe.poll(25):
        raise AssertionError("Fixture process failed to acknowledge")
    return pipe.recv()


def socket_app(uri, schema, directory):
    app = make_app(uri, schema, pilot=directory)
    app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_PILOT_ARM_DEADLINES=True)
    return app


def socket_archiver(schema, directory, uri, pipe, attempted, finished):
    app = make_app(uri, schema, pilot=directory, commissioned=True)
    started = monotonic()
    checks = []

    def now():
        return START + timedelta(minutes=15, seconds=monotonic() - started - 8)

    with patch.object(background_deadlines, "utcnow", now), app.app_context():
        event.listen(db.engine, "checkout", lambda *_: checks.append(1))
        # Only the unrelated, periodic archive timer is replaced. Its startup
        # hook and the independent pilot socket and bounded timers are real.
        worker = background_deadlines.ArchiveDeadlines(app, Mock(), startup_only=True)
        worker.recover_node_deadlines(now())
        peer = app.extensions["ermac_deadline_peer"]

        @contextmanager
        def admission(gateway, operation):
            attempted.set()
            try:
                with peer.admission(gateway, operation) as permitted:
                    app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = now().replace(tzinfo=timezone.utc)
                    yield permitted
            finally:
                finished.set()

        app.extensions["ermac_physical_admission"] = admission
        pipe.send(("ready", len(checks)))
        try:
            while pipe.recv() == "count":
                pipe.send(len(checks))
        finally:
            peer.close()


def socket_writer(schema, directory, gateway, operation, uri, rollback):
    app = make_app(uri, schema, pilot=directory, commissioned=True)
    peer = DeadlinePeers(app)
    with file_gate(peer.root / f"gateway-{gateway}.lock", True), app.app_context():
        class RejectedBusinessTransaction(Exception):
            pass

        def reserve(gateway_id, operation_id, row):
            accepted = peer.reserve(gateway_id, operation_id, row)
            if rollback and not accepted:
                raise AssertionError("The test requires an acknowledged proposal before rollback")
            if rollback:
                raise RejectedBusinessTransaction()
            return accepted

        app.extensions["ermac_reserve_deadline"] = reserve
        with patch("app.services.neoermac_snapshot_pilot.arm_deadline", side_effect=lambda *a, **kw: os._exit(87)):
            db.session.execute(update(SortDateMission).where(SortDateMission.sort_date_operation_id == operation)
                               .values(ramp_load_completed_at_utc=START))
            try:
                db.session.commit()
            except RejectedBusinessTransaction:
                db.session.rollback()
                if rollback:
                    return
                raise
        raise AssertionError("Writer survived its first after-commit hook")


class TimerOwnership(unittest.TestCase):
    def test_failed_replacement_never_acknowledges_a_dead_timer(self):
        from flask import Flask
        app = Flask(__name__)
        old, failed, retry = Mock(), Mock(), Mock()
        failed.start.side_effect = RuntimeError("thread unavailable")
        close = START + timedelta(hours=1)
        due = START + timedelta(minutes=15)
        with patch.object(background_deadlines, "utcnow", return_value=START) as clock, \
                patch("threading.Timer", side_effect=[old, failed, retry]):
            arm = background_deadlines.arm_bounded_deadline
            self.assertTrue(arm(app, "k", due, close, Mock()))
            with self.assertRaises(RuntimeError):
                arm(app, "k", due + timedelta(minutes=1), close, Mock())
            old.cancel.assert_not_called()
            self.assertIs(app.extensions["bounded_transition_deadlines"]["entries"]["k"][2], old)
            self.assertTrue(arm(app, "k", due + timedelta(minutes=1), close, Mock()))
            retry.start.assert_called_once()
            clock.return_value = close
            self.assertFalse(arm(app, "k", due + timedelta(minutes=1), close, Mock()))


@unittest.skipUnless(URI and sys.platform == "linux", "Disposable PostgreSQL and Linux OS process locks required")
class CoordinatedWriters(unittest.TestCase):
    def setUp(self):
        assert_disposable(URI)
        self.spawn = multiprocessing.get_context("spawn")

    def test_uncommissioned_release_can_serve_all_screens_before_migration(self):
        # These independent fixtures recycle synthetic account IDs. A preceding
        # cutoff fixture uses a different monotonic clock in the same interpreter.
        from app.services.live_refresh_guard import reset_live_refresh_guard_for_testing
        reset_live_refresh_guard_for_testing()
        self.addCleanup(reset_live_refresh_guard_for_testing)
        with disposable_fixture(install_pilot=False) as (_, _, _, schema):
            app = make_app(URI, schema, testing=False)
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                engine = db.engine
                self.assertIsNone(db.session.scalar(text("SELECT to_regclass('node_finalization_pilot_state')")))
            pilot_sql = []
            def observe(conn, cursor, statement, *args):
                if any(name in statement.lower() for name in ("node_finalization_pilot", "ermac_writer_policy",
                                                               "ermac_publication_stamp")):
                    pilot_sql.append(statement)
            event.listen(engine, "before_cursor_execute", observe)
            try:
                for screen in ("view-outbound", "upcoming-pulls", "door-view", "building-lineup"):
                    with self.subTest(screen=screen):
                        page = client.get(f"/neoermac/{screen}" + ("?door=D1" if screen == "door-view" else ""))
                        self.assertEqual(page.status_code, 200)
                        self.assertNotIn(b"neoermac_scheduled_requests.js", page.data)
                        packet = client.get(state_path(screen)).get_json()
                        self.assertTrue(packet["ok"])
                        self.assertTrue(packet["changed"])
                        self.assertNotIn("lifecycle", packet)
                self.assertEqual(pilot_sql, [])
            finally:
                event.remove(engine, "before_cursor_execute", observe)
                engine.dispose()

    def test_non_testing_release_cutoff_and_immediate_direct_rollback(self):
        from app.services.neoermac_snapshot_pilot import pilot_store
        from sqlalchemy.pool import Pool
        with disposable_fixture() as (fixture, op, directory, schema), disposable_writer_binding(fixture):
            checkouts = []
            def checkout(*_):
                checkouts.append(1)
            event.listen(Pool, "checkout", checkout)
            self.addCleanup(event.remove, Pool, "checkout", checkout)
            app = make_app(URI, schema, pilot=directory, commissioned=True)
            self.assertFalse(app.testing)
            with app.app_context():
                self.assertIsNone(pilot_store())
            self.assertEqual(checkouts, [])
            marker = Path(directory) / ".snapshot-enabled"
            marker.touch()
            client = app.test_client()
            set_session(app, client)
            self.assertEqual(client.get("/neoermac/view-outbound").status_code, 200)
            urls = [state_path(screen) + f"&snapshot_operation={op}" for screen in
                    ("view-outbound", "door-view", "upcoming-pulls", "building-lineup")]
            with patch("app.services.live_refresh_guard.monotonic", return_value=10000) as request_clock:
                for url in urls:
                    self.assertEqual(client.get(url).get_json()["lifecycle"]["state"], "live")
                marker.unlink()
                self.assertEqual(client.get("/neoermac/finalized").status_code, 200)
                request_clock.return_value += 10
                for url in urls:
                    packet = client.get(url).get_json()
                    self.assertNotIn("lifecycle", packet)
                    self.assertTrue(packet["changed"])
                with app.app_context():
                    db.session.execute(update(SortTimelineSortSetting).where(SortTimelineSortSetting.sort_name=="night")
                                       .values(sort_window_end_local=OPEN.time().replace(tzinfo=None)))
                    db.session.commit()
                checkouts.clear()
                for url in [*urls, state_path("view-outbound")]:
                    packet = client.get(url).get_json()
                    self.assertEqual(set(packet), {"ok", "changed", "refresh"})
                    self.assertFalse(packet["refresh"]["auto_refresh_enabled"])
                for args, headers in ((f"?snapshot_operation={op}", {}),
                                      ("", {"Referer": "http://localhost/neoermac/view-outbound"})):
                    response = client.post("/motherbrain/google-live-poll/execute" + args, headers=headers)
                    self.assertFalse(response.get_json()["continue_heartbeat"])
                    self.assertEqual(response.headers["X-Neo-Ermac-Physical-End"], "0")
                self.assertEqual(checkouts, [])
            with app.app_context():
                db.engine.dispose()

    def contract_roles(self, schema, *, bind=False):
        """Actual separate logins on a generated schema. No live migration or application grants."""
        ordinary, coordinator, archiver = ("neo87_" + uuid4().hex for _ in range(3))
        group = "neo87_" + uuid4().hex
        engine = create_engine(URI, connect_args={"options": f"-csearch_path={schema}"})
        with engine.begin() as conn:
            for role in (ordinary, coordinator, archiver):
                conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB")
                conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
                conn.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}")
            if bind:
                from app.services.neoermac_publication_fence import bind_coordinator, install
                conn.exec_driver_sql(f"CREATE ROLE {group} NOLOGIN")
                conn.exec_driver_sql(f"GRANT {group} TO {coordinator}")
                bind_coordinator(conn, group)
                install(conn)
                self.assertEqual(conn.scalar(text("SELECT ermac_writer_policy()")), group)
                # Exercise the real trigger even when SQL privileges alone permit the column write.
                conn.exec_driver_sql(f"GRANT UPDATE(ramp_load_completed_at_utc) ON sort_date_missions TO {ordinary}")
            # A narrow sample of noncritical DML, including same-column status changes.
            conn.exec_driver_sql(f"GRANT UPDATE (assigned_tail_number, departure_status) ON sort_date_missions TO {ordinary}")
            conn.exec_driver_sql(f"""CREATE FUNCTION fixture_cancellation_guard() RETURNS trigger
                LANGUAGE plpgsql SET search_path=pg_catalog AS $$
                BEGIN
                    IF session_user = '{ordinary}' AND
                      (OLD.departure_status IS NOT DISTINCT FROM 'cancelled') <>
                      (NEW.departure_status IS NOT DISTINCT FROM 'cancelled') THEN
                        RAISE insufficient_privilege USING MESSAGE='Coordinated cancellation or restoration required';
                    END IF;
                    RETURN NEW;
                END $$""")
            conn.exec_driver_sql("""CREATE TRIGGER fixture_guard BEFORE UPDATE OF departure_status ON sort_date_missions
                                     FOR EACH ROW EXECUTE FUNCTION fixture_cancellation_guard()""")
            # The ordinary caller must never be able to write the publication fence directly.
            # The trusted fixture trigger records exactly the effects of its source statement.
            from app.services.neoermac_publication_fence import SOURCES
            marker = f"ermac_mark_{SOURCES.index('sort_date_missions')}_update"
            conn.exec_driver_sql(f"ALTER FUNCTION {marker}() SET search_path TO pg_catalog,{schema},pg_temp")
            conn.exec_driver_sql(f"ALTER FUNCTION {marker}() SECURITY DEFINER")
            conn.exec_driver_sql(f"GRANT UPDATE (ramp_load_completed_at_utc,updated_at) ON sort_date_missions TO {coordinator}")
            conn.exec_driver_sql(f"GRANT UPDATE (sort_window_end_local,updated_at) ON sort_timeline_sort_settings TO {coordinator}")
            conn.exec_driver_sql(f"GRANT INSERT, UPDATE ON node_finalization_pilot_epochs, node_finalization_pilot_state TO {coordinator}")
            conn.exec_driver_sql(f"GRANT INSERT ON node_finalization_pilot_audit TO {coordinator}")
            conn.exec_driver_sql(f"GRANT INSERT, UPDATE ON node_finalization_pilot_epochs, node_finalization_pilot_state TO {archiver}")
            conn.exec_driver_sql(f"GRANT INSERT ON node_finalization_pilot_capsules, node_finalization_pilot_audit TO {archiver}")
        def cleanup():
            # disposable_fixture has already dropped its schema and grants.
            with engine.begin() as conn:
                for role in (ordinary, coordinator, archiver):
                    conn.exec_driver_sql(f"DROP ROLE {role}")
                if bind:
                    conn.exec_driver_sql(f"DROP ROLE {group}")
            engine.dispose()
        self.addCleanup(cleanup)
        return tuple(make_url(URI).set(username=role) for role in (ordinary, coordinator, archiver))

    def test_bound_writer_saves_with_no_owner_and_fences_physical_schedule_in_direct_mode(self):
        from pathlib import Path
        with disposable_fixture() as (app, op, directory, schema):
            ordinary, coordinator, _ = self.contract_roles(schema, bind=True)
            statement = update(SortDateMission).where(SortDateMission.sort_date_operation_id == op).values(
                ramp_load_completed_at_utc=START)
            for uri, expected in ((ordinary, "42501"), (coordinator, "P0001")):
                engine = create_engine(uri, connect_args={"options": f"-csearch_path={schema}"})
                try:
                    with self.assertRaises(DBAPIError) as denied, engine.begin() as conn:
                        conn.execute(statement)
                    self.assertEqual(denied.exception.orig.pgcode, expected)
                finally:
                    engine.dispose()
            writer = socket_app(coordinator, schema, directory)
            with writer.app_context():
                initial = current_state(op, "ermac")
                gateway = initial["gateway_id"]
                peer = DeadlinePeers(writer)
                peer.first_window(gateway, op, (initial["opens_at"], initial["closes_at"]))
                db.session.execute(statement)
                db.session.commit()
                self.assertEqual(current_state(op, "ermac")["phase"], "suspended")
                self.assertEqual(db.session.scalar(select(func.count()).select_from(SortDateMission)
                    .where(SortDateMission.ramp_load_completed_at_utc == START)), 4)
                (Path(directory) / ".canonical-direct").touch()
                writer.config["NEOERMAC_PILOT_ARM_DEADLINES"] = False
                db.session.execute(update(SortTimelineSortSetting).where(SortTimelineSortSetting.sort_name=="night")
                                   .values(sort_window_end_local=time(0, 18)))
                db.session.commit()
                self.assertEqual(peer.window_status(gateway, op), ((initial["opens_at"], START + timedelta(minutes=3)), True))
                db.session.execute(statement.values(ramp_load_completed_at_utc=START + timedelta(minutes=1)))
                db.session.commit()
                self.assertEqual(db.session.scalar(select(func.count()).select_from(SortDateMission)
                    .where(SortDateMission.ramp_load_completed_at_utc == START + timedelta(minutes=1))), 4)
                db.session.remove()
                db.engine.dispose()

    def test_uncoordinated_login_denied_critical_dml_can_save_ordinary_updates(self):
        with disposable_fixture() as (_, op, _, schema):
            ordinary, coordinator, _ = self.contract_roles(schema)
            client = create_engine(ordinary, connect_args={"options": f"-csearch_path={schema}"})
            try:
                with client.begin() as conn:
                    self.assertEqual(conn.scalar(text("SELECT session_user")), ordinary.username)
                    self.assertFalse(conn.scalar(text("SELECT pg_has_role(session_user,:role,'MEMBER')"),
                                                 {"role": coordinator.username}))
                    self.assertEqual(conn.execute(text("UPDATE sort_date_missions SET assigned_tail_number='N287UP', "
                        "departure_status='blocked_out' WHERE sort_date_operation_id=:op"), {"op": op}).rowcount, 4)
                    # Include destructive referential actions from other tables. A foreign key
                    # with CASCADE/SET NULL/SET DEFAULT can change a child without direct DML.
                    parent_writes = conn.execute(text("""
                        WITH RECURSIVE affected(oid) AS (
                            SELECT c.oid FROM pg_class c WHERE c.relnamespace=current_schema()::regnamespace
                            AND c.relname IN ('gateways','gateway_sort_matrix','sort_timeline_sort_settings',
                                'sort_timeline_settings','sort_date_operations','sort_date_missions',
                                'master_flight_schedules','neoermac_building_lineups',
                                'node_finalization_pilot_state','node_finalization_pilot_settings',
                                'node_finalization_pilot_audit','node_finalization_pilot_capsules')
                            UNION SELECT k.confrelid FROM pg_constraint k JOIN affected ON k.conrelid=affected.oid
                            WHERE k.contype='f' AND (k.confdeltype IN ('c','n','d') OR k.confupdtype IN ('c','n','d'))
                        ) SELECT oid::regclass::text FROM affected WHERE
                          has_table_privilege(session_user,oid,'INSERT,DELETE,TRUNCATE,TRIGGER,UPDATE')
                    """)).scalars().all()
                    self.assertEqual(parent_writes, [])
                    for statement in (
                        "UPDATE sort_date_missions SET ramp_load_completed_at_utc=now()",
                        "UPDATE sort_date_missions SET departure_status='cancelled'",
                        "UPDATE sort_timeline_sort_settings SET sort_window_end_local='00:18'",
                        "UPDATE gateway_sort_matrix SET is_active=false", "DELETE FROM neoermac_building_lineups",
                        "UPDATE sort_date_operations SET mission_removals='[]'", "DELETE FROM master_flight_schedules",
                        "UPDATE gateways SET is_active=false", "TRUNCATE sort_timeline_settings",
                        "INSERT INTO node_finalization_pilot_epochs VALUES (-1,999) ON CONFLICT DO NOTHING",
                        "DELETE FROM node_finalization_pilot_audit", "DELETE FROM node_finalization_pilot_capsules",
                    ):
                        with self.subTest(statement=statement), self.assertRaises(DBAPIError) as error:
                            with conn.begin_nested():
                                conn.exec_driver_sql(statement)
                        self.assertEqual(error.exception.orig.pgcode, "42501")
            finally:
                client.dispose()

    def peer(self, schema, directory, actor_uri):
        local, remote = self.spawn.Pipe()
        attempted, done = self.spawn.Event(), self.spawn.Event()
        proc = self.spawn.Process(target=socket_archiver,
                                  args=(schema, directory, actor_uri, remote, attempted, done))
        proc.start()
        remote.close()

        def cleanup():
            if proc.is_alive():
                local.send("stop")
                proc.join(5)
            if proc.is_alive():
                proc.kill()
                proc.join()
            local.close()

        self.addCleanup(cleanup)
        self.assertEqual(read_pipe(local), ("ready", 0))
        return proc, local, attempted, done

    def trial(self, *, rollback=False, replace_owner=False, schedule=None):
        with disposable_fixture() as (app, op, directory, schema):
            _, actor_uri, archive_uri = self.contract_roles(schema, bind=True)
            (Path(directory) / ".snapshot-enabled").touch()
            with app.app_context():
                initial = current_state(op, "ermac")
                gateway = initial["gateway_id"]
                history = db.session.scalar(select(func.count()).select_from(AUDIT))
            scope = DeadlinePeers(socket_app(actor_uri, schema, directory))
            original = initial["opens_at"], initial["closes_at"]
            atomic_json(scope.root / f"window-{gateway}-{op}.json", [t.isoformat() for t in original])
            peers = [self.peer(schema, directory, archive_uri) for _ in range(2)]
            writer = self.spawn.Process(target=socket_writer,
                                       args=(schema, directory, gateway, op, actor_uri, rollback))
            writer.start()
            try:
                writer.join(15)
                self.assertEqual(writer.exitcode, 0 if rollback else 87)
            finally:
                if writer.is_alive():
                    writer.kill()
                    writer.join()
            for _, pipe, _, _ in peers:
                pipe.send("count")
                self.assertEqual(read_pipe(pipe), 0)
            if schedule:
                clock_writer = create_engine(actor_uri, connect_args={"options": f"-csearch_path={schema}"})
                self.addCleanup(clock_writer.dispose)
                proposed = original[0], START + timedelta(minutes=3)
                changes = {(gateway, op): (original, proposed)}
                with scope.change_windows(changes) as seal, clock_writer.connect() as conn:
                    conn.execute(update(SortTimelineSortSetting).where(SortTimelineSortSetting.sort_name=="night")
                                 .values(sort_window_end_local=time(0, 18)))
                    for _, _, attempted, done in peers:
                        self.assertTrue(attempted.wait(10))
                        self.assertFalse(done.is_set())
                    if schedule == "rollback":
                        conn.rollback()
                        seal(committed=False)
                    elif schedule == "unknown":
                        # Disconnect before the commit outcome can be certified locally.
                        # The server rolls back; from the workers' perspective it might have committed.
                        conn.close()
                    else:
                        from app.services.neoermac_publication_fence import seal_coordinated_write
                        seal_coordinated_write(conn)
                        conn.commit()
                        seal(committed=True)
            if replace_owner:
                for proc, _, _, _ in peers:
                    proc.kill()
                    proc.join()
                with app.app_context():
                    self.assertEqual(current_state(op, "ermac")["phase"], "grace")
                    self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 0)
                peers = [self.peer(schema, directory, archive_uri)]
            for _, pipe, _, done in peers:
                self.assertTrue(done.wait(12), "No unattended callback")
                pipe.send("count")
                checks = read_pipe(pipe)
                if schedule in ("commit", "unknown"):
                    self.assertEqual(checks, 0)
                else:
                    self.assertGreater(checks, 0)
            with app.app_context():
                row = current_state(op, "ermac")
                history_after = db.session.scalar(select(func.count()).select_from(AUDIT))
                capsules = db.session.scalar(select(func.count()).select_from(CAPSULE))
                if rollback:
                    self.assertEqual((row["phase"], history_after, capsules), ("live", history, 0))
                elif schedule in ("commit", "unknown"):
                    self.assertEqual((row["phase"], capsules), ("grace", 0))
                    end = db.session.scalar(select(SortTimelineSortSetting.sort_window_end_local)
                                            .where(SortTimelineSortSetting.sort_name=="night"))
                    self.assertEqual(end == time(0, 18), schedule == "commit")
                else:
                    self.assertEqual((row["phase"], row["qualified_at"], capsules), ("finalized", START, 1))
                    self.assertEqual(history_after, history + 2)

    def test_writer_exits_after_commit_two_workers_one_final_generation(self):
        self.trial()

    def test_missing_or_corrupt_permit_and_absent_peer_fail_closed(self):
        with disposable_fixture() as (app, op, directory, schema), app.app_context():
            scope = DeadlinePeers(socket_app(URI, schema, directory))
            row = current_state(op, "ermac")
            gateway = row["gateway_id"]
            window = scope.root / f"window-{gateway}-{op}.json"
            with patch.object(background_deadlines, "utcnow", return_value=START):
                for invalid in (None, [], ["invalid", "interval"]):
                    if invalid is not None:
                        atomic_json(window, invalid)
                    with scope.admission(gateway, op) as allowed:
                        self.assertFalse(allowed)
                self.assertFalse(scope.reserve(gateway, op, dict(generation=1,
                    deadline=START + timedelta(minutes=15), closes_at=row["closes_at"])))

    def test_aborted_prepared_write_creates_no_grace_or_capsule(self):
        self.trial(rollback=True)

    def test_shared_clock_change_fences_all_scopes_before_database_work(self):
        with disposable_fixture() as (_, op, directory, schema):
            peer = DeadlinePeers(socket_app(URI, schema, directory))
            first, second = (8, op), (3, op + 1)
            original = START, START + timedelta(hours=2)
            later = START + timedelta(hours=1), START + timedelta(hours=3)
            for key in (first, second):
                atomic_json(peer._window_path(*key), [t.isoformat() for t in original])
            changes = {first: (original, later), second: (original, None)}
            with peer.change_windows(changes) as seal:
                self.assertEqual(peer._window(peer._window_path(*first)), (later[0], original[1]))
                self.assertIsNone(peer._window(peer._window_path(*second)))
                seal(committed=False)
            with self.assertRaises(ValueError):
                seal(committed=True)
            for key in (first, second):
                self.assertEqual(peer._window(peer._window_path(*key)), original)
            with peer.change_windows(changes) as seal:
                seal(committed=True)
            self.assertEqual(peer._window(peer._window_path(*first)), later)
            self.assertIsNone(peer._window(peer._window_path(*second)))
            with self.assertRaises(RuntimeError), peer.change_windows(changes):
                self.fail("A stale scope authorized a clock transaction")

    def test_worker_replacement_recovers_without_viewer(self):
        self.trial(replace_owner=True)

    def test_manual_open_after_host_loss_recovers_live_direct_reads_only(self):
        with disposable_fixture() as (app, op, _, _):
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=START))
                db.session.commit()
                row = current_state(op, "ermac")
                gateway = row["gateway_id"]
            with disposable_writer_binding(app):
                app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_PILOT_ARM_DEADLINES=True)
                peer = DeadlinePeers(app)
                self.assertEqual(peer.window_status(gateway, op), (None, False))
                client = app.test_client()
                set_session(app, client)
                self.assertEqual(client.get("/neoermac/view-outbound").status_code, 200)
                self.assertEqual(peer.window_status(gateway, op), ((row["opens_at"], row["closes_at"]), False))
                atomic_json(peer._window_path(gateway, op), {"intersection": None})
                self.assertEqual(client.get("/neoermac/view-outbound").status_code, 200)
                self.assertEqual(peer.window_status(gateway, op), ((row["opens_at"], row["closes_at"]), False))
                packet = client.get(state_path("view-outbound") + f"&snapshot_operation={op}").get_json()
                self.assertTrue(packet["changed"])
                self.assertTrue(packet["refresh"]["auto_refresh_enabled"])
                self.assertNotIn("lifecycle", packet)
                with patch.object(background_deadlines, "utcnow", return_value=row["deadline"]):
                    with peer.admission(gateway, op) as allowed:
                        self.assertFalse(allowed)

    def test_concurrent_shortening_suppresses_both_workers_before_checkout(self):
        self.trial(schedule="commit")

    def test_rollback_of_concurrent_shortening_preserves_deadline(self):
        self.trial(schedule="rollback")

    def test_uncertain_clock_outcome_fails_closed_and_can_miss_a_real_deadline(self):
        self.trial(schedule="unknown")

    def test_missing_owner_commits_mission_and_suspends_optional_finalization(self):
        with disposable_fixture() as (app, op, _, _), app.app_context():
            app.config["NEOERMAC_PILOT_COORDINATED_WRITES"] = True
            db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=START))
            db.session.commit()
            row = current_state(op, "ermac")
            self.assertEqual((row["phase"], row["deadline"]), ("suspended", START + timedelta(minutes=15)))
            audit = db.session.execute(select(AUDIT).where(AUDIT.c.kind=="finalization_suspended")).one()
            self.assertEqual(audit.details["reason"], "deadline_ownership_uncertain")
            self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 0)
            self.assertEqual(db.session.scalar(select(func.count()).select_from(SortDateMission)
                .where(SortDateMission.ramp_load_completed_at_utc.is_not(None))), 4)

    def test_writer_uses_physical_window_even_when_planning_window_excludes_operation(self):
        with disposable_fixture() as (app, op, _, _), app.app_context():
            db.session.execute(update(SortTimelineSortSetting).where(SortTimelineSortSetting.sort_name=="night")
                               .values(planning_start_local=time(1)))
            db.session.commit()
            db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=START))
            db.session.commit()
            row = current_state(op, "ermac")
            self.assertEqual((row["phase"], row["qualified_at"]), ("grace", START))

    def test_delayed_ack_keeps_full_grace_and_rearms_once_at_committed_deadline(self):
        with disposable_fixture() as (app, op, _, _), disposable_writer_binding(app), app.app_context():
            app.config["NEOERMAC_PILOT_COORDINATED_WRITES"] = True
            proposed = {}
            def reserve(gateway, operation, ticket):
                proposed.update(ticket)
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(seconds=40)
                return True
            app.extensions["ermac_reserve_deadline"] = reserve
            app.extensions["ermac_physical_admission"] = lambda *_: nullcontext(True)
            app.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
            initial = current_state(op, "ermac")
            peer = DeadlinePeers(app)
            peer.first_window(initial["gateway_id"], op, (initial["opens_at"], initial["closes_at"]))
            db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=START))
            db.session.commit()
            row = current_state(op, "ermac")
            self.assertEqual(row["qualified_at"], START + timedelta(seconds=40))
            self.assertEqual(row["deadline"] - row["qualified_at"], timedelta(minutes=15))
            app.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
            gateway = row["gateway_id"]
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)
            with patch.object(background_deadlines, "arm_bounded_deadline", return_value=True) as arm:
                deadline_callback(gateway, op, proposed, expected_generation=proposed["generation"])()
                arm.assert_called_once()
                _, _, due, _, callback = arm.call_args.args
                self.assertEqual(due, row["deadline"])
                self.assertEqual(current_state(op, "ermac")["phase"], "grace")
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(seconds=40)
                callback()
            self.assertEqual(current_state(op, "ermac")["phase"], "finalized")

    def test_delayed_commit_or_missing_commit_confirmation_cannot_shorten_grace(self):
        with disposable_fixture() as (app, op, _, _), disposable_writer_binding(app), app.app_context():
            app.config.update(NEOERMAC_PILOT_COORDINATED_WRITES=True, NEOERMAC_PILOT_ARM_DEADLINES=True)
            app.extensions["ermac_reserve_deadline"] = lambda *_: True
            app.extensions["ermac_physical_admission"] = lambda *_: nullcontext(True)
            initial = current_state(op, "ermac")
            gateway = initial["gateway_id"]
            peer = DeadlinePeers(app)
            peer.first_window(gateway, op, (initial["opens_at"], initial["closes_at"]))
            def delay_commit(connection):
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=4)
            event.listen(db.engine, "commit", delay_commit, once=True)
            db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=START))
            db.session.commit()
            row = current_state(op, "ermac")
            self.assertEqual(row["deadline"], START + timedelta(minutes=15))
            self.assertEqual(peer.confirmed_deadline(gateway, op, row["generation"], row["deadline"]),
                             START + timedelta(minutes=19))
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)
            with patch.object(background_deadlines, "arm_bounded_deadline", return_value=True) as arm:
                deadline_callback(gateway, op, row, expected_generation=row["generation"])()
                arm.assert_called_once()
                _, _, due, _, callback = arm.call_args.args
                self.assertEqual(due, START + timedelta(minutes=19))
                self.assertEqual(current_state(op, "ermac")["phase"], "grace")
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=19)
                receipt = peer._window_path(gateway, op).with_suffix(".committed")
                saved = receipt.read_bytes()
                receipt.unlink()
                callback()
                self.assertEqual(db.session.scalar(select(func.count()).select_from(CAPSULE)), 0)
                receipt.write_bytes(saved)
                callback()
            self.assertEqual(current_state(op, "ermac")["phase"], "finalized")
