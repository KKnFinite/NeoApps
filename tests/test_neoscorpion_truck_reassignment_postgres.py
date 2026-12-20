"""Dispatcher truck reassignment against isolated PostgreSQL visits and transactions."""
from datetime import timedelta
import unittest
from unittest.mock import patch

from app.extensions import db
from app.models import (NeoScorpionFuelAuditEntry, NeoScorpionFuelingEvent, NeoScorpionFuelWorkState,
                        NeoScorpionSortTruck, NeoScorpionTruckInventoryAudit)
from app.models.neoscorpion_spear_observation import NeoScorpionSpearObservation
from app.services import neoscorpion as fuel
from app.services.neoscorpion_assets import _assert_inventory_measurement_safe
from app.services.neoscorpion_rolldown import report_context
from tests import test_neoscorpion_segments_postgres as pg


def receipt(assignment):
    return dict(confirm_zero_transfer="yes", expected_cycle=assignment.current_cycle_number,
                expected_tail=assignment.confirmed_tail_number, expected_work_ref=assignment.active_work_state_id,
                expected_assigned_fueler_user_id=assignment.assigned_fueler_user_id,
                expected_assigned_truck_id=assignment.assigned_truck_id,
                expected_assignment_version=assignment.updated_at.isoformat())


@unittest.skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class ReleasedTruckTravelTest(unittest.TestCase):
    def setUp(self):
        from tests import test_neoscorpion_dispatch_planning as factory
        from tests.test_motherbrain_block_out_authority_postgres import postgres_setup
        from tests.test_neoscorpion_fueling_start import FuelingStartHotfixTest
        self.case = case = FuelingStartHotfixTest()
        postgres_setup(self, factory, case.setUp)
        self.addCleanup(case.doCleanups)
        from app.services.neoscorpion_schema import ensure_neoscorpion_production_schema
        db.session.commit()
        with patch.dict(case.fixture.app.config, {"TESTING": False}):
            ensure_neoscorpion_production_schema(case.fixture.app)
        case.prepare()

    def release(self, same_ramp=False):
        from tests.neoscorpion_start_workflow import previous_physical
        from app.models import SortDateParkingAssignment
        c = self.case
        if same_ramp:
            destination = SortDateParkingAssignment.query.filter_by(tail_number="N491UP").one()
            destination.ramp_code, destination.position_code = "A", "A03"
            db.session.commit()
        previous, original = previous_physical(c, position="A04")
        self.assertEqual(c.row()["truck_start_reason"], "TRUCK STILL FUELING")
        with self.assertRaisesRegex(ValueError, "TRUCK STILL FUELING"):
            c.confirm()
        db.session.rollback()
        backup = c.fixture._nightly_truck("BACKUP")
        db.session.commit()
        fuel.reassign_assignment_truck(c.gateway, c.dispatcher, previous.id, backup.id,
                                       expected=receipt(previous), now_utc=c.now)
        db.session.commit()
        self.assertIsNone(original.off_at_utc)
        self.assertEqual(original.physical_finalized_at_utc, c.now)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(), 0)
        return c

    def test_cross_ramp(self):
        c = self.release()
        row = c.row()
        self.assertEqual(row["truck_start_reason"], "COMING FROM ALPHA · ~2 MIN")
        self.assertEqual(row["truck_travel_until"], (c.now+timedelta(minutes=2)).isoformat()+"Z")
        self.assertEqual(c.row(c.now+timedelta(seconds=121))["truck_start_reason"], "TRUCK ON PENDING")

    def test_same_ramp(self):
        c = self.release(same_ramp=True)
        self.assertEqual(c.row()["truck_travel_until"], c.now.isoformat()+"Z")
        self.assertTrue(c.confirm()[0])


