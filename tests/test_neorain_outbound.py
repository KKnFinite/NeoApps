from tests.css_contracts import stylesheet_source
from datetime import date, datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    GatewayMembership,
    SortDateMission,
    SortDateOperation,
    SortDateParkingAssignment,
    StaffingDailyAttendance,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
    User,
)
from app.neonodes.neorain.services import (
    neorain_outbound_late_summary,
    neorain_outbound_context,
    neorain_inbound_context,
    neorain_inbound_late_summary,
    neorain_outbound_revision,
    neorain_outbound_staffing_summary,
    set_neorain_late_metrics_included,
)
from app.services.access_control import backfill_default_gateway_node_roles
from app.services.google_rain_integration_mode import (
    NEO_ONLY,
    NEO_PRIMARY_GOOGLE_MIRROR,
    set_rain_integration_mode,
)
from app.services.password_policy import set_user_password
from app.services.permission_rules import ensure_default_permission_rules
from app.services.live_collaboration import entity_version
from app.services.neorain_load_planner_contacts import (
    set_neorain_load_planner_contact,
)
from app.services.neorain_fuel_authority import record_google_rain_fuel_value


class NeoRainOutboundTest(unittest.TestCase):
    def setUp(self):
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        ensure_default_permission_rules()
        self.gateway = Gateway(code="RFD", name="RFD")
        db.session.add(self.gateway)
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_current_operation_rows_are_departures_ordered_and_display_canonical_fields(self):
        operation = self._operation()
        later = self._mission(
            operation,
            "UPS200",
            "LAX",
            planned=datetime(2026, 8, 30, 2, 10),
            tail="N200UP",
            wave="2",
            status="blocked_out",
        )
        earlier = self._mission(
            operation,
            "UPS100",
            "SDF",
            planned=datetime(2026, 8, 30, 1, 5),
            tail="N100UP",
            wave="1",
            status="departed",
        )
        earlier.elmac_completed_at_utc = datetime(2026, 8, 30, 6, 1)
        earlier.elmac_completed_source = "manual"
        earlier.ramp_load_completed_at_utc = datetime(2026, 8, 30, 6, 5)
        earlier.crew_load_completed_at_utc = datetime(2026, 8, 30, 6, 10)
        earlier.actual_block_out_datetime_utc = datetime(2026, 8, 30, 6, 15)
        self._mission(
            operation,
            "ARR900",
            "RFD",
            planned=datetime(2026, 8, 30, 0, 30),
            mission_type="arrival",
        )
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N100UP",
                position_code="A12",
            )
        )
        db.session.commit()

        rows = neorain_outbound_context(self.gateway, operation=operation)["rows"]

        self.assertEqual([row["flight_number"] for row in rows], ["UPS100", "UPS200"])
        self.assertEqual(rows[0]["wave"], "1")
        self.assertEqual(rows[1]["wave"], "2")
        self.assertEqual(rows[0]["tail"], "N100UP")
        self.assertEqual(rows[0]["destination"], "SDF")
        self.assertEqual(rows[0]["parking"], "A12")
        self.assertEqual(rows[0]["planned_time"], "01:05")
        self.assertEqual(rows[0]["elmac"], "01:01")
        self.assertEqual(earlier.elmac_completed_source, "manual")
        self.assertEqual(rows[0]["ramp_load_complete"], "01:05")
        self.assertEqual(rows[0]["crew_load_complete"], "01:10")
        self.assertEqual(rows[0]["official_block_out"], "01:15")
        self.assertEqual(rows[0]["departure_variance"], "+310")
        self.assertEqual(rows[0]["no_return"], "NO RETURN")
        self.assertEqual(rows[0]["version"], entity_version(earlier))
        self.assertTrue(rows[0]["late_metrics_included"])
        self.assertEqual(rows[0]["late_metrics_inclusion_source"], "default")
        self.assertEqual(rows[1]["no_return"], "")
        self.assertEqual(rows[1]["status"], "BLOCKED OUT")
        self.assertEqual(later.id, rows[1]["mission_id"])

    def test_outbound_fuel_display_uses_one_decimal_thousands_without_changing_truth(self):
        operation = self._operation()
        mission = self._mission(
            operation,
            "UPS456",
            "ONT",
            planned=datetime(2026, 8, 30, 2, 0),
        )
        record_google_rain_fuel_value(
            operation,
            mission,
            "45600",
            "49000",
        )
        db.session.commit()

        row = neorain_outbound_context(self.gateway, operation=operation)["rows"][0]

        self.assertEqual(row["neo_fuel"], "45600")
        self.assertEqual(row["center_fuel"], "49000")
        self.assertEqual(row["neo_fuel_display"], "45.6")
        self.assertEqual(row["center_fuel_display"], "49.0")

    def test_inbound_variance_uses_sta_and_exposes_late_metrics_defaults(self):
        operation = self._operation()
        arrival = self._mission(
            operation,
            "UPS300",
            "RFD",
            planned=datetime(2026, 8, 30, 1, 0),
            mission_type="arrival",
            wave="1",
        )
        arrival.eta_datetime_utc = datetime(2026, 8, 30, 0, 30)
        arrival.arrival_status = "arrived"
        arrival.actual_block_in_datetime_utc = datetime(2026, 8, 30, 1, 1)
        no_wave = self._mission(
            operation,
            "UPS301",
            "RFD",
            planned=datetime(2026, 8, 30, 2, 0),
            mission_type="arrival",
            wave=None,
        )
        db.session.commit()
        rows = neorain_inbound_context(self.gateway, operation=operation)["rows"]
        self.assertEqual(rows[0]["eta_sta"], "19:30")
        self.assertEqual(rows[0]["arrival_variance"], "+1")
        self.assertTrue(rows[0]["late_metrics_included"])
        self.assertFalse(rows[1]["late_metrics_included"])

    def test_inbound_late_summary_groups_only_included_positive_block_in_variance(self):
        operation = self._operation()
        first = self._mission(operation, "UPS310", "RFD", planned=datetime(2026, 8, 30, 1, 0), mission_type="arrival", wave="1")
        second = self._mission(operation, "UPS311", "RFD", planned=datetime(2026, 8, 30, 2, 0), mission_type="arrival", wave="2")
        no_wave = self._mission(operation, "UPS312", "RFD", planned=datetime(2026, 8, 30, 3, 0), mission_type="arrival", wave=None)
        on_time = self._mission(operation, "UPS313", "RFD", planned=datetime(2026, 8, 30, 4, 0), mission_type="arrival", wave="1")
        for mission in (first, second, no_wave, on_time):
            mission.arrival_status = "arrived"
        first.actual_block_in_datetime_utc = datetime(2026, 8, 30, 1, 10)
        second.actual_block_in_datetime_utc = datetime(2026, 8, 30, 2, 5)
        no_wave.actual_block_in_datetime_utc = datetime(2026, 8, 30, 3, 15)
        no_wave.late_metrics_included_override = True
        on_time.actual_block_in_datetime_utc = datetime(2026, 8, 30, 4, 0)
        db.session.commit()
        summary = neorain_inbound_late_summary(operation)
        self.assertEqual(summary["first_wave"], {"aircraft_late": 1, "late_minutes": 10, "average": "10"})
        self.assertEqual(summary["second_wave"], {"aircraft_late": 1, "late_minutes": 5, "average": "5"})
        self.assertEqual(summary["total"], {"aircraft_late": 3, "late_minutes": 30, "average": "10"})

    def test_inbound_connects_earliest_same_tail_departure_after_arrival(self):
        operation = self._operation()
        inbound = self._mission(
            operation, "UPS400", "RFD", planned=datetime(2026, 8, 30, 1, 0),
            mission_type="arrival", tail="N400UP",
        )
        inbound.actual_block_in_datetime_utc = datetime(2026, 8, 30, 1, 10)
        self._mission(operation, "UPS401", "SDF", planned=datetime(2026, 8, 30, 1, 5), tail="N400UP")
        next_departure = self._mission(operation, "UPS402", "ONT", planned=datetime(2026, 8, 30, 1, 57), tail="N400UP")
        next_departure.actual_block_out_datetime_utc = datetime(2026, 8, 30, 1, 55)
        self._mission(operation, "UPS403", "LAX", planned=datetime(2026, 8, 30, 2, 30), tail="N999UP")
        db.session.commit()
        row = neorain_inbound_context(self.gateway, operation=operation)["rows"][0]
        self.assertEqual(row["connecting_outbound"], "UPS402 · N400UP · ONT")
        self.assertEqual(row["ground_time"], "0:45")

    def test_departure_variance_uses_canonical_std_and_handles_midnight(self):
        operation = self._operation()
        late = self._mission(
            operation,
            "UPS110",
            "SDF",
            planned=datetime(2026, 8, 30, 23, 55),
        )
        early = self._mission(
            operation,
            "UPS111",
            "ONT",
            planned=datetime(2026, 8, 30, 2, 0),
        )
        exact = self._mission(
            operation,
            "UPS112",
            "OAK",
            planned=datetime(2026, 8, 30, 3, 0),
        )
        missing = self._mission(
            operation,
            "UPS113",
            "LAX",
            planned=datetime(2026, 8, 30, 4, 0),
        )
        for mission in (late, early, exact):
            mission.departure_status = "departed"
        late.actual_block_out_datetime_utc = datetime(2026, 8, 31, 0, 7)
        early.actual_block_out_datetime_utc = datetime(2026, 8, 30, 1, 56)
        exact.actual_block_out_datetime_utc = datetime(2026, 8, 30, 3, 0)
        db.session.commit()

        rows = neorain_outbound_context(self.gateway, operation=operation)["rows"]
        variances = {row["flight_number"]: row["departure_variance"] for row in rows}

        self.assertEqual(variances[late.flight_number], "+12")
        self.assertEqual(variances[early.flight_number], "-4")
        self.assertEqual(variances[exact.flight_number], "0")
        self.assertEqual(variances[missing.flight_number], "-")

    def test_wave_fallback_and_no_current_sort_are_clean(self):
        operation = self._operation()
        self._mission(operation, "UPS300", "ONT", planned=datetime(2026, 8, 30, 3), wave=None)
        db.session.commit()

        self.assertEqual(
            neorain_outbound_context(self.gateway, operation=operation)["rows"][0]["wave"],
            "-",
        )
        self.assertEqual(neorain_outbound_context(self.gateway, operation=None)["rows"], [])

    def test_late_metrics_defaults_and_explicit_overrides_are_canonical(self):
        operation = self._operation()
        wave_one = self._mission(operation, "UPS310", "ONT", planned=datetime(2026, 8, 30, 3), wave="1")
        wave_two = self._mission(operation, "UPS311", "ONT", planned=datetime(2026, 8, 30, 4), wave="2")
        no_wave = self._mission(operation, "UPS312", "ONT", planned=datetime(2026, 8, 30, 5), wave=None)
        db.session.commit()

        self.assertTrue(neorain_outbound_context(self.gateway, operation=operation)["rows"][0]["late_metrics_included"])
        self.assertTrue(neorain_outbound_context(self.gateway, operation=operation)["rows"][1]["late_metrics_included"])
        self.assertFalse(neorain_outbound_context(self.gateway, operation=operation)["rows"][2]["late_metrics_included"])
        self.assertEqual(set_neorain_late_metrics_included(wave_one, False), {"changed": True, "included": False, "source": "override"})
        self.assertEqual(set_neorain_late_metrics_included(no_wave, True), {"changed": True, "included": True, "source": "override"})
        with self.assertRaises(ValueError):
            set_neorain_late_metrics_included(wave_two, "true")

    def test_late_summary_groups_included_late_departures_without_persisting_totals(self):
        operation = self._operation()
        wave_one_late = self._mission(operation, "UPS320", "ONT", planned=datetime(2026, 8, 30, 1), wave="1")
        wave_one_on_time = self._mission(operation, "UPS321", "ONT", planned=datetime(2026, 8, 30, 2), wave="1")
        wave_one_excluded = self._mission(operation, "UPS322", "ONT", planned=datetime(2026, 8, 30, 3), wave="1")
        wave_two_late = self._mission(operation, "UPS323", "ONT", planned=datetime(2026, 8, 30, 4), wave="2")
        no_wave_late = self._mission(operation, "UPS324", "ONT", planned=datetime(2026, 8, 30, 5), wave=None)
        for mission in (wave_one_late, wave_one_on_time, wave_one_excluded, wave_two_late, no_wave_late):
            mission.departure_status = "departed"
        wave_one_late.actual_block_out_datetime_utc = datetime(2026, 8, 30, 1, 1)
        wave_one_on_time.actual_block_out_datetime_utc = datetime(2026, 8, 30, 2)
        wave_one_excluded.actual_block_out_datetime_utc = datetime(2026, 8, 30, 3, 9)
        wave_two_late.actual_block_out_datetime_utc = datetime(2026, 8, 30, 4, 4)
        no_wave_late.actual_block_out_datetime_utc = datetime(2026, 8, 30, 5, 3)
        set_neorain_late_metrics_included(wave_one_excluded, False)
        set_neorain_late_metrics_included(no_wave_late, True)
        db.session.commit()

        summary = neorain_outbound_late_summary(operation)

        self.assertEqual(summary["first_wave"], {"aircraft_late": 1, "late_minutes": 1, "average": "1"})
        self.assertEqual(summary["second_wave"], {"aircraft_late": 1, "late_minutes": 4, "average": "4"})
        self.assertEqual(summary["total"], {"aircraft_late": 3, "late_minutes": 8, "average": "2.7"})
        self.assertEqual(neorain_outbound_context(self.gateway, operation=operation)["late_summary"], summary)

    def test_late_summary_zero_case_is_explicit(self):
        operation = self._operation()

        self.assertEqual(
            neorain_outbound_late_summary(operation),
            {
                "first_wave": {"aircraft_late": 0, "late_minutes": 0, "average": "0"},
                "second_wave": {"aircraft_late": 0, "late_minutes": 0, "average": "0"},
                "total": {"aircraft_late": 0, "late_minutes": 0, "average": "0"},
            },
        )

    def test_staffing_summary_uses_canonical_current_sort_hub_and_ramp_totals(self):
        operation = self._operation()
        staffing = self._staffing_totals(operation)
        other_operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_date=date(2026, 8, 31),
            sort_name="night",
        )
        db.session.add(other_operation)
        db.session.flush()
        db.session.add(
            StaffingDailyAttendance(
                person_id=staffing["hub_absent"].id,
                attendance_date=other_operation.sort_date,
                sort_unit_id=staffing["sort"].id,
                work_area_unit_id=staffing["hub_area"].id,
                operation_unit_id=staffing["hub"].id,
                sort_date_operation_id=other_operation.id,
                status="here",
            )
        )
        db.session.commit()

        summary = neorain_outbound_staffing_summary(operation)

        self.assertEqual(summary, {
            "hub": {"on_payroll": 2, "worked": 1},
            "ramp": {"on_payroll": 2, "worked": 1},
        })
        self.assertEqual(
            neorain_outbound_context(self.gateway, operation=operation)["staffing_summary"],
            summary,
        )
        self.assertEqual(
            neorain_outbound_context(self.gateway, operation=None)["staffing_summary"],
            {"hub": {"on_payroll": 0, "worked": 0}, "ramp": {"on_payroll": 0, "worked": 0}},
        )

    def test_revision_changes_when_displayed_staffing_totals_change(self):
        operation = self._operation()
        staffing = self._staffing_totals(operation)
        db.session.commit()
        first = neorain_outbound_revision(self.gateway, operation=operation)

        staffing["hub_absent_record"].status = "here"
        db.session.commit()
        second = neorain_outbound_revision(self.gateway, operation=operation)

        self.assertNotEqual(first, second)

    def test_outbound_renders_read_only_hub_and_ramp_staffing_totals(self):
        operation = self._operation()
        self._staffing_totals(operation)
        db.session.commit()
        watcher = self._user("rain_staffing_watcher", "watcher")
        self._login(watcher)

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/outbound")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b">HUB<", response.data)
        self.assertNotIn(b">RAMP<", response.data)
        self.assertNotIn(b"ON PAYROLL", response.data)
        self.assertNotIn(b"WORKED", response.data)

    def test_revision_changes_for_mission_and_parking_changes_without_writes(self):
        operation = self._operation()
        mission = self._mission(operation, "UPS400", "OAK", planned=datetime(2026, 8, 30, 4))
        db.session.commit()
        first = neorain_outbound_revision(self.gateway, operation=operation)

        mission.updated_at = datetime(2026, 8, 30, 12)
        db.session.commit()
        second = neorain_outbound_revision(self.gateway, operation=operation)
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N400UP",
                position_code="B2",
            )
        )
        db.session.commit()
        third = neorain_outbound_revision(self.gateway, operation=operation)

        self.assertNotEqual(first, second)
        self.assertNotEqual(second, third)

    def test_watcher_can_view_current_board_and_no_rain_role_is_denied(self):
        operation = self._operation()
        self._mission(operation, "UPS500", "SDF", planned=datetime(2026, 8, 30, 5))
        db.session.commit()
        watcher = self._user("rain_watcher", "watcher")
        self._login(watcher)

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/outbound")
            revision = self.client.get("/neorain/outbound/revision")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS500", response.data)
        self.assertIn(b"data-neorain-outbound-live", response.data)
        for column in (
            b">WAVE<",
            b">FLIGHT #<",
            b">FUEL ACK<", b">FUELING STATUS<",
            b">RAMP LC<",
            b">CREW LC<",
            b">BLOCK-OUT<",
            b">+/-<",
            b">INCLUDE<",
            b">NO RETURN<",
        ):
            self.assertIn(column, response.data)
        self.assertIn(b'data-neorain-late-summary', response.data)
        self.assertLess(
            response.data.index(b'data-neorain-late-summary'),
            response.data.index(b'neorain-outbound-table'),
        )
        self.assertEqual(revision.status_code, 200)
        self.assertTrue(revision.get_json()["ok"])

        self.client.get("/logout")
        denied = self._user("not_rain", "watcher", rain_role=None)
        self._login(denied)
        self.assertIn(self.client.get("/neorain/outbound").status_code, (302, 403))

    def test_no_current_sort_renders_the_normal_empty_state(self):
        watcher = self._user("rain_empty", "watcher")
        self._login(watcher)

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=None,
        ):
            response = self.client.get("/neorain/outbound")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No current sort.", response.data)
        self.assertNotIn(b">HUB<", response.data)
        self.assertNotIn(b">RAMP<", response.data)
        self.assertIn(b"data-neorain-summary-total", response.data)

    def test_flight_data_keeps_completed_comparison_and_official_populations_distinct(self):
        from app.neonodes.neorain.services import neorain_inbound_context, neorain_outbound_context

        operation = self._operation()
        planned = datetime(2026, 8, 30, 6)
        for kind, context in (("arrival", neorain_inbound_context), ("departure", neorain_outbound_context)):
            actual_field = "actual_block_in_datetime_utc" if kind == "arrival" else "actual_block_out_datetime_utc"
            status_field = "arrival_status" if kind == "arrival" else "departure_status"
            completed = "arrived" if kind == "arrival" else "departed"
            for index, (wave, minutes, include, status) in enumerate((
                ("1", 10, None, completed), ("1", 20, False, completed),
                ("2", 0, None, completed), ("2", 400, True, "scheduled"),
                (None, 30, True, completed), ("2", 100, True, "cancelled"),
            )):
                mission = self._mission(operation, f"X{kind[0]}{index}", "SDF", planned=planned, mission_type=kind)
                mission.wave = wave
                mission.late_metrics_included_override = include
                setattr(mission, actual_field, planned + timedelta(minutes=minutes))
                setattr(mission, status_field, status)
            db.session.commit()
            report = context(self.gateway, operation=operation)
            self.assertEqual(report["flight_data"], {
                "first_wave": dict(aircraft_late=2, late_minutes=30, average="15", with_removed="10"),
                "second_wave": dict(aircraft_late=0, late_minutes=0, average="0", with_removed="0"),
                "combined": dict(aircraft_late=2, late_minutes=30, average="15", with_removed="10"),
            })
            self.assertEqual(report["late_summary"]["total"], dict(aircraft_late=2, late_minutes=40, average="20"))

    def test_google_primary_and_viewer_render_timestamp_milestones_read_only(self):
        operation = self._operation()
        self._mission(operation, "UPS610", "SDF", planned=datetime(2026, 8, 30, 6))
        db.session.commit()
        simulator = self._user("rain_google_primary", "simulator")
        self._login(simulator)

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            google_primary = self.client.get("/neorain/outbound")

        self.assertEqual(google_primary.status_code, 200)
        self.assertNotIn(
            b'data-neorain-field="ramp_load_complete"',
            google_primary.data,
        )
        self.assertIn(b'aria-label="Include for UPS610"', google_primary.data)
        self.assertIn(b'data-late-inclusion-url="/neorain/outbound/late-inclusion"', google_primary.data)
        self.assertNotIn(b'data-neorain-no-return-action', google_primary.data)

        self.client.get("/logout")
        viewer = self._user("rain_neo_viewer", "watcher")
        self._login(viewer)
        set_rain_integration_mode(self.gateway, operation.sort_name, NEO_ONLY)
        db.session.commit()
        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            neo_viewer = self.client.get("/neorain/outbound")

        self.assertEqual(neo_viewer.status_code, 200)
        self.assertNotIn(
            b'data-neorain-field="ramp_load_complete"',
            neo_viewer.data,
        )
        self.assertRegex(neo_viewer.get_data(as_text=True),
            r'<input[^>]*aria-label="Include for UPS610"[^>]*disabled')
        self.assertNotIn(b'data-neorain-late-inclusion-toggle', neo_viewer.data)
        self.assertNotIn(b'data-neorain-no-return-action', neo_viewer.data)

    def test_authorized_neo_mode_renders_three_hhmm_editors_only(self):
        operation = self._operation()
        mission = self._mission(
            operation,
            "UPS620",
            "ONT",
            planned=datetime(2026, 8, 30, 6, 20),
        )
        mission.ramp_load_completed_at_utc = datetime(2026, 8, 30, 6, 37)
        mission.crew_load_completed_at_utc = datetime(2026, 8, 30, 6, 45)
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 30, 6, 55)
        db.session.commit()
        simulator = self._user("rain_neo_editor", "simulator")
        self._login(simulator)

        for mode in (NEO_PRIMARY_GOOGLE_MIRROR, NEO_ONLY):
            with self.subTest(mode=mode):
                set_rain_integration_mode(self.gateway, operation.sort_name, mode)
                db.session.commit()
                with patch(
                    "app.neonodes.neorain.routes.current_neorain_outbound_operation",
                    return_value=operation,
                ):
                    response = self.client.get("/neorain/outbound")

                self.assertEqual(response.status_code, 200)
                from tests.html_contracts import document
                from tests.presentation_contracts import asset
                root=document(response)
                asset(self,response,'js/neorain_overrides.js',tag='script')
                for field,value in (('ramp_load_complete','01:37'),('crew_load_complete','01:45'),('official_block_out','01:55')):
                    groups=root.findall(**{'data-rain-override-mission':str(mission.id),'data-rain-override-field':field})
                    self.assertTrue(groups,field)
                    for group in groups:
                        self.assertEqual(group.attrs['data-rain-override-version'],entity_version(mission))
                        control=group.one('input',**{'data-rain-override-time':None})
                        self.assertEqual(control.attrs['value'],value)
                        self.assertEqual(control.attrs['inputmode'],'numeric')
                        self.assertEqual(control.attrs['maxlength'],'5')
                        self.assertEqual(control.attrs['title'],'HHMM')
                        self.assertNotIn('disabled',control.attrs)
                # Current explicit override UI also supports ETD; no-return is a checkbox.
                for field in ('etd','included','no_return'):
                    self.assertTrue(root.findall(**{'data-rain-override-field':field}))
                for group in root.findall(**{'data-rain-override-field':'no_return'}):
                    self.assertEqual(group.one('input').attrs['type'],'checkbox')
                self.assertTrue(root.findall(**{'data-rain-reset-selected':None}))
                self.assertFalse(root.findall(**{'data-neorain-collapsed-row':None}))

    def test_blocked_out_rows_remain_full_width(self):
        operation = self._operation()
        incomplete = self._mission(
            operation,
            "UPS640",
            "SDF",
            planned=datetime(2026, 8, 30, 6, 40),
        )
        ready = self._mission(
            operation,
            "UPS641",
            "ONT",
            planned=datetime(2026, 8, 30, 6, 41),
        )
        ready.ramp_load_completed_at_utc = datetime(2026, 8, 30, 6, 42)
        ready.crew_load_completed_at_utc = datetime(2026, 8, 30, 6, 43)
        ready.actual_block_out_datetime_utc = datetime(2026, 8, 30, 6, 44)
        ready.departure_status = "blocked_out"
        db.session.commit()
        editor = self._user("rain_collapse_editor", "simulator")
        self._login(editor)
        set_rain_integration_mode(self.gateway, operation.sort_name, NEO_ONLY)
        db.session.commit()

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/outbound")

        self.assertEqual(response.status_code, 200)
        body = response.data
        self.assertIn(b'data-neorain-mission-id="%d"' % incomplete.id, body)
        self.assertIn(b'data-neorain-mission-id="%d"' % ready.id, body)
        self.assertIn(b'neorain-outbound-row--blocked-out', body)
        self.assertNotIn(b'data-neorain-collapsed-row', body)
        self.assertNotIn(b'data-neorain-final-row', body)
        self.assertNotIn(b'REOPEN', body)
        self.assertIn(b'Ramp Load Complete', body)
        self.assertIn(b'Parking', body)
        self.assertIn(b'Load Planner', body)

    def test_outbound_load_planner_contact_is_a_compact_disclosure(self):
        operation = self._operation()
        staffing_sort = StaffingUnit(unit_type="sort", name="Night", active=True)
        ramp = StaffingUnit(unit_type="operation", name="Ramp", parent=staffing_sort, active=True)
        load_planning = StaffingUnit(
            unit_type="department", name="Load Planning", parent=ramp, active=True
        )
        planners = StaffingUnit(
            unit_type="work_area", name="Load Planners", parent=load_planning, active=True
        )
        db.session.add_all((staffing_sort, ramp, load_planning, planners))
        db.session.flush()
        planner = StaffingPerson(
            employee_id="RAIN-LP-1",
            first_name="Load",
            last_name="Planner",
            seniority_date=date(2020, 1, 1),
            classification="part_time",
            employee_status="active",
            active=True,
        )
        db.session.add(planner)
        db.session.flush()
        db.session.add(StaffingWorkAssignment(
            person_id=planner.id, work_area_unit_id=planners.id, active=True
        ))
        assigned = self._mission(operation, "UPS645", "SDF", planned=datetime(2026, 8, 30, 6, 45))
        self._mission(operation, "UPS646", "ONT", planned=datetime(2026, 8, 30, 6, 46))
        assigned.load_planner_person_id = planner.id
        set_neorain_load_planner_contact(
            self.gateway, planner, extension="4101", radio_channel="OPS"
        )
        db.session.commit()
        watcher = self._user("rain_planner_contact_viewer", "watcher")
        self._login(watcher)

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/outbound")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'neorain-outbound-planner-contact', response.data)
        self.assertIn(b'Show Load Planner contact for Load Planner', response.data)
        self.assertIn(b'EXT 4101', response.data)
        self.assertIn(b'RADIO OPS', response.data)
        self.assertIn(b'UNASSIGNED', response.data)
        self.assertEqual(response.data.count(b'neorain-outbound-planner-contact-popover'), 1)

    def test_departed_row_shows_no_return_and_reverse_for_authorized_editor(self):
        operation = self._operation()
        mission = self._mission(
            operation,
            "UPS630",
            "SDF",
            planned=datetime(2026, 8, 30, 6, 30),
            status="blocked_out",
        )
        mission.ramp_load_completed_at_utc = datetime(2026, 8, 30, 6, 37)
        mission.crew_load_completed_at_utc = datetime(2026, 8, 30, 6, 45)
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 30, 6, 55)
        db.session.commit()
        editor = self._user("rain_no_return_editor", "simulator")
        self._login(editor)
        set_rain_integration_mode(self.gateway, operation.sort_name, NEO_ONLY)
        db.session.commit()

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/outbound")

        from tests.html_contracts import document
        # Record No Return through its real authorized action before verifying its reversal.
        with patch('app.neonodes.neorain.routes.current_neorain_outbound_operation',return_value=operation):
            for desired in (True,False):
                changed=self.client.post('/neorain/override',json={'mission_id':mission.id,'field':'no_return',
                    'value':desired,'confirmed':not desired,'expected_version':entity_version(mission)})
                self.assertEqual(changed.status_code,200,changed.json)
                response=self.client.get('/neorain/outbound')
                self.assertEqual(response.status_code,200)
                root=document(response)
                for group in root.findall(**{'data-rain-override-field':'no_return'}):
                    control=group.one('input',**{'data-rain-override-checkbox':None})
                    self.assertEqual('checked' in control.attrs,desired)
                    self.assertNotIn('disabled',control.attrs)
                row=root.one('tr',**{'data-neorain-mission-id':str(mission.id)})
                self.assertEqual('neorain-outbound-row--no-return' in row.attrs['class'],desired)
                self.assertEqual(len(row.findall('td')),22)
                for value in ('UPS630','SDF','N630UP'):self.assertIn(value,row.text)
                for field in ('ramp_load_complete','crew_load_complete','official_block_out'):
                    self.assertTrue(row.findall(**{'data-rain-override-field':field}))

    def test_cancelled_outbound_row_is_full_width_and_locked_until_edit(self):
        operation = self._operation()
        mission = self._mission(
            operation,
            "UPS635",
            "SDF",
            planned=datetime(2026, 8, 30, 6, 35),
            status="cancelled",
        )
        db.session.commit()
        editor = self._user("rain_cancelled_editor", "simulator")
        self._login(editor)
        set_rain_integration_mode(self.gateway, operation.sort_name, NEO_ONLY)
        db.session.commit()

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/outbound")

        from tests.html_contracts import document
        self.assertEqual(response.status_code,200)
        row=document(response).one('tr',**{'data-neorain-mission-id':str(mission.id)})
        self.assertIn('neorain-outbound-row--cancelled',row.attrs['class'])
        self.assertEqual(len(row.findall('td')),22)
        for value in ('UPS635','N635UP'):self.assertIn(value,row.text)
        self.assertFalse(row.findall('input',**{'data-rain-override-time':None}))
        self.assertTrue(row.findall(**{'data-rain-override-readout':None}))
        for control in row.findall('input',**{'data-rain-override-checkbox':None}):
            self.assertIn('disabled',control.attrs)
        # Mission management, rather than a client-only unlock, must restore cancelled work.
        old=entity_version(mission)
        with patch('app.neonodes.neorain.routes.current_neorain_outbound_operation',return_value=operation):
            rejected=self.client.post('/neorain/override',json={'mission_id':mission.id,'field':'ramp_load_complete','value':'0235','expected_version':old})
        self.assertEqual(rejected.status_code,400)
        self.assertEqual(entity_version(mission),old)
        self.assertIsNone(mission.ramp_load_completed_at_utc)

    def test_inbound_blocked_in_and_cancelled_rows_remain_full_width(self):
        operation = self._operation()
        blocked_in = self._mission(
            operation, "UPS650", "RFD", planned=datetime(2026, 8, 30, 6, 50), mission_type="arrival"
        )
        blocked_in.arrival_status = "arrived"
        blocked_in.actual_block_in_datetime_utc = datetime(2026, 8, 30, 7, 0)
        cancelled = self._mission(
            operation, "UPS651", "RFD", planned=datetime(2026, 8, 30, 7, 10), mission_type="arrival"
        )
        cancelled.arrival_status = "cancelled"
        db.session.commit()
        editor = self._user("rain_inbound_full_rows", "simulator")
        self._login(editor)

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.get("/neorain/inbound")

        from tests.html_contracts import document
        root=document(response)
        self.assertEqual(response.status_code,200)
        for mission,cls in ((blocked_in,'blocked-in'),(cancelled,'cancelled')):
            row=root.one('tr',**{'data-neorain-mission-id':str(mission.id)})
            self.assertIn('neorain-inbound-row--'+cls,row.attrs['class'])
            self.assertGreater(len(row.findall('td')),10)
            self.assertFalse(row.findall(**{'data-neorain-inbound-collapsed':None}))
            groups=row.findall(**{'data-rain-override-field':'block_in'});self.assertTrue(groups)
            for group in groups:
                self.assertEqual(bool(group.findall('input',**{'data-rain-override-time':None})),mission is blocked_in)
        for control in root.one('tr',**{'data-neorain-mission-id':str(cancelled.id)}).findall('input',**{'data-rain-override-checkbox':None}):
            self.assertIn('disabled',control.attrs)
        for column in ('Ground Time','Connecting Outbound','Include/Exclude','Delay Info'):self.assertIn(column,root.text)

    def test_rain_boards_link_to_canonical_manual_mission_form_and_ui_hooks(self):
        operation = self._operation()
        self._mission(
            operation, "UPS670", "SDF", planned=datetime(2026, 8, 30, 6, 50)
        )
        self._mission(
            operation, "UPS671", "RFD", planned=datetime(2026, 8, 30, 6, 55), mission_type="arrival"
        )
        db.session.commit()
        editor = self._user("rain_add_flight", "simulator")
        self._login(editor)

        with patch("app.neonodes.neorain.routes.current_neorain_outbound_operation", return_value=operation):
            outbound = self.client.get("/neorain/outbound")
            inbound = self.client.get("/neorain/inbound")

        from tests.html_contracts import document
        for board,response in (('outbound',outbound),('inbound',inbound)):
            self.assertEqual(response.status_code,200)
            links=document(response).findall('a',cls='neorain-add-flight')
            self.assertTrue(links)
            self.assertEqual(len({n.attrs['href'] for n in links}),1)
            link=links[0]
            self.assertEqual(link.attrs['href'],'/neorain/'+board+'/missions/new')
            self.app.config['CSRF_PROTECT_TESTING']=True
            with patch('app.neonodes.neorain.mission_routes.current_neorain_outbound_operation',return_value=operation):
                form=self.client.get(link.attrs['href'])
            self.assertEqual(form.status_code,200)
            self.assertTrue(document(form).one('meta',name='csrf-token').attrs['content'])
            self.assertTrue(document(form).findall('input',name='operation_id',value=str(operation.id)))
            self.assertTrue(document(form).findall('form',method='post'))
        # View-only access must not expose an actionable creation control.
        watcher=self._user('rain_viewonly_links','watcher')
        from tests.html_contracts import csrf_token
        token=csrf_token(self.client.get('/rfd'))
        self.assertEqual(self.client.post('/logout',data={'csrf_token':token}).status_code,302)
        token=csrf_token(self.client.get('/login'))
        signed_in=self.client.post('/login',data={'username':watcher.username,'password':'TestPassword123!','csrf_token':token})
        self.assertEqual(signed_in.status_code,302)
        with patch('app.neonodes.neorain.routes.current_neorain_outbound_operation',return_value=operation):
            response=self.client.get('/neorain/outbound')
        self.assertFalse(document(response).findall('a',cls='neorain-add-flight'))

    def test_mobile_boards_render_compact_hooks_and_preserve_desktop_tables(self):
        operation = self._operation()
        arrival = self._mission(
            operation,
            "UPS660",
            "RFD",
            planned=datetime(2026, 8, 30, 6, 40),
            mission_type="arrival",
        )
        departure = self._mission(
            operation,
            "UPS661",
            "SDF",
            planned=datetime(2026, 8, 30, 6, 50),
        )
        editor = self._user("rain_mobile_editor", "simulator")
        self._login(editor)
        set_rain_integration_mode(self.gateway, operation.sort_name, NEO_ONLY)
        db.session.commit()

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            inbound = self.client.get("/neorain/inbound")
            outbound = self.client.get("/neorain/outbound")

        from tests.html_contracts import document
        for board,response,mission,field in (('inbound',inbound,arrival,'block_in'),('outbound',outbound,departure,'official_block_out')):
            self.assertEqual(response.status_code,200)
            root=document(response)
            mobile=root.one(**{'data-neorain-mobile-board':board})
            desktop=root.one(cls='neorain-desktop-board')
            self.assertTrue(mobile.findall(**{'data-neorain-mobile-row-open':None}))
            for view in (mobile,desktop):
                self.assertTrue(view.findall(**{'data-neorain-mission-id':str(mission.id)}))
                self.assertTrue(view.findall(**{'data-rain-override-field':field}))
            self.assertTrue(root.findall(**{'data-neorain-summary-total':None}))

    def test_mobile_inbound_block_in_saves_four_digit_operational_time(self):
        operation = self._operation()
        mission = self._mission(
            operation,
            "UPS670",
            "RFD",
            planned=datetime(2026, 8, 30, 6, 50),
            mission_type="arrival",
        )
        editor = self._user("rain_mobile_block_in", "simulator")
        self._login(editor)
        db.session.commit()

        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.post(
                "/neorain/inbound/block-in",
                json={
                    "mission_id": mission.id,
                    "value": "0237",
                    "expected_version": entity_version(mission),
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["row"]["block_in"], "02:37")
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 31, 7, 37))
        self.assertEqual(mission.actual_block_in_source, "neorain")

    def test_mobile_inbound_block_in_rejects_invalid_time_without_mutation(self):
        operation = self._operation()
        mission = self._mission(
            operation,
            "UPS671",
            "RFD",
            planned=datetime(2026, 8, 30, 6, 50),
            mission_type="arrival",
        )
        editor = self._user("rain_mobile_block_in_invalid", "simulator")
        self._login(editor)
        db.session.commit()

        from app.models import NeoRainMissionOverride, NeoRainOverrideAudit
        original = (entity_version(mission), mission.actual_block_in_source, mission.updated_at)
        with patch(
            "app.neonodes.neorain.routes.current_neorain_outbound_operation",
            return_value=operation,
        ):
            response = self.client.post(
                "/neorain/inbound/block-in",
                json={
                    "mission_id": mission.id,
                    "value": "24:00",
                    "expected_version": entity_version(mission),
                },
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"ok": False, "error": "BLOCK_IN is not a valid time."})
        self.assertIsNone(mission.actual_block_in_datetime_utc)
        self.assertEqual((entity_version(mission), mission.actual_block_in_source, mission.updated_at), original)
        self.assertEqual(NeoRainMissionOverride.query.count(), 0)
        self.assertEqual(NeoRainOverrideAudit.query.count(), 0)

    def _operation(self):
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_date=date(2026, 8, 30),
            sort_name="night",
        )
        db.session.add(operation)
        db.session.flush()
        return operation

    def _mission(
        self,
        operation,
        flight_number,
        destination,
        *,
        planned,
        tail=None,
        wave="1",
        status="scheduled",
        mission_type="departure",
    ):
        mission = SortDateMission(
            sort_date_operation_id=operation.id,
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            mission_type=mission_type,
            mission_source="master",
            wave=wave,
            flight_number=flight_number,
            origin="RFD",
            destination=destination,
            timezone="America/Chicago",
            planned_datetime_local=planned,
            planned_datetime_utc=planned,
            planned_source="master",
            assigned_tail_number=tail or f"N{flight_number[-3:]}UP",
            departure_status=status if mission_type == "departure" else None,
        )
        db.session.add(mission)
        db.session.flush()
        return mission

    def _staffing_totals(self, operation):
        staffing_sort = StaffingUnit(unit_type="sort", name="Night", active=True)
        ramp = StaffingUnit(
            unit_type="operation", name="Ramp", parent=staffing_sort, active=True
        )
        hub = StaffingUnit(
            unit_type="operation", name="Hub", parent=staffing_sort, active=True
        )
        ramp_area = StaffingUnit(
            unit_type="work_area", name="Ramp Direct", parent=ramp, active=True
        )
        hub_area = StaffingUnit(
            unit_type="work_area", name="Hub Direct", parent=hub, active=True
        )
        db.session.add_all([staffing_sort, ramp, hub, ramp_area, hub_area])
        db.session.flush()

        def person(employee_id, area):
            value = StaffingPerson(
                employee_id=employee_id,
                first_name="Staffing",
                last_name=employee_id,
                seniority_date=date(2020, 1, 1),
                classification="part_time",
                employee_status="active",
                active=True,
            )
            db.session.add(value)
            db.session.flush()
            db.session.add(
                StaffingWorkAssignment(
                    person_id=value.id,
                    work_area_unit_id=area.id,
                    active=True,
                )
            )
            return value

        ramp_here = person("RAIN-RAMP-HERE", ramp_area)
        ramp_absent = person("RAIN-RAMP-ABSENT", ramp_area)
        hub_here = person("RAIN-HUB-HERE", hub_area)
        hub_absent = person("RAIN-HUB-ABSENT", hub_area)
        db.session.flush()

        def attendance(person_value, area, operation_unit, status):
            record = StaffingDailyAttendance(
                person_id=person_value.id,
                attendance_date=operation.sort_date,
                sort_unit_id=staffing_sort.id,
                work_area_unit_id=area.id,
                operation_unit_id=operation_unit.id,
                sort_date_operation_id=operation.id,
                status=status,
            )
            db.session.add(record)
            return record

        attendance(ramp_here, ramp_area, ramp, "here")
        ramp_absent_record = attendance(ramp_absent, ramp_area, ramp, "call_in")
        attendance(hub_here, hub_area, hub, "here")
        hub_absent_record = attendance(hub_absent, hub_area, hub, "call_in")
        return {
            "sort": staffing_sort,
            "ramp": ramp,
            "hub": hub,
            "hub_area": hub_area,
            "hub_absent": hub_absent,
            "hub_absent_record": hub_absent_record,
            "ramp_absent_record": ramp_absent_record,
        }

    def _user(self, username, role, *, rain_role="watcher"):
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
        if rain_role is None:
            membership = GatewayMembership.query.filter_by(user_id=user.id).one()
            membership.is_active = False
        db.session.commit()
        return user

    def _login(self, user):
        return self.client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
            follow_redirects=False,
        )
