"""UCC transaction/upgrade proofs in UUID-scoped, loopback-only PostgreSQL."""
import json
import os
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from app import create_app
from app.extensions import db
from app.models import Gateway, SortDateOperation, NeoSubZeroDepartureDeiceEvent, SortDateParkingAssignment, NeoSubZeroUccTruckAssignment
from app.services.neosubzero_schema import ensure_neosubzero_pretreat_table
from app.services.neosubzero_ucc import move_ucc_unit, ucc_staffing_version, set_neosubzero_ucc_assignment, reorder_ucc_queue, neosubzero_ucc_context, NeoSubZeroUccError
from tests import test_neosubzero_ucc as fixtures

URI = os.environ.get("NEOSTAFFING_TEST_POSTGRES_URL")


@unittest.skipUnless(URI, "Requires disposable local PostgreSQL")
class UccPostgresTest(unittest.TestCase):
    def setUp(self):
        url = make_url(URI)
        if url.host not in {"127.0.0.1", "localhost"} or not url.database.startswith("neostaffing_test_"):
            raise RuntimeError("Refusing a non-disposable PostgreSQL database")
        self.schema = "subzero_ucc_" + uuid4().hex
        self.engine = create_engine(URI)
        with self.engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addCleanup(self.drop_schema)

        def app_for_schema(config):
            return create_app(type("PostgresUccConfig", (config,), {"SQLALCHEMY_DATABASE_URI": URI, "SQLALCHEMY_ENGINE_OPTIONS":{"connect_args":{"options":f"-csearch_path={self.schema}"}}}))

        self.fixture = fixtures.NeoSubZeroUccTest()
        with patch.object(fixtures, "create_app", app_for_schema):
            self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.ids = self.fixture.gateway.id, self.fixture.operation.id

    def drop_schema(self):
        if not re.fullmatch(r"subzero_ucc_[0-9a-f]{32}", self.schema):
            raise RuntimeError("Unexpected schema")
        with self.engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        self.engine.dispose()

    def race(self, callback):
        db.session.remove()
        def worker(index):
            with self.fixture.app.app_context():
                db.session.execute(text("SET LOCAL lock_timeout='5s'"))
                operation = SortDateOperation.query.filter_by(id=self.ids[1]).with_for_update().one()
                try:
                    callback(index, operation)
                    db.session.commit()
                    return "saved"
                except NeoSubZeroUccError:
                    db.session.rollback()
                    return "conflict"
                finally:
                    db.session.remove()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(worker, (0, 1)))

    def test_crew_revision_batches_reads_and_observes_a_committed_pool_change(self):
        f = self.fixture
        statements = []
        def record(conn, cursor, sql, *args):
            statements.append(sql.lower())

        before = fixtures.neosubzero_ucc_revision(f.gateway, f.operation)
        event.listen(db.engine, "before_cursor_execute", record)
        try:
            self.assertEqual(fixtures.neosubzero_ucc_revision(f.gateway, f.operation), before)
        finally:
            event.remove(db.engine, "before_cursor_execute", record)
        pool_reads = [sql for sql in statements if "staffing_person_qualifications" in sql]
        self.assertEqual(len(pool_reads), 1)
        self.assertEqual(pool_reads[0].count("union all"), 6)
        self.assertTrue(all(sql.lstrip().startswith("select") for sql in statements))
        fixtures.set_neosubzero_callout_membership(f.operation, f.callout, False, assignment=f.callout_row)
        db.session.commit()
        self.assertNotEqual(fixtures.neosubzero_ucc_revision(f.gateway, f.operation), before)

    def test_direct_crew_edits_reject_revoked_permanent_employee_in_every_group(self):
        f = self.fixture
        actor = f._user("qualification-editor", "simulator")
        client = f.app.test_client()
        f._login(client, actor)
        stale_slot = set_neosubzero_ucc_assignment(f.operation, "Alpha", 1, "driver", f.permanent)
        db.session.commit()
        fixtures.set_staffing_person_qualification(f.permanent, "deice", False)
        db.session.commit()

        from app.services.neosubzero_ucc import EARLY_OUT, UCC_STAFFING_SECTIONS

        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation", return_value=f.operation):
            for ramp in UCC_STAFFING_SECTIONS:
                for role in ("driver", "flyer"):
                    response = client.post("/neosubzero/ucc", data={
                        "operation_id": f.operation.id, "ramp": ramp, "position_number": 2,
                        "team_role": role, "person_id": f.permanent.id, "expected_version": "",
                        **({"source_assignment_id": stale_slot.id, "source_expected_version": fixtures.entity_version(stale_slot)}
                           if ramp != EARLY_OUT else {}),
                    }, headers={"X-UCC-Request": "1"})
                    self.assertEqual(response.status_code, 409)
                    self.assertIn("Deice-qualified", response.json["error"])

        db.session.refresh(stale_slot)
        self.assertEqual(stale_slot.person_id, f.permanent.id)
        crew = neosubzero_ucc_context(f.gateway, f.operation)
        self.assertNotIn(f.permanent.id, {row["person"].id for row in crew["staffing_pool"]})
        set_neosubzero_ucc_assignment(f.operation, "Alpha", 1, "driver", None, assignment=stale_slot)
        db.session.commit()
        self.assertIsNone(stale_slot.person_id)

    def test_undo_bound_to_editor_and_slot_version_has_one_winner(self):
        from app.services.neosubzero_ucc import staffing_undo, undo_staffing
        f = self.fixture
        row = set_neosubzero_ucc_assignment(f.operation, "Alpha", 1, "driver", f.permanent)
        token = staffing_undo(f.operation, None, "person", [(row, None)])
        db.session.commit()
        with self.assertRaises(NeoSubZeroUccError):
            undo_staffing(f.operation, 42, token)
        with self.assertRaises(NeoSubZeroUccError):
            undo_staffing(f.operation, None, token + "invalid")
        self.assertCountEqual(self.race(lambda i, op: undo_staffing(op, None, token)), ["saved", "conflict"])

    def test_simultaneous_whole_unit_moves_have_exactly_one_winner(self):
        from app.models import NeoSubZeroTruck
        f = self.fixture
        set_neosubzero_ucc_assignment(f.operation,"Alpha",1,"driver",f.permanent)
        set_neosubzero_ucc_assignment(f.operation,"Alpha",1,"flyer",f.callout)
        db.session.add(NeoSubZeroTruck(gateway_id=f.gateway.id, number="UCC-T1"))
        db.session.add(NeoSubZeroUccTruckAssignment(sort_date_operation_id=f.operation.id,ramp="Alpha",position_number=1,truck_number="UCC-T1"))
        db.session.commit()
        version = ucc_staffing_version(f.operation)
        results = self.race(lambda i, op: move_ucc_unit(op,"Alpha",1,("Bravo","Charlie")[i],2,expected_version=version))
        self.assertCountEqual(results,["saved","conflict"])
        db.session.expire_all()
        from app.models import NeoSubZeroUccAssignment
        people = NeoSubZeroUccAssignment.query.filter(NeoSubZeroUccAssignment.person_id.is_not(None)).all()
        self.assertEqual(len(people),2)
        self.assertEqual(len({(p.ramp,p.position_number) for p in people}),1)
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.filter_by(truck_number="UCC-T1").count(),1)

    def test_queue_corrections_are_serialized_and_do_not_change_physical_evidence(self):
        f = self.fixture
        second = f._departure("5X991", "N991", "SDF", 3)
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=f.operation.id,tail_number="N991",ramp_code="A",position_code="A04"))
        for i, mission in enumerate((f.alpha,second)):
            mission.actual_block_out_datetime_utc=datetime(2026,9,1,1,i)
            f._deice_event(mission,"deice_planned")
        db.session.commit()
        ramp = next(r for r in neosubzero_ucc_context(f.gateway,f.operation)["ramps"] if r["name"]=="Alpha")
        version, mission_id = ramp["queue_version"], second.id
        results = self.race(lambda i, op: reorder_ucc_queue(db.session.get(Gateway,self.ids[0]),op,"Alpha",mission_id,"forward",expected_version=version,user_id=None))
        self.assertCountEqual(results,["saved","conflict"])
        db.session.expire_all()
        for event in NeoSubZeroDepartureDeiceEvent.query.all():
            self.assertEqual(len(json.loads(event.ucc_queue_history)),1)
            self.assertEqual(event.status,"deice_planned")
            self.assertIsNone(event.pass1_started_at_utc)
        self.assertEqual(NeoSubZeroDepartureDeiceEvent.query.count(),2)

    def test_additive_bootstrap_preserves_existing_event_and_is_idempotent(self):
        f = self.fixture
        event = f._deice_event(f.alpha,"deice_planned")
        db.session.commit()
        original = event.id, event.tail_number, event.updated_at
        db.session.remove()
        with db.engine.begin() as connection:
            connection.execute(text("ALTER TABLE neosubzero_departure_deice_events DROP COLUMN ucc_queue_order, DROP COLUMN ucc_queue_history"))
        with patch.dict(f.app.config,{"TESTING":False}):
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
        event = db.session.get(NeoSubZeroDepartureDeiceEvent,original[0])
        self.assertEqual((event.id,event.tail_number,event.updated_at),original)
        self.assertIsNone(event.ucc_queue_order)
        self.assertIsNone(event.ucc_queue_history)

    def test_separate_pad_and_four_waiters_survive_clear_without_replacing_events(self):
        from datetime import datetime
        from app.services.neosubzero_departure_deice import mutate_departure_deice
        f=self.fixture
        missions=[f.alpha]
        for i in range(3):
            mission=f._departure(f'5X-PG{i}',f'N-PG{i}','SDF',3)
            db.session.add(SortDateParkingAssignment(sort_date_operation_id=f.operation.id,
                tail_number=mission.assigned_tail_number,ramp_code='A',position_code=f'A0{i+4}'))
            missions.append(mission)
        events=[]
        for i,mission in enumerate(missions):
            mission.actual_block_out_datetime_utc=datetime(2026,9,1,1,i)
            events.append(f._deice_event(mission,'deice_planned'))
        db.session.commit();ids=[event.id for event in events]
        before=neosubzero_ucc_context(f.gateway,f.operation)['ramps'][0]
        self.assertEqual(before['pad']['mission_id'],missions[0].id)
        self.assertTrue(before['pad_is_planned'])
        self.assertEqual([row['mission_id'] for row in before['waiting_queue']],[m.id for m in missions[1:]])
        actor=f._user('pg-pad-coordinator','grandmaster')
        mutate_departure_deice(f.operation,missions[0],'save_treatment',dict(treatment_plan='one_type_i',pass1_surface_area='wings_only',pass1_start='22:00',pass1_end='22:05'),event=events[0],actor_id=actor.id)
        mutate_departure_deice(f.operation,missions[0],'clear',{},event=events[0]);db.session.commit()
        db.session.expire_all()
        after=neosubzero_ucc_context(f.gateway,f.operation)['ramps'][0]
        self.assertEqual(after['pad']['mission_id'],missions[0].id)
        self.assertEqual([row['queue_position'] for row in after['waiting_queue']],[1,2,3])
        self.assertEqual(events[0].radio_state,'pending')
        mutate_departure_deice(f.operation,missions[0],'radio_complete',{},event=events[0],actor_id=actor.id);db.session.commit()
        after=neosubzero_ucc_context(f.gateway,f.operation)['ramps'][0]
        self.assertEqual(after['pad']['mission_id'],missions[1].id)
        self.assertTrue(after['pad_is_planned'])
        self.assertEqual(after['throat']['mission_id'],missions[2].id)
        self.assertEqual([event.id for event in NeoSubZeroDepartureDeiceEvent.query.order_by(NeoSubZeroDepartureDeiceEvent.id)],ids)
        self.assertIsNotNone(db.session.get(NeoSubZeroDepartureDeiceEvent,ids[0]).pass1_ended_at_utc)

    def test_registry_bootstrap_is_additive_and_preserves_sort_assignments(self):
        from app.models import NeoSubZeroTruck
        f=self.fixture
        db.session.add(NeoSubZeroUccTruckAssignment(sort_date_operation_id=f.operation.id,ramp='Alpha',position_number=1,truck_number='HISTORICAL'))
        db.session.commit();db.session.remove()
        with db.engine.begin() as connection: NeoSubZeroTruck.__table__.drop(connection)
        with patch.dict(f.app.config,{'TESTING':False}):
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
        self.assertEqual(NeoSubZeroTruck.query.count(),0)
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.one().truck_number,'HISTORICAL')

    def test_early_out_upgrade_retains_legacy_slots_and_enforces_both_scopes(self):
        from sqlalchemy.exc import IntegrityError
        from app.models import NeoSubZeroUccAssignment

        f = self.fixture
        slot = set_neosubzero_ucc_assignment(f.operation, "Alpha", 1, "driver", f.permanent)
        db.session.commit()
        original = (slot.id, slot.person_id, slot.updated_at)
        db.session.remove()
        with db.engine.begin() as connection:
            connection.execute(text("DROP INDEX uq_neosubzero_ucc_regular_person, uq_neosubzero_ucc_early_out_person"))
            connection.execute(text("""ALTER TABLE neosubzero_ucc_assignments
                ADD CONSTRAINT uq_neosubzero_ucc_operation_person UNIQUE (sort_date_operation_id, person_id)"""))
            for table, constraint in (
                ("neosubzero_ucc_assignments", "ck_neosubzero_ucc_assignment_ramp"),
                ("neosubzero_ucc_truck_assignments", "ck_neosubzero_ucc_truck_ramp"),
            ):
                connection.execute(text(f"""ALTER TABLE {table} DROP CONSTRAINT {constraint},
                    ADD CONSTRAINT {constraint} CHECK (ramp IN ('Remote','Alpha','Bravo','Charlie','Delta','Echo'))"""))
            connection.execute(text("ALTER TABLE staffing_person_qualifications DROP COLUMN change_history"))

        with patch.dict(f.app.config, {"TESTING": False}):
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
        slot = db.session.get(NeoSubZeroUccAssignment, original[0])
        self.assertEqual((slot.id, slot.person_id, slot.updated_at), original)
        operation = db.session.get(SortDateOperation, slot.sort_date_operation_id)
        set_neosubzero_ucc_assignment(operation, "Early Out", 1, "flyer", slot.person)
        db.session.commit()
        for ramp in ("Remote", "Early Out"):
            with self.assertRaises(IntegrityError):
                with db.session.begin_nested():
                    db.session.add(NeoSubZeroUccAssignment(
                        sort_date_operation_id=operation.id, person_id=slot.person_id,
                        ramp=ramp, position_number=3, team_role="driver",
                    ))
                    db.session.flush()
        self.assertEqual(NeoSubZeroUccAssignment.query.filter_by(person_id=slot.person_id).count(), 2)

    def test_marshaller_upgrade_and_seven_independent_scoped_slots(self):
        from sqlalchemy.exc import IntegrityError
        from app.models import NeoSubZeroUccAssignment
        from app.services.neosubzero_ucc import UCC_STAFFING_SECTIONS

        f = self.fixture
        retained = set_neosubzero_ucc_assignment(f.operation, "Alpha", 1, "driver", f.permanent)
        db.session.commit()
        original = (retained.id, retained.person_id, retained.updated_at)
        db.session.remove()
        with db.engine.begin() as connection:
            connection.execute(text("""ALTER TABLE neosubzero_ucc_assignments
                DROP CONSTRAINT ck_neosubzero_ucc_assignment_slot,
                ADD CONSTRAINT ck_neosubzero_ucc_assignment_position CHECK (position_number BETWEEN 1 AND 4),
                ADD CONSTRAINT ck_neosubzero_ucc_assignment_role CHECK (team_role IN ('driver', 'flyer'))"""))
        with patch.dict(f.app.config, {"TESTING": False}):
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
        retained = db.session.get(NeoSubZeroUccAssignment, original[0])
        self.assertEqual((retained.id, retained.person_id, retained.updated_at), original)
        operation = retained.operation
        area = retained.person.work_assignments[0].work_area
        for index, ramp in enumerate(UCC_STAFFING_SECTIONS):
            person = f._person(f"MARSHAL-{index}", "Deice", f"Marshaller{index}", area)
            fixtures.set_staffing_person_qualification(person, "deice", True)
            set_neosubzero_ucc_assignment(operation, ramp, 0, "marshaller", person)
        db.session.commit()
        assignments = NeoSubZeroUccAssignment.query.filter_by(team_role="marshaller").all()
        self.assertCountEqual([row.ramp for row in assignments], UCC_STAFFING_SECTIONS)
        self.assertEqual(len({row.person_id for row in assignments}), 7)
        for position, role in ((1, "marshaller"), (0, "driver"), (0, "flyer")):
            with self.assertRaises(IntegrityError):
                with db.session.begin_nested():
                    db.session.add(NeoSubZeroUccAssignment(
                        sort_date_operation_id=operation.id, ramp="Echo", position_number=position, team_role=role,
                    ))
                    db.session.flush()
        with self.assertRaises(NeoSubZeroUccError):
            set_neosubzero_ucc_assignment(operation, "Bravo", 0, "marshaller", retained.person)
        new_sort = SortDateOperation(gateway=operation.gateway, gateway_code=operation.gateway_code,
             sort_name="night", sort_date=operation.sort_date.replace(day=operation.sort_date.day - 1))
        db.session.add(new_sort)
        db.session.flush()
        self.assertFalse(neosubzero_ucc_context(operation.gateway, new_sort)["ramps"][0]["marshaller"]["person"])
        self.assertEqual(NeoSubZeroUccAssignment.query.filter_by(team_role="marshaller").count(), 7)

    def test_marshaller_mutations_keep_qualification_permissions_and_sort_fences(self):
        from app.models import NeoSubZeroUccAssignment
        from app.services.live_collaboration import entity_version

        f = self.fixture
        client = f.app.test_client()
        editor = f._user("marshaller-editor", "simulator")
        viewer = f._user("marshaller-viewer", "watcher")
        headers = {"X-UCC-Request": "1"}
        payload = dict(operation_id=f.operation.id, ramp="Remote", position_number=0,
                       team_role="marshaller", person_id=f.callout.id, expected_version="")
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation", return_value=f.operation):
            f._login(client, viewer)
            self.assertEqual(client.post("/neosubzero/ucc", data=payload, headers=headers).status_code, 403)
            f._login(client, editor)
            self.assertEqual(client.post("/neosubzero/ucc", data=payload, headers=headers).status_code, 200)
            slot = NeoSubZeroUccAssignment.query.filter_by(team_role="marshaller").one()
            self.assertEqual(slot.assigned_by_user_id, editor.id)
            self.assertIsNotNone(slot.assigned_at)
            for changed in (dict(person_id=""), dict(operation_id=f.operation.id + 1)):
                rejected = client.post("/neosubzero/ucc", data={**payload, **changed}, headers=headers)
                self.assertEqual(rejected.status_code, 409)
            fixtures.set_staffing_person_qualification(f.permanent, "deice", False)
            db.session.commit()
            current = {**payload, "expected_version": entity_version(slot)}
            rejected = client.post("/neosubzero/ucc", data={**current, "person_id": f.permanent.id}, headers=headers)
            self.assertEqual(rejected.status_code, 409)
            self.assertIn("Deice-qualified", rejected.json["error"])
            self.assertEqual(slot.person_id, f.callout.id)
            self.assertEqual(client.post("/neosubzero/ucc", data={**current, "person_id": ""}, headers=headers).status_code, 200)
            self.assertIsNone(slot.person_id)

    def test_competing_marshaller_posts_share_the_crew_version_fence(self):
        f = self.fixture
        people = (f.permanent.id, f.callout.id)
        from app.models import NeoSubZeroUccAssignment, StaffingPerson

        def assign(index, operation):
            if NeoSubZeroUccAssignment.query.filter_by(sort_date_operation_id=operation.id,
                   ramp="Alpha", position_number=0, team_role="marshaller").first():
                raise NeoSubZeroUccError("Occupied slot")
            set_neosubzero_ucc_assignment(operation, "Alpha", 0, "marshaller",
                                           db.session.get(StaffingPerson, people[index]))

        self.assertCountEqual(self.race(assign), ["saved", "conflict"])
        self.assertEqual(NeoSubZeroUccAssignment.query.filter_by(team_role="marshaller").count(), 1)

    def test_same_registered_truck_cannot_win_two_concurrent_positions(self):
        from app.services.neosubzero_trucks import manage_truck
        from app.services.neosubzero_spray import set_neosubzero_ucc_truck, NeoSubZeroSprayError
        f=self.fixture
        manage_truck(f.gateway,'add_truck',{'truck_number':'CONCURRENT-TRUCK'},actor_id=None);db.session.commit()
        def assign(index, operation):
            try: set_neosubzero_ucc_truck(operation,('Alpha','Bravo')[index],1,'CONCURRENT-TRUCK')
            except (NeoSubZeroSprayError,ValueError) as exc: raise NeoSubZeroUccError(str(exc)) from exc
        self.assertCountEqual(self.race(assign),['saved','conflict'])
        db.session.expire_all()
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.filter_by(truck_number='CONCURRENT-TRUCK').count(),1)

    def test_shared_employee_qualification_is_locked_and_stale_grants_roll_back(self):
        from threading import Barrier
        from app.models import StaffingPerson, StaffingPersonQualification, StaffingUnit
        from app.services.neosubzero_staffing import save_employee_deice_training
        f=self.fixture
        area=f._unit('work_area','Ramp',StaffingUnit.query.filter_by(name='Aviation Services').one())
        person=f._person('PG-TRAINED','Qualified','Employee',area);db.session.commit();pid=person.id
        barrier=Barrier(2);db.session.remove()
        def worker(_index):
            with f.app.app_context():
                person=db.session.get(StaffingPerson,pid)
                barrier.wait(timeout=10)
                try:
                    save_employee_deice_training(person,'yes',actor_id=None,expected_version='')
                    db.session.commit();return 'saved'
                except ValueError:
                    db.session.rollback();return 'conflict'
                finally:db.session.remove()
        with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(worker,(0,1)))
        self.assertCountEqual(results,['saved','conflict'])
        self.assertEqual(StaffingPersonQualification.query.filter_by(person_id=pid,qualification_key='deice',active=True).count(),1)
