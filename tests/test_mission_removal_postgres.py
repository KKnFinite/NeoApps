"""Remove an erroneous plan through MotherBrain against disposable PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (FlightApiReviewItem, MasterFlightSchedule, NeoErmacBuildingLineup, NeoRainDelayInfo,
    NeoScorpionFuelAssignment, NeoScorpionFuelTruck, NeoScorpionFuelingEvent, NeoScorpionFuelWorkState,
    NeoSubZeroPretreatState, SortDateCrewAssignment, SortDateMission, SortDateOperation,
    SortDateGoogleMissionLink, SortDateTailState)
from app.services.flight_api import process_api_flights_for_operation
from app.services.google_motherbrain_live_missions import apply_google_motherbrain_live_mission_batch
from app.services.google_rain_integration_mode import NEO_ONLY, set_rain_integration_mode
from app.services.live_collaboration import entity_version
from app.services.neoscorpion_assets import record_nightly_operational_change
from app.services.master_schedule_sync import reconcile_current_sort, master_template
from app.services.sort_date_operations import sync_sort_operation_with_master
from tests import test_flight_api_import as api
from tests import test_motherbrain_departure_parking_postgres as parking
from tests.html_contracts import document


@skipUnless(parking.URI, "Requires disposable loopback PostgreSQL")
class MissionRemovalTest(TestCase):
    def setUp(self):
        self.case = parking.DepartureParkingPostgresTest()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.f, self.op = self.case.fixture, self.case.operation
        self.client, self.gateway = self.case.client, self.f.rfd_gateway
        set_rain_integration_mode(self.gateway, "night", NEO_ONLY)
        db.session.commit()

    def seed(self, flight="UPS7130", direction="departure"):
        master = self.f._add_master(gateway_id=self.gateway.id, mission_type=direction, flight_number=flight,
                                    active_days=self.op.sort_date.strftime("%A"))
        db.session.flush()
        sync_sort_operation_with_master(self.op)
        mission = SortDateMission.query.filter_by(master_flight_schedule_id=master.id).one()
        mission.assigned_tail_number = "N491UP"
        db.session.commit()
        return mission

    def url(self, mission):
        return f"/motherbrain/operations/{self.op.id}/missions/{mission.id}/delete"

    def remove(self, mission, **fields):
        return self.client.post(self.url(mission), data=dict({"confirm_mission_id": str(mission.id),
            "expected_version": entity_version(mission)}, **fields), headers={"Accept": "application/json"})

    def test_unused_alp_arrival_keeps_review_and_blocks_runway_evidence(self):
        mission = self.seed("UPS7131", "arrival")
        review = FlightApiReviewItem(sort_date_operation_id=self.op.id, gateway_id=self.gateway.id,
            gateway_code="RFD", sort_date=self.op.sort_date, sort_name=self.op.sort_name, mission_type="arrival",
            review_key="alp:arrival:7131:SDF::202612180340", review_status="accepted", flight_number=mission.flight_number,
            origin="SDF", destination="RFD", api_status="ALP", raw_payload='{"source":"ALP"}',
            accepted_mission_id=mission.id, runway_time_utc=mission.planned_datetime_utc)
        db.session.add(review)
        db.session.commit()
        self.assertNotEqual(self.remove(mission).status_code, 200)
        review.runway_time_utc = None
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code, 200)
        self.assertEqual((review.review_status, review.accepted_mission_id, review.api_status),
                         ("ignored", None, "ALP"))

    def test_master_arrival_departure_reimport_and_shared_identity(self):
        arrival = self.seed("UPS7131", "arrival")
        departure = self.seed("UPS7132")
        other = self.seed("UPS7133")
        self.case.place("N491UP", "D08")
        tail = SortDateTailState(sort_date=self.op.sort_date, gateway_code="RFD", sort_name="night", tail_number="N491UP")
        link = SortDateGoogleMissionLink(sort_date_operation=self.op, sort_date_mission=arrival,
            mission_type="arrival", source_sheet="Inbound source", source_row=3, last_flight_number="UPS7131")
        db.session.add_all([tail, link])
        review = FlightApiReviewItem(sort_date_operation_id=self.op.id, gateway_id=self.gateway.id,
            gateway_code="RFD", sort_date=self.op.sort_date, sort_name=self.op.sort_name, mission_type="departure",
            review_key="departure|UPS7132", review_status="accepted", flight_number=departure.flight_number,
            origin="RFD", destination="SDF", accepted_mission_id=departure.id)
        db.session.add(review)
        db.session.commit()
        mid, aid, did = departure.master_flight_schedule_id, arrival.id, departure.id
        for m in (arrival, departure):
            self.assertEqual(self.remove(m).status_code, 200)
        self.assertIsNone(link.sort_date_mission_id)
        self.assertEqual((review.review_status, review.accepted_mission_id), ("ignored", None))
        self.assertEqual(self.remove(departure).status_code, 404)
        self.assertEqual(self.case.parking("N491UP").position_code, "D08")
        self.assertEqual(db.session.get(SortDateTailState, tail.id).tail_number, "N491UP")
        self.assertEqual(SortDateCrewAssignment.query.filter(SortDateCrewAssignment.sort_date_mission_id.in_([aid,did])).count(), 0)
        self.assertEqual(SortDateMission.query.one().id, other.id)
        self.assertEqual(len(self.op.mission_removals), 2)
        self.assertEqual(sync_sort_operation_with_master(self.op)["added"], [])
        master = db.session.get(MasterFlightSchedule, mid)
        reconcile_current_sort(master, self.gateway, master_template(master))
        for direction, flight, airport in (("arrival","5X07131","origin"),("departure","UPS7132","destination")):
            row = dict(sheet_row=9, flight_number=flight, effective_tail="N491UP", **{airport: "SDF"})
            result = apply_google_motherbrain_live_mission_batch(self.op, direction, [row])
            self.assertEqual(result["skipped_count"], 1)
            self.assertIn("removed", result["results"][0]["reason"])
            source = api.FlightApiImportTest()._api_flight(mission_type=direction, number=flight, call_sign=flight,
                origin="SDF" if direction=="arrival" else "RFD", destination="RFD" if direction=="arrival" else "SDF")
            process_api_flights_for_operation(self.gateway, self.op, [source], apply=True)
        self.assertFalse(FlightApiReviewItem.query.filter_by(review_status="pending").count())
        self.assertEqual(SortDateMission.query.one().id, other.id)
        future = self.f._operation(sort_date=self.op.sort_date + timedelta(days=7))
        db.session.add(future)
        db.session.flush()
        self.assertEqual(len(sync_sort_operation_with_master(future)["added"]), 3)
        self.assertEqual(MasterFlightSchedule.query.count(), 3)
        self.assertTrue(master.active)
        self.assertEqual(self.case.post("UPS7132","N491UP").status_code, 302)
        restored = SortDateMission.query.filter_by(sort_date_operation_id=self.op.id, flight_number="UPS7132").one()
        self.assertNotEqual(restored.id, did)

    def test_scoped_authority_confirmation_and_stale_posts(self):
        mission = self.seed()
        for role in ("watcher", "operator", "simulator"):
            self.f._login_motherbrain_role("remove-"+role, role)
            self.assertEqual(self.remove(mission).status_code, 403)
            self.assertEqual(self.client.get(self.url(mission)).status_code, 403)
            planning = self.client.get(f"/motherbrain/operations/{self.op.id}/alp/departure")
            self.assertNotIn(f'aria-label="Delete departure {mission.flight_number}"', planning.get_data(as_text=True))
        from app.models import GatewayNodeRole, NeoNode
        from app.services.access_control import get_user_gateway_membership
        broader = self.f._login_motherbrain_role("other-node-master", "master")
        membership = get_user_gateway_membership(broader, self.gateway.code)
        node = NeoNode.query.filter_by(code="motherbrain").one()
        scoped = GatewayNodeRole.query.filter_by(gateway_membership_id=membership.id, node_id=node.id).one()
        scoped.role = "simulator"
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code, 403)
        self.f._login_motherbrain_role("remove-master", "master")
        self.assertEqual(self.client.get(self.url(mission)).status_code, 200)
        for invalid in ({"expected_version": ""}, {"expected_version": "stale","force_overwrite":"1"},
                        {"confirm_mission_id": "0"}):
            self.assertEqual(self.remove(mission, **invalid).status_code, 409)
        old_version = entity_version(mission)
        mission.assigned_tail_number = "N492UP"
        db.session.commit()
        self.assertEqual(self.remove(mission, expected_version=old_version).status_code, 409)
        foreign = self.f._gateway("SDF","Louisville")
        op = self.f._operation(gateway_id=foreign.id, gateway_code="SDF")
        db.session.add(op)
        db.session.commit()
        self.assertEqual(self.client.post(f"/motherbrain/operations/{op.id}/missions/{mission.id}/delete").status_code,404)
        self.op.locked_at_utc = self.op.generated_at_utc
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code,409)
        self.op.locked_at_utc = None
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code,200)

    def test_operational_history_and_failed_transaction(self):
        mission = self.seed()
        for field, value in (("departure_status","loading"), ("actual_block_out_datetime_utc",self.op.generated_at_utc),
                             ("planned_fuel_load",0), ("fuel_status","complete")):
            previous = getattr(mission, field)
            setattr(mission,field,value)
            db.session.commit()
            self.assertEqual(self.remove(mission).status_code,409,field)
            setattr(mission,field,previous)
        db.session.commit()
        for child in (NeoRainDelayInfo(sort_date_mission_id=mission.id, notes="Recorded work"),
                      NeoSubZeroPretreatState(sort_date_operation_id=self.op.id, tail_number=mission.assigned_tail_number,
                                             pass1_started_at_utc=self.op.generated_at_utc)):
            db.session.add(child)
            db.session.commit()
            response = self.remove(mission)
            self.assertEqual(response.status_code,409,response.json)
            self.assertIsNotNone(db.session.get(type(child),child.id))
            db.session.delete(child)
            db.session.commit()
        crew = SortDateCrewAssignment.query.filter_by(sort_date_mission_id=mission.id).first()
        crew.assigned_at_utc = self.op.generated_at_utc
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code,409)
        crew.assigned_at_utc = None
        db.session.commit()
        with patch("app.services.mission_removal.record_nightly_operational_change",
                   side_effect=IntegrityError("fixture",None,Exception())):
            self.assertEqual(self.remove(mission).status_code,409)
        self.assertTrue(SortDateMission.query.filter_by(id=mission.id).count())
        self.assertIsNotNone(db.session.get(SortDateCrewAssignment, crew.id))
        self.assertFalse(self.op.mission_removals)

    def test_cancelled_plan_retains_its_identity_and_can_be_restored(self):
        mission = self.seed()

        def action(name):
            return self.client.post(self.url(mission).removesuffix("delete") + name,
                data={"expected_version": entity_version(mission)}, headers={"Accept":"application/json"})
        self.assertEqual(action("cancel").status_code, 200)
        self.assertEqual(self.client.get(self.url(mission)).status_code, 200)
        sync_sort_operation_with_master(self.op)
        db.session.refresh(mission)
        self.assertEqual(mission.departure_status, "cancelled")
        self.assertFalse(self.op.mission_removals)
        self.assertEqual(action("restore").status_code, 200)
        self.assertIsNone(SortDateMission.query.one().departure_status)
        self.assertEqual(self.client.get(self.url(mission)).status_code, 200)

    def test_direct_cancelled_removal_from_both_planning_views(self):
        for direction, number in (("arrival", "UPS7711"), ("departure", "UPS7712")):
            mission = self.seed(number, direction)
            mid, master_id = mission.id, mission.master_flight_schedule_id
            stale = entity_version(mission)
            response = self.client.post(self.url(mission).removesuffix("delete") + "cancel",
                data={"expected_version": stale}, headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 200)
            page = self.client.get(f"/motherbrain/operations/{self.op.id}/alp/{direction}")
            self.assertEqual(page.get_data(as_text=True).count(f'aria-label="Delete {direction} {number}"'), 2)
            confirmation = self.client.get(self.url(mission))
            self.assertIn(b"This flight is cancelled", confirmation.data)
            self.assertEqual(self.remove(mission, expected_version=stale).status_code, 409)
            self.assertEqual(self.remove(mission).status_code, 200)
            self.assertTrue(self.op.mission_removals[-1]["was_cancelled"])
            self.assertEqual(sync_sort_operation_with_master(self.op)["added"], [])
            self.assertFalse(SortDateMission.query.filter_by(id=mid).count())
            self.assertTrue(db.session.get(MasterFlightSchedule, master_id).active)

    def test_cancelled_flight_with_recorded_work_stays_cancelled(self):
        mission = self.seed()
        mission.departure_status = "cancelled"
        mission.actual_block_out_datetime_utc = self.op.generated_at_utc
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code, 409)
        db.session.refresh(mission)
        self.assertEqual(mission.departure_status, "cancelled")
        self.assertFalse(self.op.mission_removals)

    def test_completed_fuel_visit_and_inventory_are_retained(self):
        mission = self.seed()
        truck = NeoScorpionFuelTruck(gateway_id=self.gateway.id, truck_number="DELETE-TEST", remaining_fuel_gallons=6800)
        db.session.add(truck)
        db.session.flush()
        assignment = NeoScorpionFuelAssignment(sort_date_operation_id=self.op.id, sort_date_mission_id=mission.id,
            assigned_truck_id=truck.id, confirmed_tail_number=mission.assigned_tail_number)
        db.session.add(assignment)
        db.session.flush()
        work = NeoScorpionFuelWorkState(fuel_assignment_id=assignment.id, tail_number=mission.assigned_tail_number,
            visit_number=1, physical_truck_id=truck.id, on_at_utc=self.op.generated_at_utc,
            off_at_utc=self.op.generated_at_utc + timedelta(minutes=20))
        db.session.add(work)
        db.session.flush()
        event = NeoScorpionFuelingEvent(sort_date_operation_id=self.op.id, fuel_assignment_id=assignment.id,
            fuel_work_state_id=work.id, fuel_truck_id=truck.id, tail_number=work.tail_number, sequence_number=1,
            transfer_fuel_gallons=1200, started_at_utc=work.on_at_utc, ended_at_utc=work.off_at_utc)
        db.session.add(event)
        db.session.commit()
        self.assertEqual(self.remove(mission).status_code, 409)
        db.session.expire_all()
        self.assertEqual(SortDateMission.query.one().id, mission.id)
        self.assertEqual(NeoScorpionFuelingEvent.query.one().transfer_fuel_gallons, 1200)
        self.assertEqual(NeoScorpionFuelWorkState.query.one().off_at_utc, event.ended_at_utc)
        self.assertEqual(NeoScorpionFuelTruck.query.one().remaining_fuel_gallons, 6800)

    def test_removed_hot_placeholder_stays_removed_when_inbound_repeats(self):
        inbound = {"sheet_row": 4, "P": "9329", "Q": "N460UP", "R": "HOT", "W": "HOT"}
        self.assertEqual(apply_google_motherbrain_live_mission_batch(self.op, "arrival", [inbound])["applied_count"], 1)
        db.session.commit()
        hot = SortDateMission.query.filter_by(mission_type="departure").one()
        arrival_id = SortDateMission.query.filter_by(mission_type="arrival").one().id
        self.assertEqual(self.remove(hot).status_code, 200)
        self.assertEqual(apply_google_motherbrain_live_mission_batch(self.op, "arrival", [inbound])["applied_count"], 1)
        db.session.commit()
        self.assertEqual(SortDateMission.query.one().id, arrival_id)

    def test_stale_google_worker_waits_for_removal_and_new_identity_can_import(self):
        mission = self.seed("UPS7120")
        op_id = self.op.id
        app = self.f.app
        loaded, resume = Event(), Event()

        def import_after_removal():
            with app.app_context():
                op = db.session.get(SortDateOperation, op_id)
                self.assertFalse(op.mission_removals)
                loaded.set()
                self.assertTrue(resume.wait(8))
                row = dict(sheet_row=11, flight_number="5X07120", effective_tail="N491UP", destination="SDF")
                result = apply_google_motherbrain_live_mission_batch(op, "departure", [row])
                db.session.commit()
                return result

        with ThreadPoolExecutor(1) as executor:
            worker = executor.submit(import_after_removal)
            self.assertTrue(loaded.wait(8))
            def finish_removal(state, operation_id):
                resume.set()
                return record_nightly_operational_change(state, operation_id)
            with patch("app.services.mission_removal.record_nightly_operational_change",side_effect=finish_removal):
                self.assertEqual(self.remove(mission).status_code,200)
            self.assertEqual(worker.result(timeout=12)["skipped_count"],1)
        self.assertFalse(SortDateMission.query.count())
        # A different flight can use the same sheet row, tail, route and Sort.
        row = dict(sheet_row=11, flight_number="UPS7121", effective_tail="N491UP", destination="SDF")
        self.assertEqual(apply_google_motherbrain_live_mission_batch(self.op,"departure",[row])["applied_count"],1)
        self.assertEqual(SortDateMission.query.one().flight_number,"UPS7121")

    def test_removal_reaches_boards_revisions_and_presence(self):
        arrival = self.seed("UPS7310","arrival")
        selected = self.seed("UPS7311")
        remaining = self.seed("UPS7312")
        self.case.place("N491UP","D08")
        lineup = NeoErmacBuildingLineup(gateway_id=self.gateway.id,runout_key="green_runout",runout_name="D1-D4 Belts",
            east_destination_1="SDF",east_destination_2="SDF",
            flight_assignments={"east_destination_1":selected.master_flight_schedule_id,
                                "east_destination_2":remaining.master_flight_schedule_id})
        db.session.add(lineup)
        arrival.planned_datetime_utc = selected.planned_datetime_utc - timedelta(hours=2)
        db.session.commit()
        raiden = f"/neoraiden/state?gateway=RFD&operation_id={self.op.id}"
        before = self.client.get(raiden)
        self.assertIn(selected.flight_number, before.json["html"])
        fuel = "/neoscorpion/fuel-dispatch"
        selector = {"data-dispatch-mission-id":str(remaining.id)}
        self.assertNotIn("Assumed Here",document(self.client.get(fuel)).one(**selector).text)
        self.assertEqual(self.remove(arrival).status_code,200)
        self.assertIn("Assumed Here",document(self.client.get(fuel)).one(**selector).text)
        revisions = ["/neorain/outbound/revision",fuel+"/revision","/neosubzero/outbound/revision"]
        old = [self.client.get(path).json for path in revisions]
        boards = (("/neorain/outbound","data-neorain-mission-id",""),(fuel,"data-dispatch-mission-id",""),
                  ("/neoermac/view-outbound","data-outbound-key","m"),("/neosubzero/outbound","data-mission-id",""))
        for path, key, prefix in boards:
            self.assertTrue(document(self.client.get(path)).findall(**{key:prefix+str(selected.id)}), path)
        self.assertEqual(self.remove(selected).status_code,200)
        for path, key, prefix in boards:
            page = document(self.client.get(path))
            self.assertFalse(page.findall(**{key:prefix+str(selected.id)}),path)
            self.assertTrue(page.findall(**{key:prefix+str(remaining.id)}),path)
        from app.services.neoermac_view_outbound import view_outbound_context
        self.assertEqual(len(view_outbound_context(self.gateway,operation=self.op, initialize_lineup=False)["rows"]),1)
        for path, prior in zip(revisions, old):
            self.assertNotEqual(self.client.get(path).json, prior, path)
        after = self.client.get(raiden, headers={"If-None-Match":before.headers["ETag"]})
        self.assertEqual(after.status_code,200)
        self.assertNotIn("UPS7311",after.json["html"])
        self.assertIn("UPS7312",after.json["html"])
