from tests.css_contracts import stylesheet_source
from tests.html_contracts import document
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    LiveScreenRefreshSetting,
    NeoSubZeroCalloutAssignment,
    NeoSubZeroDepartureDeiceEvent,
    NeoSubZeroPretreatState,
    NeoSubZeroUccAssignment,
    NeoSubZeroUccTruckAssignment,
    NeoSubZeroUserPreference,
    SortDateMission,
    SortDateOperation,
    SortDateParkingAssignment,
    SortDateTailState,
    MotherBrainParkingSettings,
    StaffingDailyAttendance,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
    User,
)
from app.services.access_control import backfill_default_gateway_node_roles
from app.services.live_collaboration import entity_version
from app.services.neosubzero_staffing import (
    DEICE_QUALIFICATION_KEY,
    neosubzero_callout_context,
    set_neosubzero_callout_membership,
    set_staffing_person_qualification,
)
from app.services.neosubzero_ucc import (
    UCC_REFRESH_KEY,
    NeoSubZeroUccError,
    move_neosubzero_ucc_assignment,
    neosubzero_ucc_context,
    neosubzero_ucc_revision,
    set_neosubzero_ucc_assignment,
    move_ucc_unit,
    ucc_staffing_version,
    reorder_ucc_queue,
)
from app.services.neosubzero_schema import NEOSUBZERO_TABLES
from app.services.password_policy import set_user_password
from app.services.permission_rules import (
    DEFAULT_PERMISSION_RULES,
    ensure_default_permission_rules,
)


