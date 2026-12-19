"""Only projected facts from the selected gateway and eligible departure."""
from datetime import datetime, timedelta
import unittest

from sqlalchemy import event

from app.extensions import db
from app.models import (
    NeoScorpionFuelAuditEntry, NeoScorpionFuelCycleHistory, NeoScorpionFuelWorkState,
    SortDateMission, SortDateOperation, Gateway,
)
from app.services.neoscorpion_analytics import generate
from tests import test_neoscorpion_dispatch_planning as fixtures


class AnalyticsTest(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.NeoScorpionDispatchPlanningTest()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.op = self.f.operation
        self.now = datetime(2026, 8, 19, 9)
        self.start = self.now - timedelta(hours=5)
        self.m = self.f._mission("UPS410", "N100UP", 45000, 0)
        self.m.created_at = self.start
        self.m.planned_fuel_updated_at = self.start + timedelta(hours=2)

    def data(self):
        return generate(self.f.gateway, {self.op.id}, now=self.now)["sorts"][0]["missions"]

    def arrival(self, op, when, tail="N100UP"):
        row = SortDateMission(sort_date=op.sort_date, sort_name=op.sort_name,
            sort_date_operation_id=op.id, gateway_code=op.gateway_code, mission_type="arrival",
            origin="MSP", destination="RFD", flight_number="UPS411", assigned_tail_number=tail,
            actual_block_in_datetime_utc=when, planned_datetime_utc=self.start)
        db.session.add(row)
        return row

    def test_carry_over_intervening_departure_and_missing_evidence(self):
        previous = SortDateOperation(sort_date=self.op.sort_date-timedelta(days=1),
            sort_name="night", gateway_code=self.op.gateway_code, gateway_id=self.f.gateway.id)
        db.session.add(previous)
        db.session.flush()
        old = self.arrival(previous, self.start-timedelta(hours=7))
        db.session.commit()
        self.assertEqual(self.data()[0]["arrival"], 16*3600)
        old.actual_block_out_datetime_utc = self.start
        db.session.commit()
        self.assertIsNone(self.data()[0]["arrival"])
        self.arrival(self.op, None)
        self.m.planned_fuel_updated_at = None
        db.session.commit()
        row = self.data()[0]
        self.assertIsNone(row["arrival"])
        self.assertTrue(row["undated"])
        self.assertEqual(row["loads"], [])

    def test_late_block_in_is_counted_but_not_a_subsequent_return(self):
        self.m.planned_datetime_utc = self.start + timedelta(hours=1)
        inbound = self.arrival(self.op, None)
        inbound.eta_datetime_utc = self.start + timedelta(hours=2)
        inbound.arrival_status = "en_route"
        db.session.commit()
        self.assertIsNone(self.data()[0]["arrival"])
        inbound.actual_block_in_datetime_utc = inbound.eta_datetime_utc
        inbound.arrival_status = "arrived"
        db.session.commit()
        self.assertEqual(self.data()[0]["arrival"], 25*3600)
        later = self.f._mission("UPS412", "N102UP", 30000, 300)
        later.assigned_tail_number = self.m.assigned_tail_number
        later.planned_datetime_utc = self.start + timedelta(hours=4)
        db.session.commit()
        first, second = self.data()
        self.assertIsNone(first["arrival"])
        self.assertEqual(second["arrival"], 25*3600)

    def test_later_scheduled_return_cannot_supply_an_earlier_departure(self):
        self.arrival(self.op, self.start + timedelta(hours=1))
        db.session.commit()
        self.assertIsNone(self.data()[0]["arrival"])

    def test_swap_excludes_other_tail_and_retired_departures(self):
        self.m.planned_datetime_utc = self.start + timedelta(hours=3)
        self.arrival(self.op, self.start, "N101UP")
        self.arrival(self.op, self.start+timedelta(hours=1))
        self.f._mission("UPS412", "N102UP", 30000, 3).departure_status = "cancelled"
        self.f._mission("UPS413", "N103UP", 30000, 4).master_retirement = {"retired": True}
        a = self.f._assignment(self.m)
        db.session.add(NeoScorpionFuelWorkState(fuel_assignment_id=a.id, tail_number="N101UP",
                                               manual_on_at_utc=self.start))
        db.session.commit()
        row, = self.data()
        self.assertEqual(row["arrival"], 24*3600)
        self.assertEqual(row["loads"], [[25*3600, 45000]])
        self.assertFalse(row["initial"])
        self.assertEqual(row["visits"], [])

    def test_first_truck_and_pre_uplift_revision(self):
        a = self.f._assignment(self.m)
        a.truck_assigned_at_utc = self.now
        a.current_cycle_number = 2
        for i, old in enumerate((None, "12")):
            db.session.add(NeoScorpionFuelAuditEntry(sort_date_operation_id=self.op.id,
                fuel_assignment_id=a.id, action="swap_truck", field_name="assigned_truck_id",
                old_value=old, new_value=str(i+12), reason="Dispatcher recorded the truck assignment.",
                changed_by_user_id=self.op.generated_by_user_id, created_at=self.start+timedelta(hours=i)))
        db.session.add(NeoScorpionFuelCycleHistory(sort_date_operation_id=self.op.id,
            fuel_assignment_id=a.id, mission_id=self.m.id, cycle_number=1, label="FUEL",
            snapshot={"_uplift_rollbacks": [{"started_at": self.m.planned_fuel_updated_at.isoformat(),
                "tail": self.m.assigned_tail_number, "mission": {"planned_fuel_load": 37000,
                "planned_fuel_updated_at": self.start.isoformat(),
                "fuel_completed_at_utc": (self.start+timedelta(hours=1)).isoformat()}}]}))
        db.session.commit()
        row, = self.data()
        self.assertEqual(row["truck"], 23*3600)
        self.assertTrue(row["truckVerified"])
        self.assertEqual(row["loads"], [[23*3600, 37000], [25*3600, 45000]])
        self.assertEqual(row["completions"], [[24*3600, 25*3600]])

    def test_authorization_no_automatic_report_and_cross_gateway_denied(self):
        path = "/neoscorpion/reports/analytics"
        self.assertNotEqual(self.f.client.get(path+"/data?sort=1").status_code, 200)
        self.f._login_user("analytics", "simulator")
        other = Gateway(code="OTH", name="Other")
        db.session.add(other)
        db.session.flush()
        op = SortDateOperation(sort_date=self.op.sort_date, sort_name="night",
                               gateway_code=other.code, gateway_id=other.id)
        db.session.add(op)
        db.session.commit()
        statements = []
        def capture(_conn, _cursor, sql, *_args):
            statements.append(sql)
        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            page = self.f.client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertNotIn("FROM sort_date_missions", " ".join(statements))
            self.assertNotIn("live_revision.js", page.text)
            self.assertEqual(self.f.client.get(f"{path}/data?sort={op.id}&sort={self.op.id}").status_code, 400)
            self.assertEqual(self.f.client.get(f"{path}/data?sort={self.op.id}").status_code, 200)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
