"""Readiness checks against a named disposable loopback PostgreSQL database."""

from datetime import timedelta
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import unittest
from uuid import uuid4

from sqlalchemy import event, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app.extensions import db
from app.models import (Gateway, MasterFlightSchedule, NeoErmacDoorPull, NeoRainMissionOverride, NeoSektorUldOnTheWayEvent,
                        SortDateGoogleMissionLink, SortDateMission, SortDateParkingAssignment, SortDateTailState, User)
from app.services.neoermac_publication_fence import BY_GATEWAY, SOURCES, install
from app.services.node_finalization import AUDIT, CAPSULE, EPOCH, SETTINGS, STATE, current_state
from tests.test_neoermac_snapshot_pilot import (
    OPEN, SCREENS, URI, assert_disposable, disposable_fixture, make_app, set_session, state_path,
)


@unittest.skipUnless(URI, "Requires a disposable loopback PostgreSQL database")
class PublicationFenceTest(unittest.TestCase):
    def test_committed_unresolved_lineup_interrupts_grace_even_after_external_restore(self):
        import json
        from app.services.neoermac_snapshot_pilot import qualification
        from app.models import SortDateOperation
        with disposable_fixture() as (app, op, _, _):
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=OPEN.replace(tzinfo=None)))
                db.session.commit()
                engine = db.engine
                slot = text("UPDATE neoermac_building_lineups SET flight_assignments=CAST(:slots AS json) WHERE id=:id")
                with engine.begin() as writer:
                    row = writer.execute(text("SELECT id, flight_assignments FROM neoermac_building_lineups "
                                              "WHERE runout_key='green_runout'")).one()
                    original = row.flight_assignments
                    incomplete = dict(original)
                    incomplete[next(key for key, value in original.items() if value)] = None
                    writer.execute(slot, {"slots": json.dumps(incomplete), "id": row.id})
                    writer.execute(slot, {"slots": json.dumps(original), "id": row.id})
                self.assertFalse(current_state(op, "ermac")["continuity_broken"])
                with engine.begin() as writer:
                    writer.execute(slot, {"slots": json.dumps(incomplete), "id": row.id})
                operation = db.session.get(SortDateOperation, op)
                self.assertIn("unresolved-lineup-flight", qualification(operation.gateway, operation)["blockers"])
                with engine.begin() as writer:
                    writer.execute(slot, {"slots": json.dumps(original), "id": row.id})
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
            self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "grace")

    def test_failed_startup_recovery_retries_on_existing_archive_work(self):
        from unittest.mock import Mock, patch
        from app.services.background_deadlines import ArchiveDeadlines
        with disposable_fixture() as (app, _, _, _), app.app_context():
            app.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
            timers = Mock()
            archive = ArchiveDeadlines(app, timers)
            with patch("app.services.neoermac_snapshot_pilot.recover_deadlines_on_archive_startup",
                       side_effect=[RuntimeError("fixture outage"), None]) as recover:
                archive.recover_node_deadlines(OPEN.replace(tzinfo=None))
                archive.recover_node_deadlines(OPEN.replace(tzinfo=None))
                archive.recover_node_deadlines(OPEN.replace(tzinfo=None))
                self.assertEqual(recover.call_count, 2)
                self.assertEqual(timers.call_count, 1)

    def test_shortened_sort_cancels_another_workers_old_callback_before_checkout(self):
        from datetime import time
        from unittest.mock import patch
        from app.models import SortTimelineSortSetting
        from app.services.neoermac_snapshot_pilot import arm_deadline
        with disposable_fixture() as (app, op, directory, schema):
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=OPEN.replace(tzinfo=None)))
                db.session.commit()
                row = dict(current_state(op, "ermac"))
            other = make_app(URI, schema, pilot=directory)
            other.config["NEOERMAC_PILOT_ARM_DEADLINES"] = True
            checkouts = []
            try:
                with other.app_context(), patch("app.services.background_deadlines.arm_bounded_deadline") as arm:
                    arm_deadline(row["gateway_id"], op, row)
                    callback = arm.call_args.args[4]
                    event.listen(db.engine, "checkout", lambda *args: checkouts.append(1))
                with app.app_context():
                    db.session.execute(update(SortTimelineSortSetting).where(SortTimelineSortSetting.sort_name=="night")
                                       .values(sort_window_end_local=time(0, 18)))
                    db.session.commit()
                other.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=16)
                callback()
                self.assertEqual(checkouts, [])
            finally:
                with other.app_context():
                    db.engine.dispose()

    def test_qualification_after_overdue_ineligible_reopen_starts_new_grace(self):
        from app.services.neoermac_snapshot_pilot import open_physical_window, reconcile
        from app.models import SortDateOperation
        with disposable_fixture() as (app, op, _, _):
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=OPEN.replace(tzinfo=None)))
                db.session.commit()
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
            final = client.get(state_path("view-outbound")).get_json()["lifecycle"]
            self.assertEqual(final["state"], "finalized")
            with app.app_context():
                operation = db.session.get(SortDateOperation, op)
                gateway = operation.gateway
                reconcile(gateway, operation, open_physical_window(gateway, operation), actor=User.query.first().id,
                          expected_generation=final["generation"])
                db.session.commit()
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=None))
                db.session.commit()
                self.assertEqual(current_state(op, "ermac")["phase"], "reopened")
                # A downed owner of the one-shot has not yet processed its expiry.
                app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=16)
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=OPEN.replace(tzinfo=None)))
                db.session.commit()
            self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "grace")
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
            self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "finalized")

    def test_simulator_reopens_and_operator_cannot(self):
        import re
        with disposable_fixture(roles=("grandmaster", "simulator", "operator")) as (app, op, _, _):
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=OPEN.replace(tzinfo=None)))
                db.session.commit()
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
            admin = app.test_client()
            set_session(app, admin)
            result = admin.get(state_path("view-outbound")).get_json()["lifecycle"]
            self.assertEqual(result["state"], "finalized")
            for account, status in ((2, 403), (1, 302)):
                client = app.test_client()
                set_session(app, client, account)
                page = client.get("/neoermac/view-outbound").get_data(as_text=True)
                token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
                response = client.post("/neoermac/settings", data=dict(action="reopen", operation_id=op,
                    generation=result["generation"], sort_name="night", csrf_token=token))
                self.assertEqual(response.status_code, status)
            with app.app_context():
                row = db.session.execute(select(AUDIT).where(AUDIT.c.kind == "manually_reopened")).one()
                self.assertEqual(row.actor_id, User.query.filter_by(username="pilot1").one().id)

    def test_current_lineup_mission_survives_future_master_deactivation(self):
        from app.services.neoermac_snapshot_pilot import qualification
        from app.models import SortDateOperation
        with disposable_fixture() as (app, op, _, _), app.app_context():
            rows = SortDateMission.query.order_by(SortDateMission.id).all()
            for row in rows[1:]:
                row.ramp_load_completed_at_utc = OPEN.replace(tzinfo=None)
            db.session.get(MasterFlightSchedule, rows[0].master_flight_schedule_id).active = False
            db.session.commit()
            operation = db.session.get(SortDateOperation, op)
            def evidence():
                return qualification(operation.gateway, operation)
            self.assertIn("missing-ramp-load-complete", evidence()["blockers"])
            self.assertIn(str(rows[0].id), evidence()["required"])
            rows[0].master_retirement = {"reason": "fixture retirement"}
            db.session.commit()
            self.assertNotIn(str(rows[0].id), evidence()["required"])
            self.assertEqual(evidence()["blockers"], [])
            for row in rows[1:]:
                row.departure_status = "cancelled"
            db.session.commit()
            self.assertEqual(evidence()["blockers"], ["no-applicable-departures"])

    def test_independent_writer_lock_rollback_epoch_and_direct_switch(self):
        with disposable_fixture() as (app, op, directory, schema):
            second = make_app(URI, schema, pilot=directory)
            clients = [instance.test_client() for instance in (app, second)]
            for instance, client in zip((app, second), clients):
                set_session(instance, client)
            try:
                first = clients[0].get(state_path("view-outbound")).get_json()
                self.assertIn("lifecycle", first)
                with app.app_context():
                    engine = db.engine
                    mark = select(EPOCH.c.revision).where(EPOCH.c.scope == op)
                    with engine.connect() as writer, engine.connect() as observer:
                        initial = observer.scalar(mark)
                        change = text("UPDATE sort_date_missions SET flight_number=:flight WHERE flight_number='UPS8700'")
                        writer.execute(change, {"flight": "DISCARDED"})
                        self.assertEqual(observer.scalar(mark), initial)
                        writer.rollback()
                        self.assertEqual(observer.scalar(mark), initial)
                        writer.execute(change, {"flight": "NEW8700"})
                        waiting = Event()

                        def competing():
                            with engine.begin() as other:
                                waiting.set()
                                other.execute(text("UPDATE sort_date_missions SET assigned_tail_number='N987UP' "
                                                   "WHERE flight_number='UPS8701'"))

                        with ThreadPoolExecutor(1) as pool:
                            pending = pool.submit(competing)
                            self.assertTrue(waiting.wait(3))
                            with self.assertRaises(FutureTimeout):
                                pending.result(timeout=0.15)
                            self.assertEqual(observer.scalar(mark), initial)
                            writer.commit()
                            pending.result(timeout=6)
                        self.assertNotEqual(observer.scalar(mark), initial)
                packet = clients[1].get(state_path("view-outbound", first["revision"])).get_json()
                self.assertTrue(packet["changed"])
                self.assertIn("NEW8700", packet["content_html"])
                self.assertIn("N987UP", packet["content_html"])
                with app.app_context():
                    ledger = db.session.execute(select(STATE)).all()
                    audit = db.session.execute(select(AUDIT)).all()
                (Path(directory) / ".canonical-direct").touch()
                for client in clients:
                    for screen in SCREENS:
                        direct = client.get(state_path(screen))
                        self.assertEqual(direct.status_code, 200)
                        self.assertNotIn("lifecycle", direct.get_json())
                        self.assertNotIn("snapshot_pilot", direct.get_json().get("refresh", {}))
                with app.app_context():
                    self.assertEqual(ledger, db.session.execute(select(STATE)).all())
                    self.assertEqual(audit, db.session.execute(select(AUDIT)).all())
            finally:
                with second.app_context():
                    db.engine.dispose()

    def test_session_bulk_and_independent_interrupted_grace(self):
        with disposable_fixture() as (app, op, _, _):
            client = app.test_client()
            set_session(app, client)
            actual = OPEN.replace(tzinfo=None)
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=actual))
                db.session.commit()
                self.assertEqual(current_state(op, "ermac")["phase"], "grace")
                engine = db.engine
                clear = text("UPDATE sort_date_missions SET ramp_load_completed_at_utc=NULL WHERE flight_number='UPS8700'")
                restore = text("UPDATE sort_date_missions SET ramp_load_completed_at_utc=:at WHERE flight_number='UPS8700'")
                with engine.begin() as transaction:
                    transaction.execute(clear)
                    transaction.execute(restore, {"at": actual})
                self.assertFalse(current_state(op, "ermac")["continuity_broken"])
                with engine.begin() as transaction:
                    transaction.execute(clear)
                with engine.begin() as transaction:
                    transaction.execute(restore, {"at": actual})
                self.assertTrue(current_state(op, "ermac")["continuity_broken"])
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = OPEN + timedelta(minutes=15)
            packet = client.get(state_path("view-outbound")).get_json()
            self.assertEqual(packet["lifecycle"]["state"], "grace")
            with app.app_context():
                self.assertEqual(db.session.scalars(select(AUDIT.c.kind).order_by(AUDIT.c.generation)).all(),
                                 ["qualified", "qualification_interrupted"])
                self.assertFalse(db.session.execute(select(CAPSULE)).all())
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
            self.assertEqual(client.get(state_path("view-outbound")).get_json()["lifecycle"]["state"], "finalized")

    def test_all_registered_sources_mark_the_expected_operation_or_gateway(self):
        from app.models import SortDateOperation
        with disposable_fixture(populated=True) as (app, op, _, _), app.app_context():
            gateway = Gateway.query.filter_by(code="RFD").one()
            gid = gateway.id
            mission = SortDateMission.query.order_by(SortDateMission.id).first()
            user = User.query.first()
            db.session.add_all([
                SortDateGoogleMissionLink(sort_date_operation_id=op, sort_date_mission_id=mission.id,
                    mission_type="departure", source_sheet="fixture", source_row=7),
                SortDateParkingAssignment(sort_date_operation_id=op, tail_number=mission.assigned_tail_number),
                NeoRainMissionOverride(gateway_id=gid, sort_date_operation_id=op, sort_date_mission_id=mission.id,
                    field="ramp_load_complete", modified_by_user_id=user.id),
                SortDateTailState(sort_date=mission.sort_date, gateway_code=gateway.code, sort_name="night",
                    tail_number=mission.assigned_tail_number),
                NeoErmacDoorPull(gateway_id=gid, sort_date_operation_id=op, sort_date_mission_id=mission.id,
                               door="D1", destination="SDF"),
                NeoSektorUldOnTheWayEvent(gateway_id=gid, sort_date_operation_id=op, door="D1", uld_type="A1",
                                          quantity=1, expires_at_utc=OPEN.replace(tzinfo=None) + timedelta(hours=1)),
            ])
            db.session.commit()
            engine = db.engine
            for table in SOURCES:
                with self.subTest(table=table), engine.begin() as writer:
                    key = "operation_id" if table == STATE.name else "id"
                    scope = -gid if table in BY_GATEWAY else op
                    mark = select(EPOCH.c.revision).where(EPOCH.c.scope == scope)
                    previous = writer.scalar(mark)
                    # A true database UPDATE (including database clients that leave updated_at alone).
                    self.assertGreater(writer.exec_driver_sql(f"UPDATE {table} SET {key}={key}").rowcount, 0)
                    self.assertNotEqual(writer.scalar(mark), previous)
            with engine.begin() as writer:
                def marks():
                    return dict(writer.execute(select(EPOCH.c.scope, EPOCH.c.revision)).all())
                before = marks()
                writer.exec_driver_sql("UPDATE neoermac_uld_requests SET sort_date_operation_id=NULL")
                after = marks()
                self.assertNotEqual(before[op], after[op])
                self.assertNotEqual(before[-gid], after[-gid])
            with engine.begin() as writer:
                previous = writer.scalar(select(EPOCH.c.revision).where(EPOCH.c.scope == op))
                writer.exec_driver_sql("DELETE FROM sort_date_google_mission_links")
                self.assertNotEqual(writer.scalar(select(EPOCH.c.revision).where(EPOCH.c.scope == op)), previous)
            alternate = Gateway(code="SDF", name="Second scope", is_active=True)
            db.session.add(alternate)
            db.session.flush()
            other = SortDateOperation(gateway=alternate, gateway_code="SDF", sort_name="night",
                                      sort_date=mission.sort_date)
            db.session.add(other)
            db.session.commit()
            other_id = other.id
            with engine.begin() as writer:
                original_marks = dict(writer.execute(select(EPOCH.c.scope, EPOCH.c.revision)).all())
                writer.execute(text("UPDATE sort_date_parking_assignments SET sort_date_operation_id=:other "
                                    "WHERE sort_date_operation_id=:op"), {"other": other_id, "op": op})
                moved_marks = dict(writer.execute(select(EPOCH.c.scope, EPOCH.c.revision)).all())
                self.assertEqual({key for key, revision in moved_marks.items() if original_marks.get(key) != revision},
                                 {op, other_id})

    def test_migration_atomicity_idempotence_and_retention(self):
        with disposable_fixture() as (app, _, _, schema), app.app_context():
            engine = db.engine
            with engine.begin() as conn:
                install(conn)
            with engine.connect() as writer:
                writer.exec_driver_sql("LOCK TABLE sort_date_missions IN ROW EXCLUSIVE MODE")
                with self.assertRaisesRegex(DBAPIError, "lock timeout"):
                    with engine.begin() as conn:
                        install(conn)
                writer.rollback()
            with engine.begin() as conn:
                self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM sort_date_missions").scalar_one(), 4)
                triggers = conn.execute(text("""
                    SELECT c.relname, count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                    WHERE c.relnamespace=to_regnamespace(:schema) AND t.tgname LIKE 'ermac_publication_%'
                    GROUP BY c.relname"""), {"schema": schema}).all()
                self.assertEqual(dict(triggers), dict.fromkeys(SOURCES, 4))
            with self.assertRaisesRegex(ValueError, "Incompatible pilot schema"):
                with engine.begin() as conn:
                    conn.exec_driver_sql("ALTER TABLE node_finalization_pilot_epochs ALTER COLUMN revision DROP NOT NULL")
                    install(conn)
            with engine.begin() as conn:
                install(conn)
            for table in (CAPSULE, AUDIT):
                for command in (f"DELETE FROM {table.name}", f"UPDATE {table.name} SET generation=generation",
                                f"TRUNCATE TABLE {table.name}"):
                    with self.subTest(command=command), self.assertRaisesRegex(DBAPIError, "append-only"):
                        with engine.begin() as conn:
                            conn.exec_driver_sql(command)

    def test_existing_pilot_schema_upgrades_without_replacing_receipts(self):
        import hashlib
        import zlib
        with disposable_fixture(install_pilot=False) as (app, op, _, _), app.app_context(), db.engine.begin() as conn:
            for table in (SETTINGS, AUDIT, CAPSULE):
                table.create(conn)
            # Actual prior STATE column contract, without the new continuity marker or epochs.
            conn.exec_driver_sql("""CREATE TABLE node_finalization_pilot_state (
                operation_id integer NOT NULL, node varchar(32) NOT NULL, gateway_id integer NOT NULL,
                phase varchar(16) NOT NULL, generation integer NOT NULL, deadline timestamp,
                qualified_at timestamp, opens_at timestamp NOT NULL, closes_at timestamp NOT NULL,
                final_generation integer, evidence json NOT NULL, PRIMARY KEY(operation_id,node))""")
            conn.exec_driver_sql("""CREATE INDEX ix_node_finalization_pilot_pending ON node_finalization_pilot_state
                                 (node,closes_at) WHERE deadline IS NOT NULL""")
            gid = conn.scalar(select(Gateway.id).where(Gateway.code == "RFD"))
            at = OPEN.replace(tzinfo=None)
            key = dict(operation_id=op, node="ermac", generation=2)
            source = b'{"upcoming":{"board_html":"retained"}}'
            conn.execute(AUDIT.insert().values(**key, kind="grace_expired_finalized", recorded_at=at, details={}))
            conn.execute(CAPSULE.insert().values(**key, gateway_id=gid, sort_date="2026-12-02", sort_name="night",
                created_at=at, codec="json-zlib-v1", sha256=hashlib.sha256(source).hexdigest(), payload=zlib.compress(source)))
            conn.execute(text("""INSERT INTO node_finalization_pilot_state
                (operation_id,node,gateway_id,phase,generation,opens_at,closes_at,final_generation,evidence)
                VALUES (:op,'ermac',:gid,'finalized',2,:at,:end,2,'{}')"""),
                {"op": op, "gid": gid, "at": at, "end": at + timedelta(hours=2)})
            def receipts():
                return (conn.execute(select(AUDIT)).all(), conn.execute(select(CAPSULE)).all())
            before = receipts()
            install(conn)
            install(conn)
            self.assertEqual(receipts(), before)
            restored = conn.execute(select(STATE)).one()
            self.assertEqual((restored.phase, restored.final_generation, restored.continuity_broken),
                             ("finalized", 2, False))

    @unittest.skipUnless(os.environ.get("NEO87_PG_BIN"), "Requires local pg_dump and pg_restore")
    def test_restore_durable_final_generation_into_another_database(self):
        assert_disposable(URI)
        url = make_url(URI)
        restored = url.set(database="neoermac_test_restore_" + uuid4().hex)
        assert_disposable(str(restored))
        bin_dir = Path(os.environ["NEO87_PG_BIN"])
        def run(program, *args):
            subprocess.run([str(bin_dir / program), "-h", url.host, "-p", str(url.port), "-U", url.username, *args],
                           check=True, timeout=90)
        with disposable_fixture(populated=True) as (app, op, _, schema), tempfile.TemporaryDirectory() as root:
            client = app.test_client()
            set_session(app, client)
            with app.app_context():
                db.session.execute(update(SortDateMission).values(ramp_load_completed_at_utc=OPEN.replace(tzinfo=None)))
                db.session.commit()
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(minutes=15)
            state = client.get(state_path("view-outbound")).get_json()["lifecycle"]
            self.assertEqual(state["state"], "finalized")
            route = f"/neoermac/finalized/{op}/{state['generation']}/"
            def screens(browser):
                contents = []
                for name in ("upcoming", "lineup", "outbound", "door"):
                    reply = browser.get(route + name)
                    self.assertEqual(reply.status_code, 200, name)
                    contents.append(reply.data)
                return contents
            def evidence():
                return (db.session.execute(select(AUDIT).order_by(AUDIT.c.generation)).all(),
                        db.session.execute(select(CAPSULE)).all(),
                        db.session.execute(select(SortDateMission.id, SortDateMission.master_flight_schedule_id,
                                                  SortDateMission.flight_number).order_by(SortDateMission.id)).all())
            before = screens(client)
            with app.app_context():
                original = evidence()
            archive = str(Path(root) / "fixture.dump")
            run("pg_dump", "--schema", schema, "--no-owner", "--no-acl", "--format=custom", "-f", archive, url.database)
            run("createdb", restored.database)
            try:
                run("pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--no-acl", "-d",
                    restored.database, archive)
                recovered = make_app(restored.render_as_string(hide_password=False), schema, pilot=Path(root) / "cold")
                recovered.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(days=1)
                with recovered.app_context():
                    self.assertEqual(evidence(), original)
                fresh = recovered.test_client()
                set_session(recovered, fresh)
                self.assertEqual(screens(fresh), before)
                with recovered.app_context():
                    db.engine.dispose()
            finally:
                run("dropdb", restored.database)

    def test_migration_owner_is_separate_from_receipt_appender(self):
        with disposable_fixture() as (app, op, _, schema), app.app_context(), db.engine.connect() as conn:
            role = "neo87_writer_" + uuid4().hex
            # All role/grant changes and fixture inserts roll back in this local transaction.
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
            conn.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}")
            conn.exec_driver_sql(f"GRANT INSERT, UPDATE ON node_finalization_pilot_epochs TO {role}")
            conn.exec_driver_sql(f"GRANT UPDATE ON sort_date_missions TO {role}")
            conn.exec_driver_sql(f"GRANT INSERT ON node_finalization_pilot_audit, node_finalization_pilot_capsules TO {role}")
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            self.assertEqual(conn.execute(text("UPDATE sort_date_missions SET assigned_tail_number='N999UP' "
                "WHERE sort_date_operation_id=:op"), {"op": op}).rowcount, 4)
            for table in (AUDIT, CAPSULE):
                for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                    self.assertFalse(conn.scalar(text("SELECT has_table_privilege(current_user,:name,:privilege)"),
                                                 {"name": table.name, "privilege": privilege}))
                with self.assertRaisesRegex(DBAPIError, "permission denied"):
                    with conn.begin_nested():
                        conn.exec_driver_sql(f"DELETE FROM {table.name}")
            conn.rollback()

    def test_near_limit_capsule_replay_and_invalid_evidence(self):
        import base64
        import hashlib
        import json
        import random
        import zlib
        from app.services.neoermac_final_capsule import CODEC, MAX_DECODED, MAX_STORED, load_screen
        from app.services.operational_snapshots import SnapshotUnavailable
        with disposable_fixture() as (app, op, _, _), app.app_context():
            opaque = base64.b64encode(random.Random(87).randbytes(1_015_000)).decode("ascii")
            data = {"upcoming": {"board_html": opaque + "x" * (MAX_DECODED - len(opaque) - 100)}}
            plain = json.dumps(data, separators=(",", ":")).encode()
            packed = zlib.compress(plain)
            self.assertTrue(MAX_STORED * .95 < len(packed) <= MAX_STORED)
            self.assertTrue(MAX_DECODED - 100 < len(plain) <= MAX_DECODED)
            gid = Gateway.query.filter_by(code="RFD").one().id
            receipt = dict(operation_id=op, gateway_id=gid, sort_date="2026-12-02", sort_name="night",
                           node="ermac", codec=CODEC, created_at=OPEN.replace(tzinfo=None),
                           sha256=hashlib.sha256(plain).hexdigest(), payload=packed)
            for generation, overrides in enumerate(({}, {"sha256": "0"*64}, {"payload": packed + b"trailing"},
                    {"payload": zlib.compress(b"x" * (MAX_DECODED+1))}, {"codec": "unknown"}), 1):
                db.session.execute(CAPSULE.insert().values(**{**receipt, **overrides}, generation=generation))
            db.session.commit()
            self.assertEqual(load_screen(gid, op, 1, "upcoming", []), data["upcoming"])
            for generation in range(2, 6):
                with self.subTest(generation=generation), self.assertRaises(SnapshotUnavailable):
                    load_screen(gid, op, generation, "upcoming", [])
