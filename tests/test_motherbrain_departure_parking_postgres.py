"""Atomic Add Departure parking and downstream projections on disposable PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    PermissionRule, SortDateCrewAssignment, SortDateMission,
    SortDateParkingAssignment, SortDateTailState,
)
from app.neomotherbrain import routes
from app.services.google_rain_integration_mode import NEO_ONLY, set_rain_integration_mode
from tests import test_motherbrain_routes as fixtures
from tests.html_contracts import document
from tests.test_motherbrain_block_out_authority_postgres import URI, postgres_setup
from tests.test_neorain_sort_refresh import configure_sort_window


@skipUnless(URI, "Requires disposable PostgreSQL")
class DepartureParkingPostgresTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MotherBrainRoutesTest()
        postgres_setup(self, fixtures, self.fixture.setUp)
        self.addCleanup(self.fixture.tearDown)
        self.client, self.app = self.fixture.client, self.fixture.app
        self.operation = self.fixture._operation(sort_date=date(2026, 11, 25))
        db.session.add(self.operation)
        _, opening = configure_sort_window(self.fixture.rfd_gateway, self.operation.sort_date)
        self.app.config.update(
            CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE=opening + timedelta(minutes=15),
            LIVE_SCREEN_REFRESH_INTERVAL_MS=5000,
        )
        guard = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected external request"))
        guard.start()
        self.addCleanup(guard.stop)
        self.path = f"/motherbrain/operations/{self.operation.id}/missions/new?mission_type=departure"

    def post(self, flight, tail="", position="", **overrides):
        return self.client.post(self.path, data=self.fixture._mission_form_data(
            flight_number=flight, assigned_tail_number=tail, parking_position=position, **overrides,
        ))

    def parking(self, tail):
        return SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=self.operation.id, tail_number=tail,
        ).one_or_none()

    def place(self, tail, position, lane=1):
        row = SortDateParkingAssignment(sort_date_operation_id=self.operation.id, tail_number=tail,
                                        ramp_code=position[0], position_code=position, lane_number=lane)
        db.session.add(row)
        db.session.commit()
        return row

    def test_parking_is_atomic_and_scoped_to_the_flight_and_aircraft(self):
        first = self.post("UPS8101", " n491up ", "D08")
        self.assertEqual(first.status_code, 302)
        self.assertIn(b"N491UP parked at D08", self.client.get(first.location).data)
        self.assertEqual(self.post("UPS8102", "N492UP", "D09").status_code, 302)
        self.assertEqual(self.post("UPS8103", "N491UP").status_code, 302)
        self.assertEqual(self.post("UPS8104").status_code, 302)
        missions = SortDateMission.query.filter_by(sort_date_operation_id=self.operation.id).order_by(SortDateMission.id).all()
        self.assertEqual([(m.destination, m.assigned_tail_number) for m in missions],
                         [("SDF", "N491UP"), ("SDF", "N492UP"), ("SDF", "N491UP"), ("SDF", None)])
        self.assertEqual((self.parking("N491UP").position_code, self.parking("N492UP").position_code), ("D08", "D09"))
        self.assertEqual(self.parking("N491UP").lane_number, 1)
        self.assertIsNotNone(self.parking("N491UP").assigned_by_user_id)
        self.assertGreater(SortDateCrewAssignment.query.filter_by(sort_date_mission_id=missions[0].id).count(), 0)
        tail = SortDateTailState.query.filter_by(tail_number="N491UP").one()
        self.assertIsNone(tail.parking_position, "The canonical assignment is the sole new parking record")

        another = self.fixture._operation(sort_date=self.operation.sort_date + timedelta(days=1))
        db.session.add(another)
        db.session.commit()
        response = self.client.post(f"/motherbrain/operations/{another.id}/missions/new",
            data=self.fixture._mission_form_data(flight_number="UPS8101", assigned_tail_number="N491UP", parking_position="D08"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SortDateParkingAssignment.query.count(), 3)

    def test_validation_rollback_and_existing_slot_two(self):
        occupied = self.place("N491UP", "D08")
        existing = self.place("N492UP", "D08", 2)
        spare = SortDateTailState(sort_date=self.operation.sort_date, gateway_code="RFD", sort_name="night",
                                tail_number="N494UP", operational_status="spare", aircraft_type_source="unknown")
        db.session.add(spare)
        db.session.commit()
        for tail, position, message in (
            ("N494UP", "D00", b"Select a valid parking position"),
            ("N494UP", "D08", b"N491UP is already assigned"),
            ("N123UP", "D05", b"A300 cannot be parked at D05"),
            ("", "D09", b"Enter an assigned tail number"),
            ("N495UP", "D09", b"Planned time"),
        ):
            with self.subTest(tail=tail, position=position):
                extra = {"planned_time_local": ""} if tail == "N495UP" else {}
                response = self.post("UPS8201", tail, position, **extra)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.data)
                self.assertEqual(SortDateMission.query.count(), 0)
                self.assertEqual(SortDateCrewAssignment.query.count(), 0)
                self.assertEqual(SortDateTailState.query.count(), 1)
                self.assertEqual(spare.operational_status, "spare")
                if position != "D00":
                    option = document(response).one("select", name="parking_position").one("option", value=position)
                    self.assertIn("selected", option.attrs)
        self.assertEqual(self.post("UPS8202", "N492UP", "D08").status_code, 302)
        self.assertEqual((occupied.position_code, existing.position_code, existing.lane_number), ("D08", "D08", 2))

        original = routes.assign_tail_to_lane
        def fail_after_placement(*args, **kwargs):
            original(*args, **kwargs)
            raise IntegrityError("late parking failure", {}, Exception("conflict"))
        with patch.object(routes, "assign_tail_to_lane", side_effect=fail_after_placement):
            self.assertEqual(self.post("UPS8203", "N494UP", "D09").status_code, 409)
        self.assertIsNone(self.parking("N494UP"))
        self.assertEqual(spare.operational_status, "spare")
        self.assertEqual(SortDateMission.query.count(), 1)
        self.assertEqual(self.post("UPS8204", "N494UP", "D09").status_code, 302)
        self.assertEqual(spare.operational_status, "normal")

    def test_permissions_and_cross_gateway_scope(self):
        other = self.fixture._gateway("DFW", "NeoDFW")
        operation = self.fixture._operation(gateway_id=other.id, gateway_code=other.code)
        db.session.add(operation)
        db.session.commit()
        response = self.client.post(f"/motherbrain/operations/{operation.id}/missions/new",
            data=self.fixture._mission_form_data(assigned_tail_number="N491UP", parking_position="D08"))
        self.assertEqual(response.status_code, 404)
        PermissionRule.query.filter_by(permission_key="motherbrain.parking_plan.edit").one().minimum_role = "master"
        db.session.commit()
        self.fixture._login_motherbrain_role("CreateWithoutParking", "simulator")
        self.assertNotIn(b'name="parking_position"', self.client.get(self.path).data)
        self.assertEqual(self.post("UPS8301", "N491UP", "D08").status_code, 403)
        self.assertEqual(SortDateMission.query.count(), 0)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)
        self.assertEqual(self.post("UPS8302", "N491UP").status_code, 302)

    def test_concurrent_departures_cannot_both_take_the_same_slot(self):
        path, app = self.path, self.app
        start = Barrier(2)
        def submit(flight, tail):
            with app.test_client() as client:
                client.post("/login", data={"username": "Kessler", "password": "TestPassword123!"})
                start.wait(timeout=10)
                return client.post(path, data=self.fixture._mission_form_data(
                    flight_number=flight, assigned_tail_number=tail, parking_position="D08",
                )).status_code
        with ThreadPoolExecutor(2) as pool:
            requests = [pool.submit(submit, "UPS8401", "N491UP"), pool.submit(submit, "UPS8402", "N492UP")]
            self.assertEqual(sorted(job.result(timeout=15) for job in requests), [302, 400])
        self.assertEqual(SortDateParkingAssignment.query.one().tail_number, SortDateMission.query.one().assigned_tail_number)
        self.assertEqual(SortDateTailState.query.count(), 1)

    def test_authorized_boards_and_existing_live_revisions_see_new_parking(self):
        set_rain_integration_mode(self.fixture.rfd_gateway, "night", NEO_ONLY)
        db.session.commit()
        raiden = f"/neoraiden/state?gateway=RFD&operation_id={self.operation.id}"
        initial = self.client.get(raiden)
        self.assertEqual(initial.status_code, 200)
        revisions = ("/neorain/outbound/revision", "/neoscorpion/fuel-dispatch/revision", "/neosubzero/outbound/revision")
        before = [self.client.get(path).get_json() for path in revisions]
        ermac = document(self.client.get("/neoermac/view-outbound")).one(**{"data-outbound-revision": None})
        ermac_revision = ermac.attrs["data-outbound-revision"]
        self.assertEqual(self.post("UPS8501", "N491UP", "D08").status_code, 302)
        mission = SortDateMission.query.one()
        self.assertEqual(self.parking("N491UP").position_code, "D08")
        boards = (
            (f"/motherbrain/operations/{self.operation.id}/alp/departure", {"data-live-id": f"mission:{mission.id}"}),
            ("/neorain/outbound", {"data-neorain-mission-id": str(mission.id)}),
            ("/neoscorpion/fuel-dispatch", {"data-dispatch-mission-id": str(mission.id)}),
            ("/neoermac/view-outbound", {"data-outbound-key": f"m{mission.id}"}),
            ("/neosubzero/outbound", {"data-mission-id": str(mission.id)}),
        )
        for path, selector in boards:
            with self.subTest(board=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                rows = document(response).findall(**selector)
                self.assertTrue(any("D08" in row.text for row in rows), (path, selector, [row.text.strip() for row in rows]))
        after = self.client.get(raiden, headers={
            "If-None-Match": initial.headers["ETag"], "X-Raiden-Automatic": "1",
        })
        self.assertEqual(after.status_code, 200)
        self.assertIn("D08", after.get_json()["html"])
        self.assertIn("UPS8501", after.get_json()["html"])
        for path, old, key in zip(revisions, before, ("revision", "tail_revision", "revision")):
            with self.subTest(revision=path):
                self.assertNotEqual(self.client.get(path).get_json()[key], old[key])
        ermac_after = self.client.get("/neoermac/view-outbound/state", query_string={"revision": ermac_revision}).get_json()
        self.assertTrue(ermac_after["changed"])
        self.assertIn("D08", ermac_after["content_html"])
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] += timedelta(hours=12)
        self.assertEqual(self.client.get(raiden, headers={"X-Raiden-Automatic": "1"}).status_code, 204)

    def test_arrival_edit_and_rain_still_use_their_existing_workflows(self):
        arrived = self.post("UPS8601", "N491UP", "D08", mission_type="arrival", origin="SDF", destination="RFD")
        self.assertEqual(arrived.status_code, 302)
        self.assertIsNone(self.parking("N491UP"))
        departure = self.post("UPS8602", "N492UP", "D08")
        self.assertEqual(departure.status_code, 302)
        edit = departure.location + "/edit"
        form = self.client.get(edit)
        self.assertNotIn(b'name="parking_position"', form.data)
        version = document(form).one("input", name="expected_version").attrs["value"]
        self.assertEqual(self.client.post(edit, data=self.fixture._mission_form_data(
            expected_version=version, flight_number="UPS8602", assigned_tail_number="N491UP", parking_position="D09",
        )).status_code, 302)
        self.assertEqual(self.parking("N492UP").position_code, "D08")
        self.assertIsNone(self.parking("N491UP"))
        rain = self.client.post("/neorain/outbound/missions/new", data=self.fixture._mission_form_data(
            operation_id=self.operation.id, flight_number="UPS8603", assigned_tail_number="N493UP", parking_position="D09",
        ))
        self.assertEqual(rain.status_code, 302)
        self.assertEqual(self.parking("N493UP").position_code, "D09")
