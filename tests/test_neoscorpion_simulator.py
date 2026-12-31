"""Focused historical simulator checks. Use the Analytics gateway and mission fixture."""
from datetime import timedelta
import unittest

from sqlalchemy import event

from app.extensions import db
from app.models import Gateway, NeoScorpionSettings, NeoScorpionTopOffEvent as Trip, SortDateOperation
from app.services.neoscorpion_simulator import evidence
from app.services.neoscorpion_density import density_evidence, density_label
from tests import test_neoscorpion_sort_fuel_totals as totals
from tests import test_neoscorpion_analytics as analytics
from tests.test_neorain_sort_refresh import configure_sort_window


class SimulatorTest(unittest.TestCase):
    def setUp(self):
        self.t = analytics.AnalyticsTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.f = self.t.f
        configure_sort_window(self.f.gateway, self.t.op.sort_date)

    def test_delayed_inbound_quantity_and_trip_filter(self):
        t, f = self.t, self.f
        t.m.planned_datetime_utc = t.start + timedelta(hours=1)
        t.arrival(t.op, t.start + timedelta(minutes=75))
        t.m.planned_fuel_updated_at = t.start
        f._tail_fuel(t.m, inbound_lbs=11500).updated_at = t.start
        truck = f._nightly_truck("102", 9900)
        for i, duration in enumerate((29, 30, 42, None)):
            sent = t.start + timedelta(hours=i)
            keys = dict(sort_date_operation_id=t.op.id, fuel_truck_id=truck.id,
                        inventory_verified=True, inventory_epoch=1)
            row = Trip(**keys, kind="sent", occurred_at_utc=sent, gallons=2000)
            db.session.add(row)
            db.session.flush()
            if duration:
                db.session.add(Trip(**keys, kind="returned", occurred_at_utc=sent + timedelta(minutes=duration),
                                    gallons=9900, sent_event_id=row.id))
        db.session.commit()
        db.session.add(NeoScorpionSettings(gateway_id=f.gateway.id, fuel_density_lbs_per_gallon=8))
        db.session.commit()
        result = evidence(f.gateway, t.op.id)
        self.assertEqual(result["end"], 480)
        self.assertEqual(result["stats"]["count"], 2)
        self.assertEqual(result["stats"]["average"], 36)
        job, = result["jobs"]
        self.assertEqual((job["load"], job["qty"], job["gal"]), (120, 120, 5000))
        self.assertEqual(job["arrival"], 195)
        self.assertEqual(job["densityLabel"], "unknown (modeled 6.7)")

    def test_segment_densities_revise_only_remaining_pounds_at_truck_change(self):
        t, f = self.t, self.f
        f._tail_fuel(t.m, inbound_lbs=11500).updated_at = t.start
        t.m.planned_fuel_updated_at = t.start
        self.operation = t.op
        self.truck = f._nightly_truck("102")
        assignment = f._assignment(t.m, self.truck)
        for i, (rate, gallons) in enumerate(((6.7, 1000), (6.8, 3900)), 1):
            segment = totals.SortFuelTotalsIntegrationTest._event(self, assignment, i, gallons)
            segment.performance_snapshot = density_evidence(1, rate)
            segment.started_at_utc = t.start + timedelta(minutes=20*i)
            segment.ended_at_utc = segment.started_at_utc + timedelta(minutes=10)
        db.session.commit()
        data = evidence(f.gateway, t.op.id)
        job, = data["jobs"]
        self.assertEqual((job["gal"], job["actualGal"]), (5000, 4900))
        self.assertEqual((job["edits"][0]["at"], job["edits"][0]["gal"]), (160, 4941))
        self.assertEqual([b["densityLabel"] for b in data["actual"]], ["6.7 (configured)", "6.8 (configured)"])

    def test_unknown_and_unavailable_are_distinct(self):
        self.assertEqual(density_label({}), "Unknown")
        for invalid in (None, 0, -1, "NaN", "Infinity"):
            self.assertEqual(density_label(density_evidence(1, invalid)), "Unavailable")

    def test_unclassified_lease_uses_only_dated_inbound_and_actual_arrival(self):
        t, f = self.t, self.f
        t.m.assigned_tail_number = "N123AB"
        t.m.planned_datetime_utc = t.start + timedelta(hours=3)
        fuel = f._tail_fuel(t.m, inbound_lbs=11500)
        fuel.updated_at = t.start + timedelta(minutes=130)
        db.session.commit()
        result = evidence(f.gateway, t.op.id)
        self.assertNotIn("rates", result)
        job, = result["jobs"]
        self.assertEqual((job["load"], job["qty"], job["gal"]), (240, 250, 5000))
        self.assertIsNone(job["arrival"])
        t.arrival(t.op, t.start, tail=t.m.assigned_tail_number)
        fuel.inbound_fuel_lbs = None
        db.session.commit()
        job, = evidence(f.gateway, t.op.id)["jobs"]
        self.assertEqual(job["arrival"], 120)
        self.assertIsNone(job["gal"])

    def test_permission_isolation_and_on_demand_only(self):
        path = "/neoscorpion/reports/analytics/simulator"
        client = self.f.client
        self.assertNotEqual(client.get(path+"?sort=1").status_code, 200)
        self.f._login_user("analytics", "simulator")
        other = Gateway(code="OTH", name="Other")
        db.session.add(other)
        db.session.flush()
        op = SortDateOperation(sort_date=self.t.op.sort_date, sort_name="night",
                               gateway_code=other.code, gateway_id=other.id)
        db.session.add(op)
        db.session.commit()
        statements = []

        def capture(_conn, _cursor, sql, *_args):
            statements.append(sql)

        event.listen(db.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, db.engine, "before_cursor_execute", capture)
        page = client.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("FROM sort_date_missions", " ".join(statements))
        self.assertNotIn("live_revision.js", page.text)
        self.assertEqual(client.get(f"{path}?sort={op.id}").status_code, 400)
        self.assertEqual(client.get(path+"?sort=invalid").status_code, 400)
        result = client.get(f"{path}?sort={self.t.op.id}")
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.cache_control.no_store)
        self.assertIsNone(result.json["jobs"][0]["gal"])
