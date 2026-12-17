"""Forecasts agree with the existing epoch-aware exactly-once posting."""
from datetime import timedelta
import unittest
from app.extensions import db
from app.models import NeoScorpionFuelingEvent
from app.services import neoscorpion as fuel
from app.services.neoscorpion_inventory import apply_reading
from tests import test_neoscorpion_segments_postgres as pg


@unittest.skipUnless(pg.URI,'Requires disposable local PostgreSQL')
class FutureInventoryPostgresTest(unittest.TestCase):
    setUp=pg.PhysicalSegmentPostgresTest.setUp
    drop_schema=pg.PhysicalSegmentPostgresTest.drop_schema
    prepare=pg.PhysicalSegmentPostgresTest.prepare
    save=pg.PhysicalSegmentPostgresTest.save
    off=pg.PhysicalSegmentPostgresTest.off
    final_data=pg.PhysicalSegmentPostgresTest.final_data

    def test_tanks_and_work_refresh_together_without_writes(self):
        from sqlalchemy import event
        from app.models import NeoScorpionFuelWorkState, NeoScorpionFuelTankState
        self.save(self.start + timedelta(minutes=10), **self.final_data())
        aid = self.assignment.id
        empty = NeoScorpionFuelWorkState(fuel_assignment_id=aid, tail_number=self.work.tail_number,
                                        visit_number=2)
        db.session.add(empty)
        db.session.commit()
        work_id, empty_id = self.work.id, empty.id
        expected = [(t.id, t.tank_code, t.remaining_lbs, t.actual_lbs) for t in
                    NeoScorpionFuelTankState.query.filter_by(fuel_work_state_id=work_id)
                    .order_by(NeoScorpionFuelTankState.id)]
        self.assertEqual(len(expected), 3)
        db.session.expire_all()
        queries = []
        def record(conn, cur, sql, *args):
            queries.append(sql)
        event.listen(db.engine, "before_cursor_execute", record)
        try:
            loaded = {w.id: w for w in fuel._work_with_tanks([aid])}
            self.assertEqual(loaded[empty_id].tank_states, [])
            self.assertEqual([(t.id, t.tank_code, t.remaining_lbs, t.actual_lbs)
                              for t in loaded[work_id].tank_states], expected)
            db.session.flush()
            self.assertEqual(len(queries), 1)
            self.assertFalse(db.session.dirty or db.session.deleted)
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

    def test_verification_interval_preserves_release_order_and_physical_owner(self):
        from app.models import NeoScorpionFuelWorkState
        from app.services.neoscorpion_inventory import physical_interval
        active, _ = physical_interval(self.operation, self.truck.id)
        self.assertTrue(active)
        self.off()
        released = self.work.off_at_utc
        for number in (2, 3):
            other = NeoScorpionFuelWorkState(
                fuel_assignment_id=self.assignment.id, tail_number=self.work.tail_number,
                visit_number=number, physical_truck_id=self.truck.id,
                physical_fueler_user_id=self.fueler.id, ended_early_at_utc=released)
            db.session.add(other)
            db.session.flush()
        active, previous = physical_interval(self.operation, self.truck.id)
        self.assertFalse(active)
        self.assertEqual((previous.id, previous.physical_fueler_user_id), (other.id, self.fueler.id))
        other.performance_context = {"duplicate_of_work_id": self.work.id}
        db.session.flush()
        self.assertNotEqual(physical_interval(self.operation, self.truck.id)[1].id, other.id)

    def finish(self,reading_mode):
        self.save(self.start+timedelta(minutes=10),**self.final_data());self.off()
        apply_reading(self.gateway,self.operation,self.selection,self.dispatcher,8000,mode=reading_mode)
        db.session.commit()
        row=next(r for r in fuel.fuel_dispatch_context(self.gateway)['rows'] if r['mission'].id==self.mission.id)
        expected=8000 if reading_mode=='physical' else 5000
        self.assertEqual(row['projected_truck_gallons'],expected)
        self.assertEqual(self.selection.current_gallons,8000)
        baseline=fuel.fueler_context(self.gateway,self.fueler,assignment_id=self.assignment.id)['rows'][0]['edit_baseline']
        fuel.submit_fueler_assignment(self.gateway,self.fueler,self.assignment.id,expected=baseline);db.session.commit()
        for _ in range(2):
            fuel.complete_fueled_assignment(self.gateway,self.dispatcher,self.assignment.id);db.session.commit()
        db.session.refresh(self.selection)
        self.assertEqual(self.selection.current_gallons,expected)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(),1)

    def test_physical_reading_already_covers_transfer(self):self.finish('physical')
    def test_baseline_correction_still_deducts_unposted_transfer_once(self):self.finish('baseline')
