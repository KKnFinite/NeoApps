"""Private mission deltas and independent readers in loopback PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import os
import json
import unittest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from app import create_app
from app.extensions import db
from app.models import (
    NeoScorpionFuelingEvent, NeoScorpionFuelWorkState, NeoScorpionSortTruck,
    NeoScorpionTailFuelState, SortDateMission, SortDateParkingAssignment, SortDateTailState,
)
from app.services import neoscorpion as fuel
from app.services.neoscorpion_spear import _readiness_reasons
from tests import test_neoscorpion_dispatch_delta as cases
from tests import test_neoscorpion_dispatch_planning as fixtures

URI=os.environ.get('NEOSTAFFING_TEST_POSTGRES_URL')


@unittest.skipUnless(URI, 'Requires disposable loopback PostgreSQL')
class DispatchDeltaPostgresTest(cases.DispatchDeltaTest):
    def setUp(self):
        url=make_url(URI)
        if url.host not in {'localhost','127.0.0.1'} or not url.database.startswith('neostaffing_test_'):
            raise RuntimeError('Refusing non-disposable PostgreSQL')
        schema='dispatch_delta_'+uuid4().hex
        engine=create_engine(URI,connect_args={'connect_timeout':5})
        with engine.begin() as connection: connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        def drop():
            with engine.begin() as connection: connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            engine.dispose()
        self.addCleanup(drop)
        def local(config):
            return create_app(type('DeltaPostgresConfig',(config,),dict(SQLALCHEMY_DATABASE_URI=URI,
                SQLALCHEMY_ENGINE_OPTIONS={'connect_args':{'connect_timeout':5,'options':
                    f'-csearch_path={schema} -clock_timeout=3000 -cstatement_timeout=10000'}})))
        with patch.object(fixtures,'create_app',local): super().setUp()

    def _departure_with_parking_and_fuel(self, flight, tail, offset, position):
        case = self.case
        mission = case.fixture._mission(flight, tail, 25000, offset, destination="ONT")
        parking = SortDateParkingAssignment(
            sort_date_operation_id=case.operation.id, tail_number=tail,
            ramp_code="C", position_code=position, lane_number=1,
        )
        inbound = NeoScorpionTailFuelState(
            sort_date_operation_id=case.operation.id, tail_number=tail, inbound_fuel_lbs=12000,
        )
        db.session.add_all([parking, inbound])
        return mission, parking, inbound

    def _dispatch_rows(self):
        case = self.case
        with case.client.application.test_request_context():
            return {
                row["mission"].id: row
                for row in fuel.fuel_dispatch_context(case.gateway, include_spear=False)["rows"]
            }

    def test_visit_parking_uses_posted_evidence_even_when_missing(self):
        from app.services.neoscorpion_resource_timing import load_visits
        c = self.case
        work = db.session.get(NeoScorpionFuelWorkState, c.assignment.active_work_state_id)
        work.performance_context = {**work.performance_context, "resource_timing": {"parking": "D05"}}
        db.session.commit()

        def visit():
            visits, truncated = load_visits(c.operation)
            self.assertFalse(truncated)
            return next(v for v in visits if v["id"] == work.id)

        original = visit()
        self.assertEqual(original["parking"], "D05")
        fuel.complete_fueled_assignment(c.gateway, c.dispatcher, c.assignment.id)
        db.session.commit()
        posted = NeoScorpionFuelingEvent.query.filter_by(fuel_assignment_id=c.assignment.id).one()
        posted.performance_snapshot = {**posted.performance_snapshot, "resource_timing": {"parking": "B02"}}
        db.session.commit()
        final = visit()
        self.assertEqual(final["parking"], "B02")
        posted.performance_snapshot = {**posted.performance_snapshot, "resource_timing": None}
        db.session.commit()
        self.assertEqual(visit(), dict(final, parking=None))
        self.assertEqual(work.performance_context["resource_timing"]["parking"], "D05")

    def test_dispatch_keeps_excluded_work_and_unassigned_missions_in_one_read(self):
        c = self.case
        other = c.fixture._mission("1701", "N700UP", 25000, 11)
        c.mission.departure_status = "cancelled"
        db.session.commit()
        oid, mid, other_id = c.operation.id, c.mission.id, other.id
        db.session.expire_all()
        queries = []
        def record(conn, cur, sql, *args):
            queries.append(sql)
        event.listen(db.engine, "before_cursor_execute", record)
        try:
            missions, assignments = fuel._dispatch_missions_and_assignments(SimpleNamespace(id=oid))
            self.assertEqual([m.id for m in missions], [other_id])
            self.assertEqual(set(assignments), {mid})
            self.assertEqual(assignments[mid].sort_date_mission.departure_status, "cancelled")
            self.assertEqual(len(queries), 1)
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

    def test_assumed_here_satisfies_only_aircraft_readiness(self):
        mission, parking, inbound = self._departure_with_parking_and_fuel("UPS128", "N498UP", 240, "09")
        db.session.add(SortDateTailState(
            sort_date=mission.sort_date, gateway_code=mission.gateway_code, sort_name=mission.sort_name,
            tail_number="N497UP", operational_status="spare",
        ))
        db.session.commit()

        rows = self._dispatch_rows()
        self.assertNotIn("N497UP", {row["tail_number"] for row in rows.values()})
        row = rows[mission.id]
        self.assertEqual(row["tail_presence_state"], "assumed_here")
        self.assertEqual(row["arrival_status"], "Assumed Here")
        self.assertEqual(row["arrival_eta"], "-")
        self.assertIsNone(row["arrival_mission"])
        self.assertIsNone(row["fuel_work_state"])
        self.assertTrue(row["ready_to_assign"])
        self.assertEqual(row["dispatch_status_key"], "ready")
        self.assertEqual(
            _readiness_reasons(row, spear_settings=SimpleNamespace(incoming_early_staging_minutes=10),
                               now_utc=mission.planned_datetime_utc - timedelta(hours=1)),
            (),
        )

        for record, attribute, missing in (
            (mission, "planned_fuel_load", "Required Fuel Load"),
            (inbound, "inbound_fuel_lbs", "Inbound Fuel / verified measurement"),
            (parking, "position_code", "Parking"),
        ):
            with self.subTest(missing=missing):
                previous = getattr(record, attribute)
                if record is parking:
                    db.session.delete(parking)
                else:
                    setattr(record, attribute, None)
                db.session.commit()
                row = self._dispatch_rows()[mission.id]
                self.assertEqual(row["tail_presence_state"], "assumed_here")
                self.assertEqual(row["dispatch_status_key"], "pending")
                self.assertEqual(row["mission_data_missing"], (missing,))
                if record is not parking:
                    setattr(record, attribute, previous)
                    db.session.commit()

        mission.assigned_tail_number = None
        db.session.commit()
        row = self._dispatch_rows()[mission.id]
        self.assertEqual(row["tail_presence_state"], "tail_tbd")
        self.assertEqual(row["dispatch_status_key"], "pending")
        self.assertIn("Tail", row["mission_data_missing"])

    def test_delayed_inbound_crosses_departure_and_remains_pending_until_block_in(self):
        # Both overnight patterns. One aircraft subsequently had an actual
        # Block-Out and the other never acquired a saved Block-Out.
        pairs = []
        for i, (turn, late, actual) in enumerate(((81, 35, 32), (110, 11, 4))):
            dep, _, _ = self._departure_with_parking_and_fuel(
                f"UPS{150+i}", f"N{480+i}UP", 314 + i*4, f"0{7+i}")
            arrival = SortDateMission(
                sort_date_operation_id=dep.sort_date_operation_id, sort_date=dep.sort_date,
                gateway_code=dep.gateway_code, sort_name=dep.sort_name, mission_type="arrival",
                mission_source="master", flight_number=f"UPS{250+i}", origin="SDF",
                destination=dep.gateway_code, timezone=dep.timezone,
                assigned_tail_number=dep.assigned_tail_number, arrival_status="en_route",
                planned_datetime_utc=dep.planned_datetime_utc - timedelta(minutes=turn),
                eta_datetime_utc=dep.planned_datetime_utc + timedelta(minutes=late))
            db.session.add(arrival)
            pairs.append((dep, arrival, actual))
        db.session.commit()
        rows = self._dispatch_rows()
        operation = self.case.operation
        revision = fuel.fuel_dispatch_mission_revision(operation.id)
        for dep, inbound, _ in pairs:
            row = rows[dep.id]
            self.assertEqual(row["arrival_mission"].id, inbound.id)
            self.assertEqual(row["tail_presence_state"], "not_arrived")
            self.assertFalse(row["ready_to_assign"])
            self.assertEqual(row["fuel_status_secondary"], "AWAITING ARRIVAL")
        for dep, inbound, actual in pairs:
            inbound.actual_block_in_datetime_utc = dep.planned_datetime_utc + timedelta(minutes=actual)
            inbound.arrival_status = "arrived"
        db.session.commit()
        self.assertNotEqual(revision, fuel.fuel_dispatch_mission_revision(operation.id))
        rows = self._dispatch_rows()
        for dep, inbound, _ in pairs:
            self.assertEqual(rows[dep.id]["tail_presence_state"], "arrived")
            self.assertTrue(rows[dep.id]["ready_to_assign"])
        revision = fuel.fuel_dispatch_mission_revision(operation.id)
        dep = pairs[1][0]
        dep.actual_block_out_datetime_utc = dep.planned_datetime_utc + timedelta(minutes=64)
        db.session.commit()
        self.assertNotEqual(revision, fuel.fuel_dispatch_mission_revision(operation.id))
        self.assertEqual(self._dispatch_rows()[dep.id]["arrival_mission"].id, pairs[1][1].id)

    def test_return_applies_only_to_its_later_departure_and_tail(self):
        first, _, _ = self._departure_with_parking_and_fuel("UPS128", "N498UP", 120, "09")
        second, _, _ = self._departure_with_parking_and_fuel("UPS129", "N499UP", 240, "10")
        second.assigned_tail_number = first.assigned_tail_number
        arrival = SortDateMission(
            sort_date_operation_id=first.sort_date_operation_id, sort_date=first.sort_date,
            gateway_code=first.gateway_code, sort_name=first.sort_name, mission_type="arrival",
            mission_source="manual", flight_number="UPS130", origin="ONT",
            destination=first.gateway_code, timezone=first.timezone,
            assigned_tail_number=first.assigned_tail_number, arrival_status="scheduled",
            planned_datetime_utc=first.planned_datetime_utc - timedelta(minutes=15),
            eta_datetime_utc=first.planned_datetime_utc + timedelta(minutes=45),
        )
        db.session.add(arrival)
        db.session.commit()

        rows = self._dispatch_rows()
        self.assertEqual(rows[first.id]["dispatch_status_key"], "ready")
        self.assertIsNone(rows[first.id]["arrival_mission"])
        self.assertEqual(rows[second.id]["dispatch_status_key"], "pending")
        self.assertEqual(rows[second.id]["dispatch_status_detail"], "AWAITING ARRIVAL")
        self.assertEqual(rows[second.id]["arrival_mission"].id, arrival.id)

        # A personal projection without the second outbound must agree.
        from app.services.neoermac_tail_presence import arrival_presence_by_tail, departure_tail_presence
        evidence = arrival_presence_by_tail(self.case.operation, arrivals=[arrival])
        self.assertEqual(departure_tail_presence(first, evidence)["state"], "assumed_here")
        self.assertEqual(departure_tail_presence(second, evidence)["state"], "not_arrived")

        arrival.arrival_status = "on_ground"
        db.session.commit()
        row = self._dispatch_rows()[second.id]
        self.assertEqual(row["dispatch_status_key"], "ready")
        self.assertEqual(row["arrival_status"], "On Ground")
        self.assertIsNone(row["arrival_mission"].actual_block_in_datetime_utc)
        arrival.arrival_status = "cancelled"
        db.session.commit()
        row = self._dispatch_rows()[second.id]
        self.assertEqual(row["dispatch_status_key"], "pending")
        self.assertIsNone(row["arrival_mission"])
        self.assertEqual(row["arrival_eta"], "-")

        arrival.arrival_status = "arrived"
        arrival.actual_block_in_datetime_utc = arrival.eta_datetime_utc + timedelta(minutes=10)
        db.session.commit()
        rows = self._dispatch_rows()
        self.assertEqual(rows[first.id]["arrival_status"], "Assumed Here")
        self.assertEqual(rows[second.id]["tail_presence_state"], "arrived")
        self.assertEqual(rows[second.id]["arrival_status"], "Arrived")
        self.assertEqual(rows[second.id]["dispatch_status_key"], "ready")
        self.assertEqual(rows[second.id]["arrival_mission"].actual_block_in_datetime_utc,
                         arrival.actual_block_in_datetime_utc)

        second.assigned_tail_number = "N499UP"
        db.session.commit()
        row = self._dispatch_rows()[second.id]
        self.assertEqual(row["tail_number"], "N499UP")
        self.assertEqual(row["arrival_status"], "Assumed Here")
        self.assertIsNone(row["arrival_mission"])
        self.assertEqual(row["dispatch_status_key"], "ready")
        second.departure_status = "cancelled"
        db.session.commit()
        self.assertNotIn(second.id, self._dispatch_rows())

    def test_arrival_changes_reach_critical_rows_without_full_arrival_hydration(self):
        case = self.case
        app = case.client.application
        _, previous = self.initial()
        revision = case.client.get('/neoscorpion/fuel-dispatch/revision').json
        case.arrival.arrival_status = 'unloaded'
        db.session.commit()
        updated_revision = case.client.get('/neoscorpion/fuel-dispatch/revision').json
        self.assertNotEqual(updated_revision["tail_revision"], revision["tail_revision"])
        self.assertEqual(updated_revision["revision"], revision["revision"])

        arrivals, selects = [], []
        def loaded(session, item):
            if isinstance(item, SortDateMission) and item.mission_type == 'arrival':
                arrivals.append(item.id)
        def record(conn, cursor, sql, *args):
            selects.append(' '.join(sql.lower().split()))
        with app.app_context():
            engine = db.engine
            event.listen(Session, 'loaded_as_persistent', loaded)
            event.listen(engine, 'before_cursor_execute', record)
            try:
                response = case.client.get('/neoscorpion/fuel-dispatch/live-panel',
                    query_string={'completion_only': '1', 'delta': '1'},
                    headers={'X-Neo-Dispatch-Fingerprints': json.dumps(previous)})
            finally:
                event.remove(engine, 'before_cursor_execute', record)
                event.remove(Session, 'loaded_as_persistent', loaded)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["tail_revision"], updated_revision["tail_revision"])
        self.assertIn('Unloaded', response.json['html'])
        self.assertIn('>COMPLETE</button>', response.json['html'])
        self.assertEqual(arrivals, [])
        self.assertEqual(sum('from neoscorpion_fueling_events ' in sql for sql in selects), 1)
        self.assertEqual(sum('from users where users.is_active' in sql for sql in selects), 1)
        self.assertEqual(sum('from gateway_memberships join neo_nodes' in sql for sql in selects), 1)
        _, full_page_critical = self.initial()
        self.assertEqual(response.json['fingerprints'], full_page_critical)

    def test_new_uplift_keeps_posted_inventory_and_matches_initial_controls(self):
        from app.services import neoscorpion as fuel
        c = self.case
        fuel.complete_fueled_assignment(c.gateway, c.dispatcher, c.assignment.id)
        db.session.commit()
        posting = NeoScorpionFuelingEvent.query.filter_by(fuel_assignment_id=c.assignment.id).one()
        _, completed = self.initial()
        fuel.start_follow_up_fuel_cycle(c.gateway, c.dispatcher, c.assignment.id, "uplift", "55.0",
                                       c.fueler.id, c.truck.id)
        db.session.commit()
        critical = c.capture(completed).json
        self.assertIn("UPLIFT", critical["html"])
        self.assertEqual(c.assignment.current_cycle_number, 2)
        self.assertEqual(c.selection.current_gallons, 7000)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(), 1)
        with c.client.application.test_request_context():
            context = fuel.fuel_dispatch_context(c.gateway, include_spear=False)
            truck = next(v for v in context["truck_visuals"] if v["truck_id"] == c.truck.id)
            self.assertEqual(truck["inventory_posting_id"], posting.id)
        _, expected = self.initial()
        self.assertEqual(critical["fingerprints"], expected)

    def test_independent_simultaneous_readers_preserve_visit_event_and_inventory(self):
        c=self.case;app=c.client.application;email=c.dispatcher.email
        before=(NeoScorpionFuelWorkState.query.count(),NeoScorpionFuelingEvent.query.count(),c.selection.current_gallons)
        readers=[]
        # Establish authentication before racing read-only requests. Holding a
        # synthetic outer app context across login can retain last-login locks.
        for _ in range(2):
            with app.app_context():
                client=app.test_client();client.post('/login',data={'email':email,'password':'TestPassword123!'})
                initial=client.get('/neoscorpion/fuel-dispatch')
                readers.append((client,*cases.fingerprints(initial.text)))
        capturing=Event();start=Barrier(2,action=capturing.set);writes=[]
        engine=db.engine
        def record(conn,cur,sql,*args):
            if capturing.is_set() and sql.lstrip().split()[0].upper() in {'INSERT','UPDATE','DELETE'}:writes.append(sql)
        def read(index):
            with app.app_context():
                client,full,critical=readers[index]
                start.wait(10)
                try:
                    response=client.get('/neoscorpion/fuel-dispatch/live-panel?missions_delta=1',headers={
                        'X-Neo-Dispatch-Parts':__import__('json').dumps(full),
                        'X-Neo-Dispatch-Fingerprints':__import__('json').dumps(critical)})
                    return response.status_code, response.json['html'].count('data-dispatch-reuse=')
                finally:
                    db.session.remove()
        event.listen(engine,'before_cursor_execute',record)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(read,range(2)))
        finally: event.remove(engine,'before_cursor_execute',record)
        self.assertEqual(writes,[])
        self.assertTrue(all(status==200 and reused>0 for status,reused in results))
        db.session.expire_all()
        self.assertEqual((NeoScorpionFuelWorkState.query.count(),NeoScorpionFuelingEvent.query.count(),
            db.session.get(NeoScorpionSortTruck,c.selection.id).current_gallons),before)
