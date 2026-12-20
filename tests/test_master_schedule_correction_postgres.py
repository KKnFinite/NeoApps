from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Event
from unittest import TestCase, skipUnless

from sqlalchemy import event, update

from app.extensions import db
from app.models import (
    FlightApiReviewItem, NeoErmacBuildingLineup, NeoRainDelayInfo, NeoScorpionFuelAssignment,
    SortDateGoogleMissionLink, SortDateMission,
)
from app.services.flight_api import accept_review_item, pending_review_items_for_operation, process_api_flights_for_operation
from app.services.google_motherbrain_live_missions import apply_google_motherbrain_live_mission_batch
from app.services.google_rain_integration_mode import NEO_ONLY, set_rain_integration_mode
from app.services.sort_date_operations import generate_sort_date_operation_from_master
from tests import test_motherbrain_routes as fixtures
from tests.html_contracts import document
from tests.test_motherbrain_block_out_authority_postgres import URI, postgres_setup
from tests.test_neorain_sort_refresh import configure_sort_window


@skipUnless(URI, "Requires disposable loopback PostgreSQL")
class MasterCorrectionTest(TestCase):
    def setUp(self):
        self.f = fixtures.MotherBrainRoutesTest()
        postgres_setup(self, fixtures, self.f.setUp)
        self.addCleanup(self.f.tearDown)
        self.gateway = self.f.rfd_gateway
        day = date(2026, 12, 7)
        _, opening = configure_sort_window(self.gateway, day)
        self.f.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = opening + timedelta(hours=5)
        set_rain_integration_mode(self.gateway, "night", NEO_ONLY)
        self.master = self.f._add_master(flight_number="UPS0674", destination="MCI", planned_time_local=time(3, 38))
        self.inbound = self.f._add_master(flight_number="UPS0673", origin="MCI", mission_type="arrival", planned_time_local=time(23, 15))
        self.other = self.f._add_master(flight_number="UPS0820", destination="MCI")
        db.session.commit()
        self.op = generate_sort_date_operation_from_master(day, "RFD", "night")
        self.dep = SortDateMission.query.filter_by(master_flight_schedule_id=self.master.id).one()
        self.arr = SortDateMission.query.filter_by(master_flight_schedule_id=self.inbound.id).one()
        self.dep.assigned_tail_number = self.arr.assigned_tail_number = "N989CM"
        # Google echoed the existing template time without changing its value.
        self.dep.planned_source = "google_motherbrain"
        self.dep.actual_pure_pull_time_local = time(1, 50)
        self.asset = NeoScorpionFuelAssignment(sort_date_operation_id=self.op.id, sort_date_mission_id=self.dep.id)
        self.link = SortDateGoogleMissionLink(sort_date_operation_id=self.op.id, sort_date_mission_id=self.dep.id,
            source_sheet="Outbound", source_row=33, mission_type="departure", last_flight_number="UPS0674",
            last_tail_number="N989CM", pending_tail_number="N111UP", pending_swap_flight_number="UPS0674")
        db.session.add_all([self.asset, self.link, NeoErmacBuildingLineup(gateway_id=self.gateway.id,
            runout_key="green_runout", runout_name="D1-D4 Belts", east_destination_1="MCI",
            flight_assignments={"east_destination_1": self.master.id})])
        db.session.commit()

    def edit(self, master, flight, **changes):
        values = dict(flight_number=flight, mission_type=master.mission_type, origin=master.origin,
                      destination=master.destination, planned_time_local=master.planned_time_local.strftime("%H:%M"))
        values.update(changes)
        return self.f.client.post(f"/motherbrain/master-schedule/{master.id}/edit",
                                  data=self.f._master_schedule_form_data(**values))

    def test_correct_active_sort_and_ignore_stale_sources(self):
        revisions = ("/neorain/outbound/revision", "/neoscorpion/fuel-dispatch/revision", "/neosubzero/outbound/revision")
        prior = [self.f.client.get(path).json for path in revisions]
        ids = self.dep.id, self.asset.id, self.link.id
        crews = sorted(row.id for row in self.dep.crew_assignments)
        self.assertEqual(self.edit(self.master, "GXA0674", planned_time_local="04:05", pure_pull_time_local="03:05").status_code, 302)
        self.assertEqual(self.dep.id, ids[0])
        self.assertEqual(self.dep.planned_datetime_local, datetime(2026, 12, 8, 4, 5))
        self.assertEqual((self.dep.pure_pull_time_local, self.dep.actual_pure_pull_time_local), (time(3,5), time(1,50)))
        self.assertEqual(sorted(row.id for row in self.dep.crew_assignments), crews)
        self.assertEqual((self.asset.sort_date_mission_id, self.link.sort_date_mission_id), (ids[0], ids[0]))
        self.assertEqual(self.link.pending_tail_number, "N111UP")
        for path, before in zip(revisions, prior):
            self.assertNotEqual(self.f.client.get(path).json, before, path)
        for path in ("/neoscorpion/fuel-dispatch","/neorain/outbound","/neosubzero/outbound","/neoermac/view-outbound"):
            self.assertIn(b"GXA0674", self.f.client.get(path).data, path)
        self.assertIn("GXA0674",self.f.client.get(f"/neoraiden/state?gateway=RFD&operation_id={self.op.id}").json["html"])
        def google(number, row):
            return apply_google_motherbrain_live_mission_batch(self.op, "departure", [dict(sheet_row=row,
                flight_number=number, destination="MCI", effective_tail="N989CM")])["results"][0]
        self.assertEqual(google("5X674", 33)["status"], "skipped")
        self.assertEqual(google("UPS0674", 41)["status"], "skipped")
        pending = FlightApiReviewItem(sort_date_operation_id=self.op.id, gateway_id=self.gateway.id,
            gateway_code="RFD", sort_name="night", sort_date=self.op.sort_date, mission_type="departure",
            review_key="old-import", flight_number="UPS0674", destination="MCI")
        db.session.add(pending)
        db.session.commit()
        self.assertNotIn(pending, pending_review_items_for_operation(self.op))
        with self.assertRaisesRegex(ValueError, "superseded"):
            accept_review_item(pending)
        self.assertEqual(google("GXA0674", 41)["mission_id"], ids[0])
        self.assertEqual(self.dep.flight_number, "GXA0674")
        obsolete = {"direction":"departure", "number":"UPS0674", "airline":{"icao":"UPS"},
                    "departure":{"airport":"RFD"}, "arrival":{"airport":"MCI"}}
        result = process_api_flights_for_operation(self.gateway, self.op, [obsolete], apply=True)
        self.assertFalse(result["matched"])
        self.assertFalse(result["review_items"])
        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=self.op.id, mission_type="departure").count(), 2)
        next_op = generate_sort_date_operation_from_master(self.op.sort_date + timedelta(days=7), "RFD", "night")
        self.assertEqual({m.flight_number for m in next_op.missions}, {"GXA0674", "UPS0820", "UPS0673"})

    def test_replaced_inbound_and_collision_rollback(self):
        self.assertEqual(self.edit(self.inbound, "GXA0673").status_code, 302)
        retired = self.f._mission(operation=self.op, mission_type="arrival", flight_number="UPS0673",
            origin="MCI", destination="RFD", assigned_tail_number="N989CM", arrival_status="cancelled",
            planned_datetime_utc=self.arr.planned_datetime_utc, master_retirement={"status":"scheduled"})
        db.session.add(retired)
        db.session.commit()
        from app.services.neoermac_tail_presence import arrival_presence_by_tail, departure_tail_presence
        def presence():
            return departure_tail_presence(self.dep, arrival_presence_by_tail(self.op))
        self.assertGreater(retired.id, self.arr.id)
        self.assertEqual(presence()["arrival_mission_id"], self.arr.id)
        self.assertFalse(presence()["is_present"])
        dispatch = document(self.f.client.get("/neoscorpion/fuel-dispatch")).one(**{"data-dispatch-mission-id":str(self.dep.id)})
        self.assertNotIn("Cancelled", dispatch.text)
        retired.actual_block_in_datetime_utc = self.arr.planned_datetime_utc - timedelta(minutes=10)
        self.assertEqual(presence()["arrival_mission_id"], self.arr.id)
        self.assertEqual(presence()["evidence_mission_id"], retired.id)
        self.assertTrue(presence()["has_actual_block_in"])
        db.session.commit()
        dispatch = document(self.f.client.get("/neoscorpion/fuel-dispatch")).one(**{"data-dispatch-mission-id":str(self.dep.id)})
        self.assertNotIn("Cancelled", dispatch.text)
        self.assertIn("Arrived", dispatch.text)
        self.assertIsNone(self.arr.actual_block_in_datetime_utc)
        self.assertEqual(self.edit(self.master, "5X820", planned_time_local="04:45").status_code, 400)
        collision = self.f._mission(self.op,"arrival","UPS0819")
        db.session.add(collision)
        db.session.commit()
        self.assertEqual(self.edit(self.master, "5X819", planned_time_local="04:45").status_code, 409)
        self.assertEqual((self.master.flight_number, self.dep.flight_number), ("UPS0674", "UPS0674"))
        self.assertEqual(self.master.planned_time_local, time(3,38))

    def test_two_worked_departures_or_different_schedule_preserve_both_ids(self):
        db.session.delete(self.link)
        db.session.commit()
        row = dict(sheet_row=33, effective_tail="N989CM", flight_number="GXA0674",
                   destination="MCI", planned_time="03:39")
        result = apply_google_motherbrain_live_mission_batch(self.op, "departure", [row])["results"][0]
        self.assertTrue(result["created"])
        imported = db.session.get(SortDateMission, result["mission_id"])
        db.session.commit()
        def rejected(reason):
            response = self.edit(self.master, "GXA0674")
            self.assertEqual(response.status_code, 409)
            self.assertIn(reason, response.get_data(as_text=True))
            self.assertEqual(self.dep.flight_number, "UPS0674")
            self.assertEqual(self.master.flight_number, "UPS0674")
            self.assertIsNone(imported.master_flight_schedule_id)
            self.assertEqual(db.session.get(SortDateGoogleMissionLink, result["correlation_id"]).sort_date_mission_id, imported.id)
        rejected("scheduled times differ")
        imported.planned_datetime_local = self.dep.planned_datetime_local
        imported.planned_datetime_utc = self.dep.planned_datetime_utc
        imported.actual_pure_pull_time_local = time(2, 5)
        db.session.commit()
        rejected("both missions carry protected records")
        self.assertEqual(imported.actual_pure_pull_time_local, time(2, 5))

    def _arrival_correction_fixture(self):
        sort_date = date(2026, 12, 9)
        _, opening = configure_sort_window(self.gateway, sort_date)
        self.f.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = opening + timedelta(hours=4)
        self.inbound.active = False  # The old master is retired. Its Monday mission remains historical.
        master = self.f._add_master(mission_type="arrival", flight_number="UPS0674",
            origin="MCI", planned_time_local=time(23, 15), aircraft_type="757",
            active_days="tuesday,wednesday,thursday")
        db.session.commit()
        operation = generate_sort_date_operation_from_master(sort_date, "RFD", "night")
        placeholder = SortDateMission.query.filter_by(master_flight_schedule_id=master.id).one()
        google_row = dict(sheet_row=15, effective_tail="N447UP", flight_number="UPS0673",
            origin="MCI", planned_time="23:15", operational_time="23:55", status="ARRIVED")
        result = apply_google_motherbrain_live_mission_batch(operation, "arrival", [google_row])["results"][0]
        self.assertTrue(result["created"], result)
        actual = db.session.get(SortDateMission, result["mission_id"])
        self.assertEqual(actual.actual_block_in_datetime_utc, datetime(2026, 12, 10, 5, 55))
        actual.mission_source = "manual"  # Arrival Planning changes the source label.
        actual.wave = "1"
        delay = NeoRainDelayInfo(sort_date_mission_id=actual.id, notes="Preserve the recorded arrival.")
        db.session.add(delay)
        db.session.commit()
        link = db.session.get(SortDateGoogleMissionLink, result["correlation_id"])
        return operation, master, placeholder, actual, link, delay

    def _correct_arrival(self, master, **changes):
        data = dict(active_days=["tuesday", "wednesday", "thursday"], aircraft_type="757")
        data.update(changes)
        return self.edit(master, "UPS0673", **data)

    def _assert_retained_arrival(self, operation, master, unused_id, actual, link, delay):
        self.assertIsNone(db.session.get(SortDateMission, unused_id))
        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id).one().id, actual.id)
        self.assertEqual((actual.master_flight_schedule_id, actual.flight_number, actual.mission_source),
                         (master.id, "UPS0673", "manual"))
        self.assertEqual((actual.arrival_status, actual.assigned_tail_number, actual.wave), ("arrived", "N447UP", "1"))
        self.assertEqual(actual.actual_block_in_datetime_utc, datetime(2026, 12, 10, 5, 55))
        self.assertEqual(actual.actual_block_in_source, "google_motherbrain")
        self.assertEqual(actual.planned_source, "google_motherbrain")
        self.assertEqual(actual.tail_source, "google_motherbrain")
        self.assertEqual((delay.sort_date_mission_id, link.sort_date_mission_id), (actual.id, actual.id))
        self.assertEqual(actual.master_template["superseded_flights"], [["UPS674", "MCI"]])
        self.assertEqual(actual.master_template["reconciled_missions"][-1]["retained_id"], actual.id)
        self.assertEqual(actual.master_template["reconciled_missions"][-1]["google_link_id"], link.id)
        self.assertEqual(master.active_days, "tuesday,wednesday,thursday")
        self.assertEqual(master.flight_number, "UPS0673")
        stale = dict(sheet_row=16, effective_tail="N447UP", flight_number="UPS0674", origin="MCI",
                     planned_time="23:15", status="DEP")
        result = apply_google_motherbrain_live_mission_batch(operation, "arrival", [stale])["results"][0]
        self.assertEqual(result["status"], "skipped")
        self.assertIn("superseded", result["reason"])
        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id).count(), 1)

    def test_equivalent_google_number_keeps_worked_arrival(self):
        operation, master, placeholder, actual, link, delay = self._arrival_correction_fixture()
        actual.flight_number = link.last_flight_number = "UPS673"
        db.session.commit()
        unused = placeholder.id
        self.assertEqual(self._correct_arrival(master).status_code, 302)
        self._assert_retained_arrival(operation, master, unused, actual, link, delay)

    def test_adopts_manually_edited_arrival_when_unused_placeholder_remains(self):
        operation, master, placeholder, actual, link, delay = self._arrival_correction_fixture()
        unused_id = placeholder.id
        crew_ids = sorted(row.id for row in actual.crew_assignments)
        self.assertEqual(self._correct_arrival(master).status_code, 302)
        self._assert_retained_arrival(operation, master, unused_id, actual, link, delay)
        self.assertEqual(sorted(row.id for row in actual.crew_assignments), crew_ids)

    def test_adopts_manually_edited_arrival_after_confirmed_placeholder_removal(self):
        from app.services.live_collaboration import entity_version
        operation, master, placeholder, actual, link, delay = self._arrival_correction_fixture()
        unused_id = placeholder.id
        self.f._login_motherbrain_role("arrival-reconciler", "master")
        response = self.f.client.post(f"/motherbrain/operations/{operation.id}/missions/{unused_id}/delete",
            data={"confirm_mission_id": str(unused_id), "expected_version": entity_version(placeholder)},
            headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200, response.get_json())
        receipts = list(operation.mission_removals)
        self.assertEqual(receipts[0]["mission_id"], unused_id)
        link.last_flight_number = "UPS0999"
        db.session.commit()
        rejected = self._correct_arrival(master)
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("does not uniquely confirm", rejected.get_data(as_text=True))
        self.assertIsNone(actual.master_flight_schedule_id)
        self.assertEqual(master.flight_number, "UPS0674")
        link.last_flight_number = "UPS0673"
        db.session.commit()
        self.assertEqual(self._correct_arrival(master).status_code, 302)
        self._assert_retained_arrival(operation, master, unused_id, actual, link, delay)
        self.assertEqual(operation.mission_removals, receipts)
        future = generate_sort_date_operation_from_master(operation.sort_date + timedelta(days=1), "RFD", "night")
        self.assertEqual([(m.flight_number, m.arrival_status) for m in future.missions], [("UPS0673", "scheduled")])
        self.assertEqual(self.arr.flight_number, "UPS0673")

    def test_conflicting_source_or_independent_work_rolls_back_correction(self):
        operation, master, placeholder, actual, link, _ = self._arrival_correction_fixture()
        for field, wrong, message in (
            ("last_tail_number", "N491UP", "does not uniquely confirm"),
            ("pending_tail_number", "N491UP", "resolve the pending Google tail swap"),
        ):
            with self.subTest(field=field):
                prev = getattr(link, field)
                setattr(link, field, wrong)
                db.session.commit()
                response = self._correct_arrival(master)
                self.assertEqual(response.status_code, 409)
                self.assertIn(message, response.get_data(as_text=True))
                self.assertEqual(master.flight_number, "UPS0674")
                self.assertIsNone(actual.master_flight_schedule_id)
                self.assertEqual(placeholder.master_flight_schedule_id, master.id)
                setattr(link, field, prev)
                db.session.commit()
        placeholder.actual_block_in_datetime_utc = datetime(2026, 12, 10, 5, 10)
        db.session.commit()
        response = self._correct_arrival(master)
        self.assertEqual(response.status_code, 409)
        self.assertIn("both missions carry protected records", response.get_data(as_text=True))
        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id).count(), 2)

    def test_concurrent_pull_is_rechecked_before_google_mission_is_removed(self):
        db.session.delete(self.link)
        db.session.commit()
        result = apply_google_motherbrain_live_mission_batch(self.op, "departure", [
            dict(sheet_row=33, effective_tail="N989CM", flight_number="GXA0674", destination="MCI", planned_time="03:38")
        ])["results"][0]
        self.assertTrue(result["created"])
        db.session.commit()
        engine, imported_id = db.engine, result["mission_id"]
        pending, locking = Event(), Event()

        def write_pull():
            with engine.begin() as connection:
                connection.execute(update(SortDateMission).where(SortDateMission.id == imported_id)
                                   .values(actual_pure_pull_time_local=time(2, 5)))
                pending.set()
                self.assertTrue(locking.wait(10))

        def observe_candidate_lock(conn, cursor, statement, parameters, context, many):
            if ("FOR UPDATE" in statement and "WHERE sort_date_missions.id =" in statement
                    and imported_id in parameters.values()):
                locking.set()

        with ThreadPoolExecutor(1) as pool:
            writer = pool.submit(write_pull)
            self.assertTrue(pending.wait(10))
            event.listen(engine, "before_cursor_execute", observe_candidate_lock)
            try:
                response = self.edit(self.master, "GXA0674")
            finally:
                event.remove(engine, "before_cursor_execute", observe_candidate_lock)
                locking.set()
            writer.result(timeout=10)
        self.assertEqual(response.status_code, 409)
        self.assertIn("both missions carry protected records", response.get_data(as_text=True))
        self.assertEqual(self.master.flight_number, "UPS0674")
        self.assertEqual(db.session.get(SortDateMission, imported_id).actual_pure_pull_time_local, time(2, 5))