@unittest.skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class TruckReassignmentTest(unittest.TestCase):
    setUp = pg.PhysicalSegmentPostgresTest.setUp
    prepare = pg.PhysicalSegmentPostgresTest.prepare
    drop_schema = pg.PhysicalSegmentPostgresTest.drop_schema
    concurrent = pg.PhysicalSegmentPostgresTest.concurrent
    save = pg.PhysicalSegmentPostgresTest.save

    def replace(self, truck, **changes):
        expected = {**receipt(self.assignment), **changes}
        return fuel.reassign_assignment_truck(self.gateway, self.dispatcher, self.assignment.id,
                                              truck.id, expected=expected)

    def test_preserves_aircraft_data_and_releases_on_visit_without_off(self):
        self.save(self.start + timedelta(minutes=1), apu_running="no", remaining_left="6",
                  remaining_ctr="0", remaining_right="6", actual_left="6", actual_ctr="0",
                  actual_right="6", notes="Keep these measurements")
        new = self.fixture._nightly_truck("R2")
        db.session.commit()
        original_on = self.work.manual_on_at_utc
        observations = NeoScorpionSpearObservation.query.count()
        inventory = NeoScorpionTruckInventoryAudit.query.count()
        audit_count = NeoScorpionFuelAuditEntry.query.count()
        target = self.assignment.sort_date_mission.planned_fuel_load
        stale = receipt(self.assignment)
        replacement = self.replace(new).fuel_work_state
        db.session.commit()
        self.assertNotEqual(replacement.id, self.work.id)
        self.assertEqual(self.assignment.active_work_state_id, replacement.id)
        self.assertEqual(self.assignment.current_cycle_number, 1)
        self.assertEqual(self.assignment.assigned_fueler_user_id, self.fueler.id)
        self.assertEqual(self.work.physical_truck_id, self.truck.id)
        self.assertEqual(self.work.manual_on_at_utc, original_on)
        self.assertIsNotNone(self.work.physical_finalized_at_utc)
        self.assertIsNone(self.work.off_at_utc)
        self.assertIsNone(self.work.ended_early_at_utc)
        self.assertEqual(replacement.physical_truck_id, new.id)
        self.assertIsNone(replacement.on_at_utc)
        self.assertIsNone(replacement.manual_on_at_utc)
        self.assertIsNone(replacement.confirmed_on_at_utc)
        self.assertEqual(replacement.physical_required_fuel_lbs, target)
        self.assertEqual(replacement.notes, "Keep these measurements")
        self.assertIs(replacement.apu_running, False)
        self.assertEqual(replacement.apu_confirmed_at_utc, self.work.apu_confirmed_at_utc)
        def tanks(work):
            return {t.tank_code:(t.remaining_lbs,t.actual_lbs) for t in work.tank_states}
        self.assertEqual(tanks(replacement), tanks(self.work))
        self.assertEqual(len(tanks(replacement)), 3)
        self.assertEqual(NeoScorpionFuelAuditEntry.query.count(), audit_count + 1)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(), 0)
        self.assertEqual(NeoScorpionTruckInventoryAudit.query.count(), inventory)
        self.assertEqual(NeoScorpionSpearObservation.query.count(), observations)
        _assert_inventory_measurement_safe(self.operation.id, self.truck.id)
        report = report_context(self.gateway, self.operation)
        receipts = [entry for entry in report["export_rows"] if entry["Event"] == "REASSIGN TRUCK"]
        self.assertEqual({entry["Truck"] for entry in receipts}, {self.truck.truck_number, new.truck_number})
        self.assertTrue(report["fleet"]["duration_unknown"])
        self.assertFalse(any(entry["Source ID"] == f"work:{self.work.id}:off" for entry in report["export_rows"]))
        with self.assertRaises(fuel.FuelerDataConflict):
            fuel.save_fueler_entry(self.gateway, self.fueler, dict(assignment_id=self.assignment.id,
                physical_work_id=self.work.id, physical_sequence=self.work.physical_sequence_number,
                notes="Stale Fueler screen"))
        self.assertEqual(self.work.notes, "Keep these measurements")
        with self.assertRaises(fuel.FuelerDataConflict):
            fuel.reassign_assignment_truck(self.gateway, self.dispatcher, self.assignment.id, self.truck.id, expected=stale)
        db.session.rollback()
        fuel.confirm_fueler_truck_on(self.gateway, self.fueler, self.assignment.id, expected_cycle=1,
            expected_tail=self.mission.assigned_tail_number, expected_truck_id=new.id, expected_work_ref=replacement.id,
            require_work_ref=True)
        db.session.commit()
        self.assertIsNotNone(replacement.manual_on_at_utc)
        self.assertEqual(replacement.manual_on_truck_id,new.id)
        self.assertEqual(self.work.manual_on_at_utc,original_on)

    def test_contradictions_availability_and_confirmation(self):
        new = self.fixture._nightly_truck("R2")
        db.session.commit()
        with self.assertRaisesRegex(ValueError, "Confirm"):
            self.replace(new, confirm_zero_transfer="")
        for field, value in (("physical_transfer_gallons", 40), ("physical_transfer_review", True)):
            setattr(self.work, field, value)
            db.session.flush()
            with self.assertRaisesRegex(ValueError, "conflicts"):
                self.replace(new)
            db.session.rollback()
        self.save(self.start + timedelta(minutes=1), remaining_left="6", actual_left="7")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.replace(new)
        db.session.rollback()
        self.save(self.start + timedelta(minutes=2), actual_left="6")
        selection = NeoScorpionSortTruck.query.filter_by(fuel_truck_id=new.id).one()
        selection.status = "topping_off"
        db.session.flush()
        with self.assertRaisesRegex(ValueError, "topping off"):
            self.replace(new)
        db.session.rollback()
        other = self.fixture._mission("UPS9901","N492UP",25000,2)
        self.fixture._assignment(other, truck=new)
        db.session.commit()
        with self.assertRaisesRegex(ValueError, "assigned to another"):
            self.replace(new)
        self.assertEqual(self.assignment.assigned_truck_id, self.truck.id)
        self.assertIsNone(self.work.physical_finalized_at_utc)

    def test_only_dispatch_editors_can_reassign_and_submission_locks_visit(self):
        new = self.fixture._nightly_truck("R2")
        db.session.commit()
        pg.PhysicalSegmentPostgresTest.login(self, self.fueler)
        response = self.client.post("/neoscorpion/fuel-dispatch/reassign-truck",
            data={**receipt(self.assignment), "assignment_id": self.assignment.id, "replacement_truck_id": new.id},
            headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.assignment.assigned_truck_id, self.truck.id)
        self.work.fueler_submitted_at_utc = self.start + timedelta(minutes=2)
        db.session.flush()
        with self.assertRaisesRegex(ValueError, "completion changed"):
            self.replace(new)
        self.assertIsNone(self.work.physical_finalized_at_utc)

    def test_before_on_and_rollback_after_allocating_replacement(self):
        new = self.fixture._nightly_truck("R2")
        parked = self.fixture._nightly_truck("R3")
        other = self.fixture._mission("UPS9901","N492UP",25000,2)
        assignment = self.fixture._assignment(other, truck=parked)
        db.session.commit()
        expected = receipt(assignment)
        def replace():
            return fuel.reassign_assignment_truck(self.gateway,self.dispatcher,assignment.id,new.id,expected=expected)
        count = NeoScorpionFuelWorkState.query.count()
        with patch.object(fuel,"_new_fuel_audit",side_effect=RuntimeError("abort")), self.assertRaises(RuntimeError):
            replace()
        db.session.rollback()
        self.assertEqual(assignment.assigned_truck_id, parked.id)
        self.assertEqual(NeoScorpionFuelWorkState.query.count(), count)
        work = replace().fuel_work_state
        db.session.commit()
        self.assertIsNone(work.manual_on_at_utc)
        self.assertEqual(work.tail_number, other.assigned_tail_number)
        self.assertEqual(work.physical_truck_id, new.id)

    def test_transferred_fuel_requires_existing_swap_and_posts_once(self):
        new = self.fixture._nightly_truck("R2")
        self.save(self.start + timedelta(minutes=1), **pg.PhysicalSegmentPostgresTest.final_data(self))
        db.session.commit()
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.replace(new)
        with self.assertRaises(ValueError):
            fuel.swap_assignment_truck(self.gateway, self.dispatcher, self.assignment.id, new.id)
        db.session.rollback()
        pg.PhysicalSegmentPostgresTest.off(self)
        pg.PhysicalSegmentPostgresTest.submit_current(self)
        swapped = fuel.swap_assignment_truck(self.gateway, self.dispatcher, self.assignment.id, new.id)
        db.session.commit()
        self.assertEqual(swapped.fueling_event.transfer_fuel_gallons, 3000)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(), 1)
        nightly = NeoScorpionSortTruck.query.filter_by(fuel_truck_id=self.truck.id).one()
        self.assertEqual(nightly.current_gallons, 7000)
        self.assertEqual(self.assignment.assigned_truck_id, new.id)
        self.assertIsNotNone(self.work.off_at_utc)

    def test_two_dispatchers_cannot_replace_the_same_visit(self):
        trucks = [self.fixture._nightly_truck(number).id for number in ("R2","R3")]
        db.session.commit()
        expected = receipt(self.assignment)
        aid = self.assignment.id
        def replace(index, gateway, fueler, dispatcher):
            fuel.reassign_assignment_truck(gateway,dispatcher,aid,trucks[index],expected=expected)
            return "changed"
        self.assertCountEqual(self.concurrent(replace), ["changed","conflict"])
        self.assertEqual(NeoScorpionFuelWorkState.query.count(), 2)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(), 0)
