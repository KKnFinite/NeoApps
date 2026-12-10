from datetime import date, datetime, time
import unittest
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    MasterFlightSchedule,
    NeoRainLoadPlannerContact,
    NeoScorpionSortAssetState,
    SortDateMission,
    SortDateOperation,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
    User,
)
from app.services.access_control import backfill_default_gateway_node_roles
from app.services.live_collaboration import entity_version
from app.services.password_policy import set_user_password
from app.services.permission_rules import ensure_default_permission_rules


class NeoRainLoadPlannerRoutesTest(unittest.TestCase):
    def setUp(self):
        config = type(
            "NeoRainLoadPlannerRouteTestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            },
        )
        self.app = create_app(config)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        ensure_default_permission_rules()
        self.gateway = Gateway(code="RFD", name="RFD")
        db.session.add(self.gateway)
        self._create_staffing_hierarchy()
        self.eligible = self._person("LP-ELIGIBLE", self.load_planners)
        self.ineligible = self._person("LP-INELIGIBLE", self.other_area)
        self.master = self._master("5X100")
        self.operation = self._operation()
        self.manual = self._mission("5X200", source="manual")
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_master_lineup_save_publishes_only_canonically_linked_live_sort(self):
        linked = self._mission("5X100", source="master")
        linked.master_flight_schedule_id = self.master.id
        unrelated = SortDateOperation(gateway_id=self.gateway.id, gateway_code=self.gateway.code,
                                      sort_name="night", sort_date=date(2026, 9, 2))
        db.session.add(unrelated)
        db.session.flush()
        # Identical flight/destination on another operation is not a canonical link.
        db.session.add(SortDateMission(sort_date_operation_id=unrelated.id,
            sort_date=unrelated.sort_date, gateway_code=self.gateway.code, sort_name="night",
            mission_type="departure", mission_source="manual", flight_number="5X100",
            origin="RFD", destination="SDF"))
        db.session.commit()
        self._login(self._user("planner_revision_editor", "operator"))
        with self._current_operation(self.operation), patch(
                "app.neonodes.neorain.routes.current_existing_operational_sort_operations",
                return_value=[self.operation, unrelated]):
            response = self._post(assignment_scope="master", departure_id=self.master.id,
                                  planner_person_id=self.eligible.id,
                                  expected_version=entity_version(self.master))
        self.assertEqual(response.status_code, 302)
        states = NeoScorpionSortAssetState.query.all()
        self.assertEqual([(state.sort_date_operation_id, state.revision) for state in states],
                         [(self.operation.id, 1)])
        db.session.expire_all()
        with self._current_operation(self.operation), patch(
                "app.neonodes.neorain.routes.current_existing_operational_sort_operations",
                return_value=[self.operation, unrelated]):
            cleared = self._post(assignment_scope="master", departure_id=self.master.id,
                                 planner_person_id="", expected_version=entity_version(self.master))
        self.assertEqual(cleared.status_code, 302)
        self.assertEqual(NeoScorpionSortAssetState.query.one().revision, 2)

    def test_current_sort_lineup_change_and_clear_publish_but_noop_does_not(self):
        self._login(self._user("temporary_revision_editor", "operator"))
        for planner_id, revision in ((self.eligible.id, 1), (self.eligible.id, 1), ("", 2)):
            with self.subTest(planner_id=planner_id, revision=revision):
                db.session.expire_all()
                with self._current_operation(self.operation):
                    response = self._post(assignment_scope="current_sort", departure_id=self.manual.id,
                                          planner_person_id=planner_id,
                                          expected_version=entity_version(self.manual))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(NeoScorpionSortAssetState.query.one().revision, revision)

    def test_lineup_renders_shared_rows_and_separate_contacts(self):
        self.master.load_planner_person_id = self.eligible.id
        self.manual.load_planner_person_id = self.eligible.id
        self.manual.eta_datetime_utc = datetime(2026, 8, 18, 7, 45)
        self.manual.timezone = "America/Chicago"
        db.session.add(NeoRainLoadPlannerContact(
            gateway_id=self.gateway.id, staffing_person_id=self.eligible.id, extension="4101", radio_channel="OPS"))
        db.session.commit()
        self._login(self._user("mobile_lineup_editor", "operator"))
        with self._current_operation(self.operation):
            response = self.client.get("/neorain/load-planner-lineup")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertEqual(html.count('data-lineup-scope="master"'), 1)
        self.assertEqual(html.count('data-lineup-scope="current_sort"'), 1)
        self.assertIn('aria-label="ETD 02:45"', html)
        self.assertIn('aria-label="STD ', html)
        self.assertIn('name="assignment_scope" value="master"', html)
        self.assertIn('name="assignment_scope" value="current_sort"', html)
        self.assertIn('name="expected_version"', html)
        self.assertIn('data-lineup-field data-saved-value="4101"', html)
        self.assertIn('data-lineup-field data-saved-value="OPS"', html)
        self.assertNotIn(">SAVE</button>", html)
        self.assertNotIn("EXT / RADIO", html)

        self.client.get("/logout")
        self._login(self._user("mobile_lineup_viewer", "watcher"))
        with self._current_operation(self.operation):
            readonly = self.client.get("/neorain/load-planner-lineup")
        self.assertEqual(readonly.status_code, 200)
        self.assertNotIn(b"data-lineup-field", readonly.data)
        self.assertNotIn(b"name=\"assignment_scope\"", readonly.data)

    def test_autosave_uses_committed_versions_and_rejects_other_gateway_or_sort(self):
        self._login(self._user("lineup_autosave", "operator"))
        url = "/neorain/load-planner-lineup"
        headers = {"Accept": "application/json"}
        form = dict(gateway_id=self.gateway.id, operation_id=self.operation.id,
                    assignment_scope="current_sort", departure_id=self.manual.id,
                    planner_person_id=self.eligible.id, expected_version=entity_version(self.manual))
        with self._current_operation(self.operation):
            for scope in (dict(gateway_id=0), dict(operation_id=0)):
                rejected = self.client.post(url, headers=headers, data=dict(form, **scope))
                self.assertEqual(rejected.status_code, 409)
            saved = self.client.post(url, headers=headers, data=form)
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json["values"], {"planner_person_id": str(self.eligible.id)})
            self.assertNotEqual(saved.json["version"], form["expected_version"])
            self.assertEqual(self.client.post(url, headers=headers, data=form).status_code, 409)
            cleared = self.client.post(url, headers=headers, data=dict(
                form, expected_version=saved.json["version"], planner_person_id=""))
            self.assertEqual(cleared.json["values"], {"planner_person_id": ""})
        db.session.expire_all()
        self.assertIsNone(self.manual.load_planner_person_id)

    def test_master_section_renders_and_saves_without_a_current_sort(self):
        editor = self._user("load_planner_editor", "operator")
        self._login(editor)
        with self._current_operation(None):
            initial = self.client.get("/neorain/load-planner-lineup")
            response = self._post(
                assignment_scope="master",
                departure_id=self.master.id,
                planner_person_id=self.eligible.id,
                expected_version=entity_version(self.master),
            )

        self.assertEqual(initial.status_code, 200)
        self.assertIn(b"Master Departures", initial.data)
        self.assertIn(b"5X100", initial.data)
        self.assertIn(b"Current Sort Only", initial.data)
        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        self.assertEqual(
            db.session.get(MasterFlightSchedule, self.master.id).load_planner_person_id,
            self.eligible.id,
        )

    def test_current_sort_only_section_saves_temporary_assignment_and_unassigned(self):
        editor = self._user("load_planner_current_editor", "operator")
        self._login(editor)
        with self._current_operation(self.operation):
            initial = self.client.get("/neorain/load-planner-lineup")
            assign = self._post(
                assignment_scope="current_sort",
                departure_id=self.manual.id,
                planner_person_id=self.eligible.id,
                expected_version=entity_version(self.manual),
            )

        self.assertEqual(initial.status_code, 200)
        self.assertIn(b"5X200", initial.data)
        self.assertEqual(assign.status_code, 302)
        db.session.expire_all()
        manual = db.session.get(SortDateMission, self.manual.id)
        self.assertEqual(manual.load_planner_person_id, self.eligible.id)

        with self._current_operation(self.operation):
            clear = self._post(
                assignment_scope="current_sort",
                departure_id=manual.id,
                planner_person_id="",
                expected_version=entity_version(manual),
            )
        self.assertEqual(clear.status_code, 302)
        db.session.expire_all()
        self.assertIsNone(db.session.get(SortDateMission, self.manual.id).load_planner_person_id)

    def test_viewer_is_read_only_and_cannot_save(self):
        viewer = self._user("load_planner_viewer", "watcher")
        self._login(viewer)
        with self._current_operation(self.operation):
            page = self.client.get("/neorain/load-planner-lineup")
            denied = self._post(
                assignment_scope="current_sort",
                departure_id=self.manual.id,
                planner_person_id=self.eligible.id,
                expected_version=entity_version(self.manual),
            )

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"UNASSIGNED", page.data)
        self.assertNotIn(b"data-lineup-save", page.data)
        self.assertEqual(denied.status_code, 403)
        db.session.expire_all()
        self.assertIsNone(db.session.get(SortDateMission, self.manual.id).load_planner_person_id)

    def test_stale_or_ineligible_assignment_is_rejected_without_overwrite(self):
        editor = self._user("load_planner_conflict_editor", "operator")
        self._login(editor)
        expected_version = entity_version(self.master)
        self.master.destination = "ONT"
        db.session.commit()

        with self._current_operation(None):
            stale = self._post(
                assignment_scope="master",
                departure_id=self.master.id,
                planner_person_id=self.eligible.id,
                expected_version=expected_version,
            )
            ineligible = self._post(
                assignment_scope="master",
                departure_id=self.master.id,
                planner_person_id=self.ineligible.id,
                expected_version=entity_version(self.master),
            )

        self.assertEqual(stale.status_code, 409)
        self.assertIn(b"changed while you were editing", stale.data)
        self.assertEqual(ineligible.status_code, 400)
        db.session.expire_all()
        self.assertIsNone(db.session.get(MasterFlightSchedule, self.master.id).load_planner_person_id)

    def test_per_planner_contacts_save_independently_and_ignore_legacy_shared_state(self):
        editor = self._user("contact_editor", "operator")
        self._login(editor)
        second = self._person("LP-SECOND", self.load_planners)
        self.operation.load_planner_extension = "LEGACY"
        self.operation.load_planner_radio_channel = "SHARED"
        db.session.commit()
        with self._current_operation(self.operation):
            page = self.client.get("/neorain/load-planner-lineup")
            first = self._post(
                action="save_planner_contact",
                planner_person_id=self.eligible.id,
                extension="4555",
                radio_channel="RAMP 1",
                expected_version="",
            )
            second_saved = self._post(
                action="save_planner_contact",
                planner_person_id=second.id,
                extension="4666",
                radio_channel="RAMP 2",
                expected_version="",
            )
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"LOAD PLANNER CONTACTS", page.data)
        self.assertNotIn(b"LEGACY", page.data)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second_saved.status_code, 302)
        db.session.expire_all()
        contacts = NeoRainLoadPlannerContact.query.filter_by(gateway_id=self.gateway.id).all()
        self.assertEqual(
            {contact.staffing_person_id: (contact.extension, contact.radio_channel) for contact in contacts},
            {
                self.eligible.id: ("4555", "RAMP 1"),
                second.id: ("4666", "RAMP 2"),
            },
        )
        self.assertEqual(db.session.get(SortDateOperation, self.operation.id).load_planner_extension, "LEGACY")

    def test_planner_contact_explicit_blank_is_saved_and_viewer_cannot_save(self):
        editor = self._user("contact_blank_editor", "operator")
        self._login(editor)
        with self._current_operation(self.operation):
            response = self._post(
                action="save_planner_contact",
                planner_person_id=self.eligible.id,
                extension="",
                radio_channel="",
                expected_version="",
            )
        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        current = NeoRainLoadPlannerContact.query.filter_by(
            gateway_id=self.gateway.id,
            staffing_person_id=self.eligible.id,
        ).one()
        self.assertEqual(current.extension, "")
        self.assertEqual(current.radio_channel, "")

        viewer = self._user("contact_viewer", "watcher")
        self._login(viewer)
        with self._current_operation(self.operation):
            denied = self._post(
                action="save_planner_contact",
                planner_person_id=self.eligible.id,
                extension="9999",
                radio_channel="X",
                expected_version=entity_version(current),
            )
        self.assertEqual(denied.status_code, 403)

    def test_planner_contact_stale_version_is_rejected(self):
        editor = self._user("contact_conflict_editor", "operator")
        self._login(editor)
        contact = NeoRainLoadPlannerContact(
            gateway_id=self.gateway.id,
            staffing_person_id=self.eligible.id,
            extension="1111",
            radio_channel="OPS",
        )
        db.session.add(contact)
        db.session.commit()
        expected = entity_version(contact)
        contact.extension = "2222"
        db.session.commit()
        with self._current_operation(self.operation):
            response = self._post(
                action="save_planner_contact",
                planner_person_id=self.eligible.id,
                extension="1234",
                radio_channel="OPS",
                expected_version=expected,
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn(b"changed while you were editing", response.data)

    def test_planner_contacts_are_read_only_without_current_sort(self):
        viewer = self._user("contact_no_sort_viewer", "watcher")
        self._login(viewer)
        with self._current_operation(None):
            page = self.client.get("/neorain/load-planner-lineup")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"LOAD PLANNER CONTACTS", page.data)
        self.assertNotIn(b'name="action" value="save_planner_contact"', page.data)

    def _post(self, **data):
        return self.client.post(
            "/neorain/load-planner-lineup",
            data=data,
            follow_redirects=False,
        )

    def _current_operation(self, operation):
        return patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        )

    def _create_staffing_hierarchy(self):
        staffing_sort = StaffingUnit(unit_type="sort", name="Night", active=True)
        ramp = StaffingUnit(unit_type="operation", name="Ramp", parent=staffing_sort, active=True)
        load_planning = StaffingUnit(
            unit_type="department", name="Load Planning", parent=ramp, active=True
        )
        self.load_planners = StaffingUnit(
            unit_type="work_area", name="Load Planners", parent=load_planning, active=True
        )
        self.other_area = StaffingUnit(
            unit_type="work_area", name="Other", parent=load_planning, active=True
        )
        db.session.add_all(
            [staffing_sort, ramp, load_planning, self.load_planners, self.other_area]
        )
        db.session.flush()

    def _person(self, employee_id, work_area):
        person = StaffingPerson(
            employee_id=employee_id,
            first_name="Load",
            last_name=employee_id,
            seniority_date=date(2020, 1, 1),
            classification="part_time",
            employee_status="active",
            active=True,
        )
        db.session.add(person)
        db.session.flush()
        db.session.add(
            StaffingWorkAssignment(
                person_id=person.id,
                work_area_unit_id=work_area.id,
                active=True,
            )
        )
        return person

    def _master(self, flight_number):
        master = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_name="night",
            mission_type="departure",
            flight_number=flight_number,
            origin="RFD",
            destination="SDF",
            active=True,
            active_days="monday",
            planned_time_local=time(1, 30),
        )
        db.session.add(master)
        db.session.flush()
        return master

    def _operation(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_name="night",
            sort_date=date(2026, 9, 1),
        )
        db.session.add(operation)
        db.session.flush()
        return operation

    def _mission(self, flight_number, *, source):
        mission = SortDateMission(
            sort_date_operation_id=self.operation.id,
            sort_date=self.operation.sort_date,
            gateway_code=self.gateway.code,
            sort_name="night",
            mission_type="departure",
            mission_source=source,
            flight_number=flight_number,
            origin="RFD",
            destination="SDF",
            planned_datetime_local=datetime(2026, 9, 1, 1, 30),
            planned_datetime_utc=datetime(2026, 9, 1, 1, 30),
            planned_source="manual",
        )
        db.session.add(mission)
        db.session.flush()
        return mission

    def _user(self, username, role):
        user = User(
            username=username,
            email=f"{username}@example.test",
            first_name="Rain",
            last_name="User",
            full_name="Rain User",
            employee_id=f"EMP-{username}",
            email_verified_at=datetime.utcnow(),
            role=role,
            is_active=True,
        )
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role=role)
        db.session.commit()
        return user

    def _login(self, user):
        return self.client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
            follow_redirects=False,
        )


if __name__ == "__main__":
    unittest.main()
