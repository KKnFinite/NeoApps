"""Disposable #87 contract trial. No coordinator, listener, roles or grants are installed at app startup."""

from contextlib import contextmanager, nullcontext
from datetime import time, timedelta, timezone
import multiprocessing
import os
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
from app.services.operational_snapshots import SnapshotUnavailable
from app.services.node_finalization import AUDIT, CAPSULE, current_state
from tests.test_neoermac_snapshot_pilot import OPEN, URI, assert_disposable, disposable_fixture, make_app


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
    app = socket_app(uri, schema, directory)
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
    app = socket_app(uri, schema, directory)
    peer = DeadlinePeers(app)
    with file_gate(peer.root / f"gateway-{gateway}.lock", True), app.app_context():
        def reserve(gateway_id, operation_id, row):
            accepted = peer.reserve(gateway_id, operation_id, row)
            if rollback and not accepted:
                raise AssertionError("The test requires an acknowledged proposal before rollback")
            return accepted and not rollback

        app.extensions["ermac_reserve_deadline"] = reserve
        with patch("app.services.neoermac_snapshot_pilot.arm_deadline", side_effect=lambda *a, **kw: os._exit(87)):
            db.session.execute(update(SortDateMission).where(SortDateMission.sort_date_operation_id == operation)
                               .values(ramp_load_completed_at_utc=START))
            try:
                db.session.commit()
            except SnapshotUnavailable:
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

    def contract_roles(self, schema):
        """Actual separate logins on a generated schema. No live migration or application grants."""
        ordinary, coordinator, archiver = ("neo87_" + uuid4().hex for _ in range(3))
        engine = create_engine(URI, connect_args={"options": f"-csearch_path={schema}"})
        with engine.begin() as conn:
            for role in (ordinary, coordinator, archiver):
                conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB")
                conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
                conn.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}")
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
            engine.dispose()
        self.addCleanup(cleanup)
        return tuple(make_url(URI).set(username=role) for role in (ordinary, coordinator, archiver))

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
            _, actor_uri, archive_uri = self.contract_roles(schema)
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

    def test_concurrent_shortening_suppresses_both_workers_before_checkout(self):
        self.trial(schedule="commit")

    def test_rollback_of_concurrent_shortening_preserves_deadline(self):
        self.trial(schedule="rollback")

    def test_uncertain_clock_outcome_fails_closed_and_can_miss_a_real_deadline(self):
        self.trial(schedule="unknown")

    def test_missing_owner_aborts_qualification_and_mission_update(self):
        with disposable_fixture() as (app, op, _, _), app.app_context():
            app.config["NEOERMAC_PILOT_COORDINATED_WRITES"] = True
            before = current_state(op, "ermac")
            db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=START))
            with self.assertRaises(SnapshotUnavailable):
                db.session.commit()
            db.session.rollback()
            self.assertEqual(dict(current_state(op, "ermac")), dict(before))
            self.assertEqual(db.session.scalar(select(func.count()).select_from(SortDateMission)
                .where(SortDateMission.ramp_load_completed_at_utc.is_not(None))), 0)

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
        with disposable_fixture() as (app, op, _, _), app.app_context():
            app.config["NEOERMAC_PILOT_COORDINATED_WRITES"] = True
            proposed = {}
            def reserve(gateway, operation, ticket):
                proposed.update(ticket)
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(seconds=40)
                return True
            app.extensions["ermac_reserve_deadline"] = reserve
            app.extensions["ermac_physical_admission"] = lambda *_: nullcontext(True)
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