class NeoSubZeroUccTest(unittest.TestCase):
    def setUp(self):
        config = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
                "DEFAULT_GATEWAY_CODE": "RFD",
            },
        )
        self.app = create_app(config)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        ensure_default_permission_rules()
        self.gateway = Gateway(code="RFD", name="RFD", is_active=True)
        db.session.add(self.gateway)
        db.session.flush()
        self.operation = SortDateOperation(
            sort_date=date(2026, 8, 31),
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_name="night",
        )
        db.session.add(self.operation)
        db.session.flush()
        self.remote = self._departure("5X100", "N100", "SDF", 1)
        self.alpha = self._departure("5X200", "N200", "ONT", 2)
        db.session.add_all(
            [
                SortDateParkingAssignment(
                    sort_date_operation_id=self.operation.id,
                    tail_number="N100",
                    ramp_code="R",
                    position_code="R09",
                ),
                SortDateParkingAssignment(
                    sort_date_operation_id=self.operation.id,
                    tail_number="N200",
                    ramp_code="A",
                    position_code="A03",
                ),
            ]
        )
        night = self._unit("sort", "Night")
        aviation = self._unit("operation", "Aviation Services", night)
        deice = self._unit("work_area", "Deice", aviation)
        hub = self._unit("operation", "Hub", night)
        unload = self._unit("work_area", "Unload", hub)
        self.permanent = self._person("D100", "Permanent", "Deicer", deice)
        self.callout = self._person("D200", "Callout", "Deicer", unload)
        for person in (self.permanent, self.callout):
            set_staffing_person_qualification(
                person,
                DEICE_QUALIFICATION_KEY,
                True,
            )
        self.callout_row = set_neosubzero_callout_membership(
            self.operation,
            self.callout,
            True,
        )
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_context_uses_canonical_ramps_parking_and_subzero_states(self):
        db.session.add(
            NeoSubZeroPretreatState(
                sort_date_operation_id=self.operation.id,
                tail_number="N200",
                pretreat_planned=True,
            )
        )
        db.session.add(
            SortDateTailState(
                sort_date=self.operation.sort_date,
                gateway_code="RFD",
                sort_name="night",
                tail_number="N100",
                deice_status="negative",
            )
        )
        db.session.commit()
        context = neosubzero_ucc_context(self.gateway, self.operation)
        self.assertEqual([ramp["name"] for ramp in context["ramps"]], ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Remote"])
        remote = self._ramp_context("Remote")
        self.assertIsNone(remote["throat"])
        self.assertEqual(remote["aircraft"][0]["parking"], "R09")
        self.assertEqual(remote["aircraft"][0]["visual_state"], "negative")
        self.assertEqual(context["ramps"][0]["aircraft"][0]["visual_state"], "pretreat-planned")
        self.assertEqual(
            {row["person"].id for row in context["staffing_pool"]},
            {self.permanent.id, self.callout.id},
        )

    def test_configured_departure_stays_at_parking_before_block_out(self):
        event = self._deice_event(
            self.alpha,
            "configured",
            configured_at=datetime(2026, 8, 31, 0, 45),
        )
        db.session.commit()
        self.assertIsNone(self.alpha.actual_block_out_datetime_utc)
        alpha = self._ramp_context("Alpha")
        self.assertIsNone(alpha["throat"])
        self.assertEqual(alpha["parking_positions"][2]["aircraft"][0]["event"].id, event.id)

    def test_configuration_does_not_overtake_first_blocked_out_pad_candidate(self):
        planned_two = self._departure("5X201", "N201", "SLC", 3)
        configured = self._departure("5X202", "N202", "DEN", 4)
        db.session.add_all(
            [
                SortDateParkingAssignment(
                    sort_date_operation_id=self.operation.id,
                    tail_number="N201",
                    ramp_code="A",
                    position_code="A04",
                ),
                SortDateParkingAssignment(
                    sort_date_operation_id=self.operation.id,
                    tail_number="N202",
                    ramp_code="A",
                    position_code="A05",
                ),
            ]
        )
        self._deice_event(self.alpha, "deice_planned")
        self._deice_event(planned_two, "deice_planned")
        self._deice_event(
            configured,
            "configured",
            configured_at=datetime(2026, 8, 31, 0, 50),
        )
        self.alpha.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1, 40)
        planned_two.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1, 20)
        configured.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1, 30)
        db.session.commit()
        alpha = self._ramp_context("Alpha")
        self.assertEqual(alpha["pad"]["mission_id"], planned_two.id)
        self.assertTrue(alpha["pad_is_planned"])
        self.assertEqual(alpha["throat"]["mission_id"], configured.id)
        self.assertEqual(
            [row["mission_id"] for row in alpha["waiting_queue"]],
            [configured.id, self.alpha.id],
        )
        self.assertEqual(
            [row["queue_position"] for row in alpha["waiting_queue"]],
            [1, 2],
        )

    def test_outbound_selection_never_changes_universal_throat(self):
        self._deice_event(self.alpha, "deice_planned")
        configured = self._departure("5X203", "N203", "DFW", 3)
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=self.operation.id,
                tail_number="N203",
                ramp_code="A",
                position_code="A06",
            )
        )
        self._deice_event(
            configured,
            "configured",
            configured_at=datetime(2026, 8, 31, 0, 55),
        )
        configured.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1)
        db.session.commit()
        before = self._ramp_context("Alpha")["pad"]["mission_id"]
        client = self.app.test_client()
        self._login(client, self._user("outbound-pad-reader", "watcher"))
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation", return_value=self.operation):
            page = client.get(f"/neosubzero/operations?mode=outbound&ramp=Alpha&mission={self.alpha.id}")
        self.assertEqual(page.status_code, 200)
        selected = document(page).one('article', **{'data-mission-id': str(self.alpha.id)})
        self.assertEqual(selected.one(**{'data-ops-inline': None}).attrs['data-mission-id'], str(self.alpha.id))
        after = self._ramp_context("Alpha")["pad"]["mission_id"]
        self.assertEqual(before, configured.id)
        self.assertEqual(after, configured.id)

    def test_cleared_or_reset_event_leaves_throat(self):
        next_mission = self._departure("5X204", "N204", "PHX", 3)
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=self.operation.id,
                tail_number="N204",
                ramp_code="A",
                position_code="A04",
            )
        )
        next_event = self._deice_event(
            next_mission,
            "configured",
            configured_at=datetime(2026, 8, 31, 0, 55),
        )
        event = self._deice_event(
            self.alpha,
            "configured",
            configured_at=datetime(2026, 8, 31, 0, 45),
        )
        self.alpha.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1)
        next_mission.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1, 10)
        db.session.commit()
        self.assertEqual(self._ramp_context("Alpha")["pad"]["mission_id"], self.alpha.id)

        event.pass1_started_at_utc = datetime(2026, 8, 31, 1, 1)
        event.pass1_ended_at_utc = datetime(2026, 8, 31, 1, 2)
        event.status = "finished"
        db.session.commit()
        finished = self._ramp_context("Alpha")["pad"]
        self.assertEqual(finished["mission_id"], self.alpha.id)
        self.assertEqual(finished["visual_label"], "FINISHED / AWAITING CLEARANCE")

        event.status = "cleared"
        event.radio_state = "pending"
        db.session.commit()
        self.assertEqual(self._ramp_context("Alpha")["pad"]["mission_id"], self.alpha.id)
        event.radio_state = "complete"
        event.radio_completed_at_utc = datetime(2026, 8, 31, 1, 12)
        event.radio_completed_by_user_id = self._user("radio-confirmed", "grandmaster").id
        db.session.commit()
        self.assertEqual(self._ramp_context("Alpha")["pad"]["mission_id"], next_mission.id)

        next_event.status = "deice_planned"
        next_event.configured_at_utc = None
        next_mission.actual_block_out_datetime_utc = None
        db.session.commit()
        alpha = self._ramp_context("Alpha")
        self.assertIsNone(alpha["throat"])
        self.assertEqual(alpha["waiting_queue"], ())

        next_mission.actual_block_out_datetime_utc = datetime(2026, 8, 31, 1, 15)
        db.session.commit()
        alpha = self._ramp_context("Alpha")
        self.assertIsNone(alpha["throat"])
        self.assertEqual(len(alpha["waiting_queue"]), 0)
        self.assertEqual(alpha["pad"]["mission_id"], next_mission.id)

    def test_parking_position_and_pretreat_configuration_do_not_imply_throat(self):
        pretreat = NeoSubZeroPretreatState(
            sort_date_operation_id=self.operation.id,
            tail_number="N100",
            pretreat_planned=True,
            configured_at_utc=datetime(2026, 8, 31, 0, 30),
        )
        db.session.add(pretreat)
        db.session.commit()
        self.assertIsNone(self.remote.actual_block_out_datetime_utc)
        remote = self._ramp_context("Remote")
        self.assertIsNone(remote["throat"])
        self.assertEqual(remote["aircraft"][0]["parking"], "R09")
        self.assertEqual(remote["aircraft"][0]["visual_state"], "pretreat-configured")

    def test_driver_flyer_assignment_and_duplicate_prevention(self):
        driver = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 1, "driver", self.permanent
        )
        flyer = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 1, "flyer", self.callout
        )
        db.session.commit()
        self.assertEqual(driver.person_id, self.permanent.id)
        self.assertEqual(flyer.person_id, self.callout.id)
        with self.assertRaises(NeoSubZeroUccError):
            set_neosubzero_ucc_assignment(
                self.operation, "Alpha", 2, "driver", self.permanent
            )
        self.assertEqual(NeoSubZeroUccAssignment.query.count(), 2)

    def test_ucc_assignment_moves_to_empty_slot_without_unassign_step(self):
        source = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 1, "driver", self.permanent
        )
        db.session.commit()
        result = move_neosubzero_ucc_assignment(
            self.operation,
            "Alpha",
            2,
            "flyer",
            self.permanent,
            destination_assignment=None,
            source_assignment=source,
            resolution="",
        )
        db.session.commit()
        self.assertTrue(result["changed"])
        self.assertIsNone(source.person_id)
        self.assertEqual(result["destination"].person_id, self.permanent.id)

    def test_ucc_assignment_remove_replaces_occupied_destination_atomically(self):
        source = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 1, "driver", self.permanent
        )
        destination = set_neosubzero_ucc_assignment(
            self.operation, "Alpha", 2, "flyer", self.callout
        )
        db.session.commit()
        move_neosubzero_ucc_assignment(
            self.operation,
            "Alpha",
            2,
            "flyer",
            self.permanent,
            destination_assignment=destination,
            source_assignment=source,
            resolution="remove",
        )
        db.session.commit()
        self.assertIsNone(source.person_id)
        self.assertEqual(destination.person_id, self.permanent.id)
        self.assertEqual(
            NeoSubZeroUccAssignment.query.filter_by(
                sort_date_operation_id=self.operation.id,
                person_id=self.permanent.id,
            ).count(),
            1,
        )

    def test_ucc_assignment_swap_exchanges_both_slots_atomically(self):
        source = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 1, "driver", self.permanent
        )
        destination = set_neosubzero_ucc_assignment(
            self.operation, "Alpha", 2, "flyer", self.callout
        )
        db.session.commit()
        move_neosubzero_ucc_assignment(
            self.operation,
            "Alpha",
            2,
            "flyer",
            self.permanent,
            destination_assignment=destination,
            source_assignment=source,
            resolution="swap",
        )
        db.session.commit()
        self.assertEqual(source.person_id, self.callout.id)
        self.assertEqual(destination.person_id, self.permanent.id)

    def test_ucc_assignment_cancel_and_invalid_swap_leave_slots_unchanged(self):
        source = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 1, "driver", self.permanent
        )
        destination = set_neosubzero_ucc_assignment(
            self.operation, "Alpha", 2, "flyer", self.callout
        )
        db.session.commit()
        result = move_neosubzero_ucc_assignment(
            self.operation,
            "Alpha",
            2,
            "flyer",
            self.permanent,
            destination_assignment=destination,
            source_assignment=source,
            resolution="cancel",
        )
        self.assertFalse(result["changed"])
        self.assertEqual(source.person_id, self.permanent.id)
        self.assertEqual(destination.person_id, self.callout.id)

        source.person_id = None
        db.session.commit()
        with self.assertRaisesRegex(NeoSubZeroUccError, "Swap requires"):
            move_neosubzero_ucc_assignment(
                self.operation,
                "Alpha",
                2,
                "flyer",
                self.permanent,
                destination_assignment=destination,
                source_assignment=None,
                resolution="swap",
            )
        self.assertEqual(destination.person_id, self.callout.id)

    def test_unavailable_callout_stays_selected_and_assigned(self):
        slot = set_neosubzero_ucc_assignment(self.operation, "Alpha", 2, "flyer", self.callout)
        self.app.config["NEOSUBZERO_UNLOAD_LOAD_ATTENDANCE_ENABLED"] = True
        night = StaffingUnit.query.filter_by(unit_type="sort", name="Night").one()
        attendance = StaffingDailyAttendance(
            person_id=self.callout.id, sort_date_operation_id=self.operation.id,
            attendance_date=self.operation.sort_date, sort_unit_id=night.id, status="call_in",
        )
        db.session.add(attendance)
        db.session.commit()

        context = neosubzero_callout_context(self.operation)
        self.assertTrue(self.callout_row.active)
        self.assertEqual(slot.person_id, self.callout.id)
        self.assertFalse(context["callouts"][0]["available"])
        self.assertNotIn(self.callout.id, {row["person"].id for row in context["staffing_pool"]})
        attendance.status = "here"
        db.session.commit()
        self.assertTrue(neosubzero_callout_context(self.operation)["callouts"][0]["available"])

    def test_manual_callout_removal_and_qualification_revoke_preserve_slots(self):
        slot = set_neosubzero_ucc_assignment(self.operation, "Alpha", 1, "driver", self.callout)
        set_neosubzero_callout_membership(self.operation, self.callout, False, assignment=self.callout_row)
        db.session.commit()
        self.assertEqual(slot.person_id, self.callout.id)
        self.assertFalse(self.callout_row.active)
        set_neosubzero_callout_membership(self.operation, self.callout, True, assignment=self.callout_row)
        qualification = self.callout.qualifications[0]
        set_staffing_person_qualification(self.callout, DEICE_QUALIFICATION_KEY, False, qualification=qualification)
        db.session.commit()
        self.assertEqual(slot.person_id, self.callout.id)
        self.assertTrue(self.callout_row.active)
        self.assertIsNone(self.callout_row.removal_reason)
        with self.assertRaisesRegex(NeoSubZeroUccError, "Deice-qualified"):
            set_neosubzero_ucc_assignment(self.operation, "Alpha", 2, "driver", self.callout)
        self.assertEqual(slot.person_id, self.callout.id)

    def test_grid_reuse_is_bound_to_the_current_session_and_authorized_representation(self):
        client = self.app.test_client()
        self._login(client, self._user("grid_editor", "simulator"))
        url = "/neosubzero/ucc?fragment=1&crew_options=shared&staffing_grids=1"
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation", return_value=self.operation), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context", return_value=self._weather_context_fixture()
        ):
            original = document(client.get(url))
            digests = [e.attrs["data-ucc-grid"] for e in original.findall("template", **{"data-ucc-grid": None})]
            self.assertEqual(len(set(digests)), 7)
            headers = {"X-DUCC-Staffing-Grids": ",".join(digests)}
            reused = client.get(url, headers=headers)
            self.assertIn("no-store", reused.headers["Cache-Control"])
            self.assertNotIn(b'class="ucc-staffing-grid"', reused.data)
            self.assertIn(b'data-ucc-aircraft=', reused.data)
            self.assertIn(b'data-ucc-staffing-options', reused.data)

            self._login(client, self._user("other_grid_editor", "simulator"))
            self.assertEqual(client.get(url, headers=headers).data.count(b'class="ucc-staffing-grid"'), 7)
            self._login(client, self._user("grid_watcher", "watcher"))
            readonly = client.get(url, headers=headers)
            self.assertEqual(readonly.status_code, 200)
            self.assertNotIn(b'data-ucc-grid=', readonly.data)
            self.assertNotIn(b'data-ucc-crew-form=', readonly.data)
            self.assertIn(b'data-ucc-aircraft=', readonly.data)

    def test_ucc_permissions_route_refresh_and_settings_contract(self):
        defaults = {key: role for key, role, _ in DEFAULT_PERMISSION_RULES}
        self.assertEqual(defaults["neosubzero.ucc.view"], "watcher")
        self.assertEqual(defaults["neosubzero.ucc.edit"], "simulator")
        self.assertIn("neosubzero_ucc_assignments", db.metadata.tables)
        self.assertNotEqual(
            neosubzero_ucc_revision(
                self.gateway, self.operation, weather_revision="weather-r1"
            ),
            neosubzero_ucc_revision(
                self.gateway, self.operation, weather_revision="weather-r2"
            ),
        )

        watcher = self._user("ucc_watcher", "watcher")
        client = self.app.test_client()
        self._login(client, watcher)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context",
            return_value=self._weather_context_fixture(),
        ):
            page = client.get("/neosubzero/ucc")
            denied = client.post(
                "/neosubzero/ucc",
                data={
                    "ramp": "Remote",
                    "position_number": 1,
                    "team_role": "driver",
                    "person_id": self.permanent.id,
                    "expected_version": "",
                },
            )
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Time &amp; Weather - KRFD METAR", page.data)
        self.assertIn(b"KRFD", page.data)
        self.assertIn(b"Active Precipitation, human entered", page.data)
        self.assertIn(b"CURRENT SORT \xc2\xb7 HOURLY WEATHER", page.data)
        self.assertIn(b"2300", page.data)
        # Even a legacy HIGH/rising payload must never become a DUCC model alert.
        self.assertNotIn(b"FROST RISK", page.data)
        self.assertNotIn(b"Risk rising", page.data)
        self.assertNotIn(b'class="frost-high"', page.data)
        self.assertIn(b"UPCOMING OPERATIONAL SORT WINDOWS", page.data)
        self.assertIn(b"28\xc2\xb0F", page.data)
        self.assertIn(b"CHANCE SNOW", page.data)
        self.assertNotIn(b"FUTURE_HOURLY_SHOULD_NOT_RENDER", page.data)
        self.assertNotIn(b"data-weather-motion-toggle", page.data)
        self.assertNotIn(b'neosubzero-weather-ambient', page.data)
        self.assertNotIn(b'data-weather-theme=', page.data)
        self.assertNotIn(b"/neosubzero/ucc/weather-preference", page.data)
        self.assertIn(b"DEICE PAD", page.data)
        self.assertIn(b'data-ucc-deice-pad', page.data)
        self.assertNotIn(b"WAITING QUEUE", page.data)
        self.assertEqual(denied.status_code, 403)

        simulator = self._user("ucc_simulator", "simulator")
        self._login(client, simulator)
        before = neosubzero_ucc_revision(self.gateway, self.operation)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ):
            editable_page = client.get("/neosubzero/ucc")
            saved = client.post(
                "/neosubzero/ucc",
                data={
                    "ramp": "Remote",
                    "position_number": 1,
                    "team_role": "driver",
                    "person_id": self.permanent.id,
                    "expected_version": "",
                },
            )
            assigned_page = client.get("/neosubzero/ucc")
            revision = client.get("/neosubzero/ucc/revision?revision=old")
        self.assertIn(b"data-ucc-move-dialog", editable_page.data)
        self.assertIn(b'name="source_expected_version"', editable_page.data)
        self.assertIn(b'data-ucc-move-choice="remove"', editable_page.data)
        self.assertIn(b'data-ucc-move-choice="swap"', editable_page.data)
        self.assertIn(b'data-ucc-move-choice="cancel"', editable_page.data)
        self.assertIn(b"data-ucc-drag-assignee", assigned_page.data)
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(revision.status_code, 200)
        self.assertNotEqual(before, neosubzero_ucc_revision(self.gateway, self.operation))
        self.assertEqual(UCC_REFRESH_KEY, "neosubzero.ucc")

        grandmaster = self._user("ucc_grandmaster", "grandmaster")
        self._login(client, grandmaster)
        settings = client.get("/neosubzero/settings")
        self.assertNotIn(b"refresh_interval_seconds", settings.data)
        saved_refresh = client.post(
            "/motherbrain/system-settings/node-refresh-timings",
            data={
                "screen_key": UCC_REFRESH_KEY,
                "refresh_interval_seconds": "10",
            },
        )
        self.assertEqual(saved_refresh.status_code, 302)
        self.assertEqual(
            LiveScreenRefreshSetting.query.filter_by(
                gateway_id=self.gateway.id,
                screen_key=UCC_REFRESH_KEY,
            ).one().interval_seconds,
            10,
        )

    def test_ambient_presentation_is_paused_with_restoration_support_preserved(self):
        root = Path(__file__).resolve().parents[1]
        javascript = (root / "app/static/js/neosubzero_ucc.js").read_text(encoding="utf-8")
        stylesheet = stylesheet_source()
        self.assertNotIn("weatherMotionStorage", javascript)
        self.assertNotIn("weather.dataset.weatherPreferenceUrl", javascript)
        self.assertNotIn("applyWeatherMotion", javascript)
        template = (root / "app/templates/neonodes/neosubzero/ucc.html").read_text(encoding="utf-8")
        self.assertNotIn('data-weather-motion-toggle', template)
        self.assertNotIn('class="neosubzero-weather-ambient"', template)
        self.assertIn("@media (prefers-reduced-motion: reduce)", stylesheet)
        self.assertIn("animation:none !important", stylesheet)

    def test_ucc_tv_mode_is_device_local_and_has_wallboard_hooks(self):
        watcher = self._user("ucc_tv_watcher", "watcher")
        client = self.app.test_client()
        self._login(client, watcher)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context",
            return_value=self._weather_context_fixture(),
        ):
            page = client.get("/neosubzero/ucc")
        root = Path(__file__).resolve().parents[1]
        javascript = (root / "app/static/js/neosubzero_ucc.js").read_text(encoding="utf-8")
        stylesheet = stylesheet_source()
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"TV MODE", page.data)
        self.assertIn(b"data-ucc-tv-enter", page.data)
        self.assertIn(b"data-ucc-tv-exit", page.data)
        self.assertIn('"neoapps.neosubzero.ucc.tv-mode"', javascript)
        self.assertIn("window.localStorage", javascript)
        self.assertIn("requestFullscreen", javascript)
        self.assertIn('document.addEventListener("fullscreenchange"', javascript)
        self.assertIn("neosubzero-ucc-tv-cursor-hidden", javascript)
        self.assertIn("body.neosubzero-ucc-tv-mode", stylesheet)

    def test_weather_motion_preference_persists_per_user_across_sessions(self):
        watcher = self._user("weather_preference_watcher", "watcher")
        self.assertIn(NeoSubZeroUserPreference.__table__, NEOSUBZERO_TABLES)
        first_client = self.app.test_client()
        self._login(first_client, watcher)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context",
            return_value=self._weather_context_fixture(),
        ):
            default_page = first_client.get("/neosubzero/ucc")
        self.assertNotIn(b'data-weather-motion=', default_page.data)
        self.assertEqual(NeoSubZeroUserPreference.query.count(), 0)
        saved = first_client.post(
            "/neosubzero/ucc/weather-preference",
            json={"enabled": False},
        )
        self.assertEqual(NeoSubZeroUserPreference.query.count(), 1)
        self.assertFalse(saved.get_json()["enabled"])

        first_client.post("/logout")
        self._login(first_client, watcher)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context",
            return_value=self._weather_context_fixture(),
        ):
            persisted_page = first_client.get("/neosubzero/ucc")
        self.assertNotIn(b'data-weather-motion=', persisted_page.data)
        self.assertFalse(NeoSubZeroUserPreference.query.filter_by(user_id=watcher.id).one().weather_animations_enabled)

    def test_frost_why_preference_defaults_on_and_persists_per_user(self):
        watcher = self._user("frost_why_watcher", "watcher")
        client = self.app.test_client()
        self._login(client, watcher)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context",
            return_value=self._weather_context_fixture(),
        ):
            default_page = client.get("/neosubzero/ucc")
        self.assertIn(b'data-frost-explanations="on"', default_page.data)
        self.assertNotIn(b"data-frost-explanation-toggle", default_page.data)
        self.assertIn(b"/neosubzero/ucc/frost-explanation-preference", default_page.data)

        saved = client.post(
            "/neosubzero/ucc/frost-explanation-preference",
            json={"enabled": False},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertFalse(saved.get_json()["enabled"])
        self.assertFalse(
            NeoSubZeroUserPreference.query.filter_by(user_id=watcher.id)
            .one()
            .frost_risk_explanations_enabled
        )

        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ), patch(
            "app.neonodes.neosubzero.routes.neosubzero_weather_context",
            return_value=self._weather_context_fixture(),
        ):
            persisted_page = client.get("/neosubzero/ucc")
        self.assertIn(b'data-frost-explanations="off"', persisted_page.data)

    def test_ucc_route_rejects_stale_slot_version(self):
        simulator = self._user("ucc_stale_simulator", "simulator")
        slot = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 2, "driver", self.permanent
        )
        db.session.commit()
        original_version = entity_version(slot)
        slot.person_id = self.callout.id
        slot.updated_at = slot.updated_at + timedelta(minutes=1)
        db.session.commit()
        client = self.app.test_client()
        self._login(client, simulator)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ):
            response = client.post(
                "/neosubzero/ucc",
                data={
                    "ramp": "Remote",
                    "position_number": 2,
                    "team_role": "driver",
                    "person_id": self.permanent.id,
                    "expected_version": original_version,
                },
                follow_redirects=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"changed while you were editing", response.data)
        db.session.refresh(slot)
        self.assertEqual(slot.person_id, self.callout.id)

    def test_ucc_route_rejects_stale_source_during_move(self):
        simulator = self._user("ucc_move_stale_simulator", "simulator")
        source = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 3, "driver", self.permanent
        )
        db.session.commit()
        stale_source_version = entity_version(source)
        source.assigned_at = source.assigned_at + timedelta(minutes=1)
        source.updated_at = source.updated_at + timedelta(minutes=1)
        db.session.commit()
        client = self.app.test_client()
        self._login(client, simulator)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ):
            response = client.post(
                "/neosubzero/ucc",
                data={
                    "ramp": "Alpha",
                    "position_number": 3,
                    "team_role": "flyer",
                    "person_id": self.permanent.id,
                    "expected_version": "",
                    "source_assignment_id": source.id,
                    "source_expected_version": stale_source_version,
                    "move_resolution": "",
                },
                follow_redirects=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"changed while you were moving", response.data)
        db.session.refresh(source)
        self.assertEqual(source.person_id, self.permanent.id)
        self.assertIsNone(
            NeoSubZeroUccAssignment.query.filter_by(
                sort_date_operation_id=self.operation.id,
                ramp="Alpha",
                position_number=3,
                team_role="flyer",
            ).one_or_none()
        )

    def test_ucc_route_swaps_two_current_slots_in_one_save(self):
        simulator = self._user("ucc_move_simulator", "simulator")
        source = set_neosubzero_ucc_assignment(
            self.operation, "Remote", 4, "driver", self.permanent
        )
        destination = set_neosubzero_ucc_assignment(
            self.operation, "Alpha", 4, "flyer", self.callout
        )
        db.session.commit()
        client = self.app.test_client()
        self._login(client, simulator)
        with patch(
            "app.neonodes.neosubzero.routes.current_neosubzero_operation",
            return_value=self.operation,
        ):
            response = client.post(
                "/neosubzero/ucc",
                data={
                    "ramp": "Alpha",
                    "position_number": 4,
                    "team_role": "flyer",
                    "person_id": self.permanent.id,
                    "expected_version": entity_version(destination),
                    "source_assignment_id": source.id,
                    "source_expected_version": entity_version(source),
                    "move_resolution": "swap",
                },
                follow_redirects=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UCC STAFFING SAVED", response.data)
        db.session.refresh(source)
        db.session.refresh(destination)
        self.assertEqual(source.person_id, self.callout.id)
        self.assertEqual(destination.person_id, self.permanent.id)

    def _departure(self, flight, tail, destination, hour):
        mission = SortDateMission(
            sort_date=self.operation.sort_date,
            gateway_code="RFD",
            sort_name="night",
            sort_date_operation_id=self.operation.id,
            mission_type="departure",
            mission_source="master",
            flight_number=flight,
            origin="RFD",
            destination=destination,
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 8, 31, hour),
            planned_datetime_utc=datetime(2026, 8, 31, hour),
            assigned_tail_number=tail,
            departure_status="scheduled",
        )
        db.session.add(mission)
        db.session.flush()
        return mission

    def test_all_five_empty_ramps_and_all_canonical_stands_remain_visible(self):
        self.alpha.actual_block_out_datetime_utc = datetime(2026, 9, 1, 2)
        self.remote.actual_block_out_datetime_utc = datetime(2026, 9, 1, 2)
        db.session.commit()
        ramps = neosubzero_ucc_context(self.gateway, self.operation)["ramps"]
        self.assertEqual([r["name"] for r in ramps], ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Remote"])
        for ramp, prefix in zip(ramps, "ABCDE"):
            self.assertEqual([p["code"] for p in ramp["parking_positions"]], [f"{prefix}{i:02d}" for i in range(1, 9)])
            self.assertEqual(ramp["aircraft"], ())
            self.assertEqual(len(ramp["slots"]), 4)

    def test_motherbrain_switch_controls_9_10_geometry_and_live_revision_without_mutating_parking(self):
        before=neosubzero_ucc_revision(self.gateway,self.operation)
        settings=MotherBrainParkingSettings(gateway_id=self.gateway.id,gateway_code='RFD',include_throat_default=True)
        db.session.add(settings);db.session.commit()
        self.assertNotEqual(before,neosubzero_ucc_revision(self.gateway,self.operation))
        for ramp in neosubzero_ucc_context(self.gateway,self.operation)['ramps'][:5]:
            places={p['code'][-2:]:p for p in ramp['parking_positions']}
            self.assertEqual(len(places),10)
            self.assertEqual((places['10']['grid_row'],places['10']['grid_column']),(1,2))
            self.assertEqual((places['09']['grid_row'],places['09']['grid_column']),(4,2))
            for row, (left, right) in enumerate(((4, 8), (3, 7), (2, 6), (1, 5)), 1):
                self.assertEqual((places[f'{left:02}']['grid_row'], places[f'{left:02}']['grid_column']), (row, 1))
                self.assertEqual((places[f'{right:02}']['grid_row'], places[f'{right:02}']['grid_column']), (row, 3))
        parking=SortDateParkingAssignment.query.filter_by(tail_number='N200').one()
        parking.position_code='A10';settings.include_throat_default=False;db.session.commit()
        ramp=self._ramp_context('Alpha')
        self.assertEqual(len(ramp['parking_positions']),8)
        self.assertEqual(ramp['parking_exceptions'][0]['mission_id'],self.alpha.id)
        self.assertEqual(parking.position_code,'A10')
        self.assertIsNone(ramp['pad'])

    def test_remote_has_exactly_four_stands_and_never_a_pad_or_queue(self):
        self.remote.actual_block_out_datetime_utc=datetime(2026,9,1,1)
        self._deice_event(self.remote,'deice_planned');db.session.commit()
        ramp=self._ramp_context('Remote')
        self.assertEqual([p['code'] for p in ramp['parking_positions']],['R04','R03','R02','R01'])
        self.assertIsNone(ramp['pad']);self.assertEqual(ramp['waiting_queue'],())
        self.assertEqual(ramp['location_exceptions'][0]['mission_id'],self.remote.id)

    def test_parked_10_and_first_queue_have_independent_identity(self):
        db.session.add(MotherBrainParkingSettings(gateway_id=self.gateway.id,gateway_code='RFD',include_throat_default=True))
        parked=self._departure('5X-PARKED','PARKED-TEN','SDF',2)
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,tail_number=parked.assigned_tail_number,ramp_code='A',position_code='A10'))
        waiting=self._departure('5X-WAITING','WAITING-ONE','SDF',3)
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,tail_number=waiting.assigned_tail_number,ramp_code='A',position_code='A04'))
        for index,mission in enumerate((self.alpha,waiting)):
            mission.actual_block_out_datetime_utc=datetime(2026,9,1,1,index);self._deice_event(mission,'deice_planned')
        db.session.commit();ramp=self._ramp_context('Alpha')
        stand=next(p for p in ramp['parking_positions'] if p['code']=='A10')
        self.assertEqual(stand['aircraft'],())
        self.assertEqual(ramp['pad']['mission_id'], self.alpha.id)
        self.assertEqual([row['mission_id'] for row in ramp['waiting_queue']], [waiting.id])
        self.assertEqual([row['mission_id'] for row in ramp['parking_exceptions']],[parked.id])

    def test_off_sort_still_shows_five_empty_ramps_without_future_records(self):
        context=neosubzero_ucc_context(self.gateway,None)
        self.assertEqual([r["name"] for r in context["ramps"]],["Alpha","Bravo","Charlie","Delta","Echo","Remote"])
        self.assertTrue(all(len(r["parking_positions"])==(4 if r['name']=='Remote' else 8) and not r["aircraft"] and not r["slots"] for r in context["ramps"]))
        watcher=self._user("ucc_off_sort","watcher")
        client=self.app.test_client(); self._login(client,watcher)
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation",return_value=None),patch("app.neonodes.neosubzero.routes.neosubzero_weather_context",return_value=self._weather_context_fixture()):
            page=client.get("/neosubzero/ucc")
        self.assertEqual(page.status_code,200)
        self.assertEqual(page.data.count(b'data-ucc-ramp="'),6)
        self.assertIn(b'No current sort',page.data)
        self.assertNotIn(b'data-ucc-assignment-form',page.data)

    def test_parking_without_a_departure_and_arrival_only_aircraft_have_real_identity(self):
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,tail_number="SPARE1",ramp_code="D",position_code="D02"))
        arrival = self._departure("5X-ARR", "N-ARR", "RFD", 2)
        arrival.mission_type, arrival.origin = "arrival", "SDF"
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,tail_number="N-ARR",ramp_code="C",position_code="C08"))
        db.session.commit()
        spare = self._ramp_context("Delta")["parking_positions"][1]["aircraft"][0]
        self.assertEqual(spare["tail"],"SPARE1")
        self.assertIsNone(spare["mission_id"])
        self.assertTrue(spare["identity_key"].startswith("parking-"))
        row = self._ramp_context("Charlie")["parking_positions"][7]["aircraft"][0]
        self.assertEqual(row["mission_id"],arrival.id)
        self.assertEqual(row["destination"],"SDF")
        self.assertEqual(row["departure_time_label"],"ETA")

    def test_motherbrain_tail_parking_fallback_is_read_only(self):
        SortDateParkingAssignment.query.filter_by(tail_number="N200").delete()
        db.session.add(SortDateTailState(sort_date=self.operation.sort_date,gateway_code="RFD",sort_name="night",tail_number="N200",parking_position="B07"))
        db.session.commit()
        row = self._ramp_context("Bravo")["parking_positions"][6]["aircraft"][0]
        self.assertEqual(row["parking_source"],"MotherBrain tail parking")
        self.assertEqual(row["mission_id"],self.alpha.id)
        self.assertEqual(SortDateParkingAssignment.query.filter_by(tail_number="N200").count(),0)

    def test_remote_named_tail_parking_is_visible_without_fabricating_a_stand(self):
        SortDateParkingAssignment.query.filter_by(tail_number='N200').delete()
        state=SortDateTailState(sort_date=self.operation.sort_date,gateway_code='RFD',sort_name='night',
            tail_number='N200',parking_position='REMOTE')
        db.session.add(state);db.session.commit()
        remote=self._ramp_context('Remote')
        row=next(row for row in remote['aircraft'] if row['tail']=='N200')
        self.assertEqual(row['mission_id'],self.alpha.id)
        self.assertEqual(row['parking'],'REMOTE')
        self.assertEqual(row['parking_source'],'MotherBrain tail parking')
        self.assertEqual(state.parking_position,'REMOTE')
        self.assertEqual(SortDateParkingAssignment.query.filter_by(tail_number='N200').count(),0)

    def test_remote_arrival_and_state_only_parking_keep_identity_and_disappear_when_unused(self):
        self.remote.actual_block_out_datetime_utc=datetime(2026,9,1,1)
        arrival=self._departure('5X-REMOTE','N-REMOTE','RFD',2)
        arrival.mission_type='arrival';arrival.origin='SDF'
        db.session.add_all([SortDateTailState(sort_date=self.operation.sort_date,gateway_code='RFD',sort_name='night',
            tail_number='N-REMOTE',parking_position='REMOTE'),
            SortDateTailState(sort_date=self.operation.sort_date,gateway_code='RFD',sort_name='night',tail_number='SPARE-REMOTE',parking_position='R02')])
        db.session.commit()
        rows={row['tail']:row for row in self._ramp_context('Remote')['aircraft']}
        self.assertEqual(rows['N-REMOTE']['mission_id'],arrival.id)
        self.assertIsNone(rows['SPARE-REMOTE']['mission_id'])
        self.assertTrue(rows['SPARE-REMOTE']['identity_key'].startswith('tail-state-'))
        SortDateTailState.query.filter(SortDateTailState.tail_number.in_(('N-REMOTE','SPARE-REMOTE'))).delete()
        db.session.commit()
        self.assertEqual(self._ramp_context('Remote')['aircraft'],())

    def test_a_future_sort_never_occupies_current_sort_positions(self):
        other = SortDateOperation(sort_date=self.operation.sort_date+timedelta(days=1),gateway_id=self.gateway.id,gateway_code="RFD",sort_name="night")
        db.session.add(other); db.session.flush()
        mission = self._departure("5X-FUTURE","FUTURE-TAIL","DEN",3)
        mission.sort_date_operation_id, mission.sort_date = other.id,other.sort_date
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=other.id,tail_number="FUTURE-TAIL",ramp_code="A",position_code="A03"))
        db.session.commit()
        context=neosubzero_ucc_context(self.gateway,self.operation)
        self.assertNotIn("FUTURE-TAIL",{row["tail"] for ramp in context["ramps"] for row in ramp["aircraft"]})

    def test_position_labels_outside_cards_on_full_page_and_ramp_fragment(self):
        client = self.app.test_client()
        self._login(client, self._user("queue_labels", "simulator"))

        def render(query=""):
            with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation",
                       return_value=self.operation), patch(
                "app.neonodes.neosubzero.routes.neosubzero_weather_context",
                return_value=self._weather_context_fixture(),
            ):
                response = client.get("/neosubzero/ucc" + query)
            self.assertEqual(response.status_code, 200)
            return response, document(response)

        SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=self.operation.id, tail_number=self.remote.assigned_tail_number,
        ).one().position_code = "R04"
        db.session.commit()

        def assert_position(slot, label, tail=None):
            elements = [child for child in slot.children if hasattr(child, "tag")]
            self.assertEqual([child.tag for child in elements],
                             (["b"] if label else []) + (["button"] if tail else []))
            if label:
                self.assertEqual(elements[0].text, label)
            if tail:
                self.assertIn(tail, elements[-1].text)
                self.assertFalse(elements[-1].findall("b"))

        _, empty = render()
        alpha = empty.one(**{"data-ucc-ramp": "Alpha"})
        remote = empty.one(**{"data-ucc-ramp": "Remote"})
        for ramp, occupied, unoccupied, tail in (
            (alpha, "A03", "A01", "N200"), (remote, "R04", "R01", "N100"),
        ):
            assert_position(ramp.one(**{"data-ucc-parking": occupied}), occupied, tail)
            assert_position(ramp.one(**{"data-ucc-parking": unoccupied}), unoccupied)
        for level in range(1, 5):
            slot = alpha.one(**{"data-ucc-queue-position": str(level)})
            self.assertEqual(slot.text.strip(), "")
            self.assertFalse(slot.findall())
        pad = alpha.one(**{"data-ucc-deice-pad": None})
        self.assertEqual(pad.text.strip(), "DEICE PAD")
        self.assertEqual(len(pad.findall(cls="ucc-pad-outline")), 1)

        finished = self._deice_event(self.alpha, "finished")
        finished.pass1_started_at_utc = datetime(2026, 9, 1, 0, 55)
        finished.pass1_ended_at_utc = datetime(2026, 9, 1, 0, 58)
        for i in range(5):
            mission = self._departure(f"5X-QUEUE-{i}", f"N30{i}", "DEN", 4)
            db.session.add(SortDateParkingAssignment(
                sort_date_operation_id=self.operation.id, tail_number=mission.assigned_tail_number,
                ramp_code="A", position_code=f"A0{i + 4}",
            ))
            mission.actual_block_out_datetime_utc = datetime(2026, 9, 1, 1, i)
            self._deice_event(mission, "deice_planned")
        db.session.commit()

        full, full_dom = render("?view=ramp&ramp=Alpha")
        fragment, fragment_dom = render("?view=ramp&ramp=Alpha&fragment=1")
        self.assertLess(len(fragment.data), len(full.data))
        self.assertEqual(fragment.headers["Cache-Control"], "no-store")
        self.assertFalse(fragment_dom.findall("html"))
        self.assertTrue(full_dom.findall(**{"data-ucc-move-dialog": None}))
        self.assertFalse(fragment_dom.findall(**{"data-ucc-move-dialog": None}))
        for response, root in ((full, full_dom), (fragment, fragment_dom)):
            self.assertNotIn(b"MIDDLE 1", response.data.upper())
            self.assertNotIn(b"MIDDLE 2", response.data.upper())
            board = root.one(**{"data-subzero-ucc": None})
            self.assertEqual(board.attrs["data-ucc-mobile-view"], "ramp")
            alpha = board.one(**{"data-ucc-ramp": "Alpha"})
            for level, label in enumerate(("POSITION 10", None, None, "POSITION 9"), 1):
                assert_position(alpha.one(**{"data-ucc-queue-position": str(level)}),
                                label, f"N30{level - 1}")
            pad = alpha.one(**{"data-ucc-deice-pad": None})
            assert_position(pad, None, "N200")
            self.assertTrue(alpha.findall(cls="ucc-queue-exception"))
            for plane in board.findall(cls="ucc-plane"):
                self.assertFalse(plane.findall("b"))
                self.assertTrue(plane.findall(cls="ucc-plane-icon"))
                self.assertTrue(plane.findall(cls="ucc-plane-etd"))

    def test_four_waiting_places_and_separate_pad_capacity_review(self):
        missions = [self.alpha]
        for i in range(5):
            mission = self._departure(f"5X30{i}", f"N30{i}", "DEN", 4)
            db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id, tail_number=mission.assigned_tail_number, ramp_code="A", position_code=f"A0{i+4}"))
            missions.append(mission)
        for i, mission in enumerate(missions):
            mission.actual_block_out_datetime_utc = datetime(2026, 9, 1, 1, i)
            self._deice_event(mission, "deice_planned")
        db.session.commit()
        ramp = self._ramp_context("Alpha")
        self.assertEqual(ramp['pad']['mission_id'], missions[0].id)
        self.assertEqual([row['mission_id'] for row in ramp['waiting_queue']],[m.id for m in missions[1:5]])
        self.assertEqual([r["mission_id"] for r in ramp["exceptions"]], [missions[5].id])
        self.assertTrue(all(not p["aircraft"] for p in ramp["parking_positions"]))
        ramp["pad"]["event"].status = "cleared"
        db.session.commit()
        ramp = self._ramp_context("Alpha")
        self.assertEqual(ramp['pad']['mission_id'], missions[1].id)
        self.assertEqual([row['mission_id'] for row in ramp['waiting_queue']],[m.id for m in missions[2:]])
        self.assertEqual([r['mission_id'] for r in ramp['exceptions']], [])

    def test_queue_correction_uses_existing_events_stale_guard_and_audit(self):
        second = self._departure("5X400", "N400", "DEN", 4)
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id, tail_number="N400", ramp_code="A", position_code="A04"))
        for i, mission in enumerate((self.alpha, second)):
            mission.actual_block_out_datetime_utc = datetime(2026, 9, 1, 1, i)
            self._deice_event(mission, "deice_planned")
        db.session.commit()
        version = self._ramp_context("Alpha")["queue_version"]
        reorder_ucc_queue(self.gateway, self.operation, "Alpha", second.id, "forward", expected_version=version, user_id=None)
        db.session.commit()
        ramp = self._ramp_context("Alpha")
        self.assertEqual(ramp["pad"]["mission_id"], second.id)
        self.assertIn('"before"', ramp["pad"]["event"].ucc_queue_history)
        with self.assertRaisesRegex(NeoSubZeroUccError, "changed"):
            reorder_ucc_queue(self.gateway, self.operation, "Alpha", second.id, "back", expected_version=version, user_id=None)
        ramp["pad"]["event"].status = "configured"
        ramp["pad"]["event"].configured_at_utc = datetime(2026, 9, 1, 1)
        ramp["pad"]["event"].pass1_started_at_utc = datetime(2026, 9, 1, 1)
        db.session.commit()
        with self.assertRaisesRegex(NeoSubZeroUccError, "active deice"):
            reorder_ucc_queue(self.gateway, self.operation, "Alpha", second.id, "back", expected_version=self._ramp_context("Alpha")["queue_version"], user_id=None)

    def test_canonical_required_aircraft_enters_after_block_out_without_invented_event(self):
        self.alpha.actual_block_out_datetime_utc = datetime(2026, 9, 1, 1)
        db.session.add(SortDateTailState(sort_date=self.operation.sort_date, gateway_code="RFD", sort_name="night", tail_number="N200", deice_status="required"))
        db.session.commit()
        self.assertEqual(self._ramp_context("Alpha")["pad"]["mission_id"], self.alpha.id)
        self.assertEqual(NeoSubZeroDepartureDeiceEvent.query.count(), 0)

    def test_motherbrain_location_and_tail_identity_conflict_do_not_fabricate_work(self):
        parking = SortDateParkingAssignment.query.filter_by(tail_number="N200").one()
        parking.ramp_code, parking.position_code = "MB", "MB01"
        event = self._deice_event(self.alpha, "configured", configured_at=datetime(2026, 9, 1, 1))
        event.tail_number = "OLD-TAIL"
        db.session.commit()
        context=neosubzero_ucc_context(self.gateway,self.operation)
        self.assertNotIn('MotherBrain',[r['name'] for r in context['ramps']])
        row=context['unlocated_aircraft'][0]
        self.assertEqual(row['parking'],'MB01')
        self.assertIsNone(row['event'])
        self.assertNotIn('identity_note',row)  # Release 2 resolves physical-tail ownership, not former mission linkage.
        self.assertEqual(event.tail_number, "OLD-TAIL")

    def test_unit_move_swap_and_stale_guard_preserve_canonical_people_and_trucks(self):
        source = set_neosubzero_ucc_assignment(self.operation, "Alpha", 1, "driver", self.permanent)
        destination = set_neosubzero_ucc_assignment(self.operation, "Bravo", 4, "flyer", self.callout)
        from app.models import NeoSubZeroTruck
        db.session.add_all([NeoSubZeroTruck(gateway_id=self.gateway.id, number=number) for number in ("T1", "T2")])
        db.session.add_all([NeoSubZeroUccTruckAssignment(sort_date_operation_id=self.operation.id, ramp="Alpha", position_number=1, truck_number="T1"), NeoSubZeroUccTruckAssignment(sort_date_operation_id=self.operation.id, ramp="Bravo", position_number=4, truck_number="T2")])
        db.session.commit()
        version = ucc_staffing_version(self.operation)
        with self.assertRaisesRegex(NeoSubZeroUccError, "occupied"):
            move_ucc_unit(self.operation, "Alpha", 1, "Bravo", 4, expected_version=version)
        move_ucc_unit(self.operation, "Alpha", 1, "Bravo", 4, expected_version=version, swap=True)
        db.session.commit()
        self.assertIsNone(source.person_id)
        self.assertIsNone(destination.person_id)
        self.assertEqual(NeoSubZeroUccAssignment.query.filter_by(ramp="Bravo", position_number=4, team_role="driver").one().person_id, self.permanent.id)
        self.assertEqual(NeoSubZeroUccAssignment.query.filter_by(ramp="Alpha", position_number=1, team_role="flyer").one().person_id, self.callout.id)
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.filter_by(ramp="Alpha", position_number=1).one().truck_number, "T2")
        with self.assertRaisesRegex(NeoSubZeroUccError, "changed"):
            move_ucc_unit(self.operation, "Alpha", 1, "Charlie", 2, expected_version=version)
        move_ucc_unit(self.operation, "Alpha", 1, "Charlie", 2, expected_version=ucc_staffing_version(self.operation))
        db.session.commit()
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.filter_by(ramp="Charlie", position_number=2).one().truck_number, "T2")
        self.assertEqual(NeoSubZeroDepartureDeiceEvent.query.count(), 0)

    def test_ajax_staffing_conflict_and_sort_rollover_preserve_server_state(self):
        user = self._user("ucc_ajax", "simulator")
        client = self.app.test_client()
        self._login(client, user)
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation", return_value=self.operation):
            values = dict(operation_id=self.operation.id, ramp="Echo", position_number=1, team_role="driver", person_id=self.permanent.id, expected_version="")
            saved = client.post("/neosubzero/ucc", data=values, headers={"X-UCC-Request":"1"})
            self.assertEqual(saved.status_code, 200)
            rejected = client.post("/neosubzero/ucc", data=values, headers={"X-UCC-Request":"1"})
            self.assertEqual(rejected.status_code, 409)
            self.assertIn("changed", rejected.json["error"])
            values["operation_id"] = self.operation.id + 100
            self.assertEqual(client.post("/neosubzero/ucc", data=values, headers={"X-UCC-Request":"1"}).status_code, 409)
        self.assertEqual(NeoSubZeroUccAssignment.query.filter(NeoSubZeroUccAssignment.person_id.is_not(None)).count(), 1)

    def test_planning_permissions_and_duplicate_truck_rejection(self):
        watcher = self._user("ucc_readonly_units", "watcher")
        client = self.app.test_client()
        self._login(client, watcher)
        for path in ("/neosubzero/ucc/unit", "/neosubzero/ucc/queue"):
            self.assertEqual(client.post(path,data={"operation_id":self.operation.id}).status_code,403)
        editor = self._user("ucc_truck_editor", "simulator")
        self._login(client,editor)
        db.session.add(NeoSubZeroUccTruckAssignment(sort_date_operation_id=self.operation.id,ramp="Alpha",position_number=1,truck_number="TR-83"))
        db.session.commit()
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation",return_value=self.operation):
            response=client.post("/neosubzero/truck",data={"board":"ucc","operation_id":self.operation.id,"ramp":"Echo","position_number":4,"truck_number":"tr-83","expected_version":""},headers={"X-UCC-Request":"1"})
        self.assertEqual(response.status_code,409)
        self.assertIn("already at Alpha",response.json["error"])
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.count(),1)

    def test_later_preassignment_does_not_resurrect_a_blocked_out_tail(self):
        later=self._departure("5X-LATER","N200","DEN",4)
        self.alpha.actual_block_out_datetime_utc=datetime(2026,9,1,1)
        db.session.commit()
        self.assertEqual(self._ramp_context("Alpha")["aircraft"],())
        self._deice_event(self.alpha,"deice_planned")
        db.session.commit()
        ramp=self._ramp_context("Alpha")
        self.assertEqual(ramp["pad"]["mission_id"],self.alpha.id)
        self.assertNotEqual(ramp["pad"]["mission_id"],later.id)

    def test_visible_empty_remote_ramp_keeps_canonical_staff_and_unit_moves_available(self):
        from app.models import NeoSubZeroTruck
        source=set_neosubzero_ucc_assignment(self.operation,"Remote",1,"driver",self.permanent)
        db.session.add(NeoSubZeroTruck(gateway_id=self.gateway.id, number="REMOTE-T1"))
        db.session.add(NeoSubZeroUccTruckAssignment(sort_date_operation_id=self.operation.id,ramp="Remote",position_number=1,truck_number="REMOTE-T1"))
        self.remote.actual_block_out_datetime_utc=datetime(2026,9,1,1)
        db.session.commit()
        context=neosubzero_ucc_context(self.gateway,self.operation)
        self.assertIn("Remote",[r["name"] for r in context["ramps"]])
        self.assertEqual(context["assignment_index"]["regular"][str(self.permanent.id)]["assignmentId"],str(source.id))
        self.assertEqual(self._ramp_context('Remote')['slots'][0]['truck_number'],'REMOTE-T1')
        editor=self._user("ucc_remote_mover","simulator")
        client=self.app.test_client(); self._login(client,editor)
        with patch("app.neonodes.neosubzero.routes.current_neosubzero_operation",return_value=self.operation):
            response=client.post("/neosubzero/ucc/unit",data={"operation_id":self.operation.id,"ramp":"Alpha","position_number":1,"source_slot":"Remote|1","destination_ramp":"Bravo","destination_position":2,"resolution":"move","expected_version":ucc_staffing_version(self.operation)},headers={"X-UCC-Request":"1"})
        self.assertEqual(response.status_code,200,response.json)
        self.assertEqual(NeoSubZeroUccTruckAssignment.query.filter_by(ramp="Bravo",position_number=2).one().truck_number,"REMOTE-T1")
        self.assertEqual(NeoSubZeroUccAssignment.query.filter_by(ramp="Bravo",position_number=2,team_role="driver").one().person_id,self.permanent.id)

    def test_conflicting_verified_spray_claims_leave_pad_in_review(self):
        verified = [self.alpha, self._departure("UPS-PAD2", "N-PAD2", "DEN", 3)]
        waiting = self._departure("UPS-PAD3", "N-PAD3", "SDF", 4)
        for mission, parking in zip([*verified, waiting], ["A03", "A04", "A05"]):
            mission.actual_block_out_datetime_utc = datetime(2026, 9, 1, 1)
            if mission is not self.alpha:
                db.session.add(SortDateParkingAssignment(
                    sort_date_operation_id=self.operation.id, tail_number=mission.assigned_tail_number,
                    ramp_code="A", position_code=parking,
                ))
            event = self._deice_event(mission, "deice_planned")
            if mission in verified:
                event.pass1_started_at_utc = datetime(2026, 9, 1, 1, 5)
        db.session.commit()
        ramp = self._ramp_context("Alpha")
        self.assertIsNone(ramp["pad"])
        self.assertEqual([row["mission_id"] for row in ramp["active_conflicts"]], [m.id for m in verified])
        self.assertEqual([row["mission_id"] for row in ramp["waiting_queue"]], [waiting.id])

    def _deice_event(self, mission, status, *, configured_at=None):
        event = NeoSubZeroDepartureDeiceEvent(
            sort_date_operation_id=self.operation.id,
            sort_date_mission_id=mission.id,
            tail_number=mission.assigned_tail_number,
            status=status,
            configured_at_utc=configured_at,
        )
        db.session.add(event)
        db.session.flush()
        return event

    def _ramp_context(self, ramp_name):
        return next(
            row
            for row in neosubzero_ucc_context(self.gateway, self.operation)["ramps"]
            if row["name"] == ramp_name
        )

    def test_pretreat_uses_tail_milestones_and_preserves_departure_precedence(self):
        from app.neonodes.neosubzero.services import mutate_pretreat

        mission = self.alpha
        event = self._deice_event(mission, "deice_planned")
        tail = SortDateTailState(sort_date=self.operation.sort_date, gateway_code="RFD",
                                 sort_name="night", tail_number=mission.assigned_tail_number,
                                 pretreat_status=True)
        db.session.add(tail)
        db.session.commit()

        def projected():
            return next(row for row in self._ramp_context("Alpha")["aircraft"] if row["mission_id"] == mission.id)

        self.assertEqual(projected()["visual_state"], "deice-planned")
        self.assertEqual(projected()["pretreat_label"], "")
        state = mutate_pretreat(self.operation, mission, "toggle_planned", {})
        db.session.commit()
        self.assertEqual(projected()["visual_state"], "pretreat-planned")
        mutate_pretreat(self.operation, mission, "toggle_configured", {}, state)
        db.session.commit()
        self.assertEqual(projected()["visual_state"], "pretreat-configured")
        values = {}
        for field in ("pass1_start", "pass1_end", "pass2_start", "pass2_end"):
            values[field] = "22:15"
            mutate_pretreat(self.operation, mission, "save_treatment", values, state)
            db.session.commit()
            expected = "pretreated" if field == "pass2_end" else "pretreat-in-progress"
            self.assertEqual(projected()["visual_state"], expected)
        tail.pretreat_status = False
        db.session.commit()
        row = projected()
        self.assertEqual(row["pretreat_label"], "PRETREATED")
        self.assertIsNone(self._ramp_context("Alpha")["pad"])
        self.assertEqual(self._ramp_context("Alpha")["waiting_queue"], ())
        self.assertEqual(
            [place["code"] for place in self._ramp_context("Alpha")["parking_positions"]
             for aircraft in place["aircraft"] if aircraft["mission_id"] == mission.id],
            ["A03"],
        )
        event.status = "negative"
        db.session.commit()
        self.assertEqual(projected()["visual_state"], "negative")
        self.assertEqual(projected()["pretreat_label"], "PRETREATED")
        event.status = "configured"
        event.pass1_started_at_utc = datetime(2026, 9, 1, 5)
        db.session.commit()
        self.assertEqual(projected()["visual_state"], "deicing")
        self.assertEqual(self._ramp_context("Alpha")["pad"]["pretreat_label"], "PRETREATED")
        event.status = "cleared"
        event.radio_state = "pending"
        db.session.commit()
        self.assertEqual(projected()["visual_state"], "radio-pending")
        self.assertEqual(projected()["pretreat_label"], "PRETREATED")
        event.radio_state = None
        event.status = "configured"
        event.pass_evidence = {"1": {"start": "2026-09-01T05:00:00", "tail": "DIFFERENT"}}
        db.session.commit()
        self.assertEqual(projected()["visual_state"], "review")
        self.assertEqual(projected()["pretreat_label"], "PRETREATED")
        self.assertIsNone(self._ramp_context("Alpha")["pad"])

    def _departure_rows(self):
        from app.services.neosubzero_departure_deice import departure_deice_context

        return departure_deice_context(self.gateway, self.operation)["rows"]

    def _unit(self, unit_type, name, parent=None):
        unit = StaffingUnit(unit_type=unit_type, name=name, parent=parent, active=True)
        db.session.add(unit)
        db.session.flush()
        return unit

    def _person(self, employee_id, first_name, last_name, work_area):
        person = StaffingPerson(
            employee_id=employee_id,
            first_name=first_name,
            last_name=last_name,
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
        db.session.flush()
        return person

    def _user(self, username, role):
        user = User(
            username=username,
            email=f"{username}@example.com",
            employee_id=f"EMP-{username}",
            first_name="UCC",
            last_name="User",
            full_name="UCC User",
            role=role,
            is_active=True,
            email_verified_at=datetime.utcnow(),
        )
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role=role)
        db.session.commit()
        return user

    def _weather_context_fixture(self):
        return {
            "station": "KRFD",
            "theme": "snow",
            "sources": {
                "current": "AviationWeather.gov",
                "forecast": "NOAA / National Weather Service",
            },
            "revision": "weather-r1",
            "current": {
                "available": True,
                "observed_at_label": "2026-08-31 23:00Z",
                "stale": False,
                "error": None,
                "temperature": "28\u00b0F",
                "dewpoint": "25\u00b0F",
                "spread": "3\u00b0F",
                "relative_humidity": "88%",
                "wind": "320\u00b0 12 G28 kt",
                "wind_parts": {"direction":"320°", "speed":"12", "gust":"G28", "units":"kt", "stage":1},
                "metar_precip": "Light snow",
                "visibility": "4 SM",
                "conditions": "-SN",
                "sky": "OVC 1,500",
                "flight_category": "IFR",
            },
            "forecast_status": {
                "issued_at_label": "2026-08-31 22:00Z",
                "stale": False,
                "error": None,
            },
            "current_sort": {
                "date_label": "MON AUG 31",
                "window_label": "18:00\u201306:00",
                "hours": (
                    {
                        "time": "2300",
                        "temperature": "28\u00b0F",
                        "dewpoint": "25\u00b0F",
                        "spread": "3\u00b0F",
                        "probability": "70%",
                        "humidity": "88%",
                        "wind": "NW 15 mph",
                        "gust": "G25 mph",
                        "condition": "Chance Snow",
                        "frost_risk": {
                            "level": "HIGH",
                            "rationale": "near freezing, tight dew-point spread",
                            "explanation": "28°F · spread 3°F · light wind · chance snow",
                            "trend_label": "Risk rising → HIGH at 0000",
                        },
                    },
                ),
            },
            "future_forecast": (
                {
                    "date_label": "TUE SEP 01",
                    "window_label": "18:00\u201306:00",
                    "temperature_range": "25\u201330\u00b0F",
                    "dewpoint_range": "22\u201325\u00b0F",
                    "spread_range": "3\u20135\u00b0F",
                    "precipitation_probability": "70%",
                    "gust": "G25 mph",
                    "conditions": "CHANCE SNOW",
                    "wind": "NW 15 mph",
                    "hours": ({"condition": "FUTURE_HOURLY_SHOULD_NOT_RENDER"},),
                },
            ),
        }

    def _login(self, client, user):
        return client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
        )


if __name__ == "__main__":
    unittest.main()
