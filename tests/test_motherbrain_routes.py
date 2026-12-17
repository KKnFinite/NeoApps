from tests.css_contracts import stylesheet_source
from tests.html_contracts import document, assert_mobile_drawer
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, patch

from flask import g
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    GatewayMembership,
    GatewaySortMatrix,
    FlightApiReviewItem,
    MasterFlightSchedule,
    MotherBrainAlert,
    NeoErmacBuildingLineup,
    MotherBrainParkingRule,
    MotherBrainParkingSettings,
    PermissionRule,
    SortTimelineApiParticipation,
    SortTimelineMonthVariance,
    SortTimelineSettings,
    SortTimelineSortSetting,
    SortTimelineSpecialPollTime,
    SortTimelineUsageCounter,
    SortDateCrewAssignment,
    SortDateAlpPreview,
    SortDateMission,
    SortDateOperation,
    SortDateParkingAssignment,
    SortDateTailState,
    User,
)
from app.services.access_control import backfill_default_gateway_node_roles
from app.services.alp_import import preview_alp_paste
from app.services.gateway_matrix import current_gateway_local_date
from app.services.gateway_matrix import current_gateway_local_datetime
from app.services.gateway_matrix import current_operations_for_gateway
from app.services.night_sorting import night_sort_time_key
from app.services.parking_plan import (
    parking_plan_context,
    parking_status_for_rows,
    set_tail_hot,
)
from app.services.parking_plan_collaboration import (
    assignment_snapshot,
    parking_plan_live_state,
    parking_plan_revision,
)
from app.services.parking_optimizer import (
    _four_eight_slot_score,
    apply_parking_optimizer_plan as service_apply_parking_optimizer_plan,
    parking_optimizer_preview,
)
from app.services.parking_aircraft import resolve_parking_aircraft_type_from_tail
from app.services.parking_physical_validator import (
    validate_parking_physical_rules,
)
from app.services.parking_rules import (
    AIRCRAFT_TYPE_RAMP_RESTRICTION,
    AIRCRAFT_TYPE_RAMP_PREFERENCE,
    ARRIVAL_PARKING_PREFERENCE,
    ARRIVAL_PARKING_REQUIREMENT,
    BLOCKED_PARKING_POSITION,
    DEPARTURE_PARKING_PREFERENCE,
    DEPARTURE_PARKING_REQUIREMENT,
    ORIGIN_RAMP_RESTRICTION,
    ORIGIN_RAMP_PREFERENCE,
    parking_rules_context,
    parking_schedule_rule_key,
)
from app.services.building_lineup_parking_preferences import (
    BELT_PAIR_PREFERENCE_BEHAVIOR,
    BELT_PAIR_SUBJECT_TYPE,
    BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
    BUILDING_LINEUP_PARKING_BELT_PAIRS,
    active_belt_pair_preference_map,
    parking_belt_preference_form_field,
)
from app.services.permission_rules import ensure_default_permission_rules
from app.services.password_policy import set_user_password
from app.services.schema_sync import sync_local_sqlite_schema
from app.services.sort_timeline import (
    ensure_sort_timeline_settings,
    record_sort_timeline_api_attempt,
    sort_timeline_context,
)
from app.services.sort_date_operations import (
    generate_sort_date_operation_from_master,
    mission_display_timing_data,
)


class MotherBrainRoutesTest(unittest.TestCase):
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
        # Web workers no longer bootstrap production data during create_app().
        # Keep this legacy route fixture explicit about the permission defaults
        # it needs before exercising guarded MotherBrain mutations.
        ensure_default_permission_rules()

        user = User(username="Kessler", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="grandmaster")
        self.rfd_gateway = Gateway.query.filter_by(code="RFD").first()
        db.session.commit()

        self.client = self.app.test_client()
        self.client.post(
            "/login",
            data={"username": "Kessler", "password": "TestPassword123!"},
        )

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_motherbrain_dashboard_renders_tile_menu(self):
        operation = self._operation(sort_date=current_gateway_local_date(self.rfd_gateway))
        db.session.add(operation)
        db.session.commit()

        response = self.client.get(f"/motherbrain?operation_id={operation.id}", follow_redirects=False)

        self.assertEqual(response.status_code, 200)
        dashboard_body = response.data.split(b'<main class="content">', 1)[1].split(b"</main>", 1)[0]
        self.assertIn(b"motherbrain-home-page", response.data)
        self.assertIn(b"data-motherbrain-dashboard", dashboard_body)
        self.assertIn(b"data-motherbrain-dashboard-body", dashboard_body)
        self.assertNotIn(b"data-motherbrain-mobile-dashboard", dashboard_body)
        self.assertNotIn(b"motherbrain-screen-logo", dashboard_body)
        self.assertNotIn(b"motherbrain-dashboard-title", dashboard_body)
        self.assertNotIn(b"motherbrain-dashboard-brand", dashboard_body)
        self.assertNotIn(b"motherbrain-current-sort-overview", dashboard_body)
        self.assertNotIn(b"current-sort-overview-card", dashboard_body)
        self.assertNotIn(b"CURRENT SORT OVERVIEW", dashboard_body)
        self.assertNotIn(b"MIN WINDOW", dashboard_body)
        # The dashboard is an operational entry point.  Administration moved
        # under System Settings and selected-sort work begins in Manage Sort.
        self.assertEqual(dashboard_body.count(b"data-motherbrain-dashboard-tile="), 8)
        expected_links = (
            b'href="/motherbrain/manage-sort"',
            b'href="/motherbrain/parking-plan"',
            b'href="/motherbrain/parking-rules"',
            b'href="/motherbrain/master-schedule"',
            b'href="/motherbrain/flight-api-review"',
            b'href="/motherbrain/system-settings"',
        )
        for link in expected_links:
            self.assertIn(link, dashboard_body)
        for removed_admin_tile in (
            b"gateway-matrix",
            b"sort-timeline",
            b"manage-api",
            b"portal-management",
            b"permission-rules",
        ):
            self.assertNotIn(removed_admin_tile, dashboard_body)

    def test_system_settings_dashboard_is_available_with_any_child_permission(self):
        self._login_motherbrain_role("system_child_operator", "operator")
        PermissionRule.query.filter_by(
            permission_key="neomotherbrain.system_settings.view"
        ).one().minimum_role = "grandmaster"
        db.session.commit()

        dashboard = self.client.get("/motherbrain")
        settings = self.client.get("/motherbrain/system-settings")

        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'data-motherbrain-dashboard-tile="system-settings"', dashboard.data)
        self.assertEqual(settings.status_code, 200)
        self.assertIn(b"Gateway Matrix", settings.data)
        self.assertNotIn(b"Integrations &amp; Migration", settings.data)

    def test_motherbrain_dashboard_tiles_include_expected_pages(self):
        response = self.client.get("/motherbrain", follow_redirects=False)

        self.assertEqual(response.status_code, 200)
        dashboard_body = response.data.split(b'<main class="content">', 1)[1].split(b"</main>", 1)[0]
        self.assertIn(b"data-motherbrain-dashboard", dashboard_body)
        self.assertIn(b"data-motherbrain-dashboard-body", dashboard_body)
        self.assertGreater(len(dashboard_body.strip()), 1000)
        expected_tiles = (
            (b"manage-sort", b"MANAGE SORT"),
            (b"arrival-planning", b"ARRIVAL PLANNING"),
            (b"departure-planning", b"DEPARTURE PLANNING"),
            (b"parking-plan", b"PARKING PLAN"),
            (b"parking-rules", b"PARKING RULES"),
            (b"master-schedule", b"MASTER SCHEDULE"),
            (b"unmatched-queue", b"UNMATCHED QUEUE"),
        )
        for tile_key, label in expected_tiles:
            self.assertIn(b'data-motherbrain-dashboard-tile="' + tile_key + b'"', response.data)
            self.assertIn(b'data-motherbrain-dashboard-tile="' + tile_key + b'"', dashboard_body)
            self.assertIn(label, dashboard_body)
        self.assertTrue(document(response).one(**{"data-operational-mobile-header":None}).findall(cls="motherbrain-alert-tray"))
        self.assertIn(b"data-motherbrain-alert-tray", response.data)
        for nav_label in (
            b"Manage Sort",
            b"Arrival Planning",
            b"Departure Planning",
            b"Parking Plan",
            b"Parking Rules",
            b"Master Schedule",
            b"Unmatched Queue",
            b"System Settings",
        ):
            self.assertIn(nav_label, response.data)

        css = stylesheet_source()
        self.assertIn(".motherbrain-dashboard-grid {\n    display: grid;", css)
        self.assertNotIn(".motherbrain-dashboard-grid {\n    display: none;", css)
        self.assertIn(
            "body.motherbrain-home-page:not(.mobile-app-chrome) .motherbrain-dashboard-card",
            css,
        )
        self.assertIn("aspect-ratio: 1 / 1;", css)

    def test_motherbrain_header_navigation_routes_work(self):
        for path in ('/motherbrain/master-schedule', '/motherbrain/manage-sort', '/motherbrain/system-settings'):
            with self.subTest(path=path):
                response = self.client.get(path)
                root, drawer, dock = assert_mobile_drawer(self, response)
                sidebar = root.one(**{'data-motherbrain-desktop-side-nav':None})
                self.assertEqual(sidebar.one('img').attrs['src'].split('?')[0], '/static/images/optimized/newlogo_motherbrain.webp')
                self.assertTrue(sidebar.findall('a', href=path, **{'aria-current':'page'}))
                self.assertEqual(len(root.findall(**{'data-operational-topbar':None})), 1)
                menu = drawer.one(**{'data-drawer-view':'menu'})
                for label in ('Arrival Planning', 'Departure Planning', 'Parking Plan',
                              'Parking Rules', 'Master Schedule', 'Unmatched Queue', 'System Settings'):
                    self.assertIn(label, menu.text)
                self.assertIn('NeoPortal', menu.text)
                self.assertIn('Change Characters', root.text)
                self.assertTrue(root.findall(**{'data-motherbrain-alert-tray':None}))
                self.assertEqual(menu.one('form', action='/logout').attrs['method'], 'post')
        for path in ('/portal/manage', '/rfd', '/motherbrain'):
            destination = self.client.get(path, follow_redirects=True)
            self.assertEqual(destination.status_code, 200)
            self.assertNotIn('/login', destination.request.path)
        self.assertEqual(self.client.post('/logout').status_code, 302)
        self.assertEqual(self.client.get('/motherbrain').status_code, 302)

    def test_motherbrain_desktop_titles_match_side_menu_labels(self):
        operation = self._operation(sort_date=date(2026, 7, 1), sort_name="night")
        db.session.add(operation)
        db.session.commit()

        pages = [
            (f"/motherbrain/operations/{operation.id}", "Manage Sort", False),
            (f"/motherbrain/operations/{operation.id}/alp/arrival", "Arrival Planning", True),
            (f"/motherbrain/operations/{operation.id}/alp/departure", "Departure Planning", True),
            (f"/motherbrain/parking-plan/{operation.id}", "Parking Plan", True),
            (f"/motherbrain/parking-rules?operation_id={operation.id}", "Parking Rules", True),
            (f"/motherbrain/master-schedule?operation_id={operation.id}", "Master Schedule", True),
            (f"/motherbrain/flight-api-review?operation_id={operation.id}", "Unmatched Queue", True),
            ("/motherbrain/system-settings", "System Settings", True),
        ]

        for path, label, has_duplicate_title in pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                html = response.data.decode()

                self.assertEqual(response.status_code, 200)
                root = document(response)
                sidebar = root.one(**{'data-motherbrain-desktop-side-nav':None})
                self.assertEqual(root.one(**{'data-operational-mobile-header':None}).one('small').text, label)
                active = sidebar.one('nav', 'motherbrain-desktop-side-menu').findall('a', **{'aria-current':'page'})
                self.assertEqual([link.text.strip() for link in active], [label])
                self.assertIn(label, sidebar.one('nav', 'motherbrain-desktop-side-menu').text)
                if has_duplicate_title:
                    self.assertIn("motherbrain-body-duplicate-title", html)

        unmatched_queue = self.client.get(
            f"/motherbrain/flight-api-review?operation_id={operation.id}"
        ).data.decode()
        master_schedule = self.client.get(
            f"/motherbrain/master-schedule?operation_id={operation.id}"
        ).data.decode()

        self.assertNotIn("FLIGHT API REVIEW</h1>", unmatched_queue)
        self.assertNotIn("MASTER FLIGHT SCHEDULE</h1>", master_schedule)

        css = stylesheet_source()
        self.assertIn(
            "body.motherbrain-desktop-nav-page .motherbrain-body-duplicate-title {\n"
            "        display: none;",
            css,
        )
        self.assertIn(
            ".motherbrain-desktop-top-title-text.neo-page-title {\n"
            "  text-transform: none;",
            css,
        )

    def test_sort_timeline_is_grandmaster_only(self):
        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Sort Timeline", response.data)
        self.assertIn(b"API PLANNING SETTINGS", response.data)
        self.assertIn(b'href="/motherbrain/system-settings"', response.data)
        self.assertIn(b"motherbrain-desktop-side-menu", response.data)

        self._login_motherbrain_role("timeline_master", "master")
        blocked = self.client.get("/motherbrain/sort-timeline", follow_redirects=False)
        self.assertEqual(blocked.status_code, 302)
        self.assertEqual(blocked.location, "/rfd")

    def test_sort_timeline_desktop_offset_grid_uses_wide_layout(self):
        css = stylesheet_source()

        self.assertIn(".sort-timeline-page .sort-timeline-form", css)
        self.assertIn("max-width: none;", css)
        self.assertIn("@media (min-width: 980px)", css)
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr));", css)
        self.assertIn("min-height: 54px;", css)

    def test_sort_timeline_renders_autosave_without_save_button(self):
        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"data-sort-timeline-autosave", response.data)
        self.assertIn(b"data-sort-timeline-save-status", response.data)
        self.assertIn(b"AUTO-SAVE READY", response.data)
        self.assertNotIn(b"SAVE SORT TIMELINE SETTINGS", response.data)

    def test_sort_timeline_autosave_post_returns_json_and_saves(self):
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                monthly_api_units="900",
                units_per_poll="3",
                taxi_to_ramp_minutes="14",
                minimum_auto_poll_interval_minutes="17",
                provider_enabled="1",
                month_variance_6="2",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )

        settings = SortTimelineSettings.query.filter_by(gateway_id=self.rfd_gateway.id).one()
        variance = SortTimelineMonthVariance.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            month_number=6,
        ).one()

        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["status"], "saved")
        self.assertEqual(payload["month"], "2026-06")
        self.assertIn("2026-06", payload["previews"])
        self.assertEqual(payload["previews"]["2026-06"]["monthly_api_units"], 900)
        self.assertEqual(payload["previews"]["2026-06"]["units_per_poll"], 3)
        self.assertEqual(payload["previews"]["2026-06"]["taxi_to_ramp_minutes"], 14)
        self.assertEqual(payload["previews"]["2026-06"]["minimum_auto_poll_interval_minutes"], 17)
        self.assertEqual(settings.monthly_api_units, 900)
        self.assertEqual(settings.units_per_poll, 3)
        self.assertEqual(settings.taxi_to_ramp_minutes, 14)
        self.assertEqual(settings.minimum_auto_poll_interval_minutes, 17)
        self.assertTrue(settings.provider_enabled)
        self.assertEqual(variance.variance, 2)

    def test_sort_timeline_saves_and_renders_planning_and_google_polling_times(self):
        db.session.add(
            GatewaySortMatrix(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                day_of_week="monday",
                sort_name="night",
                is_active=True,
            )
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                night_planning_start="14:00",
                night_google_polling_start="18:00",
                night_google_polling_end="04:00",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        night_setting = SortTimelineSortSetting.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            sort_name="night",
        ).one()
        rendered = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(night_setting.planning_start_local, time(14, 0))
        self.assertEqual(night_setting.google_polling_start_local, time(18, 0))
        self.assertEqual(night_setting.google_polling_end_local, time(4, 0))
        self.assertIn(b'name="night_planning_start"', rendered.data)
        self.assertIn(b'name="night_google_polling_start"', rendered.data)
        self.assertIn(b'name="night_google_polling_end"', rendered.data)
        self.assertIn(b'value="14:00"', rendered.data)
        self.assertIn(b'value="18:00"', rendered.data)
        self.assertIn(b'value="04:00"', rendered.data)

    def test_sort_timeline_taxi_to_ramp_default_is_ten_minutes(self):
        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        settings = SortTimelineSettings.query.filter_by(gateway_id=self.rfd_gateway.id).one()
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(settings.taxi_to_ramp_minutes, 10)
        self.assertEqual(context["summary"]["taxi_to_ramp_minutes"], 10)
        self.assertIn(b"Taxi-To-Ramp Minutes", response.data)
        self.assertIn(b"Used to calculate Assumed Arrived from API runway time.", response.data)
        self.assertIn(b"Scheduled / Expected -> In Air -> On Ground", response.data)

    def test_sort_timeline_minimum_auto_poll_interval_default_is_ten_minutes(self):
        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        settings = SortTimelineSettings.query.filter_by(gateway_id=self.rfd_gateway.id).one()
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(settings.minimum_auto_poll_interval_minutes, 10)
        self.assertEqual(context["summary"]["minimum_auto_poll_interval_minutes"], 10)
        self.assertIn(b"Minimum Auto Poll Interval Minutes", response.data)
        self.assertIn(
            b"Auto polling will never run more often than this interval",
            response.data,
        )

    def test_sort_timeline_taxi_to_ramp_reload_preserves_value(self):
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                taxi_to_ramp_minutes="18",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )

        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="taxi_to_ramp_minutes" min="0" step="1" value="18"', response.data)
        self.assertIn(b'<strong data-preview-metric="taxi_to_ramp_minutes">18</strong>', response.data)

    def test_sort_timeline_minimum_auto_poll_interval_saves_as_integer_minutes(self):
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                minimum_auto_poll_interval_minutes="23",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )

        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        settings = SortTimelineSettings.query.filter_by(gateway_id=self.rfd_gateway.id).one()

        self.assertEqual(settings.minimum_auto_poll_interval_minutes, 23)
        self.assertIn(
            b'name="minimum_auto_poll_interval_minutes" min="1" step="1" value="23"',
            response.data,
        )

    def test_sort_timeline_monthly_limit_and_provider_settings_save_without_key(self):
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                monthly_api_units="750",
                units_per_poll="3",
                provider_enabled="1",
                provider_name="AeroDataBox",
                api_key_env_var_name="aerodatabox_api_key",
                api_key="SHOULD_NOT_BE_STORED",
            ),
            follow_redirects=True,
        )
        settings = SortTimelineSettings.query.filter_by(gateway_id=self.rfd_gateway.id).one()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(settings.monthly_api_units, 750)
        self.assertEqual(settings.units_per_poll, 3)
        self.assertTrue(settings.provider_enabled)
        self.assertEqual(settings.provider_name, "AeroDataBox")
        self.assertEqual(settings.api_key_env_var_name, "AERODATABOX_API_KEY")
        self.assertNotIn("SHOULD_NOT_BE_STORED", settings.api_key_env_var_name)
        self.assertNotIn(b"SHOULD_NOT_BE_STORED", response.data)

    def test_sort_timeline_default_weekday_calculation(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday", "friday"])
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["operating_days"], 22)
        self.assertEqual(context["summary"]["monthly_api_units"], 600)
        self.assertEqual(context["summary"]["units_per_poll"], 2)
        self.assertEqual(context["summary"]["monthly_poll_limit"], 300)
        self.assertEqual(context["summary"]["original_daily_poll_cap"], 0)
        self.assertEqual(context["summary"]["effective_daily_poll_cap"], 0)

    def test_sort_timeline_provider_enabled_acts_as_master_switch(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled=None,
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00"],
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(context["current_preview"]["provider_enabled"])
        self.assertEqual(context["current_preview"]["effective_daily_poll_cap"], 0)
        self.assertEqual(context["current_preview"]["auto_interval_poll_count"], 0)
        self.assertEqual(context["current_preview"]["total_scheduled_polls"], 0)

    def test_sort_timeline_gateway_matrix_populates_api_schedule(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday"])
        self._add_matrix_days("day", ["sunday", "monday", "tuesday", "wednesday", "thursday"])
        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"NIGHT", response.data)
        self.assertIn(b"DAY", response.data)
        self.assertIn(b"Monday", response.data)
        self.assertIn(b"Sunday", response.data)
        self.assertEqual(
            {
                (day_info["day"], sort_info["sort_name"])
                for sort_info in context["api_schedule"]["configured_sorts"]
                for day_info in sort_info["days"]
            },
            {
                ("monday", "night"),
                ("tuesday", "night"),
                ("wednesday", "night"),
                ("thursday", "night"),
                ("sunday", "day"),
                ("monday", "day"),
                ("tuesday", "day"),
                ("wednesday", "day"),
                ("thursday", "day"),
            },
        )

    def test_sort_timeline_api_participation_can_be_disabled_without_gateway_matrix_change(self):
        self._add_matrix_cell("monday", "night")
        self._add_matrix_cell("tuesday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        tuesday_participation = SortTimelineApiParticipation.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            day_of_week="tuesday",
            sort_name="night",
        ).one()
        tuesday_matrix = GatewaySortMatrix.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            day_of_week="tuesday",
            sort_name="night",
        ).one()

        self.assertFalse(tuesday_participation.is_enabled)
        self.assertTrue(tuesday_matrix.is_active)
        self.assertEqual(context["summary"]["base_operating_days"], 10)
        self.assertEqual(context["summary"]["operating_days"], 10)
        self.assertEqual(context["summary"]["api_polling_days"], 5)
        self.assertEqual(context["preview_by_sort"]["night"]["api_day_count"], 5)

    def test_sort_timeline_api_enabled_toggle_does_not_change_operating_days(self):
        self._add_matrix_cell("monday", "night")
        self._add_matrix_cell("tuesday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
            ),
        )
        all_enabled = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                api_enabled_night_monday="1",
            ),
        )
        tuesday_disabled = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(all_enabled["summary"]["base_operating_days"], 10)
        self.assertEqual(tuesday_disabled["summary"]["base_operating_days"], 10)
        self.assertEqual(all_enabled["summary"]["operating_days"], 10)
        self.assertEqual(tuesday_disabled["summary"]["operating_days"], 10)
        self.assertEqual(all_enabled["summary"]["api_polling_days"], 10)
        self.assertEqual(tuesday_disabled["summary"]["api_polling_days"], 5)
        self.assertEqual(all_enabled["summary"]["original_daily_poll_cap"], 30)
        self.assertEqual(tuesday_disabled["summary"]["original_daily_poll_cap"], 60)
        self.assertEqual(all_enabled["preview_by_sort"]["night"]["api_day_count"], 10)
        self.assertEqual(tuesday_disabled["preview_by_sort"]["night"]["api_day_count"], 5)

    def test_sort_timeline_ajax_preview_api_day_toggle_changes_api_polling_days_only(self):
        self._add_matrix_cell("monday", "night")
        self._add_matrix_cell("tuesday", "night")
        all_enabled = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        ).get_json()["previews"]["2026-06"]

        tuesday_disabled = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                api_enabled_night_monday="1",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        ).get_json()["previews"]["2026-06"]

        self.assertEqual(all_enabled["operating_days"], 10)
        self.assertEqual(tuesday_disabled["operating_days"], 10)
        self.assertEqual(all_enabled["api_polling_days"], 10)
        self.assertEqual(tuesday_disabled["api_polling_days"], 5)
        self.assertEqual(tuesday_disabled["original_daily_poll_cap"], 60)

    def test_sort_timeline_daily_cap_uses_api_polling_days(self):
        self._add_matrix_cell("monday", "night")
        self._add_matrix_cell("tuesday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                api_enabled_night_monday="1",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["monthly_poll_limit"], 300)
        self.assertEqual(context["summary"]["operating_days"], 10)
        self.assertEqual(context["summary"]["api_polling_days"], 5)
        self.assertEqual(context["summary"]["original_daily_poll_cap"], 60)

    def test_sort_timeline_remaining_api_polling_days_use_current_rfd_month_time(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_polling_start="08:00",
                night_polling_end="16:00",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 16, 17, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["full_month_api_polling_days"], 5)
        self.assertEqual(context["summary"]["remaining_api_polling_days"], 2)
        self.assertEqual(context["summary"]["adjusted_daily_poll_cap"], 150)

    def test_sort_timeline_today_counts_only_when_api_window_has_time_remaining(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_polling_start="08:00",
                night_polling_end="16:00",
            ),
        )

        during_window = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 20, 0, tzinfo=timezone.utc),
        )
        after_window = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(during_window["summary"]["remaining_api_polling_days"], 5)
        self.assertEqual(after_window["summary"]["remaining_api_polling_days"], 4)

    def test_sort_timeline_overnight_today_counts_before_window_starts(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_polling_start="22:00",
                night_polling_end="04:00",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 17, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["remaining_api_polling_days"], 5)

    def test_sort_timeline_gateway_matrix_changes_update_source_days(self):
        self._add_matrix_cell("monday", "night")
        one_sort = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self._add_matrix_cell("monday", "day")
        two_sorts = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(one_sort["summary"]["operating_days"], 5)
        self.assertEqual(one_sort["summary"]["api_polling_days"], 5)
        self.assertEqual(two_sorts["summary"]["operating_days"], 10)
        self.assertEqual(two_sorts["summary"]["api_polling_days"], 10)
        self.assertIn("night", two_sorts["preview_by_sort"])
        self.assertIn("day", two_sorts["preview_by_sort"])

    def test_sort_timeline_month_offset_changes_api_polling_preview(self):
        self._add_matrix_cell("monday", "night")
        self._add_matrix_cell("tuesday", "night")
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                month_variance_6="2",
                api_enabled_night_monday="1",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        preview = response.get_json()["previews"]["2026-06"]

        self.assertEqual(preview["operating_days"], 12)
        self.assertEqual(preview["api_polling_days"], 7)
        self.assertEqual(preview["original_daily_poll_cap"], 42)

    def test_sort_timeline_month_variance_positive_increases_ops_days(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday", "friday"])
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                month_variance_6="2",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
                api_enabled_night_wednesday="1",
                api_enabled_night_thursday="1",
                api_enabled_night_friday="1",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["base_operating_days"], 22)
        self.assertEqual(context["summary"]["month_variance"], 2)
        self.assertEqual(context["summary"]["operating_days"], 24)
        self.assertEqual(context["summary"]["monthly_poll_limit"], 300)
        self.assertEqual(context["summary"]["original_daily_poll_cap"], 12)

    def test_sort_timeline_month_variance_negative_decreases_ops_days(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday", "friday"])
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                month_variance_6="-1",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
                api_enabled_night_wednesday="1",
                api_enabled_night_thursday="1",
                api_enabled_night_friday="1",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["base_operating_days"], 22)
        self.assertEqual(context["summary"]["month_variance"], -1)
        self.assertEqual(context["summary"]["operating_days"], 21)
        self.assertEqual(context["summary"]["original_daily_poll_cap"], 14)

    def test_sort_timeline_month_variance_persists_by_month_across_years(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                month_key="2026-01",
                month_variance_1="2",
                api_enabled_night_monday="1",
            ),
        )
        jan_2026 = sort_timeline_context(
            self.rfd_gateway,
            "2026-01",
            now=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        )
        jan_2027 = sort_timeline_context(
            self.rfd_gateway,
            "2027-01",
            now=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
        )
        variance = SortTimelineMonthVariance.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            month_number=1,
        ).one()

        self.assertEqual(variance.variance, 2)
        self.assertEqual(
            jan_2026["summary"]["operating_days"],
            jan_2026["summary"]["base_operating_days"] + 2,
        )
        self.assertEqual(
            jan_2027["summary"]["operating_days"],
            jan_2027["summary"]["base_operating_days"] + 2,
        )

    def test_sort_timeline_month_variance_clamps_adjusted_ops_days_to_zero(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday", "friday"])
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                month_variance_6="-100",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
                api_enabled_night_wednesday="1",
                api_enabled_night_thursday="1",
                api_enabled_night_friday="1",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["base_operating_days"], 22)
        self.assertEqual(context["summary"]["month_variance"], -100)
        self.assertEqual(context["summary"]["operating_days"], 0)
        self.assertEqual(context["summary"]["original_daily_poll_cap"], 0)

    def test_sort_timeline_old_added_removed_fields_do_not_drive_calculation(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday", "friday"])
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                added_operating_days="2026-06-06\n2026-06-07",
                removed_operating_days="2026-06-01",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
                api_enabled_night_wednesday="1",
                api_enabled_night_thursday="1",
                api_enabled_night_friday="1",
            ),
            follow_redirects=True,
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["base_operating_days"], 22)
        self.assertEqual(context["summary"]["month_variance"], 0)
        self.assertEqual(context["summary"]["operating_days"], 22)
        self.assertNotIn(b"Added Operating Days", response.data)
        self.assertNotIn(b"Removed Operating Days", response.data)

    def test_sort_timeline_special_polls_reduce_auto_polls_and_count_outside_window(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="44",
                units_per_poll="2",
                api_enabled_night_monday="1",
                night_polling_start="01:00",
                night_polling_end="03:00",
                night_special_poll_time=["00:30", "04:30"],
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc),
        )
        night_preview = context["preview_by_sort"]["night"]

        self.assertEqual(context["summary"]["operating_days"], 5)
        self.assertEqual(context["summary"]["monthly_poll_limit"], 22)
        self.assertEqual(context["summary"]["effective_daily_poll_cap"], 4)
        self.assertEqual(night_preview["special_poll_count"], 2)
        self.assertEqual(night_preview["budget_poll_interval_minutes"], 30)
        self.assertEqual(night_preview["actual_auto_poll_interval_minutes"], 30)
        self.assertEqual(night_preview["projected_polls_per_polling_day"], 4)
        self.assertEqual(context["summary"]["auto_interval_poll_count"], 2)
        self.assertEqual(context["summary"]["total_scheduled_polls"], 4)

    def test_sort_timeline_special_poll_delete_control_is_compact_x(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00"],
            ),
        )

        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"sort-timeline-delete-row", response.data)
        self.assertIn(b"data-special-poll-delete", response.data)
        self.assertIn(b"data-delete-name=\"night_delete_special_poll_time\"", response.data)
        self.assertIn(b"&times;", response.data)
        self.assertNotIn(b"<span>Delete</span>", response.data)
        self.assertNotIn(b"sort-timeline-delete-checkbox", response.data)

    def test_sort_timeline_time_fields_use_military_text_inputs(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_sort_start="22:15",
                night_polling_start="23:30",
                night_special_poll_time=["01:00"],
            ),
        )

        response = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'data-military-time', response.data)
        self.assertIn(b'placeholder="HH:MM"', response.data)
        self.assertIn(b'name="night_sort_start"', response.data)
        self.assertIn(b'value="22:15"', response.data)
        self.assertIn(b'value="01:00"', response.data)
        self.assertNotIn(b'data-time-part="hour"', response.data)
        self.assertNotIn(b"NeoAppsTimeInputs", response.data)
        self.assertNotIn(b'type="time"', response.data)

    def test_sort_timeline_compact_times_and_dynamic_special_poll_persist(self):
        self._add_matrix_cell("monday", "night")
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                night_sort_start="0500", night_polling_start="930",
                night_special_poll_time=["500", "21:00"],
            ),
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)
        setting = SortTimelineSortSetting.query.filter_by(sort_name="night").one()
        self.assertEqual(setting.sort_window_start_local, time(5, 0))
        self.assertEqual(setting.polling_start_local, time(9, 30))
        page = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        self.assertIn(b'value="05:00"', page.data)
        self.assertIn(b'value="09:30"', page.data)
        self.assertIn(b'value="21:00"', page.data)
        self.assertEqual(
            sorted(row.poll_time_local for row in SortTimelineSpecialPollTime.query.filter_by(sort_name="night").all()),
            [time(5, 0), time(21, 0)],
        )

    def test_sort_timeline_invalid_partial_time_cannot_clear_saved_value(self):
        self._add_matrix_cell("monday", "night")
        initial = self._sort_timeline_form_data(
            night_sort_start="05:00", night_special_poll_time=["09:30"],
        )
        self.assertEqual(self.client.post("/motherbrain/sort-timeline", data=initial).status_code, 302)
        invalid = self._sort_timeline_form_data(
            night_sort_start="05", night_special_poll_time=["09:30"],
        )
        response = self.client.post(
            "/motherbrain/sort-timeline", data=invalid,
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 400)
        setting = SortTimelineSortSetting.query.filter_by(sort_name="night").one()
        self.assertEqual(setting.sort_window_start_local, time(5, 0))
        page = self.client.get("/motherbrain/sort-timeline?month=2026-06")
        self.assertIn(b'value="05:00"', page.data)
        self.assertIn(b'value="09:30"', page.data)

    def test_sort_timeline_special_poll_delete_persists(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00", "02:00"],
            ),
        )

        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["02:00"],
                night_delete_special_poll_time=["01:00"],
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        remaining_times = [
            row.poll_time_local.strftime("%H:%M")
            for row in SortTimelineSpecialPollTime.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                sort_name="night",
            ).order_by(SortTimelineSpecialPollTime.poll_time_local.asc()).all()
        ]
        reload_response = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(remaining_times, ["02:00"])
        self.assertNotIn(b'value="01:00"', reload_response.data)
        self.assertIn(b'value="02:00"', reload_response.data)

    def test_sort_timeline_blank_special_poll_rows_are_ignored(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["", "01:00", ""],
            ),
        )
        saved_times = [
            row.poll_time_local.strftime("%H:%M")
            for row in SortTimelineSpecialPollTime.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                sort_name="night",
            ).all()
        ]

        self.assertEqual(saved_times, ["01:00"])

    def test_sort_timeline_blank_special_poll_row_not_counted_in_preview(self):
        self._add_matrix_cell("monday", "night")
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="44",
                units_per_poll="2",
                api_enabled_night_monday="1",
                night_special_poll_time=["", "01:00", ""],
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        payload = response.get_json()
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(payload["previews"]["2026-06"]["special_poll_count"], 1)
        self.assertEqual(payload["sort_previews"]["night"]["special_poll_count"], 1)
        self.assertEqual(context["summary"]["special_poll_count"], 1)

    def test_sort_timeline_valid_special_poll_updates_preview_math(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="44",
                units_per_poll="2",
                api_enabled_night_monday="1",
                night_polling_start="01:00",
                night_polling_end="03:00",
                night_special_poll_time=["01:00"],
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc),
        )
        preview = context["summary"]

        self.assertEqual(preview["effective_daily_poll_cap"], 4)
        self.assertEqual(preview["special_poll_count"], 1)
        self.assertEqual(preview["auto_interval_poll_count"], 3)
        self.assertEqual(preview["total_scheduled_polls"], 4)
        self.assertEqual(preview["budget_poll_interval_minutes"], 30)
        self.assertEqual(preview["actual_auto_poll_interval_minutes"], 30)
        self.assertEqual(preview["projected_polls_per_polling_day"], 4)

    def test_sort_timeline_actual_auto_interval_respects_minimum(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="600",
                units_per_poll="2",
                minimum_auto_poll_interval_minutes="45",
                api_enabled_night_monday="1",
                night_polling_start="01:00",
                night_polling_end="03:00",
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc),
        )
        night_preview = context["preview_by_sort"]["night"]

        self.assertEqual(context["summary"]["adjusted_daily_poll_cap"], 60)
        self.assertEqual(night_preview["budget_poll_interval_minutes"], 2)
        self.assertEqual(night_preview["actual_auto_poll_interval_minutes"], 45)
        self.assertEqual(night_preview["projected_polls_per_polling_day"], 2)

    def test_sort_timeline_projected_polls_do_not_exceed_adjusted_cap(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="10",
                units_per_poll="2",
                minimum_auto_poll_interval_minutes="1",
                api_enabled_night_monday="1",
                night_polling_start="01:00",
                night_polling_end="05:00",
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc),
        )
        night_preview = context["preview_by_sort"]["night"]

        self.assertEqual(context["summary"]["adjusted_daily_poll_cap"], 1)
        self.assertEqual(night_preview["projected_polls_per_polling_day"], 1)

    def test_sort_timeline_autosave_payload_includes_dynamic_special_poll_rows(self):
        self._add_matrix_cell("monday", "night")
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="44",
                units_per_poll="2",
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00", "02:00", ""],
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        payload = response.get_json()
        saved_times = sorted(
            row.poll_time_local.strftime("%H:%M")
            for row in SortTimelineSpecialPollTime.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                sort_name="night",
            ).all()
        )

        self.assertEqual(saved_times, ["01:00", "02:00"])
        self.assertEqual(payload["sort_previews"]["night"]["special_poll_count"], 2)
        self.assertEqual(payload["previews"]["2026-06"]["special_poll_count"], 2)

    def test_sort_timeline_changing_special_poll_time_updates_count_without_duplicate(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00"],
            ),
        )

        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["02:00"],
                night_delete_special_poll_time=["01:00"],
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        saved_times = [
            row.poll_time_local.strftime("%H:%M")
            for row in SortTimelineSpecialPollTime.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                sort_name="night",
            ).order_by(SortTimelineSpecialPollTime.poll_time_local.asc()).all()
        ]
        payload = response.get_json()

        self.assertEqual(saved_times, ["02:00"])
        self.assertEqual(payload["sort_previews"]["night"]["special_poll_count"], 1)
        self.assertEqual(payload["previews"]["2026-06"]["special_poll_count"], 1)

    def test_sort_timeline_deleted_special_poll_not_counted_after_reload(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00", "02:00"],
            ),
        )
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                night_special_poll_time=["02:00"],
                night_delete_special_poll_time=["01:00"],
            ),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        reload_response = self.client.get("/motherbrain/sort-timeline?month=2026-06")

        self.assertEqual(context["summary"]["special_poll_count"], 1)
        self.assertEqual(context["preview_by_sort"]["night"]["special_poll_count"], 1)
        self.assertNotIn(b'value="01:00"', reload_response.data)
        self.assertIn(b'value="02:00"', reload_response.data)

    def test_sort_timeline_too_many_special_polls_clamp_auto_polls_to_zero(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="10",
                units_per_poll="2",
                api_enabled_night_monday="1",
                night_polling_start="01:00",
                night_polling_end="03:00",
                night_special_poll_time=["00:30", "01:30"],
            ),
        )
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        night_preview = context["preview_by_sort"]["night"]

        self.assertEqual(context["summary"]["effective_daily_poll_cap"], 1)
        self.assertEqual(night_preview["special_poll_count"], 2)
        self.assertEqual(context["summary"]["auto_interval_poll_count"], 0)
        self.assertEqual(context["summary"]["total_scheduled_polls"], 2)

    def test_sort_timeline_adjusted_daily_cap_drops_when_usage_is_high(self):
        self._add_matrix_days("night", ["monday", "tuesday", "wednesday", "thursday", "friday"])
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
                api_enabled_night_tuesday="1",
                api_enabled_night_wednesday="1",
                api_enabled_night_thursday="1",
                api_enabled_night_friday="1",
            ),
        )
        db.session.add(
            SortTimelineUsageCounter(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                month_key="2026-06",
                attempted_call_count=250,
            )
        )
        db.session.commit()
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(context["summary"]["monthly_poll_limit"], 300)
        self.assertEqual(context["summary"]["polls_used"], 250)
        self.assertEqual(context["summary"]["polls_remaining"], 50)
        self.assertEqual(context["summary"]["original_daily_poll_cap"], 13)
        self.assertEqual(context["summary"]["adjusted_daily_poll_cap"], 2)
        self.assertEqual(context["summary"]["effective_daily_poll_cap"], 2)

    def test_sort_timeline_budget_exhausted_schedules_zero_polls(self):
        self._add_matrix_cell("monday", "night")
        self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                monthly_api_units="10",
                units_per_poll="2",
                api_enabled_night_monday="1",
                night_special_poll_time=["01:00"],
            ),
        )
        db.session.add(
            SortTimelineUsageCounter(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                month_key="2026-06",
                attempted_call_count=5,
            )
        )
        db.session.commit()
        context = sort_timeline_context(
            self.rfd_gateway,
            "2026-06",
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(context["summary"]["budget_exhausted"])
        self.assertEqual(context["summary"]["polls_remaining"], 0)
        self.assertEqual(context["summary"]["effective_daily_poll_cap"], 0)
        self.assertEqual(context["summary"]["auto_interval_poll_count"], 0)
        self.assertEqual(context["summary"]["total_scheduled_polls"], 0)

    def test_sort_timeline_preview_labels_and_values_render(self):
        self._add_matrix_cell("monday", "night")
        response = self.client.post(
            "/motherbrain/sort-timeline",
            data=self._sort_timeline_form_data(
                provider_enabled="1",
                api_enabled_night_monday="1",
            ),
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Current Month Preview", response.data)
        self.assertIn(b"Next Month Preview", response.data)
        self.assertIn(b"Monthly API Units", response.data)
        self.assertIn(b"Units Used", response.data)
        self.assertIn(b"Polls Remaining", response.data)
        self.assertIn(b"Full-Month API Polling Days", response.data)
        self.assertIn(b"Remaining API Polling Days", response.data)
        self.assertIn(b"Adjusted Daily Poll Cap", response.data)
        self.assertNotIn(b"Budget Poll Interval", response.data)
        self.assertIn(b"Minimum Auto Poll Interval", response.data)
        self.assertIn(b"Actual Auto Poll Interval", response.data)
        self.assertIn(b"Projected Polls Per Polling Day", response.data)
        self.assertNotIn(b"Effective Daily Poll Cap", response.data)

    def test_sort_timeline_usage_counter_uses_rfd_local_month_boundary(self):
        before_local_midnight = record_sort_timeline_api_attempt(
            self.rfd_gateway,
            datetime(2026, 7, 1, 4, 30, tzinfo=timezone.utc),
        )
        after_local_midnight = record_sort_timeline_api_attempt(
            self.rfd_gateway,
            datetime(2026, 7, 1, 5, 30, tzinfo=timezone.utc),
        )
        db.session.commit()

        self.assertEqual(before_local_midnight.month_key, "2026-06")
        self.assertEqual(after_local_midnight.month_key, "2026-07")
        self.assertEqual(
            SortTimelineUsageCounter.query.filter_by(month_key="2026-06").one().attempted_call_count,
            1,
        )
        self.assertEqual(
            SortTimelineUsageCounter.query.filter_by(month_key="2026-06").one().units_consumed,
            2,
        )
        self.assertEqual(
            SortTimelineUsageCounter.query.filter_by(month_key="2026-07").one().attempted_call_count,
            1,
        )
        self.assertEqual(
            SortTimelineUsageCounter.query.filter_by(month_key="2026-07").one().units_consumed,
            2,
        )

    def test_motherbrain_desktop_side_nav_routes_home_without_logout(self):
        response = self.client.get("/motherbrain/master-schedule")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("data-motherbrain-desktop-side-nav", html)
        self.assertIn("neo-brand--motherbrain", html)
        sidebar_html = html.split('data-motherbrain-desktop-side-nav', 1)[1].split("</aside>", 1)[0]
        self.assertIn('href="/motherbrain/manage-sort"', sidebar_html)
        self.assertIn("Manage Sort", sidebar_html)
        self.assertNotIn("Dashboard", sidebar_html)
        self.assertNotIn("Sort Summary", sidebar_html)
        self.assertIn("Master Schedule", sidebar_html)
        self.assertLess(
            html.index('data-motherbrain-desktop-side-nav'),
            html.index("MASTER ARRIVALS"),
        )

        home_response = self.client.get("/motherbrain", follow_redirects=False)
        self.assertEqual(home_response.status_code, 200)
        self.assertIn(b"data-motherbrain-dashboard", home_response.data)

    def test_motherbrain_auto_poll_widget_only_displays_on_manage_api(self):
        local_now = current_gateway_local_datetime(self.rfd_gateway)
        window_start = local_now - timedelta(hours=1)
        window_end = local_now + timedelta(hours=1)
        sort_date = window_start.date()
        day_name = sort_date.strftime("%A").lower()
        self._set_sort_window(
            "night",
            window_start.time().replace(second=0, microsecond=0),
            window_end.time().replace(second=0, microsecond=0),
        )
        self._add_matrix_cell(day_name, "night")
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.provider_enabled = True
        operation = self._operation(sort_date=sort_date, sort_name="night")
        db.session.add(operation)
        db.session.commit()

        parking_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        manage_api_response = self.client.get(
            f"/motherbrain/flight-api-test?operation_id={operation.id}"
        )

        self.assertEqual(parking_response.status_code, 200)
        self.assertEqual(manage_api_response.status_code, 200)
        self.assertIn(b"flight-api-auto-poll-driver", parking_response.data)
        self.assertIn(b"data-flight-api-auto-poll-timer", parking_response.data)
        self.assertNotIn(b"flight-api-auto-poll-widget", parking_response.data)
        self.assertIn(b"data-auto-poll-trigger", manage_api_response.data)
        self.assertIn(b"Check auto-poll once", manage_api_response.data)
        self.assertNotIn(b"data-auto-poll-trigger", parking_response.data)

    def test_gateway_matrix_displays_dynamic_gateway_and_sort_order(self):
        response = self.client.get("/motherbrain/gateway-matrix")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('<table class="mb-week"', html)
        self.assertIn("motherbrain-gateway-matrix-page", html)
        self.assertEqual(html.count('<th scope="row">'), 7)
        self.assertIn("SET ACTIVE SORTS FOR RFD", html)
        for sort_header in ("Sunrise Sort", "Day Sort", "Twilight Sort", "Night Sort"):
            self.assertIn(sort_header, html)
        self.assertLess(
            html.index('name="monday_sunrise"'),
            html.index('name="monday_day"'),
        )
        self.assertLess(
            html.index('name="monday_day"'),
            html.index('name="monday_twilight"'),
        )
        self.assertLess(
            html.index('name="monday_twilight"'),
            html.index('name="monday_night"'),
        )
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"):
            for sort in ("Sunrise", "Day", "Twilight", "Night"):
                self.assertIn(f'aria-label="{day}, {sort} Sort"', html)

    def test_schedule_workspaces_respect_independent_view_and_edit_permissions(self):
        self._add_matrix_cell("monday", "night")
        PermissionRule.query.filter_by(permission_key="neomotherbrain.sort_timeline.view").one().minimum_role = "operator"
        db.session.commit()
        self._login_motherbrain_role("ScheduleViewer", "operator")

        matrix = self.client.get("/motherbrain/gateway-matrix")
        self.assertEqual(matrix.status_code, 200)
        self.assertIn(b"View only", matrix.data)
        self.assertNotIn(b"SAVE GATEWAY MATRIX", matrix.data)
        timeline = self.client.get("/motherbrain/sort-timeline")
        self.assertEqual(timeline.status_code, 200)
        self.assertIn(b'<fieldset class="mb-fields" disabled', timeline.data)
        self.assertNotIn(b"data-sort-timeline-save-status role=", timeline.data)

        settings = SortTimelineSettings.query.filter_by(gateway_id=self.rfd_gateway.id).one()
        initial_units = settings.monthly_api_units
        for path, changes in (("gateway-matrix", {"friday_day": "1"}),
                              ("sort-timeline", {"monthly_api_units": "3"})):
            denied = self.client.post(f"/motherbrain/{path}", data=changes)
            self.assertEqual(denied.status_code, 302)
            self.assertEqual(denied.location, "/rfd")
        db.session.refresh(settings)
        self.assertEqual(settings.monthly_api_units, initial_units)
        rows = GatewaySortMatrix.query.filter_by(gateway_id=self.rfd_gateway.id, is_active=True).all()
        self.assertEqual({(row.day_of_week, row.sort_name) for row in rows}, {("monday", "night")})

    def test_gateway_matrix_saves_current_gateway_sort_toggles(self):
        response = self.client.post(
            "/motherbrain/gateway-matrix",
            data={
                "monday_night": "1",
                "monday_day": "1",
                "tuesday_twilight": "1",
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        active_rows = GatewaySortMatrix.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            is_active=True,
        ).all()
        self.assertEqual(
            {(row.day_of_week, row.sort_name) for row in active_rows},
            {
                ("monday", "night"),
                ("monday", "day"),
                ("tuesday", "twilight"),
            },
        )
        monday_day = GatewaySortMatrix.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            day_of_week="monday",
            sort_name="day",
        ).one()
        self.assertEqual(monday_day.gateway_code, "RFD")
        self.assertTrue(monday_day.is_active)

    def test_motherbrain_get_does_not_generate_active_matrix_sort(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        self._add_master(
            flight_number="AUTO01",
            active_days=day,
            sort_name="night",
        )
        db.session.commit()

        response = self.client.get("/motherbrain", follow_redirects=True)

        operation = SortDateOperation.query.filter_by(
            gateway_code="RFD",
            sort_date=sort_date,
            sort_name="night",
        ).first()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(operation)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_rfd_hub_get_does_not_create_today_active_sort(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        db.session.commit()

        response = self.client.get("/rfd")

        operation = SortDateOperation.query.filter_by(
            gateway_code="RFD",
            sort_date=sort_date,
            sort_name="night",
        ).first()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(operation)
        self.assertIn(b"No active sort configured for today.", response.data)
        self.assertNotIn(b'rfd-active-sort-select', response.data)

    def test_operational_read_pages_do_not_create_any_sort_rows(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        self._add_master(
            flight_number="READONLY",
            active_days=day,
            sort_name="night",
        )
        db.session.commit()

        for method, path in (
            ("GET", "/rfd"),
            ("GET", "/motherbrain"),
            ("GET", "/motherbrain/manage-sort"),
            ("HEAD", "/motherbrain/manage-sort"),
            ("GET", "/motherbrain/flight-api-test"),
            ("GET", "/motherbrain/flight-api-review"),
        ):
            with self.subTest(method=method, path=path):
                statements = []

                def capture(_conn, _cursor, statement, _params, _context, _many):
                    statements.append(statement.strip().lower())

                event.listen(db.engine, "before_cursor_execute", capture)
                try:
                    response = self.client.open(path, method=method)
                finally:
                    event.remove(db.engine, "before_cursor_execute", capture)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(
                    any(
                        statement.startswith(("insert", "update", "delete"))
                        for statement in statements
                    )
                )
                self.assertEqual(SortDateOperation.query.count(), 0)
                self.assertEqual(SortDateMission.query.count(), 0)
                self.assertEqual(SortDateTailState.query.count(), 0)
                self.assertEqual(SortDateCrewAssignment.query.count(), 0)

    def test_rfd_hub_reuses_existing_active_sort_without_duplicate(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        existing = self._operation(sort_date=sort_date, sort_name="night")
        db.session.add(existing)
        db.session.commit()

        response = self.client.get("/rfd")

        operations = SortDateOperation.query.filter_by(
            gateway_code="RFD",
            sort_date=sort_date,
            sort_name="night",
        ).all()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(operations), 1)
        self.assertIn(
            f"NIGHT {sort_date.month:02d}/{sort_date.day:02d}".encode(),
            response.data,
        )
        self.assertIn(f'href="/motherbrain?operation_id={existing.id}"'.encode(), response.data)
        self.assertIn(f'href="/neosektor?operation_id={existing.id}"'.encode(), response.data)

    def test_rfd_hub_multiple_active_sorts_render_selector_and_update_launch_context(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "day")
        self._add_matrix_cell(day, "night")
        self._set_sort_window("day", time(0, 0), time(23, 59))
        self._set_sort_window("night", time(0, 0), time(23, 59))
        day_operation = self._operation(sort_date=sort_date, sort_name="day")
        night_operation = self._operation(sort_date=sort_date, sort_name="night")
        db.session.add_all([day_operation, night_operation])
        db.session.commit()

        response = self.client.get(f"/rfd?operation_id={night_operation.id}")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('class="rfd-active-sort-select"', html)
        self.assertIn(f'value="{day_operation.id}"', html)
        self.assertIn(f'value="{night_operation.id}" selected', html)
        self.assertIn(f'href="/motherbrain?operation_id={night_operation.id}"', html)
        self.assertIn(f'href="/neosektor?operation_id={night_operation.id}"', html)
        self.assertIn(f'href="/neoermac?operation_id={night_operation.id}"', html)
        self.assertIn(f'href="/neoscorpion?operation_id={night_operation.id}"', html)

    def test_rfd_hub_missing_active_sort_config_shows_non_blocking_status(self):
        response = self.client.get("/rfd")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No active sort configured for today.", response.data)
        self.assertIn(b"rfd-hub-sort-status", response.data)
        self.assertEqual(SortDateOperation.query.filter_by(gateway_code="RFD").count(), 0)

    def test_manage_sort_displays_existing_operation_without_duplicates(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        self._add_master(
            flight_number="SORT01",
            active_days=day,
            sort_name="night",
        )
        operation = self._operation(sort_date=sort_date, sort_name="night")
        db.session.add(operation)
        db.session.commit()

        first_response = self.client.get("/motherbrain/manage-sort")
        second_response = self.client.get("/motherbrain/manage-sort")

        operations = SortDateOperation.query.filter_by(
            gateway_code="RFD",
            sort_date=sort_date,
            sort_name="night",
        ).all()
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(len(operations), 1)
        self.assertIn(b"Manage Sort", first_response.data)
        self.assertIn(b"NIGHT", first_response.data)
        html = first_response.data.decode()
        main_html = html.split('<main class="content">', 1)[1].split("</main>", 1)[0]
        workflow_html = main_html
        self.assertIn('aria-label="Select active sort"', workflow_html)
        self.assertIn('aria-current="true"', workflow_html)
        self.assertIn(f"RFD NIGHT {sort_date.month}/{sort_date.day}/{sort_date.year % 100:02d}", workflow_html)
        self.assertIn("manage-sort-sidebar", workflow_html)
        self.assertIn("Selected Sort", workflow_html)
        self.assertIn("Manage Sort", workflow_html)
        self.assertNotIn("Sort Summary", workflow_html)
        self.assertIn("Arrival Planning", workflow_html)
        self.assertIn("Departure Planning", workflow_html)
        self.assertIn("Parking Plan", workflow_html)
        self.assertIn("Master Schedule", workflow_html)
        self.assertIn("System Settings", workflow_html)
        self.assertIn("Unmatched Queue", workflow_html)
        self.assertIn("Night Sort windows", workflow_html)
        self.assertIn("Schedule source and Flight API readiness", workflow_html)
        self.assertIn("Operation settings</a>", workflow_html)
        self.assertIn("Refresh Sort</a>", workflow_html)
        self.assertNotIn("Selected Sort Menu", workflow_html)
        self.assertNotIn("SORT ACTIONS", workflow_html)
        self.assertNotIn("Warnings / Preview", workflow_html)
        self.assertNotIn("Selected Operation", workflow_html)
        self.assertNotIn("Current Sort Operations", workflow_html)
        self.assertNotIn("OPEN SORT OPERATION", workflow_html)
        self.assertNotIn("Flight API Test", workflow_html)
        self.assertNotIn("Flight API Review", workflow_html)
        self.assertNotIn("ADD SPECIAL FLIGHT", workflow_html)
        self.assertIn(f'href="/motherbrain/master-schedule?operation_id={operations[0].id}"', workflow_html)
        self.assertIn('href="/motherbrain/system-settings"', workflow_html)
        self.assertNotIn('href="/motherbrain"', workflow_html)
        self.assertNotIn('class="motherbrain-main-menu-return"', main_html)
        self.assertIn('data-motherbrain-desktop-side-nav', html)
        desktop_sidebar_html = html.split('data-motherbrain-desktop-side-nav', 1)[1].split("</aside>", 1)[0]
        self.assertIn(f'href="/motherbrain/operations/{operations[0].id}"', desktop_sidebar_html)
        self.assertIn("Selected Sort", desktop_sidebar_html)

    def test_planning_pages_preserve_view_only_access(self):
        ensure_default_permission_rules()
        for feature in ("manage_sort", "master_schedule"):
            for action, role in (("view", "simulator"), ("edit", "master")):
                rule = PermissionRule.query.filter_by(permission_key=f"neomotherbrain.{feature}.{action}").one()
                rule.minimum_role = role
        operation = self._operation(window_minutes=18)
        db.session.add(operation)
        db.session.commit()
        self._login_motherbrain_role("PlanningReadOnly", "simulator")

        board = self.client.get("/motherbrain/master-schedule")
        self.assertEqual(board.status_code, 200)
        fields = document(board).findall("fieldset", **{"class": "mb-fields"})
        self.assertEqual(len(fields), 2)
        self.assertTrue(all("disabled" in field.attrs for field in fields))
        path = f"/motherbrain/operations/{operation.id}"
        settings = self.client.get(path)
        self.assertEqual(settings.status_code, 200)
        self.assertIn(b"18 MIN", settings.data)
        self.assertFalse(document(settings).findall("form", action=path + "/window"))
        denied = self.client.post(path + "/window", data={"window_minutes": "42"})
        self.assertEqual(denied.status_code, 302)
        self.assertEqual(db.session.get(SortDateOperation, operation.id).window_minutes, 18)

    def test_manage_sort_unmatched_queue_links_selected_operation(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._add_matrix_cell(day, "day")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        self._set_sort_window("day", time(0, 0), time(23, 59))
        night_operation = self._operation(sort_date=sort_date, sort_name="night")
        day_operation = self._operation(sort_date=sort_date, sort_name="day")
        db.session.add_all((night_operation, day_operation))
        db.session.commit()

        response = self.client.get(f"/motherbrain/manage-sort?operation_id={night_operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'href="/motherbrain/flight-api-review?operation_id={night_operation.id}"'.encode(),
            response.data,
        )

    def test_flight_api_review_uses_selected_operation_context(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        self._add_matrix_cell(day, "night")
        self._add_matrix_cell(day, "day")
        self._set_sort_window("night", time(0, 0), time(23, 59))
        self._set_sort_window("day", time(0, 0), time(23, 59))
        night_operation = self._operation(sort_date=sort_date, sort_name="night")
        day_operation = self._operation(sort_date=sort_date, sort_name="day")
        db.session.add_all([night_operation, day_operation])
        db.session.flush()
        db.session.add(
            self._api_review_item(
                night_operation,
                mission_type="arrival",
                flight_number="UPS0111",
                origin="SDF",
            )
        )
        db.session.add(
            self._api_review_item(
                day_operation,
                mission_type="arrival",
                flight_number="UPS0222",
                origin="DFW",
            )
        )
        db.session.commit()

        response = self.client.get(
            f"/motherbrain/flight-api-review?operation_id={day_operation.id}"
        )
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("UPS0222", html)
        self.assertNotIn("UPS0111", html)
        self.assertIn(f'value="{day_operation.id}" selected', html)

    def test_manage_sort_after_midnight_shows_previous_day_active_night_sort(self):
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 19, 0, 30)
        self._add_matrix_cell("thursday", "night")
        self._set_sort_window("night", time(22, 0), time(4, 0))
        previous_operation = self._operation(
            gateway_id=self.rfd_gateway.id,
            sort_date=date(2026, 6, 18),
            sort_name="night",
        )
        db.session.add(previous_operation)
        db.session.commit()

        response = self.client.get("/motherbrain/manage-sort")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Manage Sort", response.data)
        self.assertIn(b"RFD NIGHT 6/18/26", response.data)
        self.assertIn(b"NIGHT", response.data)
        self.assertNotIn(b"No active sorts today.", response.data)

    def test_current_operations_drop_previous_day_night_after_sort_end(self):
        self._set_sort_window("night", time(22, 0), time(4, 0))
        previous_operation = self._operation(
            gateway_id=self.rfd_gateway.id,
            sort_date=date(2026, 6, 18),
            sort_name="night",
        )
        db.session.add(previous_operation)
        db.session.commit()

        operations = current_operations_for_gateway(
            self.rfd_gateway,
            now=datetime(2026, 6, 19, 4, 0),
        )

        self.assertNotIn(previous_operation, operations)

    def test_manage_sort_does_not_create_current_day_duplicate_while_prior_night_active(self):
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 6, 19, 0, 30)
        self._set_sort_window("night", time(22, 0), time(4, 0))
        self._add_matrix_cell("thursday", "night")
        self._add_matrix_cell("friday", "night")
        previous_operation = self._operation(
            gateway_id=self.rfd_gateway.id,
            sort_date=date(2026, 6, 18),
            sort_name="night",
        )
        db.session.add(previous_operation)
        db.session.commit()

        response = self.client.get("/motherbrain/manage-sort")

        current_day_operations = SortDateOperation.query.filter_by(
            gateway_code="RFD",
            sort_date=date(2026, 6, 19),
            sort_name="night",
        ).all()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(current_day_operations, [])
        self.assertIn(b"RFD NIGHT 6/18/26", response.data)

    def test_manage_sort_get_does_not_sync_new_master_rows(self):
        sort_date = current_gateway_local_date(self.rfd_gateway)
        day = sort_date.strftime("%A").lower()
        operation = self._operation(sort_date=sort_date)
        db.session.add(operation)
        master = self._add_master(
            flight_number="SYNCIN",
            active_days=day,
        )
        db.session.commit()

        response = self.client.get("/motherbrain/manage-sort")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            SortDateMission.query.filter_by(flight_number="SYNCIN").count(),
            0,
        )

    def test_operation_detail_get_does_not_sync_newer_master_template_fields(self):
        master = self._add_master(
            flight_number="SYNCUP",
            active_days="monday",
            destination="SDF",
        )
        db.session.flush()
        operation = self._operation(
            sort_date=date(2026, 6, 1),
            generated_at_utc=datetime(2026, 1, 1, 0, 0),
        )
        db.session.add(operation)
        db.session.flush()
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="SYNCUP",
            mission_source="master",
            master_flight_schedule_id=master.id,
            destination="OLD",
        )
        db.session.add(mission)
        db.session.flush()
        master.destination = "ONT"
        master.planned_time_local = time(3, 20)
        master.updated_at = datetime(2026, 1, 2, 0, 0)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}")

        updated_mission = db.session.get(SortDateMission, mission.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(updated_mission.destination, "OLD")
        self.assertNotEqual(
            updated_mission.planned_datetime_local,
            datetime(2026, 6, 2, 3, 20),
        )

    def test_manage_sort_empty_state_is_simple_centered_message(self):
        response = self.client.get("/motherbrain/manage-sort")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No active sorts today.", response.data)
        self.assertIn(b"centered-empty-message", response.data)
        self.assertNotIn(b"No Active Sorts Today", response.data)
        self.assertNotIn(b"Open Gateway Matrix", response.data)
        self.assertNotIn(b"Enable today", response.data)

    def test_kessler_grandmaster_can_access_motherbrain_pages(self):
        operation = self._operation()
        db.session.add(operation)
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="DEPACCESS",
        )
        db.session.add(mission)
        db.session.commit()

        motherbrain_home = self.client.get("/motherbrain", follow_redirects=False)
        self.assertEqual(motherbrain_home.status_code, 200)
        self.assertIn(b"motherbrain-home-page", motherbrain_home.data)
        self.assertIn(b"data-motherbrain-dashboard", motherbrain_home.data)

        get_paths = (
            "/motherbrain/gateway-matrix",
            "/motherbrain/manage-sort",
            "/motherbrain/operations",
            "/motherbrain/operations/new",
            "/motherbrain/master-schedule",
            "/motherbrain/master-schedule/new",
            "/motherbrain/master-schedule/bulk-edit",
            f"/motherbrain/operations/{operation.id}",
            f"/motherbrain/operations/{operation.id}/arrivals",
            f"/motherbrain/operations/{operation.id}/departures",
            f"/motherbrain/operations/{operation.id}/missions/new",
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}",
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
        )

        for path in get_paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'src="/static/images/logos/newlogo_motherbrain_small.png"', response.data)
                self.assertNotIn(b"motherbrain_logo1.png", response.data)
                self.assertIn(b'class="operational-mobile-identity"', response.data)
                self.assertIn(b"neo-mobile-product-name", response.data)
                identity=document(response).one('a',cls='operational-mobile-identity')
                self.assertEqual(identity.attrs['aria-label'],'NeoMotherBrain home')
                self.assertIn('MotherBrain',identity.text.replace(' ',''))
                self.assertNotIn(b"motherbrain-home-page", response.data)
                self.assertNotIn(b"motherbrain-screen-logo", response.data)
                self.assertIn(b'data-motherbrain-desktop-side-nav', response.data)
                desktop_sidebar = response.data.split(b"data-motherbrain-desktop-side-nav", 1)[1].split(b"</aside>", 1)[0]
                self.assertIn(b'newlogo_motherbrain.png', desktop_sidebar)
                self.assertNotIn(b'neomotherbrain-inapp-128.png', desktop_sidebar)
                self.assertIn(b"motherbrain-desktop-side-menu", response.data)
                self.assertNotIn(b"motherbrain-main-menu-return", response.data)
                self.assertNotIn(b"NEOMOTHERBRAIN", response.data)
                self.assertNotIn(b">Command<", response.data)
                self.assertNotIn(b"Command Console", response.data)
                self.assertNotIn(b"NeoRFD Command", response.data)
                self.assertNotIn(b"NeoRFD command", response.data)
                self.assertNotIn(b"NEORFD COMMAND", response.data)
                self.assertNotIn(b"<p class=\"eyebrow\">NeoMotherBrain</p>", response.data)
                self.assertNotIn(b"MotherBrain Home", response.data)
                self.assertNotIn(b"Back to NeoMotherBrain", response.data)
                self.assertTrue(document(response).findall(**{'data-current-sort-control':None}) or 'SORT' in document(response).text.upper())
        self.assertEqual(self.client.get('/motherbrain/manage-sort').status_code,200)

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": "10"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)

    def test_master_schedule_requires_login(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()
        self.client.post("/logout")

        protected_paths = (
            "/motherbrain/master-schedule",
            "/motherbrain/operations",
            f"/motherbrain/operations/{operation.id}/missions/new",
        )
        for path in protected_paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login", response.location)

    def test_user_without_rfd_access_cannot_enter_motherbrain(self):
        dfw_gateway = self._gateway("DFW", "NeoDFW")
        user = User(username="dfw_only", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        db.session.add(
            GatewayMembership(
                user_id=user.id,
                gateway_id=dfw_gateway.id,
                status="approved",
                is_active=True,
            )
        )
        db.session.commit()

        client = self.app.test_client()
        # This class intentionally keeps an app context for database setup. Clear
        # Flask-Login's app-context cache before modeling a separate browser.
        g.pop("_login_user", None)
        client.post(
            "/login",
            data={"username": "dfw_only", "password": "TestPassword123!"},
        )
        response = client.get("/motherbrain", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/access-pending")

    def test_motherbrain_routes_do_not_leak_other_gateway_records(self):
        dfw_gateway = self._gateway("DFW", "NeoDFW")
        rfd_master = self._add_master(flight_number="RFD001", gateway_id=self.rfd_gateway.id)
        dfw_master = self._add_master(
            flight_number="DFW001",
            gateway_id=dfw_gateway.id,
            gateway_code="DFW",
            origin="DFW",
            destination="ONT",
        )
        rfd_operation = self._operation(gateway_id=self.rfd_gateway.id, gateway_code="RFD")
        dfw_operation = self._operation(gateway_id=dfw_gateway.id, gateway_code="DFW")
        db.session.add_all((rfd_operation, dfw_operation))
        db.session.flush()
        dfw_mission = self._mission(
            dfw_operation,
            "departure",
            "DFWDEP",
            gateway_code="DFW",
            origin="DFW",
            destination="ONT",
        )
        db.session.add(dfw_mission)
        db.session.commit()

        master_list = self.client.get("/motherbrain/master-schedule")
        operations_list = self.client.get("/motherbrain/operations")
        dfw_master_detail = self.client.get(f"/motherbrain/master-schedule/{dfw_master.id}")
        dfw_master_edit = self.client.get(f"/motherbrain/master-schedule/{dfw_master.id}/edit")
        dfw_operation_detail = self.client.get(f"/motherbrain/operations/{dfw_operation.id}")
        dfw_arrivals = self.client.get(f"/motherbrain/operations/{dfw_operation.id}/arrivals")
        dfw_departures = self.client.get(f"/motherbrain/operations/{dfw_operation.id}/departures")
        dfw_mission_detail = self.client.get(
            f"/motherbrain/operations/{dfw_operation.id}/missions/{dfw_mission.id}"
        )

        self.assertEqual(master_list.status_code, 200)
        self.assertIn(rfd_master.flight_number.encode(), master_list.data)
        self.assertNotIn(b"DFW001", master_list.data)
        self.assertEqual(operations_list.status_code, 200)
        self.assertIn(str(rfd_operation.sort_date).encode(), operations_list.data)
        self.assertNotIn(b"DFW", operations_list.data)
        for response in (
            dfw_master_detail,
            dfw_master_edit,
            dfw_operation_detail,
            dfw_arrivals,
            dfw_departures,
            dfw_mission_detail,
        ):
            self.assertEqual(response.status_code, 404)

    def test_logged_in_user_can_view_master_schedule_list(self):
        self._add_master(
            flight_number="ARR001",
            mission_type="arrival",
            origin="SDF",
            destination="RFD",
        )
        self._add_master(
            flight_number="DEP001",
            pure_pull_time_local=time(1, 10),
            mix_pull_time_local=time(1, 40),
        )
        db.session.commit()

        response = self.client.get("/motherbrain/master-schedule")

        self.assertEqual(response.status_code, 200)
        html = response.data.decode()
        self.assertIn(b"Master Schedule", response.data)
        self.assertNotIn(b"MASTER FLIGHT SCHEDULE</h1>", response.data)
        self.assertIn(b"centered-command-page", response.data)
        self.assertIn(b"MASTER ARRIVALS", response.data)
        self.assertIn(b"MASTER DEPARTURES", response.data)
        self.assertIn(b"class=\"master-board-form\"", response.data)
        self.assertNotIn(b"Add Master Flights", response.data)
        self.assertIn(b"ADD ARRIVAL ROW", response.data)
        self.assertIn(b"ADD DEPARTURE ROW", response.data)
        self.assertIn(b"data-master-add-row", response.data)
        self.assertIn(b"data-master-row-template", response.data)
        self.assertNotIn(b"Edit Multiple Rows", response.data)
        self.assertIn(b"<th>FLIGHT</th>", response.data)
        self.assertIn(b"<th>ORIGIN</th>", response.data)
        self.assertIn(b"<th>AC Type</th>", response.data)
        self.assertIn(b"<th>WAVE</th>", response.data)
        self.assertIn(b"<th>STA</th>", response.data)
        self.assertIn(b"<th>DESTINATION</th>", response.data)
        self.assertIn(b"<th>STD</th>", response.data)
        self.assertIn(b"<th>PURE PULL</th>", response.data)
        self.assertIn(b"<th>MIX PULL</th>", response.data)
        self.assertNotIn(b"1ST MIX", response.data)
        self.assertNotIn(b"2ND MIX", response.data)
        self.assertIn(b"data-label=\"STD\"", response.data)
        self.assertIn(b"data-label=\"AC Type\"", response.data)
        self.assertIn(b"data-label=\"Mix Pull\"", response.data)
        self.assertIn(b"ARR001", response.data)
        self.assertIn(b"DEP001", response.data)
        self.assertIn(b"SDF", response.data)
        self.assertIn(b'name="row_arrival_0_planned_time_local_hour"', response.data)
        self.assertIn(b'data-time-max="23"', response.data)
        self.assertIn(b'data-time-max="59"', response.data)
        self.assertIn(b'data-time-part="hour"', response.data)
        self.assertIn(b'data-time-part="minute"', response.data)
        self.assertIn(b'<script nonce="', response.data)
        self.assertIn(b"NeoAppsTimeInputs", response.data)
        self.assertIn(b'padStart(2, "0")', response.data)
        self.assertIn(b"minute.focus()", response.data)
        self.assertNotIn(b'<select name="row_arrival_0_planned_time_local_hour"', response.data)
        self.assertIn(b'name="row_arrival_0_aircraft_type"', response.data)
        self.assertIn(b'name="row_departure_0_aircraft_type"', response.data)
        self.assertIn(b'name="row_arrival_0_wave"', response.data)
        self.assertIn(b'name="row_departure_0_wave"', response.data)
        self.assertIn(b">1</option>", response.data)
        self.assertIn(b">2</option>", response.data)
        self.assertIn(b'name="row_departure_0_pure_pull_time_local_hour"', response.data)
        self.assertIn(b'name="row_departure_0_mix_pull_time_local_hour"', response.data)
        self.assertIn(b'name="row_arrival_new__INDEX___flight_number"', response.data)
        self.assertIn(b'name="row_departure_new__INDEX___flight_number"', response.data)
        self.assertIn(b'class="table-row-button master-row-save-button"', response.data)
        self.assertIn(b'name="master_save_row"', response.data)
        self.assertIn(b'value="arrival_new__INDEX__"', response.data)
        self.assertIn(b'value="departure_new__INDEX__"', response.data)
        self.assertIn(b">SAVE</button>", response.data)
        self.assertNotIn(b'name="row_arrival_new_flight_number"', response.data)
        self.assertNotIn(b'name="row_departure_new_flight_number"', response.data)
        self.assertNotIn(b"New arrival", response.data)
        self.assertNotIn(b"New departure", response.data)
        self.assertNotIn(b"SAVE MASTER ARRIVALS", response.data)
        self.assertNotIn(b"SAVE MASTER DEPARTURES", response.data)
        self.assertIn(b"<th>ACTION</th>", response.data)
        for aircraft_type in (b"A300", b"747", b"757", b"767", b"Other"):
            self.assertIn(b'<option value="' + aircraft_type + b'"', response.data)
        self.assertIn(b'<option value="" selected></option>', response.data)
        self.assertNotIn(b">AC</option>", response.data)
        self.assertNotIn(b">Edit</a>", response.data)
        self.assertIn(b"&times;</button>", response.data)
        self.assertLess(
            html.index("<th>STA</th>"),
            html.index("<th>WAVE</th>"),
        )
        departure_header_start = html.index('<section class="master-schedule-section" id="master-departures">')
        departure_header_html = html[departure_header_start:]
        self.assertLess(
            departure_header_html.index("<th>STD</th>"),
            departure_header_html.index("<th>WAVE</th>"),
        )
        self.assertLess(
            departure_header_html.index("<th>WAVE</th>"),
            departure_header_html.index("<th>PURE PULL</th>"),
        )
        self.assertNotIn(b"<th>TAIL</th>", response.data)
        self.assertNotIn(b"<th>PARKING</th>", response.data)
        self.assertNotIn(b"<th>ETA</th>", response.data)
        self.assertNotIn(b"<th>ETD</th>", response.data)
        self.assertNotIn(b"data-label=\"Tail\"", response.data)
        self.assertNotIn(b"data-label=\"Parking\"", response.data)
        self.assertNotIn(b"data-label=\"ETA\"", response.data)
        self.assertNotIn(b"<th>MISSION</th>", response.data)
        self.assertNotIn(b"Origin/Destination", response.data)
        self.assertNotIn(b"<th>SORT</th>", response.data)
        self.assertNotIn(b"<th>ACTIVE DAYS</th>", response.data)
        self.assertNotIn(b"<td>night</td>", response.data)
        self.assertNotIn(b"<td>departure</td>", response.data)

    def test_master_schedule_list_sorts_existing_rows_by_schedule_time(self):
        self._add_master(
            flight_number="ARRLATE",
            mission_type="arrival",
            origin="SDF",
            destination="RFD",
            planned_time_local=time(3, 30),
            sort_name="night",
        )
        self._add_master(
            flight_number="ARREARLY",
            mission_type="arrival",
            origin="ONT",
            destination="RFD",
            planned_time_local=time(1, 10),
            sort_name="day",
        )
        self._add_master(
            flight_number="DEPLATE",
            destination="SDF",
            planned_time_local=time(5, 30),
            sort_name="night",
        )
        self._add_master(
            flight_number="DEPEARLY",
            destination="ONT",
            planned_time_local=time(2, 45),
            sort_name="day",
        )
        db.session.commit()

        response = self.client.get("/motherbrain/master-schedule")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertLess(html.index("ARREARLY"), html.index("ARRLATE"))
        self.assertLess(html.index("DEPEARLY"), html.index("DEPLATE"))

    def test_night_sort_time_key_places_after_midnight_times_after_late_night(self):
        self.assertLess(
            night_sort_time_key(time(23, 34), "night"),
            night_sort_time_key(time(0, 43), "night"),
        )
        self.assertLess(
            night_sort_time_key(time(0, 43), "day"),
            night_sort_time_key(time(23, 34), "day"),
        )

    def test_night_sort_generation_rolls_post_midnight_missions_to_next_local_date(self):
        self._add_master(
            flight_number="ARR0005",
            mission_type="arrival",
            origin="SDF",
            planned_time_local=time(0, 5),
            active_days="thursday",
        )
        self._add_master(
            flight_number="DEP0054",
            mission_type="departure",
            destination="MEM",
            planned_time_local=time(0, 54),
            active_days="thursday",
        )
        db.session.commit()

        operation = generate_sort_date_operation_from_master(
            date(2026, 7, 2),
            "RFD",
            "night",
        )
        missions = {
            mission.flight_number: mission
            for mission in SortDateMission.query.filter_by(
                sort_date_operation_id=operation.id,
            ).all()
        }

        self.assertEqual(
            missions["ARR0005"].planned_datetime_local,
            datetime(2026, 7, 3, 0, 5),
        )
        self.assertEqual(
            missions["ARR0005"].planned_datetime_utc,
            datetime(2026, 7, 3, 5, 5),
        )
        self.assertEqual(
            missions["DEP0054"].planned_datetime_local,
            datetime(2026, 7, 3, 0, 54),
        )
        self.assertEqual(
            missions["DEP0054"].planned_datetime_utc,
            datetime(2026, 7, 3, 5, 54),
        )

    def test_master_schedule_night_sort_orders_late_night_before_after_midnight(self):
        self._add_master(
            flight_number="NITE0043",
            mission_type="arrival",
            origin="SDF",
            destination="RFD",
            planned_time_local=time(0, 43),
            sort_name="night",
        )
        self._add_master(
            flight_number="NITE2334",
            mission_type="arrival",
            origin="ONT",
            destination="RFD",
            planned_time_local=time(23, 34),
            sort_name="night",
        )
        db.session.commit()

        response = self.client.get("/motherbrain/master-schedule")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertLess(html.index("NITE2334"), html.index("NITE0043"))

    def test_departure_board_night_sort_orders_late_night_before_after_midnight(self):
        operation = self._operation(sort_name="night")
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="departure",
                flight_number="DEP0043",
                planned_datetime_local=datetime(2026, 6, 2, 0, 43),
                planned_datetime_utc=datetime(2026, 6, 2, 5, 43),
            )
        )
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="departure",
                flight_number="DEP2334",
                planned_datetime_local=datetime(2026, 6, 1, 23, 34),
                planned_datetime_utc=datetime(2026, 6, 2, 4, 34),
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertLess(html.index("DEP2334"), html.index("DEP0043"))

    def test_revised_eta_reorders_board_and_planning_among_scheduled_arrivals(self):
        operation = self._operation(sort_date=date(2026, 12, 7))
        revised = self._mission(
            operation, "arrival", "UPS1387", origin="MEM", assigned_tail_number="N468UP",
            arrival_status="en_route", eta_source="alp",
            planned_datetime_local=datetime(2026, 12, 8, 0, 11),
            planned_datetime_utc=datetime(2026, 12, 8, 6, 11),
            eta_datetime_utc=datetime(2026, 12, 8, 5, 52),
        )
        db.session.add_all([operation, revised])
        for flight, hour, minute in (("EARLY", 23, 57), ("CENTRE", 0, 22), ("LATER", 1, 5)):
            local = datetime(2026, 12, 7 if hour == 23 else 8, hour, minute)
            db.session.add(self._mission(
                operation, "arrival", flight, planned_datetime_local=local,
                planned_datetime_utc=local + timedelta(hours=6),
            ))
        db.session.commit()

        def check_order(order, clock, delta):
            for path in ("arrivals", "alp/arrival"):
                with self.subTest(path=path, clock=clock):
                    response = self.client.get(f"/motherbrain/operations/{operation.id}/{path}")
                    self.assertEqual(response.status_code, 200)
                    html = response.get_data(as_text=True)
                    self.assertIn(clock, html)
                    if path == "arrivals":
                        self.assertIn(delta, html)
                    positions = [html.index(">" + flight + "<") for flight in order]
                    self.assertEqual(positions, sorted(positions))

        check_order(["UPS1387", "EARLY", "CENTRE", "LATER"], "23:52", "-19")
        revised.eta_datetime_utc = datetime(2026, 12, 8, 6, 43)
        db.session.commit()
        check_order(["EARLY", "CENTRE", "UPS1387", "LATER"], "00:43", "+32")

    def test_arrival_board_night_sort_orders_late_night_before_after_midnight(self):
        operation = self._operation(sort_name="night")
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="ARR0043",
                planned_datetime_local=datetime(2026, 6, 2, 0, 43),
                planned_datetime_utc=datetime(2026, 6, 2, 5, 43),
            )
        )
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="ARR2334",
                planned_datetime_local=datetime(2026, 6, 1, 23, 34),
                planned_datetime_utc=datetime(2026, 6, 2, 4, 34),
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertLess(html.index("ARR2334"), html.index("ARR0043"))

    def test_master_schedule_board_save_updates_existing_and_creates_new_row(self):
        existing = self._add_master(
            flight_number="DEPOLD",
            destination="SDF",
            active_days="monday,tuesday",
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "departure",
                "row_indexes": ["departure_0", "departure_new"],
                "row_departure_0_id": str(existing.id),
                "row_departure_0_mission_type": "departure",
                "row_departure_0_sort_name": "night",
                "row_departure_0_active": "1",
                "row_departure_0_active_days": ["monday", "tuesday"],
                "row_departure_0_flight_number": "depold",
                "row_departure_0_aircraft_type": "757",
                "row_departure_0_origin": "RFD",
                "row_departure_0_destination": "ont",
                "row_departure_0_planned_time_local": "03:15",
                "row_departure_0_pure_pull_time_local": "01:10",
                "row_departure_0_mix_pull_time_local": "01:40",
                "row_departure_new_id": "",
                "row_departure_new_mission_type": "departure",
                "row_departure_new_sort_name": "night",
                "row_departure_new_active": "1",
                "row_departure_new_active_days": ["monday", "tuesday"],
                "row_departure_new_flight_number": "depnew",
                "row_departure_new_aircraft_type": "747",
                "row_departure_new_origin": "RFD",
                "row_departure_new_destination": "sdf",
                "row_departure_new_planned_time_local": "04:20",
                "row_departure_new_pure_pull_time_local": "02:10",
                "row_departure_new_mix_pull_time_local": "02:40",
            },
            follow_redirects=False,
        )

        updated = db.session.get(MasterFlightSchedule, existing.id)
        created = MasterFlightSchedule.query.filter_by(flight_number="DEPNEW").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated.flight_number, "DEPOLD")
        self.assertEqual(updated.destination, "ONT")
        self.assertEqual(updated.aircraft_type, "757")
        self.assertEqual(updated.planned_time_local, time(3, 15))
        self.assertEqual(updated.pure_pull_time_local, time(1, 10))
        self.assertIsNotNone(created)
        self.assertEqual(created.origin, "RFD")
        self.assertEqual(created.destination, "SDF")
        self.assertEqual(created.aircraft_type, "747")
        self.assertEqual(created.planned_time_local, time(4, 20))
        self.assertEqual(created.mix_pull_time_local, time(2, 40))

    def test_master_schedule_board_autosave_json_updates_and_skips_incomplete_add_row(self):
        existing = self._add_master(
            flight_number="ARROLD",
            mission_type="arrival",
            origin="SDF",
            destination="RFD",
            active_days="monday,tuesday",
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "arrival",
                "row_indexes": ["arrival_0", "arrival_new"],
                "row_arrival_0_id": str(existing.id),
                "row_arrival_0_mission_type": "arrival",
                "row_arrival_0_sort_name": "night",
                "row_arrival_0_active": "1",
                "row_arrival_0_active_days": ["monday", "tuesday"],
                "row_arrival_0_flight_number": "arrold",
                "row_arrival_0_aircraft_type": "A300",
                "row_arrival_0_origin": "ont",
                "row_arrival_0_destination": "RFD",
                "row_arrival_0_planned_time_local": "03:15",
                "row_arrival_new_id": "",
                "row_arrival_new_mission_type": "arrival",
                "row_arrival_new_sort_name": "night",
                "row_arrival_new_active": "1",
                "row_arrival_new_active_days": ["monday", "tuesday"],
                "row_arrival_new_flight_number": "partial",
                "row_arrival_new_aircraft_type": "767",
                "row_arrival_new_origin": "",
                "row_arrival_new_destination": "RFD",
                "row_arrival_new_planned_time_local": "04:20",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        updated = db.session.get(MasterFlightSchedule, existing.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["updated"], 1)
        self.assertEqual(response.get_json()["created"], 0)
        self.assertEqual(updated.origin, "ONT")
        self.assertEqual(updated.aircraft_type, "A300")
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="PARTIAL").first())

    def test_master_schedule_departure_add_row_accepts_blank_wave_and_pull_times(self):
        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "departure",
                "master_save_row": "departure_new",
                "row_indexes": ["departure_new"],
                "row_departure_new_id": "",
                "row_departure_new_mission_type": "departure",
                "row_departure_new_sort_name": "night",
                "row_departure_new_active": "1",
                "row_departure_new_active_days": ["monday", "tuesday"],
                "row_departure_new_flight_number": "depprt",
                "row_departure_new_aircraft_type": "757",
                "row_departure_new_origin": "RFD",
                "row_departure_new_destination": "sdf",
                "row_departure_new_planned_time_local": "04:20",
                "row_departure_new_wave": "",
                "row_departure_new_pure_pull_time_local": "",
                "row_departure_new_mix_pull_time_local": "",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        created = MasterFlightSchedule.query.filter_by(flight_number="DEPPRT").first()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["created"], 1)
        self.assertIsNotNone(created)
        self.assertEqual(created.aircraft_type, "757")
        self.assertEqual(created.destination, "SDF")
        self.assertEqual(created.planned_time_local, time(4, 20))
        self.assertIsNone(created.wave)
        self.assertIsNone(created.pure_pull_time_local)
        self.assertIsNone(created.mix_pull_time_local)

    def test_master_schedule_departure_add_row_rejects_each_missing_required_field(self):
        required_fields = (
            "flight_number",
            "destination",
            "aircraft_type",
            "planned_time_local",
        )
        for missing_field in required_fields:
            with self.subTest(missing_field=missing_field):
                values = {
                    "flight_number": "DEPREQ",
                    "aircraft_type": "757",
                    "destination": "SDF",
                    "planned_time_local": "04:20",
                }
                values[missing_field] = ""
                response = self.client.post(
                    "/motherbrain/master-schedule",
                    data={
                        "board_mission_type": "departure",
                        "master_save_row": "departure_new",
                        "row_indexes": ["departure_new"],
                        "row_departure_new_id": "",
                        "row_departure_new_mission_type": "departure",
                        "row_departure_new_sort_name": "night",
                        "row_departure_new_active": "1",
                        "row_departure_new_active_days": ["monday", "tuesday"],
                        "row_departure_new_origin": "RFD",
                        "row_departure_new_wave": "",
                        "row_departure_new_pure_pull_time_local": "",
                        "row_departure_new_mix_pull_time_local": "",
                        **{
                            f"row_departure_new_{field}": value
                            for field, value in values.items()
                        },
                    },
                    headers={"Accept": "application/json", "X-Requested-With": "fetch"},
                )

                payload = response.get_json()
                self.assertEqual(response.status_code, 400)
                self.assertFalse(payload["ok"])
                self.assertIn("Complete all required fields", payload["message"])
                self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="DEPREQ").first())

    def test_master_schedule_existing_departure_autosave_does_not_create_unsaved_add_row(self):
        existing = self._add_master(
            flight_number="DEPAUTO",
            destination="SDF",
            active_days="monday,tuesday",
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "departure",
                "row_indexes": ["departure_0", "departure_new0"],
                "row_departure_0_id": str(existing.id),
                "row_departure_0_mission_type": "departure",
                "row_departure_0_sort_name": "night",
                "row_departure_0_active": "1",
                "row_departure_0_active_days": ["monday", "tuesday"],
                "row_departure_0_flight_number": "depauto",
                "row_departure_0_aircraft_type": "757",
                "row_departure_0_origin": "RFD",
                "row_departure_0_destination": "ont",
                "row_departure_0_planned_time_local_hour": "3",
                "row_departure_0_planned_time_local_minute": "15",
                "row_departure_0_pure_pull_time_local_hour": "1",
                "row_departure_0_pure_pull_time_local_minute": "10",
                "row_departure_0_mix_pull_time_local_hour": "1",
                "row_departure_0_mix_pull_time_local_minute": "40",
                "row_departure_new0_id": "",
                "row_departure_new0_mission_type": "departure",
                "row_departure_new0_sort_name": "night",
                "row_departure_new0_active": "1",
                "row_departure_new0_active_days": ["monday", "tuesday"],
                "row_departure_new0_flight_number": "unsaved",
                "row_departure_new0_aircraft_type": "",
                "row_departure_new0_origin": "RFD",
                "row_departure_new0_destination": "sdf",
                "row_departure_new0_planned_time_local_hour": "4",
                "row_departure_new0_planned_time_local_minute": "20",
                "row_departure_new0_pure_pull_time_local_hour": "2",
                "row_departure_new0_pure_pull_time_local_minute": "10",
                "row_departure_new0_mix_pull_time_local_hour": "2",
                "row_departure_new0_mix_pull_time_local_minute": "40",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        updated = db.session.get(MasterFlightSchedule, existing.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["updated"], 1)
        self.assertEqual(response.get_json()["created"], 0)
        self.assertEqual(updated.destination, "ONT")
        self.assertEqual(updated.aircraft_type, "757")
        self.assertEqual(updated.planned_time_local, time(3, 15))
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="UNSAVED").first())

    def test_master_schedule_board_save_creates_multiple_dynamic_add_rows(self):
        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "arrival",
                "row_indexes": ["arrival_new0", "arrival_new1"],
                "row_arrival_new0_id": "",
                "row_arrival_new0_mission_type": "arrival",
                "row_arrival_new0_sort_name": "night",
                "row_arrival_new0_active": "1",
                "row_arrival_new0_active_days": ["monday", "tuesday"],
                "row_arrival_new0_flight_number": "arr100",
                "row_arrival_new0_aircraft_type": "",
                "row_arrival_new0_origin": "sdf",
                "row_arrival_new0_destination": "RFD",
                "row_arrival_new0_planned_time_local": "01:15",
                "row_arrival_new1_id": "",
                "row_arrival_new1_mission_type": "arrival",
                "row_arrival_new1_sort_name": "night",
                "row_arrival_new1_active": "1",
                "row_arrival_new1_active_days": ["monday", "tuesday"],
                "row_arrival_new1_flight_number": "arr101",
                "row_arrival_new1_aircraft_type": "A300",
                "row_arrival_new1_origin": "ont",
                "row_arrival_new1_destination": "RFD",
                "row_arrival_new1_planned_time_local": "02:25",
            },
            follow_redirects=False,
        )

        created = MasterFlightSchedule.query.order_by(
            MasterFlightSchedule.flight_number
        ).all()
        self.assertEqual(response.status_code, 302)
        self.assertEqual([row.flight_number for row in created], ["ARR100", "ARR101"])
        self.assertEqual(created[0].origin, "SDF")
        self.assertIsNone(created[0].aircraft_type)
        self.assertEqual(created[1].aircraft_type, "A300")

    def test_master_schedule_new_arrival_row_save_button_saves_and_reloads(self):
        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "arrival",
                "master_save_row": "arrival_new0",
                "row_indexes": ["arrival_new0"],
                "row_arrival_new0_id": "",
                "row_arrival_new0_mission_type": "arrival",
                "row_arrival_new0_sort_name": "night",
                "row_arrival_new0_active": "1",
                "row_arrival_new0_active_days": ["monday", "tuesday"],
                "row_arrival_new0_flight_number": "arrsave",
                "row_arrival_new0_aircraft_type": "",
                "row_arrival_new0_origin": "sdf",
                "row_arrival_new0_destination": "RFD",
                "row_arrival_new0_planned_time_local_hour": "1",
                "row_arrival_new0_planned_time_local_minute": "5",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )
        reload_response = self.client.get("/motherbrain/master-schedule")

        created = MasterFlightSchedule.query.filter_by(flight_number="ARRSAVE").first()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["created"], 1)
        self.assertIsNotNone(created)
        self.assertEqual(created.origin, "SDF")
        self.assertEqual(created.destination, "RFD")
        self.assertIsNone(created.wave)
        self.assertEqual(created.planned_time_local, time(1, 5))
        self.assertIn(b"ARRSAVE", reload_response.data)

    def test_master_schedule_new_arrival_allows_same_origin_with_different_flight(self):
        existing = self._add_master(
            flight_number="ARRSDF1",
            mission_type="arrival",
            origin="SDF",
            destination="RFD",
            planned_time_local=time(0, 30),
            active_days="monday,tuesday",
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "arrival",
                "master_save_row": "arrival_new0",
                "row_indexes": ["arrival_0", "arrival_new0"],
                "row_arrival_0_id": str(existing.id),
                "row_arrival_0_mission_type": "arrival",
                "row_arrival_0_sort_name": "night",
                "row_arrival_0_active": "1",
                "row_arrival_0_active_days": ["monday", "tuesday"],
                "row_arrival_0_flight_number": "arrsdf1",
                "row_arrival_0_aircraft_type": "",
                "row_arrival_0_origin": "sdf",
                "row_arrival_0_destination": "RFD",
                "row_arrival_0_planned_time_local_hour": "0",
                "row_arrival_0_planned_time_local_minute": "30",
                "row_arrival_0_wave": "1",
                "row_arrival_new0_id": "",
                "row_arrival_new0_mission_type": "arrival",
                "row_arrival_new0_sort_name": "night",
                "row_arrival_new0_active": "1",
                "row_arrival_new0_active_days": ["monday", "tuesday"],
                "row_arrival_new0_flight_number": "arrsdf2",
                "row_arrival_new0_aircraft_type": "",
                "row_arrival_new0_origin": "sdf",
                "row_arrival_new0_destination": "RFD",
                "row_arrival_new0_planned_time_local_hour": "1",
                "row_arrival_new0_planned_time_local_minute": "5",
                "row_arrival_new0_wave": "1",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        created = MasterFlightSchedule.query.filter_by(flight_number="ARRSDF2").first()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["created"], 1)
        self.assertEqual(response.get_json()["updated"], 1)
        self.assertIsNotNone(created)
        self.assertEqual(created.origin, "SDF")
        self.assertEqual(created.planned_time_local, time(1, 5))

    def test_master_schedule_new_departure_row_save_button_saves_and_reloads(self):
        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "departure",
                "master_save_row": "departure_new0",
                "row_indexes": ["departure_new0"],
                "row_departure_new0_id": "",
                "row_departure_new0_mission_type": "departure",
                "row_departure_new0_sort_name": "night",
                "row_departure_new0_active": "1",
                "row_departure_new0_active_days": ["monday", "tuesday"],
                "row_departure_new0_flight_number": "depsave",
                "row_departure_new0_aircraft_type": "757",
                "row_departure_new0_origin": "RFD",
                "row_departure_new0_destination": "ont",
                "row_departure_new0_planned_time_local_hour": "4",
                "row_departure_new0_planned_time_local_minute": "20",
                "row_departure_new0_wave": "2",
                "row_departure_new0_pure_pull_time_local_hour": "2",
                "row_departure_new0_pure_pull_time_local_minute": "10",
                "row_departure_new0_mix_pull_time_local_hour": "2",
                "row_departure_new0_mix_pull_time_local_minute": "40",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )
        reload_response = self.client.get("/motherbrain/master-schedule")

        created = MasterFlightSchedule.query.filter_by(flight_number="DEPSAVE").first()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["created"], 1)
        self.assertIsNotNone(created)
        self.assertEqual(created.destination, "ONT")
        self.assertEqual(created.aircraft_type, "757")
        self.assertEqual(created.wave, "2")
        self.assertEqual(created.planned_time_local, time(4, 20))
        self.assertEqual(created.pure_pull_time_local, time(2, 10))
        self.assertEqual(created.mix_pull_time_local, time(2, 40))
        self.assertIn(b"DEPSAVE", reload_response.data)

    def test_master_schedule_existing_departure_edit_allows_blank_optional_fields(self):
        master = self._add_master(
            flight_number="DEPLEG1",
            aircraft_type="",
            wave=None,
            pure_pull_time_local=None,
            mix_pull_time_local=None,
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/master-schedule/{master.id}/edit",
            data=self._master_schedule_form_data(
                flight_number="DEPLEG1",
                aircraft_type="",
                destination="ONT",
                wave="",
                pure_pull_time_local="",
                mix_pull_time_local="",
            ),
            follow_redirects=False,
        )

        updated = db.session.get(MasterFlightSchedule, master.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated.destination, "ONT")
        self.assertIsNone(updated.aircraft_type)
        self.assertIsNone(updated.wave)
        self.assertIsNone(updated.pure_pull_time_local)
        self.assertIsNone(updated.mix_pull_time_local)

    def test_current_sort_master_lifecycle_preserves_ids_and_evidence(self):
        # At 01:00 Tuesday the ongoing Night Sort still owns Monday's departures.
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 11, 24, 1)
        self._set_sort_window("night", time(21), time(5))
        operation = self._operation(sort_date=date(2026, 11, 23))
        history = self._operation(sort_date=date(2026, 11, 16))
        db.session.add_all([operation, history])
        db.session.commit()
        def save(number, days, planned, master=None):
            data = self._master_schedule_form_data(flight_number=number, destination="EWR",
                                                  active_days=days, planned_time_local=planned)
            url = f"/motherbrain/master-schedule/{master.id}/edit" if master else "/motherbrain/master-schedule/new"
            response = self.client.post(url, data=data)
            self.assertEqual(response.status_code, 302, response.data[:300])
        save("UPS101", ["monday"], "23:50")
        save("UPS202", ["monday", "tuesday"], "00:15")
        save("UPS303", ["tuesday"], "01:00")
        def active():
            return {m.flight_number: (m.id, m.display_destination) for m in operation.missions if not m.master_retirement}
        first, second = sorted(operation.missions, key=lambda m: m.flight_number)
        first_id, second_id = first.id, second.id
        self.assertEqual(active(), {"UPS101": (first_id, "1st EWR"), "UPS202": (second_id, "2nd EWR")})
        first.assigned_tail_number, second.assigned_tail_number = "N101UP", "N202UP"
        first.fuel_completed_at_utc = datetime(2026, 11, 24, 5)
        first.fuel_status = "complete"
        first.actual_pure_pull_time_local = time(23, 30)
        first.departure_status = "ramp_load_complete"
        db.session.commit()
        master = first.master_flight_schedule
        url = f"/motherbrain/master-schedule/{master.id}/toggle-active"
        old_version = master.updated_at.isoformat()
        for _ in range(2):
            save("UPS101", ["monday"], "02:30", master)
        self.assertEqual(active()["UPS101"], (first_id, "2nd EWR"))
        response = self.client.post(url, data={"desired_active": "0", f"version_{master.id}": old_version},
                                    headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 409)
        save("UPS101", ["tuesday"], "02:30", master)
        self.assertEqual(active(), {"UPS202": (second_id, "EWR")})
        save("UPS101", ["monday"], "02:30", master)
        self.assertEqual(first.departure_status, "ramp_load_complete")
        from app.models import NeoSubZeroDepartureDeiceEvent
        event = NeoSubZeroDepartureDeiceEvent(sort_date_operation_id=operation.id, sort_date_mission_id=first_id,
                                              tail_number=first.assigned_tail_number, status="cleared", radio_state="pending")
        db.session.add(event)
        db.session.commit()
        blocked = self.client.post(url, data={"desired_active": "0"})
        self.assertEqual(blocked.status_code, 409)
        self.assertTrue(master.active)
        self.assertIsNone(first.master_retirement)
        event.radio_state = "complete"
        event.radio_completed_at_utc = datetime(2026, 11, 24, 6, 20)
        event.radio_completed_by_user_id = User.query.first().id
        db.session.commit()
        self.assertEqual(self.client.post(url, data={"desired_active": "0"}).status_code, 302)
        self.assertFalse(master.active)
        self.assertEqual(first.departure_status, "cancelled")
        row = self._master_schedule_form_data(flight_number="UPS101", destination="EWR",
                                              active_days=["monday"], planned_time_local="03:30")
        post = {"board_mission_type": "departure", "row_indexes": "A", "row_A_id": str(master.id),
                **{"row_A_" + key: value for key, value in row.items()}}
        result = self.client.post("/motherbrain/master-schedule", data=post, headers={"Accept":"application/json"})
        self.assertEqual(result.status_code, 200, result.data[:300])
        self.assertFalse(master.active)
        self.assertEqual(first.planned_datetime_local.hour, 2)
        self.assertEqual(self.client.post(url, data={"desired_active": "1"}).status_code, 302)
        self.assertEqual(first.planned_datetime_local, datetime(2026, 11, 24, 3, 30))
        self.assertEqual(active()["UPS101"], (first_id, "2nd EWR"))
        self.assertEqual(self.client.post(f"/motherbrain/master-schedule/{master.id}/delete").status_code, 302)
        self.assertEqual(first.master_flight_schedule_id, master.id)
        self.assertEqual(self.client.post(f"/motherbrain/operations/{operation.id}/missions/{first_id}/delete").status_code, 409)
        self.assertEqual((first.assigned_tail_number, first.actual_pure_pull_time_local, first.fuel_status),
                         ("N101UP", time(23, 30), "complete"))
        self.assertEqual(second.assigned_tail_number, "N202UP")
        self.assertEqual(active(), {"UPS202": (second_id, "EWR")})
        self.assertEqual(history.missions, [])

    def test_master_schedule_time_edit_rejects_manual_override_atomically(self):
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(
            2026,
            6,
            1,
            23,
            0,
        )
        self._set_sort_window("night", time(22, 0), time(4, 0))
        master = self._add_master(
            gateway_id=self.rfd_gateway.id,
            flight_number="DEPTIME",
            destination="ONT",
            active_days="monday,tuesday",
            planned_time_local=time(3, 0),
            pure_pull_time_local=time(2, 0),
            mix_pull_time_local=time(2, 30),
        )
        db.session.flush()
        operation = self._operation(sort_date=date(2026, 6, 1), window_minutes=10)
        db.session.add(operation)
        db.session.flush()
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="DEPTIME",
            mission_source="master",
            master_flight_schedule_id=master.id,
            destination="ONT",
            planned_datetime_local=datetime(2026, 6, 2, 3, 15),
            planned_datetime_utc=datetime(2026, 6, 2, 8, 15),
            planned_source="manual",
            pure_pull_time_local=time(2, 15),
            mix_pull_time_local=time(2, 45),
            pull_time_source="manual",
            actual_pure_pull_time_local=time(2, 16),
            actual_mix_pull_time_local=time(2, 46),
            actual_block_out_datetime_utc=datetime(2026, 6, 2, 8, 20),
            actual_block_out_source="manual",
            assigned_tail_number="N123UP",
            tail_source="manual",
            departure_status="ramp_load_complete",
            planned_fuel_load=42000,
            fuel_status="assigned",
        )
        db.session.add(mission)
        db.session.flush()
        parking = SortDateParkingAssignment(
            sort_date_operation_id=operation.id,
            tail_number="N123UP",
            ramp_code="A",
            position_code="A01",
            lane_number=1,
        )
        db.session.add(parking)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/master-schedule/{master.id}/edit",
            data=self._master_schedule_form_data(
                flight_number="DEPTIME",
                destination="ONT",
                planned_time_local="03:30",
                pure_pull_time_local="02:30",
                mix_pull_time_local="03:00",
            ),
            follow_redirects=False,
        )

        db.session.expire_all()
        updated = db.session.get(SortDateMission, mission.id)
        self.assertEqual(response.status_code, 409)
        self.assertIn(b"override", response.data)
        self.assertEqual(master.planned_time_local, time(3))
        self.assertEqual(updated.planned_datetime_local, datetime(2026, 6, 2, 3, 15))
        self.assertEqual(updated.planned_datetime_utc, datetime(2026, 6, 2, 8, 15))
        self.assertEqual(updated.planned_source, "manual")
        self.assertEqual(updated.pure_pull_time_local, time(2, 15))
        self.assertEqual(updated.mix_pull_time_local, time(2, 45))
        self.assertEqual(updated.pull_time_source, "manual")
        self.assertEqual(updated.actual_pure_pull_time_local, time(2, 16))
        self.assertEqual(updated.actual_mix_pull_time_local, time(2, 46))
        self.assertEqual(
            updated.actual_block_out_datetime_utc,
            datetime(2026, 6, 2, 8, 20),
        )
        self.assertEqual(updated.actual_block_out_source, "manual")
        self.assertEqual(updated.assigned_tail_number, "N123UP")
        self.assertEqual(updated.tail_source, "manual")
        self.assertEqual(updated.departure_status, "ramp_load_complete")
        self.assertEqual(updated.planned_fuel_load, 42000)
        self.assertEqual(updated.fuel_status, "assigned")
        self.assertEqual(
            db.session.get(SortDateParkingAssignment, parking.id).position_code,
            "A01",
        )
        timing = mission_display_timing_data(updated, operation)
        self.assertEqual(
            timing["adjusted_planned_departure_time"],
            datetime(2026, 6, 2, 3, 25),
        )
        self.assertEqual(timing["adjusted_pure_pull_time"], time(2, 25))
        self.assertEqual(timing["adjusted_mix_pull_time"], time(2, 55))

    def test_master_schedule_explicit_new_row_save_rejects_invalid_partial_row(self):
        response = self.client.post(
            "/motherbrain/master-schedule",
            data={
                "board_mission_type": "arrival",
                "master_save_row": "arrival_new0",
                "row_indexes": ["arrival_new0"],
                "row_arrival_new0_id": "",
                "row_arrival_new0_mission_type": "arrival",
                "row_arrival_new0_sort_name": "night",
                "row_arrival_new0_active": "1",
                "row_arrival_new0_active_days": ["monday", "tuesday"],
                "row_arrival_new0_flight_number": "badadd",
                "row_arrival_new0_aircraft_type": "",
                "row_arrival_new0_origin": "",
                "row_arrival_new0_destination": "RFD",
                "row_arrival_new0_planned_time_local_hour": "1",
                "row_arrival_new0_planned_time_local_minute": "5",
            },
            headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        )

        payload = response.get_json()
        self.assertEqual(response.status_code, 400)
        self.assertFalse(payload["ok"])
        self.assertIn("Complete all required fields", payload["message"])
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="BADADD").first())

    def test_master_schedule_form_uses_limited_sort_dropdown_and_capitalized_missions(self):
        response = self.client.get("/motherbrain/master-schedule/new")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<form class="master-schedule-single-form"', response.data)
        self.assertIn(b'data-master-mode="arrival"', response.data)
        self.assertIn(b'data-master-mode="departure"', response.data)
        self.assertIn(b'<select name="row_0_sort_name">', response.data)
        self.assertIn(b'<select name="row_0_aircraft_type">', response.data)
        self.assertNotIn(b'name="sort_name" value=', response.data)
        for value, label in (
            (b"night", b"Night"),
            (b"twilight", b"Twilight"),
            (b"day", b"Day"),
            (b"sunrise", b"Sunrise"),
        ):
            self.assertIn(b'<option value="' + value + b'"', response.data)
            self.assertIn(b">" + label + b"</option>", response.data)
        self.assertIn(b">ARRIVAL</a>", response.data)
        self.assertIn(b">DEPARTURE</a>", response.data)
        for aircraft_type in (b"A300", b"747", b"757", b"767", b"Other"):
            self.assertIn(b'<option value="' + aircraft_type + b'"', response.data)
        self.assertNotIn(b">arrival</option>", response.data)
        self.assertNotIn(b">departure</option>", response.data)

    def test_add_master_schedule_arrival_mode_does_not_render_pull_time_fields(self):
        response = self.client.get("/motherbrain/master-schedule/new?mission_type=arrival")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-master-mode="arrival" aria-selected="true"', html)
        self.assertIn(">STA</span>", html)
        self.assertIn(b"SAVE ARRIVAL", response.data)
        self.assertIn('<select name="row_0_sort_name">', html)
        self.assertIn(b">SORT</span>", response.data)
        self.assertIn(b">ORIGIN</span>", response.data)
        self.assertNotIn(b">DESTINATION</span>", response.data)
        self.assertNotIn(b">STD</span>", response.data)
        self.assertNotIn(b"PURE PULL", response.data)
        self.assertNotIn(b"MIX PULL", response.data)
        self.assertNotIn(b"pure_pull_time_local_hour", response.data)
        self.assertNotIn(b"mix_pull_time_local_hour", response.data)

    def test_master_schedule_arrival_mode_hides_pull_time_fields(self):
        master = self._add_master(
            mission_type="arrival",
            flight_number="ARRMODE",
            origin="SDF",
            destination="RFD",
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/master-schedule/{master.id}/edit")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn(">STA</span>", html)
        self.assertIn(b"SAVE ARRIVAL", response.data)
        self.assertIn('type="hidden" name="row_0_mission_type" value="arrival"', html)
        self.assertIn('type="hidden" name="row_0_sort_name" value="night"', html)
        self.assertNotIn('data-master-mode="arrival"', html)
        self.assertNotIn('data-master-mode="departure"', html)
        self.assertNotIn('<select name="row_0_sort_name">', html)
        self.assertNotIn(b">SORT</span>", response.data)
        self.assertIn(b">ORIGIN</span>", response.data)
        self.assertNotIn(b">DESTINATION</span>", response.data)
        self.assertNotIn(b">STD</span>", response.data)
        self.assertNotIn(b"PURE PULL", response.data)
        self.assertNotIn(b"MIX PULL", response.data)
        self.assertNotIn(b"pure_pull_time_local_hour", response.data)
        self.assertNotIn(b"mix_pull_time_local_hour", response.data)

    def test_master_schedule_departure_mode_shows_pull_time_fields(self):
        response = self.client.get("/motherbrain/master-schedule/new")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-master-mode="departure" aria-selected="true"', html)
        self.assertIn(">STD</span>", html)
        self.assertIn(b"SAVE DEPARTURE", response.data)
        self.assertIn(b">DESTINATION</span>", response.data)
        self.assertNotIn(b">ORIGIN</span>", response.data)
        self.assertNotIn(b">STA</span>", response.data)
        self.assertEqual(html.count('class="master-pull-field" data-departure-only'), 2)
        self.assertNotIn("data-departure-only hidden", html)
        self.assertIn(b"PURE PULL", response.data)
        self.assertIn(b"MIX PULL", response.data)

    def test_rfd_master_schedule_airport_defaults_use_current_gateway(self):
        arrival = self.client.get("/motherbrain/master-schedule/new?mission_type=arrival")
        departure = self.client.get("/motherbrain/master-schedule/new?mission_type=departure")
        arrival_html = arrival.data.decode()
        departure_html = departure.data.decode()

        self.assertEqual(arrival.status_code, 200)
        self.assertIn('type="hidden" name="row_0_destination"', arrival_html)
        self.assertIn('value="RFD"', arrival_html)
        self.assertIn('name="row_0_origin"', arrival_html)
        self.assertNotIn('readonly aria-readonly="true"', arrival_html)
        self.assertEqual(departure.status_code, 200)
        self.assertIn('type="hidden" name="row_0_origin"', departure_html)
        self.assertIn('value="RFD"', departure_html)
        self.assertIn('name="row_0_destination"', departure_html)
        self.assertNotIn('readonly aria-readonly="true"', departure_html)

    def test_master_schedule_create_defaults_home_airport_from_current_gateway(self):
        arrival = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                mission_type="arrival",
                flight_number="ARRDEF",
                origin="SDF",
                destination="",
            ),
            follow_redirects=False,
        )
        departure = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="DEPDEF",
                origin="",
                destination="SDF",
            ),
            follow_redirects=False,
        )

        arrival_master = MasterFlightSchedule.query.filter_by(flight_number="ARRDEF").first()
        departure_master = MasterFlightSchedule.query.filter_by(flight_number="DEPDEF").first()
        self.assertEqual(arrival.status_code, 302)
        self.assertEqual(departure.status_code, 302)
        self.assertEqual(arrival_master.destination, "RFD")
        self.assertEqual(departure_master.origin, "RFD")
        self.assertEqual(arrival_master.gateway_id, self.rfd_gateway.id)
        self.assertEqual(departure_master.gateway_id, self.rfd_gateway.id)

    def test_bulk_create_master_schedule_rows(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._bulk_master_schedule_form_data(
                {
                    "flight_number": "BULK001",
                    "origin": "rfd",
                    "destination": "sdf",
                    "planned_time_local": "01:10",
                    "pure_pull_time_local": "00:40",
                },
                {
                    "mission_type": "arrival",
                    "flight_number": "BULK002",
                    "origin": "sdf",
                    "destination": "rfd",
                    "planned_time_local": "03:20",
                    "pure_pull_time_local": "01:10",
                },
            ),
            follow_redirects=False,
        )

        departure = MasterFlightSchedule.query.filter_by(flight_number="BULK001").first()
        arrival = MasterFlightSchedule.query.filter_by(flight_number="BULK002").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/motherbrain/master-schedule")
        self.assertEqual(departure.origin, "RFD")
        self.assertEqual(departure.destination, "SDF")
        self.assertEqual(departure.pure_pull_time_local, time(0, 40))
        self.assertEqual(arrival.mission_type, "arrival")
        self.assertIsNone(arrival.pure_pull_time_local)

    def test_bulk_edit_master_schedule_rows(self):
        first = self._add_master(flight_number="EDITA1", active=True)
        second = self._add_master(
            flight_number="EDITA2",
            mission_type="arrival",
            origin="SDF",
            destination="RFD",
            active=True,
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/master-schedule/bulk-edit",
            data=self._bulk_master_schedule_form_data(
                {
                    "id": str(first.id),
                    "flight_number": "EDITA1",
                    "origin": "RFD",
                    "destination": "ONT",
                    "planned_time_local": "04:15",
                    "active_days": ["monday", "friday"],
                },
                {
                    "id": str(second.id),
                    "mission_type": "departure",
                    "flight_number": "EDITA2",
                    "origin": "RFD",
                    "destination": "SDF",
                    "planned_time_local": "05:20",
                },
            ),
            follow_redirects=False,
        )

        updated_first = db.session.get(MasterFlightSchedule, first.id)
        updated_second = db.session.get(MasterFlightSchedule, second.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated_first.destination, "ONT")
        self.assertEqual(updated_first.active_days, "monday,friday")
        self.assertEqual(updated_second.mission_type, "departure")

    def test_master_schedule_rejects_unknown_sort_name(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(sort_name="midnight"),
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Sort name must be Night, Twilight, Day, or Sunrise.", response.data)
        self.assertIsNone(MasterFlightSchedule.query.filter_by(sort_name="midnight").first())

    def test_master_schedule_rejects_flight_number_over_8_characters(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(flight_number="FLIGHT999"),
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Flight number must be 8 characters or fewer.", response.data)
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="FLIGHT999").first())

    def test_master_schedule_origin_destination_are_three_letters_and_save_uppercase(self):
        invalid = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(destination="SD1"),
        )
        valid = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="UP123",
                origin="rfd",
                destination="sdf",
            ),
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="UP123").first()
        self.assertEqual(invalid.status_code, 400)
        self.assertIn(b"Destination must be exactly 3 letters.", invalid.data)
        self.assertEqual(valid.status_code, 302)
        self.assertEqual(master.flight_number, "UP123")
        self.assertEqual(master.origin, "RFD")
        self.assertEqual(master.destination, "SDF")

    def test_new_master_schedule_departure_requires_valid_aircraft_type(self):
        valid = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="ACTYPE1",
                aircraft_type="Other",
            ),
            follow_redirects=False,
        )
        invalid = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="ACTYPE2",
                aircraft_type="A330",
            ),
        )
        missing = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="ACTYPE3",
                aircraft_type="",
            ),
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="ACTYPE1").first()
        self.assertEqual(valid.status_code, 302)
        self.assertEqual(master.aircraft_type, "Other")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(missing.status_code, 400)
        self.assertIn(b"AC Type is required for new departures.", missing.data)
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="ACTYPE3").first())
        self.assertIn(b"AC Type must be A300, 747, 757, 767, or Other.", invalid.data)
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="ACTYPE2").first())

    def test_master_schedule_flight_number_saves_uppercase(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(flight_number="up789"),
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(MasterFlightSchedule.query.filter_by(flight_number="UP789").first())

    def test_master_schedule_saves_arrival_wave_assignment(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                mission_type="arrival",
                flight_number="WAVE01",
                origin="SDF",
                destination="RFD",
                wave="2",
            ),
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="WAVE01").first()
        detail_response = self.client.get(f"/motherbrain/master-schedule/{master.id}")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.wave, "2")
        self.assertIn(b"WAVE", detail_response.data)
        self.assertIn(b">2</dd>", detail_response.data)

    def test_master_schedule_saves_departure_wave_assignment(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="WAVE02",
                wave="2",
            ),
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="WAVE02").first()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.wave, "2")

    def test_master_schedule_allows_blank_wave_assignment(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="WAVENULL",
                wave="",
            ),
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="WAVENULL").first()

        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(master)
        self.assertIsNone(master.wave)

    def test_master_schedule_rejects_invalid_wave_assignment(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="WAVE03",
                wave="3",
            ),
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Wave must be blank, 1, or 2.", response.data)
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="WAVE03").first())

    def test_master_schedule_time_fields_use_24_hour_format_and_save(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="TIME01",
                planned_time_local="23:45",
                pure_pull_time_local="20:10",
            ),
            follow_redirects=False,
        )
        form_response = self.client.get("/motherbrain/master-schedule/new")

        master = MasterFlightSchedule.query.filter_by(flight_number="TIME01").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.planned_time_local, time(23, 45))
        self.assertEqual(master.pure_pull_time_local, time(20, 10))
        self.assertIn(b'class="military-time-select"', form_response.data)
        self.assertIn(b'name="row_0_planned_time_local_hour"', form_response.data)
        self.assertIn(b'name="row_0_planned_time_local_minute"', form_response.data)
        self.assertIn(b'data-time-max="23"', form_response.data)
        self.assertIn(b'data-time-max="59"', form_response.data)
        self.assertIn(b'data-time-part="hour"', form_response.data)
        self.assertIn(b'data-time-part="minute"', form_response.data)
        self.assertIn(b'<script nonce="', form_response.data)
        self.assertIn(b"NeoAppsTimeInputs", form_response.data)
        self.assertIn(b'padStart(2, "0")', form_response.data)
        self.assertIn(b"minute.focus()", form_response.data)
        self.assertNotIn(b'<select name="row_0_planned_time_local_hour"', form_response.data)
        self.assertNotIn(b'type="time"', form_response.data)

    def test_master_schedule_split_time_fields_save_zero_padded_values(self):
        data = self._master_schedule_form_data(
            flight_number="PAD001",
            planned_time_local="",
            pure_pull_time_local="",
            mix_pull_time_local="",
        )
        data.update(
            {
                "planned_time_local_hour": "1",
                "planned_time_local_minute": "5",
                "pure_pull_time_local_hour": "0",
                "pure_pull_time_local_minute": "7",
                "mix_pull_time_local_hour": "4",
                "mix_pull_time_local_minute": "9",
            }
        )

        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=data,
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="PAD001").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.planned_time_local, time(1, 5))
        self.assertEqual(master.pure_pull_time_local, time(0, 7))
        self.assertEqual(master.mix_pull_time_local, time(4, 9))

    def test_master_schedule_rejects_non_military_time(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="BADTIME",
                planned_time_local="9:30",
            ),
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Planned time must use HH:MM military format.", response.data)
        self.assertIsNone(MasterFlightSchedule.query.filter_by(flight_number="BADTIME").first())

    def test_master_schedule_timezone_is_not_selectable_and_uses_gateway_timezone(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="TZ001",
                timezone="America/New_York",
            ),
            follow_redirects=False,
        )
        form_response = self.client.get("/motherbrain/master-schedule/new")

        master = MasterFlightSchedule.query.filter_by(flight_number="TZ001").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.timezone, "America/Chicago")
        self.assertNotIn(b'name="timezone"', form_response.data)

    def test_master_schedule_list_does_not_show_parking_when_applicable(self):
        master = self._add_master(flight_number="PARK01", preferred_parking="A1")
        db.session.commit()

        form_response = self.client.get(f"/motherbrain/master-schedule/{master.id}/edit")
        list_response = self.client.get("/motherbrain/master-schedule")
        detail_response = self.client.get(f"/motherbrain/master-schedule/{master.id}")

        self.assertEqual(list_response.status_code, 200)
        list_html = list_response.data.decode()
        schedule_html = list_html.split('<div class="master-schedule-sections">', 1)[1].split("</section>", 1)[0]
        self.assertNotIn("Parking", schedule_html)
        self.assertNotIn("A1", schedule_html)

        for label, response in (("form", form_response), ("detail", detail_response)):
            with self.subTest(page=label):
                self.assertEqual(response.status_code, 200)
                content_html = response.data.decode().split('<main class="content">', 1)[1].split("</main>", 1)[0]
                self.assertNotIn("Preferred Parking", content_html)
                self.assertNotIn("Parking", content_html)
                self.assertNotIn("A1", content_html)
        self.assertNotIn(b">Edit</a>", detail_response.data)

    def test_delete_master_schedule_removes_row_and_preserves_generated_mission(self):
        master = self._add_master(flight_number="DELMS")
        operation = self._operation()
        db.session.add(operation)
        db.session.flush()
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="DELMS",
            master_flight_schedule_id=master.id,
        )
        db.session.add(mission)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/master-schedule/{master.id}/delete",
            follow_redirects=False,
        )

        updated_mission = db.session.get(SortDateMission, mission.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/motherbrain/master-schedule")
        self.assertIsNotNone(master.deleted_at)
        self.assertFalse(master.active)
        self.assertEqual(self.client.get(f"/motherbrain/master-schedule/{master.id}").status_code, 404)
        self.assertEqual(updated_mission.master_flight_schedule_id, master.id)

    def test_create_departure_master_row_with_pull_times(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="DEP100",
                pure_pull_time_local="01:20",
                mix_pull_time_local="01:55",
                active_days=["monday", "wednesday"],
            ),
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="DEP100").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.mission_type, "departure")
        self.assertEqual(master.active_days, "monday,wednesday")
        self.assertEqual(master.timezone, "America/Chicago")
        self.assertEqual(master.pure_pull_time_local, time(1, 20))
        self.assertEqual(master.mix_pull_time_local, time(1, 55))

    def test_create_arrival_master_row_clears_pull_times(self):
        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                mission_type="arrival",
                flight_number="ARR100",
                origin="SDF",
                destination="RFD",
                pure_pull_time_local="01:20",
                mix_pull_time_local="01:55",
            ),
            follow_redirects=False,
        )

        master = MasterFlightSchedule.query.filter_by(flight_number="ARR100").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(master.mission_type, "arrival")
        self.assertIsNone(master.pure_pull_time_local)
        self.assertIsNone(master.mix_pull_time_local)

    def test_edit_arrival_clears_pull_times_after_type_change(self):
        master = self._add_master(
            flight_number="DEP200",
            pure_pull_time_local=time(1, 20),
            mix_pull_time_local=time(1, 55),
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/master-schedule/{master.id}/edit",
            data=self._master_schedule_form_data(
                mission_type="arrival",
                flight_number="DEP200",
                origin="SDF",
                destination="RFD",
                pure_pull_time_local="01:20",
                mix_pull_time_local="01:55",
            ),
            follow_redirects=False,
        )

        updated = db.session.get(MasterFlightSchedule, master.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated.mission_type, "arrival")
        self.assertIsNone(updated.pure_pull_time_local)
        self.assertIsNone(updated.mix_pull_time_local)

    def test_duplicate_active_master_row_is_rejected(self):
        self._add_master(flight_number="DEP300", active=True)
        db.session.commit()

        response = self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(flight_number="DEP300"),
        )

        active_duplicates = MasterFlightSchedule.query.filter_by(
            gateway_code="RFD",
            sort_name="night",
            mission_type="departure",
            flight_number="DEP300",
            active=True,
        ).count()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(active_duplicates, 1)
        self.assertIn(b"already exists", response.data)

    def test_inactive_master_row_does_not_generate_operation_mission(self):
        self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="DEP400",
                active=False,
            ),
        )

        response = self.client.post(
            "/motherbrain/operations/new",
            data={
                "sort_date": "2026-06-01",
                "gateway_code": "RFD",
                "sort_name": "night",
            },
            follow_redirects=False,
        )

        operation = SortDateOperation.query.first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(operation.missions), 0)

    def test_active_days_saved_from_form_work_with_generation(self):
        self.client.post(
            "/motherbrain/master-schedule/new",
            data=self._master_schedule_form_data(
                flight_number="DEP500",
                active_days=["monday"],
            ),
        )

        self.client.post(
            "/motherbrain/operations/new",
            data={
                "sort_date": "2026-06-01",
                "gateway_code": "RFD",
                "sort_name": "night",
            },
        )

        operation = SortDateOperation.query.first()
        self.assertEqual(operation.missions[0].flight_number, "DEP500")

    def test_operation_generation_uses_only_current_gateway_master_schedules(self):
        dfw_gateway = self._gateway("DFW", "NeoDFW")
        self._add_master(flight_number="RFDGEN", gateway_id=self.rfd_gateway.id)
        self._add_master(
            flight_number="DFWGEN",
            gateway_id=dfw_gateway.id,
            gateway_code="DFW",
            origin="DFW",
            destination="ONT",
        )
        db.session.commit()

        response = self.client.post(
            "/motherbrain/operations/new",
            data={
                "sort_date": "2026-06-01",
                "gateway_code": "DFW",
                "sort_name": "night",
            },
            follow_redirects=False,
        )

        operation = SortDateOperation.query.filter_by(gateway_code="RFD").first()
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(operation)
        self.assertEqual(operation.gateway_id, self.rfd_gateway.id)
        self.assertEqual([mission.flight_number for mission in operation.missions], ["RFDGEN"])
        self.assertEqual(SortDateOperation.query.filter_by(gateway_code="DFW").count(), 0)

    def test_toggle_active_changes_active_state(self):
        master = self._add_master(flight_number="DEP600", active=True)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/master-schedule/{master.id}/toggle-active",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(db.session.get(MasterFlightSchedule, master.id).active)

        self.client.post(
            f"/motherbrain/master-schedule/{master.id}/toggle-active",
            follow_redirects=False,
        )
        self.assertTrue(db.session.get(MasterFlightSchedule, master.id).active)

    def test_create_manual_arrival_mission_clears_pull_times(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(
                mission_type="arrival",
                flight_number="arrman",
                origin="sdf",
                destination="rfd",
                assigned_tail_number="n123up",
                arrival_status="en_route",
                pure_pull_time_local="01:20",
                mix_pull_time_local="01:55",
            ),
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="ARRMAN").first()
        tail_state = SortDateTailState.query.filter_by(tail_number="N123UP").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.mission_source, "manual")
        self.assertEqual(mission.mission_type, "arrival")
        self.assertEqual(mission.flight_number, "ARRMAN")
        self.assertEqual(mission.origin, "SDF")
        self.assertEqual(mission.destination, "RFD")
        self.assertEqual(mission.assigned_tail_number, "N123UP")
        self.assertEqual(mission.arrival_status, "en_route")
        self.assertIsNone(mission.pure_pull_time_local)
        self.assertIsNone(mission.mix_pull_time_local)
        self.assertIsNone(mission.pull_time_source)
        self.assertEqual(tail_state.aircraft_type, "A300")
        self.assertEqual(tail_state.aircraft_type_source, "derived")

    def test_canonical_manual_mission_form_returns_to_matching_rain_board(self):
        operation = self._operation(sort_date=current_gateway_local_date(self.rfd_gateway))
        db.session.add(operation)
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes.current_operational_sort_operation",
            return_value=operation,
        ):
            response = self.client.post(
                f"/motherbrain/operations/{operation.id}/missions/new",
                data=self._mission_form_data(
                    mission_type="arrival",
                    flight_number="RAINARR",
                    origin="SDF",
                    destination="RFD",
                    return_to="neorain.inbound",
                ),
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/neorain/inbound")
        mission = SortDateMission.query.filter_by(flight_number="RAINARR").one()
        self.assertEqual(mission.mission_source, "manual")
        self.assertEqual(mission.mission_type, "arrival")

    def test_create_manual_departure_mission_with_pull_times(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(
                flight_number="depman",
                origin="rfd",
                destination="sdf",
                pure_pull_time_local="01:20",
                mix_pull_time_local="01:55",
                departure_status="loading",
            ),
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="DEPMAN").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.mission_source, "manual")
        self.assertEqual(mission.mission_type, "departure")
        self.assertEqual(mission.flight_number, "DEPMAN")
        self.assertEqual(mission.origin, "RFD")
        self.assertEqual(mission.destination, "SDF")
        self.assertEqual(mission.pure_pull_time_local, time(1, 20))
        self.assertEqual(mission.mix_pull_time_local, time(1, 55))
        self.assertEqual(mission.pull_time_source, "manual")
        self.assertEqual(mission.departure_status, "loading")

    def test_create_manual_departure_defaults_to_scheduled(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(flight_number="DEPSCHED"),
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="DEPSCHED").one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.mission_type, "departure")
        self.assertEqual(mission.departure_status, "scheduled")

    def test_arrival_mission_form_does_not_render_pull_time_fields(self):
        operation = self._operation()
        db.session.add(operation)
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="ARRFORM",
            origin="SDF",
            destination="RFD",
        )
        db.session.add(mission)
        db.session.commit()

        response = self.client.get(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"PURE PULL", response.data)
        self.assertNotIn(b"MIX PULL", response.data)
        self.assertNotIn(b"pure_pull_time_local_hour", response.data)

    def test_departure_mission_form_renders_pull_time_fields(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/missions/new")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"PURE PULL", response.data)
        self.assertIn(b"MIX PULL", response.data)
        self.assertIn(b"pure_pull_time_local_hour", response.data)

    def test_duplicate_mission_flight_number_is_rejected_inside_operation(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.add(self._mission(operation, "departure", "DUP001"))
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(flight_number="DUP001"),
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"already exists", response.data)
        self.assertEqual(
            SortDateMission.query.filter_by(
                sort_date_operation_id=operation.id,
                flight_number="DUP001",
            ).count(),
            1,
        )

    def test_motherbrain_mission_form_cannot_overwrite_scorpion_fuel_load(self):
        operation = self._operation()
        db.session.add(operation)
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="FUEL383",
            origin="RFD",
            destination="SDF",
        )
        mission.planned_fuel_load = 38300
        db.session.add(mission)
        db.session.commit()

        edit_page = self.client.get(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit"
        )
        self.assertEqual(edit_page.status_code, 200)
        self.assertNotIn(b'name="planned_fuel_load"', edit_page.data)
        self.assertIn(b"FUEL LOAD (NEOSCORPION)", edit_page.data)

        edited = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
            data=self._mission_form_data(
                flight_number="FUEL383",
                planned_fuel_load="38349",
            ),
            follow_redirects=False,
        )
        self.assertEqual(edited.status_code, 302)
        db.session.refresh(mission)
        self.assertEqual(mission.planned_fuel_load, 38300)

        created = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(
                flight_number="FUELNEW",
                planned_fuel_load="38349",
            ),
            follow_redirects=False,
        )
        self.assertEqual(created.status_code, 302)
        new_mission = SortDateMission.query.filter_by(
            sort_date_operation_id=operation.id, flight_number="FUELNEW"
        ).one()
        self.assertIsNone(new_mission.planned_fuel_load)

    def test_edit_departure_mission_into_arrival_clears_pull_times(self):
        operation = self._operation()
        db.session.add(operation)
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="EDIT001",
            pure_pull_time_local=time(1, 20),
            mix_pull_time_local=time(1, 55),
            pull_time_source="manual",
        )
        db.session.add(mission)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
            data=self._mission_form_data(
                mission_type="arrival",
                flight_number="EDIT001",
                origin="SDF",
                destination="RFD",
                pure_pull_time_local="01:20",
                mix_pull_time_local="01:55",
            ),
            follow_redirects=False,
        )

        updated = db.session.get(SortDateMission, mission.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated.mission_type, "arrival")
        self.assertIsNone(updated.pure_pull_time_local)
        self.assertIsNone(updated.mix_pull_time_local)
        self.assertIsNone(updated.pull_time_source)

    def test_manual_arrival_appears_on_arrival_board(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.add(self._mission(operation, "arrival", "arrboard", arrival_status="unloaded"))
        db.session.add(self._mission(operation, "departure", "DEPBOARD"))
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ARRBOARD", response.data)
        self.assertIn(b"Unloaded", response.data)
        self.assertIn(b">STATUS<", response.data)
        self.assertNotIn(b"DEPBOARD", response.data)

    def test_manual_departure_appears_on_departure_board(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.add(self._mission(operation, "arrival", "ARRBOARD"))
        db.session.add(self._mission(operation, "departure", "depboard", departure_status="crew_load_complete"))
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DEPBOARD", response.data)
        self.assertNotIn(b"Crew Load Complete", response.data)
        self.assertNotIn(b">STATUS<", response.data)
        self.assertNotIn(b"ARRBOARD", response.data)

    def test_manual_departure_window_adjusted_times_still_display(self):
        operation = self._operation(window_minutes=20)
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="departure",
                flight_number="WINMAN",
                planned_datetime_local=datetime(2026, 6, 1, 2, 10),
                pure_pull_time_local=time(1, 20),
                mix_pull_time_local=time(1, 55),
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"02:30", response.data)
        self.assertNotIn(b"02:10", response.data)
        self.assertNotIn(b"02:15", response.data)

    def test_delete_mission_removes_mission_and_crew_assignments(self):
        operation = self._operation()
        from tests.test_neorain_sort_refresh import configure_sort_window
        _, opening = configure_sort_window(self.rfd_gateway, operation.sort_date)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = opening
        db.session.add(operation)
        mission = self._mission(operation, "departure", "DEL001")
        db.session.add(mission)
        db.session.flush()
        db.session.add(
            SortDateCrewAssignment(
                sort_date_mission_id=mission.id,
                aircraft_section="topside",
                required=True,
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/delete",
            data={"confirm_mission_id": str(mission.id), "expected_version": mission.updated_at.isoformat(timespec="microseconds")},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(db.session.get(SortDateMission, mission.id))
        self.assertEqual(
            SortDateCrewAssignment.query.filter_by(
                sort_date_mission_id=mission.id,
            ).count(),
            0,
        )

    def test_tail_state_manual_aircraft_type_is_preserved_on_mission_save(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.add(
            SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number="N123UP",
                aircraft_type="A330",
                aircraft_type_source="manual",
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(
                flight_number="TAILMAN",
                assigned_tail_number="N123UP",
            ),
            follow_redirects=False,
        )

        tail_state = SortDateTailState.query.filter_by(tail_number="N123UP").first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(tail_state.aircraft_type, "A330")
        self.assertEqual(tail_state.aircraft_type_source, "manual")

    def test_tail_state_lookup_is_scoped_by_gateway(self):
        dfw_gateway = self._gateway("DFW", "NeoDFW")
        rfd_operation = self._operation(gateway_id=self.rfd_gateway.id, gateway_code="RFD")
        dfw_operation = self._operation(gateway_id=dfw_gateway.id, gateway_code="DFW")
        db.session.add_all((rfd_operation, dfw_operation))
        db.session.flush()
        db.session.add(
            SortDateTailState(
                sort_date=dfw_operation.sort_date,
                gateway_code="DFW",
                sort_name=dfw_operation.sort_name,
                tail_number="N123UP",
                aircraft_type="A330",
                aircraft_type_source="manual",
            )
        )
        rfd_mission = self._mission(
            rfd_operation,
            "departure",
            "RFDTAL",
            assigned_tail_number="N123UP",
        )
        db.session.add(rfd_mission)
        db.session.flush()

        response = self.client.post(
            f"/motherbrain/operations/{rfd_operation.id}/missions/{rfd_mission.id}/edit",
            data=self._mission_form_data(
                flight_number="RFDTAL",
                assigned_tail_number="N123UP",
            ),
            follow_redirects=False,
        )

        rfd_tail = SortDateTailState.query.filter_by(
            gateway_code="RFD",
            tail_number="N123UP",
        ).first()
        dfw_tail = SortDateTailState.query.filter_by(
            gateway_code="DFW",
            tail_number="N123UP",
        ).first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(rfd_tail.aircraft_type, "A300")
        self.assertEqual(rfd_tail.aircraft_type_source, "derived")
        self.assertEqual(dfw_tail.aircraft_type, "A330")
        self.assertEqual(dfw_tail.aircraft_type_source, "manual")

    def test_tail_swap_rebuilds_crew_slots_using_existing_rules(self):
        operation = self._operation()
        db.session.add(operation)
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="SWAP001",
            assigned_tail_number="N123UP",
        )
        db.session.add(mission)
        db.session.flush()
        for section in ("topside", "front_p", "rear_p", "ab"):
            db.session.add(
                SortDateCrewAssignment(
                    sort_date_mission_id=mission.id,
                    aircraft_section=section,
                    required=True,
                )
            )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
            data=self._mission_form_data(
                flight_number="SWAP001",
                assigned_tail_number="N456UP",
            ),
            follow_redirects=False,
        )

        sections = sorted(
            assignment.aircraft_section
            for assignment in SortDateCrewAssignment.query.filter_by(
                sort_date_mission_id=mission.id,
            ).all()
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(sections, ["belly_31", "belly_34", "topside"])

    def test_operation_generation_route_creates_operation(self):
        self._add_master(flight_number="ARR001", mission_type="arrival")
        self._add_master(flight_number="DEP001", mission_type="departure")
        db.session.commit()

        response = self.client.post(
            "/motherbrain/operations/new",
            data={
                "sort_date": "2026-06-01",
                "gateway_code": "rfd",
                "sort_name": "night",
            },
            follow_redirects=False,
        )

        operation = SortDateOperation.query.first()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(operation.gateway_code, "RFD")
        self.assertEqual(operation.sort_name, "night")
        self.assertEqual(len(operation.missions), 2)

    def test_duplicate_generation_redirects_to_existing_operation(self):
        self._add_master(flight_number="DEP001")
        db.session.commit()
        self.client.post(
            "/motherbrain/operations/new",
            data={
                "sort_date": "2026-06-01",
                "gateway_code": "RFD",
                "sort_name": "night",
            },
        )

        response = self.client.post(
            "/motherbrain/operations/new",
            data={
                "sort_date": "2026-06-01",
                "gateway_code": "RFD",
                "sort_name": "night",
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(
            f"/motherbrain/operations/{SortDateOperation.query.first().id}".encode(),
            response.location.encode(),
        )
        self.assertEqual(SortDateOperation.query.count(), 1)

    def test_arrival_board_shows_only_arrival_missions(self):
        operation = self._operation_with_missions()
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ARR001", response.data)
        self.assertNotIn(b"DEP999", response.data)

    def test_arrival_board_eta_displays_api_eta_as_local_time(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS555",
                planned_datetime_local=datetime(2026, 6, 1, 21, 55),
                planned_datetime_utc=datetime(2026, 6, 2, 2, 55),
                eta_datetime_utc=datetime(2026, 6, 2, 3, 8),
                eta_source="api",
                api_status="Scheduled",
                api_status_raw="Expected",
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS555", response.data)
        self.assertIn(b"22:12", response.data)
        self.assertIn(b"Expected", response.data)
        self.assertNotIn(b"03:08", response.data)

    def test_arrival_board_eta_applies_taxi_minutes_to_api_eta_and_delta(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS0001",
                planned_datetime_local=datetime(2026, 6, 2, 0, 5),
                planned_datetime_utc=datetime(2026, 6, 2, 5, 5),
                eta_datetime_utc=datetime(2026, 6, 2, 5, 1),
                eta_source="api",
                api_status="Scheduled",
                api_status_raw="Expected",
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        html = response.data.decode()
        row = html.split("UPS0001", 1)[1].split("</tr>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn("00:05", row)
        self.assertIn(">0</td>", row)
        self.assertNotIn("00:01", row)
        self.assertNotIn("Est parking", html)

    def test_arrival_board_runway_time_displays_on_ground_parking_estimate(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS777",
                planned_datetime_local=datetime(2026, 6, 1, 21, 55),
                planned_datetime_utc=datetime(2026, 6, 2, 2, 55),
                eta_datetime_utc=datetime(2026, 6, 2, 3, 8),
                eta_source="api",
                api_status="On Ground",
                api_status_raw="Expected",
                api_runway_time_utc=datetime(2026, 6, 2, 3, 8),
                api_assumed_arrived_time_utc=datetime(2026, 6, 2, 3, 18),
            )
        )
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes._current_utc_naive",
            return_value=datetime(2026, 6, 2, 3, 10),
        ):
            response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS777", response.data)
        self.assertIn(b"22:12", response.data)
        self.assertIn(b"On Ground", response.data)
        self.assertNotIn(b"Est parking", response.data)
        self.assertNotIn(b"Actual runway", response.data)
        self.assertNotIn(b"22:18", response.data)
        self.assertNotIn(b"03:12", response.data)

    def test_arrival_board_on_ground_becomes_assumed_arrived_after_adjusted_eta(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS779",
            planned_datetime_local=datetime(2026, 6, 1, 21, 55),
            planned_datetime_utc=datetime(2026, 6, 2, 2, 55),
            eta_datetime_utc=datetime(2026, 6, 2, 3, 8),
            eta_source="api",
            api_status="On Ground",
            api_status_raw="Expected",
            api_runway_time_utc=datetime(2026, 6, 2, 3, 8),
        )
        db.session.add(operation)
        db.session.add(mission)
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes._current_utc_naive",
            return_value=datetime(2026, 6, 2, 3, 13),
        ):
            response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        html = response.data.decode()
        row = html.split("UPS779", 1)[1].split("</tr>", 1)[0]
        refreshed = db.session.get(SortDateMission, mission.id)

        self.assertEqual(response.status_code, 200)
        self.assertIn("22:12", row)
        self.assertIn("Assumed Arrived", row)
        self.assertNotIn("On Ground", row)
        self.assertNotEqual(refreshed.arrival_status, "arrived")

    def test_arrival_board_api_arrived_with_runway_still_displays_on_ground_estimate(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS888",
                planned_datetime_local=datetime(2026, 6, 1, 21, 55),
                planned_datetime_utc=datetime(2026, 6, 2, 2, 55),
                eta_datetime_utc=datetime(2026, 6, 2, 3, 6),
                eta_source="api",
                api_status="On Ground",
                api_status_raw="Arrived",
                api_runway_time_utc=datetime(2026, 6, 2, 3, 8),
                api_assumed_arrived_time_utc=datetime(2026, 6, 2, 3, 18),
            )
        )
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes._current_utc_naive",
            return_value=datetime(2026, 6, 2, 3, 10),
        ):
            response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS888", response.data)
        self.assertIn(b"22:12", response.data)
        self.assertIn(b"On Ground", response.data)
        self.assertNotIn(b"Actual runway", response.data)
        self.assertNotIn(b"22:08", response.data)

    def test_arrival_board_manual_arrived_status_overrides_api_runway_time(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS889",
                planned_datetime_local=datetime(2026, 6, 1, 21, 55),
                planned_datetime_utc=datetime(2026, 6, 2, 2, 55),
                eta_datetime_utc=datetime(2026, 6, 2, 3, 6),
                eta_source="api",
                actual_block_in_datetime_utc=datetime(2026, 6, 2, 3, 20),
                actual_block_in_source="manual",
                arrival_status="arrived",
                api_status="On Ground",
                api_status_raw="Arrived",
                api_runway_time_utc=datetime(2026, 6, 2, 3, 8),
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS889", response.data)
        self.assertIn(b"22:20", response.data)
        self.assertIn(b"Arrived", response.data)
        self.assertNotIn(b"On Ground", response.data)
        self.assertNotIn(b"22:12", response.data)

    def test_arrival_board_runway_parking_estimate_crosses_midnight_locally(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS890",
                planned_datetime_local=datetime(2026, 6, 1, 23, 40),
                planned_datetime_utc=datetime(2026, 6, 2, 4, 40),
                eta_datetime_utc=datetime(2026, 6, 2, 4, 55),
                eta_source="api",
                api_status="On Ground",
                api_status_raw="Expected",
                api_runway_time_utc=datetime(2026, 6, 2, 4, 58),
            )
        )
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes._current_utc_naive",
            return_value=datetime(2026, 6, 2, 5, 0),
        ):
            response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS890", response.data)
        self.assertIn(b"00:02", response.data)
        self.assertIn(b"On Ground", response.data)
        self.assertNotIn(b"Est parking", response.data)
        self.assertNotIn(b"05:02", response.data)

    def test_arrival_board_eta_falls_back_to_scheduled_local_time(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS1487",
                planned_datetime_local=datetime(2026, 6, 1, 22, 9),
                planned_datetime_utc=datetime(2026, 6, 2, 3, 9),
                eta_datetime_utc=None,
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS1487", response.data)
        self.assertIn(b"22:09", response.data)
        self.assertNotIn(b"03:09", response.data)

    def test_arrival_board_eta_displays_crossing_midnight_local_time(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS999",
                planned_datetime_local=datetime(2026, 6, 2, 0, 0),
                planned_datetime_utc=datetime(2026, 6, 2, 5, 0),
                eta_datetime_utc=datetime(2026, 6, 2, 5, 9),
                eta_source="api",
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS999", response.data)
        self.assertIn(b"00:13", response.data)
        self.assertNotIn(b"05:09", response.data)

    def test_arrival_board_columns_start_with_wave_and_show_eta_delta(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add_all(
            [
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPSEARLY",
                    planned_datetime_local=datetime(2026, 6, 1, 22, 0),
                    planned_datetime_utc=datetime(2026, 6, 2, 3, 0),
                    eta_datetime_utc=datetime(2026, 6, 2, 2, 50),
                    eta_source="api",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPSLATE",
                    planned_datetime_local=datetime(2026, 6, 1, 22, 0),
                    planned_datetime_utc=datetime(2026, 6, 2, 3, 0),
                    eta_datetime_utc=datetime(2026, 6, 2, 3, 12),
                    eta_source="api",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPSONTIME",
                    planned_datetime_local=datetime(2026, 6, 1, 22, 0),
                    planned_datetime_utc=datetime(2026, 6, 2, 3, 0),
                    eta_datetime_utc=datetime(2026, 6, 2, 2, 56),
                    eta_source="api",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPSMISSING",
                    planned_datetime_local=datetime(2026, 6, 1, 22, 0),
                    planned_datetime_utc=datetime(2026, 6, 2, 3, 0),
                    eta_datetime_utc=None,
                ),
            ]
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        html = response.data.decode()
        header = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
        header_labels = re.findall(r"<th>(.*?)</th>", header)

        self.assertEqual(
            header_labels,
            [
                "WAVE",
                "FLIGHT",
                "TAIL",
                "ORIGIN",
                "PARKING",
                "ETA",
                "+/-",
                "STATUS",
            ],
        )
        self.assertIn(">-6</td>", html)
        self.assertIn(">+16</td>", html)
        self.assertIn(">0</td>", html)
        self.assertNotIn("Est parking", html)
        self.assertIsNone(re.search(r"\b\d{1,2}:\d{2}\s*(AM|PM)\b", html))
        missing_row = html.split("UPSMISSING", 1)[1].split("</tr>", 1)[0]
        self.assertIn(">-</td>", missing_row)

    def test_arrival_board_eta_delta_handles_midnight_operational_times(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 4
        db.session.add(operation)
        db.session.add_all(
            [
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS0005",
                    planned_datetime_local=datetime(2026, 6, 2, 0, 5),
                    planned_datetime_utc=datetime(2026, 6, 2, 5, 5),
                    eta_datetime_utc=datetime(2026, 6, 2, 5, 1),
                    eta_source="api",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS0010",
                    planned_datetime_local=datetime(2026, 6, 2, 0, 5),
                    planned_datetime_utc=datetime(2026, 6, 2, 5, 5),
                    eta_datetime_utc=datetime(2026, 6, 2, 5, 6),
                    eta_source="api",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS2355",
                    planned_datetime_local=datetime(2026, 6, 2, 0, 5),
                    planned_datetime_utc=datetime(2026, 6, 2, 5, 5),
                    eta_datetime_utc=datetime(2026, 6, 2, 4, 51),
                    eta_source="api",
                ),
            ]
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        html = response.data.decode()

        self.assertIn("UPS0005", html)
        self.assertIn("UPS0010", html)
        self.assertIn("UPS2355", html)
        self.assertIn("00:05", html)
        self.assertIn("00:10", html)
        self.assertIn("23:55", html)
        on_time_row = html.split("UPS0005", 1)[1].split("</tr>", 1)[0]
        late_row = html.split("UPS0010", 1)[1].split("</tr>", 1)[0]
        early_row = html.split("UPS2355", 1)[1].split("</tr>", 1)[0]
        self.assertIn(">0</td>", on_time_row)
        self.assertIn(">+5</td>", late_row)
        self.assertIn(">-10</td>", early_row)
        self.assertNotIn("+1440", html)
        self.assertIsNone(re.search(r"\b\d{1,2}:\d{2}\s*(AM|PM)\b", html))

    def test_departure_board_shows_only_departure_missions(self):
        operation = self._operation_with_missions()
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DEP999", response.data)
        self.assertNotIn(b"ARR001", response.data)

    def test_departure_board_uses_adjusted_window_display_fields(self):
        operation = SortDateOperation(
            sort_date=date(2026, 6, 1),
            gateway_code="RFD",
            sort_name="night",
            window_minutes=20,
        )
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="departure",
                flight_number="DEP999",
                planned_datetime_local=datetime(2026, 6, 1, 2, 10),
                pure_pull_time_local=time(1, 20),
                mix_pull_time_local=time(1, 55),
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"02:30", response.data)
        self.assertNotIn(b"02:10", response.data)
        self.assertNotIn(b"01:20", response.data)
        self.assertNotIn(b"01:40", response.data)
        self.assertNotIn(b"02:15", response.data)

    def test_departure_board_columns_use_requested_order_and_omit_status(self):
        operation = self._operation_with_missions()
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")
        html = response.data.decode()
        header = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
        header_labels = re.findall(r"<th>(.*?)</th>", header)

        self.assertEqual(
            header_labels,
            [
                "WAVE",
                "FLIGHT",
                "TAIL",
                "DESTINATION",
                "PARKING",
                "STD",
            ],
        )
        self.assertNotIn("<th>STATUS</th>", header)
        self.assertNotIn("<th>+/-</th>", header)
        self.assertIsNone(re.search(r"\b\d{1,2}:\d{2}\s*(AM|PM)\b", html))

    def test_arrival_planning_renders_current_sort_arrival_mission_list(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            wave="2",
            origin="SDF",
            assigned_tail_number="N910UP",
            planned_datetime_local=datetime(2026, 6, 24, 2, 10),
            planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
            eta_datetime_utc=datetime(2026, 6, 24, 7, 24),
            eta_source="api",
            arrival_status="en_route",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        mission_section = html.split("CURRENT ARRIVAL MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("ARRIVAL PLANNING REVIEW", html)
        self.assertIn("CURRENT ARRIVAL MISSIONS", html)
        self.assertIn("UPS0910", mission_section)
        self.assertIn("N910UP", mission_section)
        self.assertIn("SDF", mission_section)
        self.assertIn("02:10", mission_section)
        self.assertIn("02:34", mission_section)
        self.assertIn("<th>+/-</th>", mission_section)
        self.assertIn(">+24</td>", mission_section)
        self.assertIn('class="is-arrival-late"', mission_section)
        self.assertIn("En Route", mission_section)
        self.assertIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
            mission_section,
        )
        self.assertIn(">TAILSWAP</button>", mission_section)
        self.assertNotIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/tail-swap",
            mission_section,
        )
        self.assertIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            mission_section,
        )
        self.assertIn(">CANCEL</button>", mission_section)
        self.assertNotIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            mission_section,
        )
        self.assertNotIn(">RESTORE</button>", mission_section)

    def test_arrival_planning_renders_late_early_variance(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.add_all(
            [
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPSLATE",
                    origin="EWR",
                    planned_datetime_local=datetime(2026, 6, 24, 2, 10),
                    planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
                    eta_datetime_utc=datetime(2026, 6, 24, 7, 24),
                    eta_source="alp",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPSEARLY",
                    origin="SDF",
                    planned_datetime_local=datetime(2026, 6, 24, 2, 10),
                    planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
                    eta_datetime_utc=datetime(2026, 6, 24, 6, 55),
                    eta_source="alp",
                ),
            ]
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        mission_section = html.split("CURRENT ARRIVAL MISSIONS", 1)[1]
        late_row = re.search(r"<tr[^>]*>.*?UPSLATE.*?</tr>", mission_section, re.S).group(0)
        early_row = re.search(r"<tr[^>]*>.*?UPSEARLY.*?</tr>", mission_section, re.S).group(0)

        self.assertEqual(response.status_code, 200)
        self.assertIn("<th>+/-</th>", mission_section)
        self.assertIn(">+14</td>", late_row)
        self.assertIn("class=\"is-arrival-late\"", late_row)
        self.assertIn(">-15</td>", early_row)
        self.assertNotIn("is-arrival-late", early_row)

    def test_departure_planning_renders_current_sort_departure_mission_list(self):
        operation = self._operation(sort_date=date(2026, 6, 24), window_minutes=20)
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            wave="1",
            destination="DFW",
            assigned_tail_number="N856UP",
            planned_datetime_local=datetime(2026, 6, 24, 2, 10),
            planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
            departure_status="ramp_load_complete",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        html = response.data.decode()
        mission_section = html.split("CURRENT DEPARTURE MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("DEPARTURE PLANNING REVIEW", html)
        self.assertIn("CURRENT DEPARTURE MISSIONS", html)
        self.assertIn("UPS0856", mission_section)
        self.assertIn("N856UP", mission_section)
        self.assertIn("DFW", mission_section)
        self.assertIn("02:30", mission_section)
        self.assertIn("Ramp Load Complete", mission_section)
        self.assertIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
            mission_section,
        )
        self.assertIn(">TAILSWAP</button>", mission_section)
        self.assertIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/tail-swap",
            mission_section,
        )
        self.assertIn('name="replacement_tail"', mission_section)
        self.assertIn('name="confirm_tail_swap"', mission_section)
        self.assertIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            mission_section,
        )
        self.assertIn(">CANCEL</button>", mission_section)
        self.assertNotIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            mission_section,
        )
        self.assertNotIn(">RESTORE</button>", mission_section)

    def test_planning_mission_rows_hide_edit_for_view_only_user(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            assigned_tail_number="N910UP",
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        self._login_motherbrain_role("simulator-user", "simulator")

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        mission_section = html.split("CURRENT ARRIVAL MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("UPS0910", mission_section)
        self.assertIn("VIEW ONLY", mission_section)
        self.assertNotIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/edit",
            mission_section,
        )
        self.assertNotIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            mission_section,
        )
        self.assertNotIn(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            mission_section,
        )
        self.assertNotIn(">TAILSWAP</button>", mission_section)
        self.assertNotIn(">CANCEL</button>", mission_section)
        self.assertNotIn(">RESTORE</button>", mission_section)

    def test_arrival_planning_row_shows_assigned_parking_context_link(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N457UP",
                ramp_code="A",
                position_code="A03",
                lane_number=1,
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        mission_section = html.split("CURRENT ARRIVAL MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("A03", mission_section)
        self.assertNotIn("VIEW PARKING", mission_section)
        self.assertIn(f'href="/motherbrain/parking-plan/{operation.id}"', html)
        self.assertNotIn("NOT PARKED", mission_section)

    def test_departure_planning_row_shows_not_parked_for_known_tail(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        html = response.data.decode()
        mission_section = html.split("CURRENT DEPARTURE MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("N457UP", mission_section)
        self.assertIn("NOT PARKED", mission_section)
        self.assertNotIn("VIEW PARKING", mission_section)
        self.assertIn(f'href="/motherbrain/parking-plan/{operation.id}"', html)

    def test_planning_row_shows_oos_red_badge(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.flush()
        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        tail_state.is_out_of_service = True
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N457UP",
                ramp_code="R",
                position_code="R01",
                lane_number=1,
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        mission_section = html.split("CURRENT ARRIVAL MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("R01", mission_section)
        self.assertIn("OOS / RED", mission_section)

    def test_cancelled_planning_row_still_shows_parking_context(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(operation, "N457UP", destination="LAX")
        arrival.arrival_status = "cancelled"
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N457UP",
                ramp_code="A",
                position_code="A03",
                lane_number=1,
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        mission_section = html.split("CURRENT ARRIVAL MISSIONS", 1)[1]

        self.assertEqual(response.status_code, 200)
        self.assertIn("N457UP", mission_section)
        self.assertIn("A03", mission_section)
        self.assertIn("MISSION CANCELLED", mission_section)
        self.assertNotIn("VIEW PARKING", mission_section)

    def test_cancel_arrival_marks_mission_cancelled_and_keeps_planning_row(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            assigned_tail_number="N910UP",
            arrival_status="en_route",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )
        db.session.refresh(mission)
        repeated = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )
        board = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        planning_html = repeated.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(mission.arrival_status, "cancelled")
        self.assertIn("UPS0910", planning_html)
        self.assertIn("CANCELLED", planning_html)
        self.assertIn(">RESTORE</button>", planning_html)
        self.assertNotIn(">CANCEL</button>", planning_html)
        self.assertNotIn("UPS0910", board.data.decode())

    def test_restore_arrival_returns_mission_to_active_board(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            assigned_tail_number="N910UP",
            arrival_status="en_route",
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            follow_redirects=True,
        )
        db.session.refresh(mission)
        repeated = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            follow_redirects=True,
        )
        board = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        planning_html = repeated.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertIsNone(mission.arrival_status)
        self.assertIn("UPS0910", planning_html)
        self.assertNotIn("CANCELLED", planning_html)
        self.assertIn(">CANCEL</button>", planning_html)
        self.assertNotIn(">RESTORE</button>", planning_html)
        self.assertIn("UPS0910", board.data.decode())

    def test_cancel_departure_marks_mission_cancelled_and_keeps_planning_row(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            assigned_tail_number="N856UP",
            departure_status="loading",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )
        db.session.refresh(mission)
        repeated = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )
        board = self.client.get(f"/motherbrain/operations/{operation.id}/departures")
        planning_html = repeated.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(mission.departure_status, "cancelled")
        self.assertIn("UPS0856", planning_html)
        self.assertIn("CANCELLED", planning_html)
        self.assertIn(">RESTORE</button>", planning_html)
        self.assertNotIn(">CANCEL</button>", planning_html)
        self.assertNotIn("UPS0856", board.data.decode())

    def test_restore_departure_returns_mission_to_active_board(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            assigned_tail_number="N856UP",
            departure_status="loading",
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            follow_redirects=True,
        )
        db.session.refresh(mission)
        repeated = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            follow_redirects=True,
        )
        board = self.client.get(f"/motherbrain/operations/{operation.id}/departures")
        planning_html = repeated.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertIsNone(mission.departure_status)
        self.assertIn("UPS0856", planning_html)
        self.assertNotIn("CANCELLED", planning_html)
        self.assertIn(">CANCEL</button>", planning_html)
        self.assertNotIn(">RESTORE</button>", planning_html)
        self.assertIn("UPS0856", board.data.decode())

    def test_tail_swap_updates_selected_departure_tail(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            assigned_tail_number="N111UP",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/tail-swap",
            data={"replacement_tail": "N222UP"},
            follow_redirects=True,
        )
        db.session.refresh(mission)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.assigned_tail_number, "N222UP")
        self.assertEqual(mission.tail_source, "manual")
        self.assertIn("Tail Swap complete.", response.data.decode())

    def test_tail_swap_respects_current_sort_scope(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        other_operation = self._operation(sort_date=date(2026, 6, 25))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            assigned_tail_number="N111UP",
        )
        other_mission = self._mission(
            operation=other_operation,
            mission_type="departure",
            flight_number="UPS0910",
            assigned_tail_number="N222UP",
        )
        db.session.add_all([operation, other_operation, mission, other_mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/tail-swap",
            data={"replacement_tail": "N222UP"},
            follow_redirects=True,
        )
        db.session.refresh(mission)
        db.session.refresh(other_mission)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.assigned_tail_number, "N222UP")
        self.assertNotEqual(other_mission.departure_status, "cancelled")

    def test_tail_swap_from_non_hot_source_flags_replacement_tail(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        selected = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            assigned_tail_number="N111UP",
        )
        chained = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0910",
            assigned_tail_number="N222UP",
        )
        db.session.add_all([operation, selected, chained])
        db.session.commit()

        blocked = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{selected.id}/tail-swap",
            data={"replacement_tail": "N222UP"},
            follow_redirects=True,
        )
        db.session.refresh(selected)
        db.session.refresh(chained)

        self.assertEqual(blocked.status_code, 200)
        self.assertEqual(selected.assigned_tail_number, "N111UP")
        self.assertNotEqual(chained.departure_status, "cancelled")
        self.assertIn("Check CONFIRM", blocked.data.decode())

        confirmed = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{selected.id}/tail-swap",
            data={"replacement_tail": "N222UP", "confirm_tail_swap": "1"},
            follow_redirects=True,
        )
        db.session.refresh(selected)
        db.session.refresh(chained)

        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(selected.assigned_tail_number, "N222UP")
        self.assertNotEqual(chained.departure_status, "cancelled")
        self.assertIsNone(chained.assigned_tail_number)
        self.assertIsNotNone(db.session.get(SortDateMission, chained.id))
        html = confirmed.data.decode()
        self.assertIn("flagged UPS0910 as needing a replacement tail", html)
        self.assertIn("UPS0910", html)
        self.assertIn("NEEDS TAIL", html)
        self.assertIn("planning-status-badge is-needs-tail", html)

    def test_tail_swap_hot_duplicate_conflict_keeps_hot_departure_active(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        selected = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0856",
            assigned_tail_number="N111UP",
        )
        hot_duplicate = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0999",
            assigned_tail_number="N222UP",
            planned_datetime_local=datetime(2026, 6, 24, 3, 45),
            planned_datetime_utc=datetime(2026, 6, 24, 8, 45),
        )
        db.session.add_all([operation, selected, hot_duplicate])
        db.session.flush()
        db.session.add(
            SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number="N222UP",
                operational_status="hot",
            )
        )
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N222UP",
                ramp_code="R",
                position_code="R01",
                lane_number=1,
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{selected.id}/tail-swap",
            data={"replacement_tail": "N222UP", "confirm_tail_swap": "1"},
            follow_redirects=True,
        )
        db.session.refresh(selected)
        db.session.refresh(hot_duplicate)
        active_departures = [
            mission
            for mission in SortDateMission.query.filter_by(
                sort_date_operation_id=operation.id,
                mission_type="departure",
            ).all()
            if mission.departure_status != "cancelled"
        ]
        departure_board = self.client.get(
            f"/motherbrain/operations/{operation.id}/departures"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(selected.assigned_tail_number, "N222UP")
        self.assertNotEqual(hot_duplicate.departure_status, "cancelled")
        self.assertIsNone(hot_duplicate.assigned_tail_number)
        self.assertEqual(
            hot_duplicate.planned_datetime_local,
            datetime(2026, 6, 24, 3, 45),
        )
        self.assertEqual(
            {mission.id for mission in active_departures},
            {selected.id, hot_duplicate.id},
        )
        self.assertIn(
            "flagged UPS0999 as needing a replacement tail",
            response.data.decode(),
        )
        self.assertIn(b"UPS0999", departure_board.data)
        self.assertIn(b"03:45", departure_board.data)

    def test_hot_departure_status_preserves_std_and_departure_board_row(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0999",
            assigned_tail_number="N999UP",
            planned_datetime_local=datetime(2026, 6, 24, 4, 5),
            planned_datetime_utc=datetime(2026, 6, 24, 9, 5),
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        set_tail_hot(operation, "N999UP", True)
        db.session.commit()
        marked_board = self.client.get(
            f"/motherbrain/operations/{operation.id}/departures"
        )
        set_tail_hot(operation, "N999UP", False)
        db.session.commit()
        restored_board = self.client.get(
            f"/motherbrain/operations/{operation.id}/departures"
        )
        db.session.refresh(mission)

        self.assertNotEqual(mission.departure_status, "cancelled")
        self.assertEqual(mission.assigned_tail_number, "N999UP")
        self.assertEqual(
            mission.planned_datetime_local,
            datetime(2026, 6, 24, 4, 5),
        )
        self.assertIn(b"UPS0999", marked_board.data)
        self.assertIn(b"04:05", marked_board.data)
        self.assertIn(b"UPS0999", restored_board.data)
        self.assertIn(b"04:05", restored_board.data)

    def test_view_only_user_cannot_cancel_mission_by_post(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            arrival_status="en_route",
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        self._login_motherbrain_role("simulator-cancel-user", "simulator")

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/cancel",
            follow_redirects=True,
        )
        db.session.refresh(mission)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.arrival_status, "en_route")
        self.assertIn("Access denied.", response.data.decode())

    def test_view_only_user_cannot_restore_mission_by_post(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            arrival_status="cancelled",
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        self._login_motherbrain_role("simulator-restore-user", "simulator")

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{mission.id}/restore",
            follow_redirects=True,
        )
        db.session.refresh(mission)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.arrival_status, "cancelled")
        self.assertIn("Access denied.", response.data.decode())

    def test_alp_apply_does_not_reactivate_cancelled_arrival(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            assigned_tail_number="NOLDUP",
            arrival_status="cancelled",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tArrived\t07:24 (A)",
                "alp_action": "apply",
            },
            follow_redirects=True,
        )
        db.session.refresh(mission)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.arrival_status, "cancelled")
        self.assertEqual(mission.assigned_tail_number, "N910UP")
        self.assertIn("CANCELLED", response.data.decode())

    def test_arrival_board_rows_are_data_view_only(self):
        operation = self._operation_with_missions()
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")
        html = response.data.decode()
        body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(">VIEW</a>", body)
        self.assertNotIn(">EDIT</a>", body)
        self.assertNotIn("/missions/", body)

    def test_departure_board_rows_are_data_view_only(self):
        operation = self._operation_with_missions()
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/departures")
        html = response.data.decode()
        body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(">VIEW</a>", body)
        self.assertNotIn(">EDIT</a>", body)
        self.assertNotIn("/missions/", body)

    def test_alp_arrival_paste_preview_matches_and_converts_zulu_times(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.add_all(
            [
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS0910",
                    planned_datetime_local=datetime(2026, 6, 23, 22, 0),
                    planned_datetime_utc=datetime(2026, 6, 24, 3, 0),
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS0612",
                    planned_datetime_local=datetime(2026, 6, 23, 22, 11),
                    planned_datetime_utc=datetime(2026, 6, 24, 3, 11),
                ),
            ]
        )
        db.session.commit()
        paste = "\n".join(
            [
                "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tScheduled\t07:24 (S)",
                "24-JUN-2026\t5X 612\tSDF\tN612UP\tA02\tArrived\t03:11 (A)",
            ]
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={"paste_text": paste, "alp_action": "preview"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ARRIVAL PLANNING", response.data)
        self.assertIn(b"UPS0910", response.data)
        self.assertIn(b"N910UP", response.data)
        self.assertIn(b"02:24 Local Jun 24", response.data)
        self.assertIn(b"UPS0612", response.data)
        self.assertIn(b"22:11 Local Jun 23", response.data)
        self.assertIn(b"- -&gt; N612UP", response.data)

    def test_alp_preview_and_apply_show_post_midnight_night_sort_local_date(self):
        operation = self._operation(sort_date=date(2026, 7, 2), sort_name="night")
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            origin="EWR",
            assigned_tail_number="N910UP",
            planned_datetime_local=datetime(2026, 7, 3, 0, 5),
            planned_datetime_utc=datetime(2026, 7, 3, 5, 5),
            eta_datetime_utc=datetime(2026, 7, 3, 5, 5),
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        preview = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "03-JUL-2026\tUPS910\tEWR\tN910UP\tA01\tScheduled\t05:05 (S)",
                "alp_action": "preview",
            },
        )
        apply = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "03-JUL-2026\tUPS910\tEWR\tN910UP\tA01\tScheduled\t05:54 (S)",
                "alp_action": "apply",
            },
        )
        db.session.refresh(mission)

        self.assertEqual(preview.status_code, 200)
        self.assertIn(b"00:05 Local Jul 3", preview.data)
        self.assertEqual(apply.status_code, 200)
        self.assertIn(b"00:54 Local Jul 3", apply.data)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 7, 3, 5, 54))

    def test_alp_arrival_repaste_preview_shows_eta_change(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            origin="EWR",
            assigned_tail_number="N910UP",
            tail_source="alp",
            planned_datetime_local=datetime(2026, 6, 24, 2, 10),
            planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
            eta_datetime_utc=datetime(2026, 6, 24, 7, 10),
            eta_source="alp",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS910\tEWR\tN910UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ETA CHANGE", response.data)
        self.assertIn(b"02:10 Local Jun 24 -&gt; 02:24 Local Jun 24", response.data)
        self.assertIn(b"UPS0910", response.data)
        self.assertIn(b"EWR", response.data)

    def test_alp_arrival_repaste_preview_keeps_unchanged_eta_no_change(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            assigned_tail_number="N910UP",
            planned_datetime_utc=datetime(2026, 6, 24, 7, 24),
            eta_datetime_utc=datetime(2026, 6, 24, 7, 24),
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        preview = preview_alp_paste(
            operation,
            "arrival",
            "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tScheduled\t07:24 (S)",
        )

        self.assertEqual(preview["matched_rows"][0]["eta_change"], "No change")
        self.assertFalse(preview["matched_rows"][0]["time_changed"])

    def test_alp_arrival_repaste_apply_updates_changed_eta(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            assigned_tail_number="N910UP",
            planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
            eta_datetime_utc=datetime(2026, 6, 24, 7, 10),
            eta_source="alp",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "apply",
            },
        )
        db.session.refresh(mission)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 24, 7, 24))
        self.assertEqual(mission.eta_source, "alp")

    def test_alp_departure_paste_apply_updates_selected_operation_only(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        other_operation = self._operation(sort_date=date(2026, 6, 25))
        db.session.add_all([operation, other_operation])
        selected_mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0910",
            planned_datetime_local=datetime(2026, 6, 24, 2, 10),
            planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
        )
        other_mission = self._mission(
            operation=other_operation,
            mission_type="departure",
            flight_number="UPS0910",
            planned_datetime_local=datetime(2026, 6, 25, 2, 10),
            planned_datetime_utc=datetime(2026, 6, 25, 7, 10),
        )
        db.session.add_all([selected_mission, other_mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/departure",
            data={
                "paste_text": "24-JUN-2026\t5X 910\tSDF\tN910UP\tA01\tScheduled\t07:24 (A)",
                "alp_action": "apply",
            },
        )

        db.session.refresh(selected_mission)
        db.session.refresh(other_mission)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(selected_mission.assigned_tail_number, "N910UP")
        self.assertEqual(selected_mission.tail_source, "alp")
        self.assertEqual(
            selected_mission.actual_block_out_datetime_utc,
            datetime(2026, 6, 24, 7, 24),
        )
        self.assertEqual(selected_mission.actual_block_out_source, "alp")
        self.assertIsNone(other_mission.assigned_tail_number)

    def test_alp_arrival_paste_apply_does_not_mutate_master_schedule(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0948",
            assigned_tail_number="NOLDUP",
            tail_source="api",
        )
        master = MasterFlightSchedule(
            gateway_id=self.rfd_gateway.id,
            gateway_code="RFD",
            sort_name="night",
            mission_type="arrival",
            wave="1",
            flight_number="UPS0948",
            origin="SDF",
            destination="RFD",
            active_days="wednesday",
            planned_time_local=time(2, 10),
            timezone="America/Chicago",
            preferred_parking="A01",
            active=True,
        )
        db.session.add_all([mission, master])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS948\tSDF\tN948UP\tA99\tIgnored\t07:24 (S)",
                "alp_action": "apply",
            },
        )

        db.session.refresh(mission)
        db.session.refresh(master)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.assigned_tail_number, "N948UP")
        self.assertEqual(mission.tail_source, "alp")
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 24, 7, 24))
        self.assertEqual(mission.eta_source, "alp")
        self.assertEqual(master.preferred_parking, "A01")
        self.assertEqual(MasterFlightSchedule.query.count(), 1)
        self.assertIn(b"API tail differs; ALP will replace API tail.", response.data)

    def test_alp_paste_preview_reports_duplicate_invalid_unmatched_and_missing_rows(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.add_all(
            [
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS0910",
                ),
                self._mission(
                    operation=operation,
                    mission_type="arrival",
                    flight_number="UPS0856",
                ),
            ]
        )
        db.session.commit()
        paste = "\n".join(
            [
                "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tScheduled\t07:24 (S)",
                "24-JUN-2026\t5X 910\tSDF\tN911UP\tA02\tScheduled\t07:25 (S)",
                "24-JUN-2026\tUPS999\tSDF\tN999UP\tA03\tScheduled\t07:26 (S)",
                "BROKEN ROW",
            ]
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={"paste_text": paste, "alp_action": "preview"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DUPLICATE ROWS", response.data)
        self.assertIn(b"UPS0910", response.data)
        self.assertIn(b"N911UP", response.data)
        self.assertIn(b"ARRIVAL PLANNING REVIEW", response.data)
        self.assertIn(b"UPS0999", response.data)
        self.assertIn(b"INVALID ROWS", response.data)
        self.assertIn(b"Expected 7 ALP columns.", response.data)
        self.assertIn(b"CURRENT OPERATION FLIGHTS MISSING FROM PASTE", response.data)
        self.assertIn(b"UPS0856", response.data)

    def test_alp_paste_links_remain_available_on_desktop_and_marked_desktop_only(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        board_pages = [
            f"/motherbrain/operations/{operation.id}/arrivals",
            f"/motherbrain/operations/{operation.id}/departures",
        ]

        detail_response = self.client.get(f"/motherbrain/operations/{operation.id}")
        detail_html = detail_response.data.decode()
        self.assertEqual(detail_response.status_code, 200)
        self.assertIn("manage-sort-sidebar", detail_html)
        self.assertIn(f"/motherbrain/operations/{operation.id}/alp/arrival", detail_html)
        self.assertIn(f"/motherbrain/operations/{operation.id}/alp/departure", detail_html)

        for page in board_pages:
            with self.subTest(page=page):
                response = self.client.get(page)
                html = response.data.decode()

                self.assertEqual(response.status_code, 200)
                self.assertIn("alp-desktop-only", html)
                self.assertIn("/alp/", html)

    def test_alp_import_page_has_mobile_desktop_only_message_and_desktop_form(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("ALP paste entry is desktop-only.", html)
        self.assertIn("ARRIVAL PLANNING", html)
        self.assertIn("alp-mobile-only", html)
        self.assertIn("alp-desktop-only", html)
        self.assertIn('textarea name="paste_text"', html)
        self.assertIn('name="alp_action" value="preview"', html)

    def test_alp_mobile_css_hides_import_links_and_controls_without_overflow(self):
        css = stylesheet_source()

        self.assertIn(".alp-mobile-only", css)
        self.assertIn(".alp-desktop-only", css)
        self.assertIn("@media (max-width: 760px)", css)
        mobile_css = css.split("@media (max-width: 760px)", 1)[1]
        self.assertIn(".alp-desktop-only", mobile_css)
        self.assertIn("display: none !important;", mobile_css)
        self.assertIn(".alp-mobile-only", mobile_css)
        self.assertIn("display: block;", mobile_css)

    def test_planning_labels_replace_alp_paste_buttons_but_old_route_works(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        detail = self.client.get(f"/motherbrain/operations/{operation.id}").data.decode()
        arrivals = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals").data.decode()
        departures = self.client.get(f"/motherbrain/operations/{operation.id}/departures").data.decode()
        old_route = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")

        self.assertEqual(old_route.status_code, 200)
        self.assertIn("Arrival Planning", detail)
        self.assertIn("Departure Planning", detail)
        self.assertIn("ARRIVAL PLANNING", arrivals)
        self.assertIn("DEPARTURE PLANNING", departures)
        self.assertNotIn("ALP ARRIVAL PASTE", detail)
        self.assertNotIn("ALP DEPARTURE PASTE", detail)

    def test_arrival_planning_renders_alp_and_api_unmatched_rows(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.add(
            self._api_review_item(
                operation,
                mission_type="arrival",
                flight_number="UPS0856",
                origin="DFW",
                tail_number="N856UP",
                revised_time_utc=datetime(2026, 6, 24, 7, 56),
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ARRIVAL PLANNING REVIEW", response.data)
        self.assertIn(b"ALP", response.data)
        self.assertIn(b"UPS0999", response.data)
        self.assertIn(b"API", response.data)
        self.assertIn(b"UPS0856", response.data)
        self.assertIn(b"ADD TO CURRENT SORT", response.data)
        self.assertIn(b">HOT</button>", response.data)
        self.assertIn(b"IGNORE", response.data)

    def test_alp_unmatched_preview_persists_in_planning_review(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        preview = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )
        persisted = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")

        marker = FlightApiReviewItem.query.filter_by(review_status="pending").one()
        payload = json.loads(marker.raw_payload)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(marker.review_key, "alp:arrival:0999:SDF:N999UP:202606240724")
        self.assertEqual(payload["source"], "ALP")
        self.assertEqual(payload["reason"], "No current operation mission match.")
        self.assertIn(b"ARRIVAL PLANNING REVIEW", persisted.data)
        self.assertIn(b"ALP", persisted.data)
        self.assertIn(b"LINE 1", persisted.data)
        self.assertIn(b"UPS0999", persisted.data)
        self.assertIn(b"N999UP", persisted.data)
        self.assertIn(b"02:24 Local Jun 24", persisted.data)
        self.assertIn(b"ADD TO CURRENT SORT", persisted.data)
        self.assertIn(b">HOT</button>", persisted.data)
        self.assertIn(b"IGNORE", persisted.data)

    def test_alp_planning_mismatch_detail_shows_current_and_alp_flights(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS1234",
            origin="SDF",
            planned_datetime_local=datetime(2026, 6, 24, 2, 30),
            planned_datetime_utc=datetime(2026, 6, 24, 7, 30),
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS5678\tSDF\tN567UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )
        persisted = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")

        marker = FlightApiReviewItem.query.filter_by(review_status="pending").one()
        payload = json.loads(marker.raw_payload)
        self.assertEqual(payload["reason"], "No current operation mission match.")
        self.assertEqual(
            payload["reason_detail"],
            "Current flight: UPS1234 / ALP flight: UPS5678",
        )
        self.assertIn(b"Current flight: UPS1234 / ALP flight: UPS5678", persisted.data)

    def test_alp_unmatched_apply_persists_in_planning_review(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            origin="SDF",
            planned_datetime_local=datetime(2026, 6, 24, 2, 34),
            planned_datetime_utc=datetime(2026, 6, 24, 7, 34),
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "\n".join(
                    [
                        "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tScheduled\t07:24 (S)",
                        "24-JUN-2026\tUPS999\tDFW\tN999UP\tA02\tScheduled\t07:56 (S)",
                    ]
                ),
                "alp_action": "apply",
            },
        )
        persisted = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")

        db.session.refresh(mission)
        marker = FlightApiReviewItem.query.filter_by(review_status="pending").one()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mission.assigned_tail_number, "N910UP")
        self.assertEqual(mission.tail_source, "alp")
        self.assertEqual(marker.review_key, "alp:arrival:0999:DFW:N999UP:202606240756")
        self.assertIn(b"UPS0999", persisted.data)
        self.assertIn(b"N999UP", persisted.data)
        self.assertIn(b"02:56 Local Jun 24", persisted.data)

    def test_add_persisted_alp_planning_row_creates_mission_and_removes_row(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/add",
            data={
                "line_number": "1",
                "flight_number": "UPS0999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
                "wave": "2",
            },
            follow_redirects=False,
        )
        persisted = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")

        mission = SortDateMission.query.filter_by(flight_number="UPS0999").one()
        marker = FlightApiReviewItem.query.filter_by(review_status="accepted").one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.sort_date_operation_id, operation.id)
        self.assertEqual(mission.wave, "2")
        self.assertEqual(marker.accepted_mission_id, mission.id)
        self.assertEqual(FlightApiReviewItem.query.filter_by(review_status="pending").count(), 0)
        self.assertIn(b"NO UNMATCHED ARRIVAL PLANNING ROWS.", persisted.data)
        self.assertNotIn(b"ADD TO CURRENT SORT</button>", persisted.data)

    def test_hot_persisted_alp_planning_row_marks_hot_and_removes_row(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/departure",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/departure/alp/hot",
            data={
                "line_number": "1",
                "flight_number": "UPS0999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
            },
            follow_redirects=False,
        )
        persisted = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")

        mission = SortDateMission.query.filter_by(flight_number="UPS0999").one()
        marker = FlightApiReviewItem.query.filter_by(review_status="accepted").one()
        hot_state = SortDateTailState.query.filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number="N999UP",
        ).one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.mission_type, "departure")
        self.assertEqual(marker.accepted_mission_id, mission.id)
        self.assertEqual(hot_state.operational_status, "hot")
        self.assertFalse(hasattr(mission, "operational_status"))
        self.assertEqual(FlightApiReviewItem.query.filter_by(review_status="pending").count(), 0)
        self.assertIn(b"NO UNMATCHED DEPARTURE PLANNING ROWS.", persisted.data)
        self.assertNotIn(b"ADD TO CURRENT SORT</button>", persisted.data)

    def test_ignore_persisted_alp_planning_row_removes_row_for_current_operation(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/ignore",
            data={
                "line_number": "1",
                "flight_number": "UPS0999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
            },
            follow_redirects=False,
        )
        persisted = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")

        marker = FlightApiReviewItem.query.filter_by(review_status="ignored").one()
        self.assertEqual(response.status_code, 302)
        self.assertIn("alp:arrival:0999:SDF:N999UP:202606240724", marker.review_key)
        self.assertEqual(SortDateMission.query.count(), 0)
        self.assertEqual(FlightApiReviewItem.query.filter_by(review_status="pending").count(), 0)
        self.assertIn(b"NO UNMATCHED ARRIVAL PLANNING ROWS.", persisted.data)
        self.assertNotIn(b"ADD TO CURRENT SORT</button>", persisted.data)

    def test_arrival_alp_preview_survives_each_unmatched_resolution_action(self):
        actions = (
            ("add", "accepted"),
            ("hot", "accepted"),
            ("ignore", "ignored"),
        )
        for index, (action, expected_status) in enumerate(actions, start=1):
            with self.subTest(action=action):
                operation = self._operation(sort_date=date(2026, 8, index))
                db.session.add(operation)
                db.session.commit()
                target_row = (
                    f"24-JUN-2026\tUPS{900 + index}\tSDF\tN{900 + index}UP"
                    "\tA01\tScheduled\t07:24 (S)"
                )
                remaining_row = (
                    f"24-JUN-2026\tUPS{950 + index}\tDFW\tN{950 + index}UP"
                    "\tA02\tScheduled\t07:56 (S)"
                )
                invalid_row = "BROKEN ALP ROW"
                paste = "\n".join((target_row, remaining_row, invalid_row))
                preview = self.client.post(
                    f"/motherbrain/operations/{operation.id}/alp/arrival",
                    data={"paste_text": paste, "alp_action": "preview"},
                )
                target = FlightApiReviewItem.query.filter_by(
                    sort_date_operation_id=operation.id,
                    flight_number=f"UPS{900 + index:04d}",
                ).one()

                response = self.client.post(
                    f"/motherbrain/operations/{operation.id}/planning/arrival/alp/{action}",
                    data=self._alp_review_item_form(target, wave="2"),
                    follow_redirects=True,
                )
                db.session.refresh(target)

                self.assertEqual(preview.status_code, 200)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(target.review_status, expected_status)
                self.assertIn(target_row.encode(), response.data)
                self.assertIn(remaining_row.encode(), response.data)
                self.assertIn(invalid_row.encode(), response.data)
                self.assertIn(b"Expected 7 ALP columns.", response.data)
                self.assertIn(b"APPLY PREVIEW", response.data)
                self.assertIn(f"UPS{950 + index:04d}".encode(), response.data)
                self.assertIn(b"ADD TO CURRENT SORT", response.data)
                self.assertEqual(
                    SortDateAlpPreview.query.filter_by(
                        sort_date_operation_id=operation.id,
                        mission_type="arrival",
                    ).count(),
                    1,
                )

    def test_departure_alp_preview_survives_each_unmatched_resolution_action(self):
        actions = (
            ("add", "accepted"),
            ("hot", "accepted"),
            ("ignore", "ignored"),
        )
        for index, (action, expected_status) in enumerate(actions, start=11):
            with self.subTest(action=action):
                operation = self._operation(sort_date=date(2026, 8, index))
                db.session.add(operation)
                db.session.commit()
                target_row = (
                    f"24-JUN-2026\tUPS{900 + index}\tSDF\tN{900 + index}UP"
                    "\tA01\tScheduled\t07:24 (S)"
                )
                remaining_row = (
                    f"24-JUN-2026\tUPS{950 + index}\tDFW\tN{950 + index}UP"
                    "\tA02\tScheduled\t07:56 (S)"
                )
                paste = "\n".join((target_row, remaining_row))
                preview = self.client.post(
                    f"/motherbrain/operations/{operation.id}/alp/departure",
                    data={"paste_text": paste, "alp_action": "preview"},
                )
                target = FlightApiReviewItem.query.filter_by(
                    sort_date_operation_id=operation.id,
                    flight_number=f"UPS{900 + index:04d}",
                ).one()

                response = self.client.post(
                    f"/motherbrain/operations/{operation.id}/planning/departure/alp/{action}",
                    data=self._alp_review_item_form(target, wave="1"),
                    follow_redirects=True,
                )
                db.session.refresh(target)

                self.assertEqual(preview.status_code, 200)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(target.review_status, expected_status)
                if action == "add":
                    mission = SortDateMission.query.filter_by(
                        sort_date_operation_id=operation.id,
                        flight_number=target.flight_number,
                    ).one()
                    self.assertEqual(mission.departure_status, "scheduled")
                self.assertIn(target_row.encode(), response.data)
                self.assertIn(remaining_row.encode(), response.data)
                self.assertIn(b"APPLY PREVIEW", response.data)
                self.assertIn(f"UPS{950 + index:04d}".encode(), response.data)
                self.assertIn(b"ADD TO CURRENT SORT", response.data)
                self.assertEqual(
                    SortDateAlpPreview.query.filter_by(
                        sort_date_operation_id=operation.id,
                        mission_type="departure",
                    ).count(),
                    1,
                )

    def test_departure_alp_preview_survives_mark_spare(self):
        operation = self._operation(sort_date=date(2026, 8, 20))
        arrival = self._mission(
            operation,
            "arrival",
            "UPS0800",
            assigned_tail_number="N800UP",
            arrival_status="scheduled",
        )
        db.session.add_all([operation, arrival])
        db.session.commit()
        paste = "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)"
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/departure",
            data={"paste_text": paste, "alp_action": "preview"},
        )

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/mark",
            data={"tail_number": "N800UP"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(paste.encode(), response.data)
        self.assertIn(b"APPLY PREVIEW", response.data)
        self.assertIn(b"UPS0999", response.data)
        self.assertIn(b"ARRIVAL SPARE", response.data)

    def test_alp_row_validation_error_keeps_preview_and_marks_affected_row(self):
        operation = self._operation(sort_date=date(2026, 8, 21))
        db.session.add(operation)
        db.session.commit()
        paste = "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)"
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/departure",
            data={"paste_text": paste, "alp_action": "preview"},
        )
        target = FlightApiReviewItem.query.filter_by(
            sort_date_operation_id=operation.id,
            flight_number="UPS0999",
        ).one()
        invalid_form = self._alp_review_item_form(target)
        invalid_form.pop("wave", None)

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/departure/alp/add",
            data=invalid_form,
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(paste.encode(), response.data)
        self.assertIn(b"APPLY PREVIEW", response.data)
        self.assertIn(b"planning-row-action-error", response.data)
        self.assertIn(b"Wave is required. Select 1 or 2.", response.data)
        self.assertEqual(target.review_status, "pending")

    def test_final_apply_uses_preserved_preview_then_clears_it(self):
        operation = self._operation(sort_date=date(2026, 8, 22))
        mission = self._mission(
            operation,
            "arrival",
            "UPS0910",
            assigned_tail_number="NOLDUP",
            planned_datetime_utc=datetime(2026, 6, 24, 7, 10),
            eta_datetime_utc=datetime(2026, 6, 24, 7, 10),
        )
        db.session.add_all([operation, mission])
        db.session.commit()
        matched_row = "24-JUN-2026\tUPS910\tSDF\tN910UP\tA01\tScheduled\t07:24 (S)"
        unmatched_row = "24-JUN-2026\tUPS999\tDFW\tN999UP\tA02\tScheduled\t07:56 (S)"
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={"paste_text": "\n".join((matched_row, unmatched_row)), "alp_action": "preview"},
        )
        unmatched = FlightApiReviewItem.query.filter_by(
            sort_date_operation_id=operation.id,
            flight_number="UPS0999",
        ).one()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/ignore",
            data=self._alp_review_item_form(unmatched),
        )

        applied = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={"alp_action": "apply"},
        )
        reloaded = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        db.session.refresh(mission)

        self.assertEqual(applied.status_code, 200)
        self.assertEqual(mission.assigned_tail_number, "N910UP")
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 24, 7, 24))
        self.assertEqual(unmatched.review_status, "ignored")
        self.assertEqual(
            SortDateAlpPreview.query.filter_by(sort_date_operation_id=operation.id).count(),
            0,
        )
        self.assertNotIn(matched_row.encode(), reloaded.data)
        self.assertNotIn(b"APPLY PREVIEW", reloaded.data)

    def test_alp_preview_replacement_clear_and_cancel_manage_saved_state(self):
        operation = self._operation(sort_date=date(2026, 8, 23))
        db.session.add(operation)
        db.session.commit()
        old_paste = "24-JUN-2026\tUPS901\tSDF\tN901UP\tA01\tScheduled\t07:24 (S)"
        new_paste = "24-JUN-2026\tUPS902\tDFW\tN902UP\tA02\tScheduled\t07:56 (S)"
        endpoint = f"/motherbrain/operations/{operation.id}/alp/arrival"
        self.client.post(endpoint, data={"paste_text": old_paste, "alp_action": "preview"})
        replaced = self.client.post(
            endpoint,
            data={"paste_text": new_paste, "alp_action": "preview"},
        )
        state = SortDateAlpPreview.query.filter_by(
            sort_date_operation_id=operation.id,
            mission_type="arrival",
        ).one()

        self.assertIn(new_paste.encode(), replaced.data)
        self.assertNotIn(old_paste.encode(), replaced.data)
        self.assertEqual(state.paste_text, new_paste)

        cleared = self.client.post(
            endpoint,
            data={"alp_action": "clear"},
            follow_redirects=True,
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(SortDateAlpPreview.query.count(), 0)
        self.assertEqual(
            FlightApiReviewItem.query.filter_by(review_status="pending").count(),
            0,
        )
        self.assertNotIn(new_paste.encode(), cleared.data)

        self.client.post(endpoint, data={"paste_text": old_paste, "alp_action": "preview"})
        cancelled = self.client.post(
            endpoint,
            data={"alp_action": "cancel"},
            follow_redirects=False,
        )
        self.assertEqual(cancelled.status_code, 302)
        self.assertIn(f"/motherbrain/operations/{operation.id}", cancelled.location)
        self.assertEqual(SortDateAlpPreview.query.count(), 0)
        self.assertEqual(
            FlightApiReviewItem.query.filter_by(review_status="pending").count(),
            0,
        )

    def test_duplicate_alp_add_reuses_existing_current_sort_mission(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0999",
            origin="SDF",
        )
        db.session.add_all([operation, mission])
        db.session.flush()
        db.session.add(
            FlightApiReviewItem(
                sort_date_operation_id=operation.id,
                gateway_id=operation.gateway_id,
                gateway_code=operation.gateway_code,
                sort_date=operation.sort_date,
                sort_name=operation.sort_name,
                mission_type="arrival",
                review_key="alp:arrival:0999:SDF:N999UP:202606240724",
                review_status="pending",
                flight_number="UPS0999",
                origin="SDF",
                destination="RFD",
                revised_time_utc=datetime(2026, 6, 24, 7, 24),
                tail_number="N999UP",
                api_status="ALP",
                raw_payload=json.dumps(
                    {
                        "source": "ALP",
                        "line_number": "1",
                        "reason": "No current operation mission match.",
                    }
                ),
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/add",
            data={
                "line_number": "1",
                "flight_number": "UPS0999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
                "wave": "2",
            },
            follow_redirects=False,
        )

        marker = FlightApiReviewItem.query.filter_by(review_status="accepted").one()
        db.session.refresh(mission)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SortDateMission.query.filter_by(flight_number="UPS0999").count(), 1)
        self.assertEqual(marker.accepted_mission_id, mission.id)
        self.assertEqual(mission.assigned_tail_number, "N999UP")
        self.assertEqual(mission.tail_source, "alp")
        self.assertEqual(mission.wave, "2")

    def test_add_alp_arrival_planning_row_allows_blank_wave_and_stores_null(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/add",
            data={
                "line_number": "1",
                "flight_number": "UPS999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
                "wave": "",
            },
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="UPS0999").one()
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(mission.wave)

    def test_add_alp_arrival_planning_row_persists_selected_wave(self):
        for index, wave in enumerate(("1", "2"), start=1):
            operation = self._operation(sort_date=date(2026, 6, 24 + index))
            db.session.add(operation)
            db.session.commit()

            response = self.client.post(
                f"/motherbrain/operations/{operation.id}/planning/arrival/alp/add",
                data={
                    "line_number": str(index),
                    "flight_number": f"UPS99{index:02d}",
                    "airport": "SDF",
                    "tail_number": f"N99{index}UP",
                    "utc_datetime": "2026-06-24T07:24:00",
                    "reason": "No current operation mission match.",
                    "wave": wave,
                },
                follow_redirects=False,
            )

            mission = SortDateMission.query.filter_by(
                sort_date_operation_id=operation.id,
                flight_number=f"UPS99{index:02d}",
            ).one()
            self.assertEqual(response.status_code, 302)
            self.assertEqual(mission.wave, wave)

    def test_add_alp_arrival_planning_row_rejects_invalid_wave(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/add",
            data={
                "line_number": "1",
                "flight_number": "UPS999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
                "wave": "3",
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Wave must be 1 or 2.", response.data)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_add_api_arrival_planning_row_allows_blank_wave_and_stores_null(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.flush()
        item = self._api_review_item(
            operation,
            mission_type="arrival",
            flight_number="UPS0856",
            origin="SDF",
            tail_number="N856UP",
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/api/{item.id}/add",
            data={"mission_type": "arrival", "wave": ""},
            follow_redirects=False,
        )

        db.session.refresh(item)
        mission = item.accepted_mission
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(mission)
        self.assertIsNone(mission.wave)

    def test_arrival_planning_review_wave_field_is_not_required(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.flush()
        item = self._api_review_item(
            operation,
            mission_type="arrival",
            flight_number="UPS0856",
            origin="SDF",
            tail_number="N856UP",
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.get(
            f"/motherbrain/operations/{operation.id}/alp/arrival"
        )
        html = response.data.decode()
        add_form = html.split(
            f'action="/motherbrain/operations/{operation.id}/planning/api/{item.id}/add"',
            1,
        )[1].split("</form>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn('<select name="wave" aria-label="Wave">', add_form)
        self.assertNotIn('<select name="wave" required', add_form)

    def test_add_api_departure_planning_row_requires_wave(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        item = self._api_review_item(
            operation,
            mission_type="departure",
            flight_number="UPS0856",
            destination="DFW",
            tail_number="N856UP",
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/api/{item.id}/add",
            data={"mission_type": "departure"},
            follow_redirects=True,
        )

        db.session.refresh(item)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Wave is required. Select 1 or 2.", response.data)
        self.assertEqual(SortDateMission.query.count(), 0)
        self.assertEqual(item.review_status, "pending")

    def test_planning_review_preselects_inferred_wave(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        existing = self._mission(
            operation,
            "departure",
            "UPS0856",
            destination="DFW",
            wave="2",
        )
        db.session.add_all([operation, existing])
        db.session.flush()
        item = self._api_review_item(
            operation,
            mission_type="departure",
            flight_number="UPS0856",
            destination="DFW",
            tail_number="N856UP",
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        html = response.data.decode()
        add_form = html.split(
            f'action="/motherbrain/operations/{operation.id}/planning/api/{item.id}/add"',
            1,
        )[1].split("</form>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn('<select name="wave" required aria-label="Wave">', add_form)
        self.assertIn('<option value="2" selected>', add_form)
        self.assertNotIn('<option value="" selected>', add_form)

    def test_departure_planning_renders_alp_and_api_unmatched_rows_with_hot(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.add(
            self._api_review_item(
                operation,
                mission_type="departure",
                flight_number="UPS0856",
                destination="DFW",
                tail_number="N856UP",
                revised_time_utc=datetime(2026, 6, 24, 7, 56),
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/departure",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DEPARTURE PLANNING REVIEW", response.data)
        self.assertIn(b"ALP", response.data)
        self.assertIn(b"UPS0999", response.data)
        self.assertIn(b"API", response.data)
        self.assertIn(b"UPS0856", response.data)
        self.assertIn(b"ADD TO CURRENT SORT", response.data)
        self.assertIn(b'name="wave"', response.data)
        self.assertIn(b"SELECT WAVE", response.data)
        self.assertIn(b">HOT</button>", response.data)
        self.assertIn(b"IGNORE", response.data)

    def test_alp_9xxx_same_tail_normal_outbound_does_not_create_unmatched_row(self):
        operation = self._operation(sort_date=date(2026, 7, 2), sort_name="night")
        normal_outbound = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS1382",
            destination="MEM",
            assigned_tail_number="N409UP",
            planned_datetime_local=datetime(2026, 7, 3, 1, 51),
            planned_datetime_utc=datetime(2026, 7, 3, 6, 51),
        )
        db.session.add_all([operation, normal_outbound])
        db.session.commit()

        paste = "03-JUL-2026\tUPS9329\tRFD\tN409UP\tA01\tScheduled\t05:05 (S)"
        preview = preview_alp_paste(operation, "departure", paste)
        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/departure",
            data={"paste_text": paste, "alp_action": "preview"},
        )

        self.assertEqual(preview["unmatched_rows"], [])
        self.assertEqual(preview["summary"]["unmatched"], 0)
        self.assertEqual(preview["summary"]["suppressed_hot"], 1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FlightApiReviewItem.query.filter_by(review_status="pending").count(), 0)

    def test_api_planning_time_mismatch_detail_shows_current_and_api_times(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0910",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 24, 4, 10),
            planned_datetime_utc=datetime(2026, 6, 24, 9, 10),
        )
        db.session.add_all([operation, mission])
        db.session.flush()
        item = self._api_review_item(
            operation,
            mission_type="departure",
            flight_number="UPS0910",
            destination="SDF",
            revised_time_utc=datetime(2026, 6, 24, 18, 25),
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"departure time mismatch", response.data)
        self.assertIn(b"Current STD: 04:10 / API STD: 13:25", response.data)

    def test_api_planning_destination_mismatch_detail_shows_both_destinations(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        mission = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS0910",
            destination="SDF",
        )
        db.session.add_all([operation, mission])
        db.session.flush()
        item = self._api_review_item(
            operation,
            mission_type="departure",
            flight_number="UPS0910",
            destination="ONT",
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"destination mismatch", response.data)
        self.assertIn(b"Current destination: SDF / API destination: ONT", response.data)

    def test_planning_view_only_user_cannot_use_unmatched_actions(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        item = self._api_review_item(
            operation,
            mission_type="arrival",
            flight_number="UPS0856",
            origin="DFW",
            tail_number="N856UP",
        )
        db.session.add(item)
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )
        self._login_motherbrain_role("simulator-user", "simulator")

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        blocked = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/api/{item.id}/add",
            data={"mission_type": "arrival"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"VIEW ONLY", response.data)
        self.assertIn(b"UPS0999", response.data)
        self.assertNotIn(b"ADD TO CURRENT SORT", response.data)
        self.assertNotIn(b">HOT</button>", response.data)
        self.assertNotIn(b"IGNORE</button>", response.data)
        self.assertIn(b"Access denied.", blocked.data)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_add_alp_arrival_planning_row_creates_current_sort_only_mission(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/add",
            data={
                "line_number": "1",
                "flight_number": "UPS999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
                "wave": "2",
            },
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="UPS0999").one()
        marker = FlightApiReviewItem.query.filter_by(review_status="accepted").one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.sort_date_operation_id, operation.id)
        self.assertEqual(mission.mission_type, "arrival")
        self.assertEqual(mission.origin, "SDF")
        self.assertEqual(mission.destination, "RFD")
        self.assertEqual(mission.assigned_tail_number, "N999UP")
        self.assertEqual(mission.tail_source, "alp")
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 6, 24, 7, 24))
        self.assertEqual(mission.wave, "2")
        self.assertTrue(mission.api_added_current_sort_only)
        self.assertIsNone(mission.master_flight_schedule_id)
        self.assertEqual(marker.accepted_mission_id, mission.id)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)

    def test_add_api_departure_planning_row_creates_current_sort_only_mission(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        item = self._api_review_item(
            operation,
            mission_type="departure",
            flight_number="UPS0856",
            destination="DFW",
            tail_number="N856UP",
            revised_time_utc=datetime(2026, 6, 24, 7, 56),
        )
        db.session.add(item)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/api/{item.id}/add",
            data={"mission_type": "departure", "wave": "2"},
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="UPS0856").one()
        db.session.refresh(item)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.sort_date_operation_id, operation.id)
        self.assertEqual(mission.mission_type, "departure")
        self.assertEqual(mission.destination, "DFW")
        self.assertEqual(mission.assigned_tail_number, "N856UP")
        self.assertEqual(mission.wave, "2")
        self.assertEqual(mission.departure_status, "scheduled")
        self.assertTrue(mission.api_added_current_sort_only)
        self.assertIsNone(mission.master_flight_schedule_id)
        self.assertEqual(item.review_status, "accepted")
        self.assertEqual(item.accepted_mission_id, mission.id)

    def test_hot_departure_planning_row_marks_tail_hot(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/departure/alp/hot",
            data={
                "line_number": "1",
                "flight_number": "UPS999",
                "airport": "SDF",
                "tail_number": "N999UP",
                "utc_datetime": "2026-06-24T07:24:00",
                "reason": "No current operation mission match.",
            },
            follow_redirects=False,
        )

        mission = SortDateMission.query.filter_by(flight_number="UPS0999").one()
        hot_state = SortDateTailState.query.filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number="N999UP",
        ).one()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mission.mission_type, "departure")
        self.assertEqual(hot_state.operational_status, "hot")
        self.assertFalse(hasattr(mission, "operational_status"))

    def test_hot_alp_departure_creates_mission_when_arrival_has_same_flight(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        arrival = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0999",
            origin="EWR",
            destination="RFD",
            assigned_tail_number="N999UP",
            planned_datetime_local=datetime(2026, 6, 24, 1, 20),
            planned_datetime_utc=datetime(2026, 6, 24, 6, 20),
            eta_datetime_utc=datetime(2026, 6, 24, 6, 20),
            eta_source="alp",
        )
        db.session.add_all([operation, arrival])
        db.session.commit()
        form = {
            "line_number": "1",
            "flight_number": "UPS999",
            "airport": "SDF",
            "tail_number": "N999UP",
            "utc_datetime": "2026-06-24T07:24:00",
            "reason": "No current operation mission match.",
        }

        # Legacy method name predates the normalized cross-direction invariant.
        # The October 20 HOT contract explicitly preserves one flight per Sort.
        arrival_snapshot = (arrival.flight_number, arrival.assigned_tail_number, arrival.eta_datetime_utc)
        for _ in range(2):
            denied = self.client.post(
                f"/motherbrain/operations/{operation.id}/planning/departure/alp/hot",
                data=form, follow_redirects=False)
            self.assertEqual(denied.status_code, 302)
            self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id).count(), 1)
            self.assertEqual(SortDateTailState.query.count(), 0)
            self.assertEqual(SortDateParkingAssignment.query.count(), 0)
            self.assertEqual((arrival.flight_number, arrival.assigned_tail_number, arrival.eta_datetime_utc), arrival_snapshot)
        with self.client.session_transaction() as session:
            self.assertTrue(any("flight number already exists" in text for _, text in session['_flashes']))
        # An independent flight identity is legitimate and retains the positive
        # HOT, tail, parking, presentation and repeated-request assertions.
        form['flight_number'] = 'UPS1000'
        first = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/departure/alp/hot",
            data=form,
            follow_redirects=False,
        )
        second = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/departure/alp/hot",
            data=form,
            follow_redirects=False,
        )
        planning = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        parking = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        departures = SortDateMission.query.filter_by(
            sort_date_operation_id=operation.id,
            mission_type="departure",
            flight_number="UPS1000",
        ).all()
        arrival_missions = SortDateMission.query.filter_by(
            sort_date_operation_id=operation.id,
            mission_type="arrival",
            flight_number="UPS0999",
        ).all()
        hot_state = SortDateTailState.query.filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number="N999UP",
        ).one()
        mission_section = planning.data.decode().split(
            "CURRENT DEPARTURE MISSIONS",
            1,
        )[1]

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(len(departures), 1)
        self.assertEqual(len(arrival_missions), 1)
        self.assertEqual(departures[0].destination, "SDF")
        self.assertEqual(departures[0].assigned_tail_number, "N999UP")
        self.assertEqual(
            departures[0].actual_block_out_datetime_utc,
            datetime(2026, 6, 24, 7, 24),
        )
        self.assertEqual(hot_state.operational_status, "hot")
        self.assertEqual(SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=operation.id,
            tail_number="N999UP",
        ).count(), 0)
        self.assertIn("UPS1000", mission_section)
        self.assertIn("N999UP", mission_section)
        self.assertIn("SDF", mission_section)
        self.assertIn("NOT PARKED", mission_section)
        self.assertIn(b"UNPARKED TAILS", parking.data)
        self.assertIn(b"N999UP", parking.data)

    def test_ignore_alp_planning_row_hides_same_row_for_operation(self):
        operation = self._operation(sort_date=date(2026, 6, 24))
        db.session.add(operation)
        db.session.commit()
        form = {
            "line_number": "1",
            "flight_number": "UPS999",
            "airport": "SDF",
            "tail_number": "N999UP",
            "utc_datetime": "2026-06-24T07:24:00",
            "reason": "No current operation mission match.",
        }

        ignore = self.client.post(
            f"/motherbrain/operations/{operation.id}/planning/arrival/alp/ignore",
            data=form,
            follow_redirects=False,
        )
        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            data={
                "paste_text": "24-JUN-2026\tUPS999\tSDF\tN999UP\tA01\tScheduled\t07:24 (S)",
                "alp_action": "preview",
            },
        )

        marker = FlightApiReviewItem.query.filter_by(review_status="ignored").one()
        self.assertEqual(ignore.status_code, 302)
        self.assertIn("alp:arrival:0999:SDF:N999UP:202606240724", marker.review_key)
        self.assertNotIn(b"LINE 1", response.data)
        self.assertNotIn(b"ADD TO CURRENT SORT", response.data)

    def test_window_update_rejects_negative_values(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": "-1"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Window minutes must be 0 or higher.", response.data)
        self.assertIn(b'name="window_minutes" value="-1"', response.data)
        self.assertIsNone(db.session.get(SortDateOperation, operation.id).window_minutes)

    def test_operation_detail_renders_manage_sort_header_and_compact_windows(self):
        operation = self._operation(sort_date=date(2026, 7, 1), window_minutes=18)
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation,
                "departure",
                "UPS1234",
                destination="EWR",
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("RFD Night 07-01-2026", html)
        self.assertIn("manage-sort-operation-title neo-page-title", html)
        self.assertIn("manage-sort-window-form", html)
        self.assertIn("GLOBAL WINDOW", html)
        self.assertNotIn("GLOBAL / LEFT WINDOW", html)
        self.assertIn("data-global-window-input", html)
        self.assertIn("data-wave-window-input", html)
        self.assertIn("disabled", html)
        self.assertGreaterEqual(html.count("18 MIN"), 3)
        self.assertNotIn("ADD MISSION", html)
        self.assertNotIn("<th>FLIGHT</th>", html)
        self.assertNotIn("UPS1234", html)

        css = stylesheet_source()
        self.assertIn(
            "body.motherbrain-desktop-nav-page .manage-sort-operation-page .manage-sort-operation-title",
            css,
        )
        self.assertIn("font-size: clamp(1.35rem, 2vw, 1.8rem);", css)
        self.assertIn("white-space: nowrap;", css)

    def test_mobile_manage_sort_detail_has_compact_locked_layout_hooks(self):
        operation = self._operation(sort_date=date(2026, 7, 1), window_minutes=18)
        db.session.add(operation)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}")
        html = response.data.decode()
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn("motherbrain-mobile-manage-sort-shell", html)
        self.assertIn("data-mobile-manage-sort-compact", html)
        compact=document(response).one(**{'data-mobile-manage-sort-compact':None})
        self.assertIn(operation.sort_name.title(),compact.one('h1').text)
        self.assertIn(operation.gateway_code,compact.one('h1').text)
        self.assertIn('18 MIN',compact.text)
        self.assertEqual(compact.one('input',name='window_minutes').attrs['value'],'18')
        self.assertTrue(compact.findall('form',action=f'/motherbrain/operations/{operation.id}/window'))

    def test_nested_operation_pages_use_document_scrolling(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()
        base = f"/motherbrain/operations/{operation.id}"
        for path in ("/motherbrain/operations", "/motherbrain/operations/new",
                     f"{base}/missions/new?mission_type=arrival",
                     f"{base}/missions/new?mission_type=departure"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(b"motherbrain-mobile-manage-sort-shell", response.data)
                self.assertIn(b"<title>Manage Sort | NeoGateway</title>", response.data)

    def test_operation_window_form_keeps_blank_and_zero_values_distinct(self):
        operation = self._operation(
            window_minutes=None,
            first_wave_window_minutes=0,
            second_wave_window_minutes=None,
        )
        db.session.add(operation)
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}")
        html = response.data.decode()
        first_wave_input = re.search(
            r'<input[^>]+name="first_wave_window_minutes"[^>]*>',
            html,
        ).group(0)

        self.assertEqual(response.status_code, 200)
        self.assertIn('name="window_minutes" value=""', html)
        self.assertIn('name="first_wave_window_minutes" value="0"', html)
        self.assertIn('name="second_wave_window_minutes" value=""', html)
        self.assertNotIn("disabled", first_wave_input)
        self.assertIn('globalInput.value.trim() !== ""', html)
        self.assertGreaterEqual(html.count("TBD"), 3)

    def test_mobile_arrival_planning_renders_simple_current_sort_list(self):
        operation = self._operation(sort_date=date(2026, 7, 2))
        arrival = self._mission(
            operation,
            "arrival",
            "UPS1234",
            assigned_tail_number="N123UP",
            origin="EWR",
            wave="2",
            eta_datetime_utc=datetime(2026, 6, 1, 7, 25),
        )
        db.session.add_all([operation, arrival])
        db.session.flush()
        self._parking_assignment(operation, "N123UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        html = response.data.decode()
        css = stylesheet_source()
        mobile_list = html.split('data-mobile-arrival-list', 1)[1].split("</section>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn("<small>Arrival Planning</small>", html)
        self.assertIn("planning-page planning-page-arrival", html)
        self.assertIn("planning-mobile-current-arrivals", html)
        self.assertIn("RFD · Night · Thu, Jul 02, 2026", html)
        self.assertIn('class="mb-list-head"', mobile_list)
        self.assertIn("planning-mobile-arrival-list", mobile_list)
        self.assertIn("planning-mobile-arrival-row is-arrival-late", mobile_list)
        self.assertIn("data-mobile-arrival-late-row", mobile_list)
        self.assertIn("UPS1234", mobile_list)
        self.assertIn("N123UP", mobile_list)
        self.assertIn("EWR", mobile_list)
        self.assertIn("02:25", mobile_list)
        self.assertIn("+15", mobile_list)
        self.assertIn("planning-mobile-arrival-flight", mobile_list)
        self.assertIn("planning-mobile-arrival-tail", mobile_list)
        self.assertIn("planning-mobile-arrival-origin", mobile_list)
        self.assertIn("planning-mobile-arrival-eta", mobile_list)
        self.assertIn("planning-mobile-arrival-variance", mobile_list)
        self.assertNotIn("planning-mobile-arrival-wave", mobile_list)
        self.assertNotIn("planning-mobile-arrival-parking", mobile_list)
        self.assertNotIn("planning-mobile-arrival-status", mobile_list)
        self.assertNotIn("A01", mobile_list)
        self.assertNotIn("Expected", mobile_list)
        self.assertNotIn(">W2</span>", mobile_list)
        self.assertNotIn("planning-mobile-mission-card", mobile_list)
        self.assertNotIn("Arrival Planning", mobile_list)
        self.assertIn(
            '<h1>Arrival Planning</h1>',
            html,
        )
        self.assertIn("CURRENT ARRIVAL MISSIONS", html)
        self.assertIn(
            "body.mobile-app-chrome .planning-page .alp-mobile-only,\n",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .planning-page > .section-heading,\n",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .planning-page .manage-sort-main > .section-heading,\n",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .mobile-shell-duplicate-title {\n"
            "        display: none !important;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .planning-mobile-current-list {\n"
            "        display: grid;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .planning-mobile-arrival-row {\n"
            "        display: grid;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .planning-mobile-arrival-row.is-arrival-late",
            css,
        )
        self.assertIn("overflow-x: hidden;", css)

    def test_mobile_departure_planning_renders_simple_current_sort_list(self):
        operation = self._operation(sort_date=date(2026, 6, 1))
        departure = self._mission(
            operation,
            "departure",
            "UPS5678",
            assigned_tail_number="N567UP",
            destination="OMA",
        )
        db.session.add_all([operation, departure])
        db.session.flush()
        self._parking_assignment(operation, "N567UP", "B02")
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        html = response.data.decode()
        css = stylesheet_source()
        mobile_list = html.split('data-mobile-departure-list', 1)[1].split("</section>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn("planning-page planning-page-departure", html)
        self.assertIn('<small>Departure Planning</small>', html)
        self.assertIn("planning-mobile-current-departures", html)
        self.assertIn("RFD · Night · Mon, Jun 01, 2026", html)
        self.assertIn('class="mb-list-head"', mobile_list)
        self.assertIn("planning-mobile-departure-list", mobile_list)
        self.assertIn("planning-mobile-departure-row", mobile_list)
        self.assertIn("planning-mobile-departure-flight", mobile_list)
        self.assertIn("planning-mobile-departure-tail", mobile_list)
        self.assertIn("planning-mobile-departure-destination", mobile_list)
        self.assertIn("planning-mobile-departure-parking", mobile_list)
        self.assertIn("UPS5678", mobile_list)
        self.assertIn("N567UP", mobile_list)
        self.assertIn("OMA", mobile_list)
        self.assertIn("B02", mobile_list)
        self.assertIn("data-mobile-tail-swap-options", mobile_list)
        self.assertIn("planning-mobile-tail-swap-details", mobile_list)
        self.assertIn("planning-mobile-tail-swap-button", mobile_list)
        self.assertIn(">Swap</summary>", mobile_list)
        self.assertIn("planning-mobile-tail-swap-form", mobile_list)
        self.assertIn('<select name="replacement_tail"', mobile_list)
        self.assertNotIn("planning-mobile-tail-swap-confirm", mobile_list)
        self.assertNotIn('type="checkbox" name="confirm_tail_swap"', mobile_list)
        self.assertNotIn(">OK<", mobile_list)
        self.assertNotIn("planning-mobile-mission-card", mobile_list)
        self.assertNotIn("planning-mobile-mission-fields", mobile_list)
        self.assertNotIn("PASTE ALP", mobile_list)
        self.assertIn(
            "body.mobile-app-chrome .planning-mobile-departure-row {\n"
            "        display: grid;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome .planning-mobile-tail-swap-details[open] .planning-mobile-tail-swap-form",
            css,
        )
        self.assertIn("body.mobile-app-chrome .planning-mobile-departure-row .planning-mobile-tail-swap", css)

    def test_window_update_accepts_zero_or_positive_values(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": "25"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(db.session.get(SortDateOperation, operation.id).window_minutes, 25)

        self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": "0"},
        )
        self.assertEqual(db.session.get(SortDateOperation, operation.id).window_minutes, 0)

        self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": ""},
        )
        self.assertIsNone(db.session.get(SortDateOperation, operation.id).window_minutes)

    def test_window_update_accepts_wave_specific_overrides(self):
        operation = self._operation(window_minutes=20)
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={
                "window_minutes": "20",
                "first_wave_window_minutes": "5",
                "second_wave_window_minutes": "35",
            },
            follow_redirects=False,
        )

        updated = db.session.get(SortDateOperation, operation.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated.window_minutes, 20)
        self.assertEqual(updated.first_wave_window_minutes, 5)
        self.assertEqual(updated.second_wave_window_minutes, 35)

    def test_global_override_preserves_stored_wave_values_when_inputs_are_disabled(self):
        operation = self._operation(
            window_minutes=None,
            first_wave_window_minutes=5,
            second_wave_window_minutes=35,
        )
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": "0"},
            follow_redirects=False,
        )

        updated = db.session.get(SortDateOperation, operation.id)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(updated.window_minutes, 0)
        self.assertEqual(updated.first_wave_window_minutes, 5)
        self.assertEqual(updated.second_wave_window_minutes, 35)

    def test_blank_wave_inputs_persist_as_null(self):
        operation = self._operation(
            window_minutes=10,
            first_wave_window_minutes=5,
            second_wave_window_minutes=35,
        )
        db.session.add(operation)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={
                "window_minutes": "",
                "first_wave_window_minutes": "8",
                "second_wave_window_minutes": "",
            },
            follow_redirects=False,
        )

        updated = db.session.get(SortDateOperation, operation.id)
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(updated.window_minutes)
        self.assertEqual(updated.first_wave_window_minutes, 8)
        self.assertIsNone(updated.second_wave_window_minutes)

    def test_window_update_recalculates_current_sort_timing_without_mutating_operations(self):
        operation = self._operation(window_minutes=None)
        mission = self._mission(
            operation,
            "departure",
            "UPS2200",
            wave="1",
            assigned_tail_number="N220UP",
            destination="SDF",
            planned_datetime_local=datetime(2026, 6, 1, 2, 0),
            pure_pull_time_local=time(1, 10),
            mix_pull_time_local=time(1, 30),
            actual_pure_pull_time_local=time(1, 12),
            actual_mix_pull_time_local=time(1, 33),
            departure_status="ramp_load_complete",
        )
        db.session.add_all([operation, mission])
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/window",
            data={"window_minutes": "15"},
            follow_redirects=False,
        )

        updated_mission = db.session.get(SortDateMission, mission.id)
        timing = mission_display_timing_data(updated_mission, operation)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(timing["adjusted_planned_departure_time"], datetime(2026, 6, 1, 2, 15))
        self.assertEqual(timing["adjusted_pure_pull_time"], time(1, 25))
        self.assertEqual(timing["adjusted_mix_pull_time"], time(1, 45))
        self.assertEqual(updated_mission.actual_pure_pull_time_local, time(1, 12))
        self.assertEqual(updated_mission.actual_mix_pull_time_local, time(1, 33))
        self.assertEqual(updated_mission.departure_status, "ramp_load_complete")
        self.assertEqual(updated_mission.assigned_tail_number, "N220UP")

    def _add_master(self, **overrides):
        values = {
            "gateway_code": "RFD",
            "sort_name": "night",
            "mission_type": "departure",
            "wave": "1",
            "flight_number": "DEP001",
            "aircraft_type": "",
            "origin": "RFD",
            "destination": "SDF",
            "active": True,
            "active_days": "monday,tuesday",
            "planned_time_local": time(2, 10),
        }
        if overrides.get("mission_type") == "arrival":
            values["origin"] = "SDF"
            values["destination"] = "RFD"
        values.update(overrides)
        master = MasterFlightSchedule(**values)
        db.session.add(master)
        return master

    def _gateway(self, code, name):
        gateway = Gateway.query.filter_by(code=code).first()
        if gateway:
            return gateway

        gateway = Gateway(code=code, name=name, is_active=True)
        db.session.add(gateway)
        db.session.flush()
        return gateway

    def _add_matrix_cell(self, day_of_week, sort_name, gateway=None, is_active=True):
        gateway = gateway or self.rfd_gateway
        matrix_cell = GatewaySortMatrix(
            gateway_id=gateway.id,
            gateway_code=gateway.code,
            day_of_week=day_of_week,
            sort_name=sort_name,
            is_active=is_active,
        )
        db.session.add(matrix_cell)
        return matrix_cell

    def _add_matrix_days(self, sort_name, days, gateway=None):
        return [
            self._add_matrix_cell(day, sort_name, gateway=gateway)
            for day in days
        ]

    def test_parking_plan_landing_lists_planned_sort_before_active_window(self):
        operation = self._parking_operation(now=datetime(2026, 6, 18, 10, 0))
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get("/motherbrain/parking-plan")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Parking Plan", response.data)
        self.assertIn(b"SELECT A PLANNED OR CURRENT SORT OPERATION", response.data)
        self.assertIn(b"PLANNED", response.data)
        self.assertIn(b"NIGHT", response.data)
        self.assertIn(b"SORT DATE 2026-06-18", response.data)
        self.assertIn(f'href="/motherbrain/parking-plan/{operation.id}"'.encode(), response.data)
        self.assertNotIn(b"UNPARKED TAILS", response.data)
        self.assertNotIn(b"NO CURRENT SORT OPERATION", response.data)

    def test_parking_plan_selected_operation_renders_sidebar_left_rail_and_board(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Parking Plan", response.data)
        self.assertIn(b"motherbrain-parking-plan-page", response.data)
        self.assertIn(b"<h1>Parking Plan</h1>", response.data)
        self.assertIn(b'data-motherbrain-desktop-side-nav', response.data)
        self.assertIn(b"parking-layout-with-sidebar", response.data)
        self.assertIn(b"parking-left-rail", response.data)
        self.assertIn(b"manage-sort-sidebar", response.data)
        self.assertIn(f'href="/motherbrain/operations/{operation.id}"'.encode(), response.data)
        self.assertIn(
            f'href="/motherbrain/operations/{operation.id}/alp/arrival"'.encode(),
            response.data,
        )
        self.assertIn(
            f'href="/motherbrain/operations/{operation.id}/alp/departure"'.encode(),
            response.data,
        )
        self.assertIn(f'href="/motherbrain/parking-plan/{operation.id}"'.encode(), response.data)
        self.assertIn(f'href="/motherbrain/master-schedule?operation_id={operation.id}"'.encode(), response.data)
        self.assertIn(b'href="/motherbrain/system-settings"', response.data)
        self.assertIn(f'href="/motherbrain/flight-api-review?operation_id={operation.id}"'.encode(), response.data)
        self.assertIn(b"UNPARKED TAILS", response.data)
        self.assertIn(b"N457UP", response.data)
        self.assertIn(b"R01", response.data)
        self.assertIn(b"A01", response.data)
        self.assertIn(b"E10", response.data)
        self.assertEqual(response.data.count(b"data-lane-number"), 108)
        self.assertIn(b"data-slot-number", response.data)
        self.assertIn(b"SLOT 1", response.data)
        self.assertIn(b"data-slot-expand", response.data)
        self.assertIn(b"Show A01 Slot 2", response.data)
        self.assertNotIn(b"LANE 1", response.data)
        self.assertNotIn(b"LANE 2", response.data)
        self.assertIn(b"data-parking-tail", response.data)
        self.assertIn(b"data-parking-tail-assigned=\"0\"", response.data)
        self.assertIn(b"data-parking-selection-status", response.data)
        self.assertIn(b"data-parking-unassign-drop", response.data)
        self.assertIn(f'data-unassign-url="/motherbrain/parking-plan/{operation.id}/unassign"'.encode(), response.data)
        self.assertIn(b"parking-mobile-assignment", response.data)
        self.assertNotIn(b"parking-checklist", response.data)
        self.assertNotIn(b"parking-checklist-wrap", response.data)
        self.assertNotIn(b"<th>TAIL</th>", response.data)
        self.assertNotIn(b"<th>ARR</th>", response.data)
        self.assertNotIn(b"<th>DEP</th>", response.data)
        self.assertNotIn(b"<th>PARK</th>", response.data)
        self.assertIn(
            f'href="/motherbrain/parking-rules?operation_id={operation.id}"'.encode(),
            response.data,
        )
        self.assertIn(b"Parking Rules", response.data)
        self.assertIn(f'action="/motherbrain/parking-plan/{operation.id}/assign"'.encode(), response.data)

    def test_parking_plan_clear_button_renders_when_tails_are_parked(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"CLEAR PARKING", response.data)
        self.assertIn(
            f'action="/motherbrain/parking-plan/{operation.id}/clear"'.encode(),
            response.data,
        )

    def test_parking_plan_clear_button_unassigns_current_operation_only(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        other_operation = self._operation(sort_date=date(2026, 6, 19))
        db.session.add(other_operation)
        db.session.flush()
        self._parking_pair(other_operation, "N999UP", destination="SDF")
        self._parking_assignment(operation, "N457UP", "A01")
        self._parking_assignment(operation, "N349UP", "A02")
        other_assignment = self._parking_assignment(other_operation, "N999UP", "B01")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/clear",
            follow_redirects=True,
        )
        first_assignment = self._parking_assignment_for_tail(operation, "N457UP")
        second_assignment = self._parking_assignment_for_tail(operation, "N349UP")
        db.session.refresh(other_assignment)
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("Cleared 2 parked tail assignment(s) for this sort.", html)
        self.assertIsNone(first_assignment.position_code)
        self.assertIsNone(first_assignment.ramp_code)
        self.assertIsNone(first_assignment.lane_number)
        self.assertIsNone(second_assignment.position_code)
        self.assertIsNone(second_assignment.ramp_code)
        self.assertIsNone(second_assignment.lane_number)
        self.assertEqual(other_assignment.position_code, "B01")
        self.assertEqual(other_assignment.ramp_code, "B")
        self.assertEqual(other_assignment.lane_number, 1)
        self.assertIn("N457UP", html)
        self.assertIn("N349UP", html)
        self.assertIn("data-parking-tail-assigned=\"0\"", html)
        self.assertNotIn('data-occupied-tail="N457UP"', html)
        self.assertNotIn('data-occupied-tail="N349UP"', html)

    def test_motherbrain_alert_tray_renders_empty_state_on_key_pages(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        pages = [
            "/motherbrain/manage-sort",
            f"/motherbrain/operations/{operation.id}/alp/arrival",
            f"/motherbrain/operations/{operation.id}/alp/departure",
            f"/motherbrain/operations/{operation.id}/arrivals",
            f"/motherbrain/operations/{operation.id}/departures",
            f"/motherbrain/parking-plan/{operation.id}",
            f"/motherbrain/parking-rules?operation_id={operation.id}",
        ]

        for path in pages:
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                self.assertIn(b'data-motherbrain-alert-tray', response.data)
                self.assertIn(b'data-alert-count="0"', response.data)
                self.assertIn(b"data-motherbrain-alert-toggle", response.data)
                self.assertIn(b"My Alerts", response.data)
                self.assertIn(b"No alerts.", response.data)

    def test_my_alert_tray_renders_outside_motherbrain_without_operational_alerts(self):
        response = self.client.get("/rfd")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'data-my-alerts-tray', response.data)
        self.assertIn(b'data-motherbrain-alert-tray', response.data)
        self.assertIn(b"My Alerts", response.data)
        self.assertIn(b"No alerts.", response.data)

    def test_motherbrain_alert_tray_renders_active_alert_rows(self):
        db.session.add(
            MotherBrainAlert(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                severity="warning",
                title="Parking plan needs review",
                message="One tail needs conflict review.",
                related_url="/motherbrain/parking-plan",
                related_label="VIEW PARKING PLAN",
            )
        )
        db.session.commit()

        response = self.client.get("/motherbrain", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Parking plan needs review", response.data)
        self.assertIn(b"One tail needs conflict review.", response.data)
        self.assertIn(b"WARNING", response.data)
        self.assertIn(b"VIEW PARKING PLAN", response.data)
        self.assertNotIn(b"No alerts.", response.data)

    def test_motherbrain_alert_tray_scopes_parking_alerts_to_selected_operation(self):
        operation_a = self._parking_operation()
        self._parking_pair(operation_a, "N457UP", aircraft_type="757")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.flush()
        self._parking_assignment(operation_a, "N457UP", "D01")
        operation_b = self._operation(sort_date=date(2026, 6, 19), sort_name="night")
        db.session.add(operation_b)
        db.session.commit()

        sort_a_response = self.client.get(f"/motherbrain/parking-plan/{operation_a.id}")
        alert = MotherBrainAlert.query.filter_by(active=True).one()

        self.assertEqual(sort_a_response.status_code, 200)
        self.assertEqual(alert.sort_date_operation_id, operation_a.id)
        self.assertIn(b"Blocked parking position", sort_a_response.data)
        self.assertIn(f"/motherbrain/parking-plan/{operation_a.id}".encode(), sort_a_response.data)
        self.assertIn(b'<span class="motherbrain-alert-count">1</span>', sort_a_response.data)

        sort_b_response = self.client.get(f"/motherbrain/parking-plan/{operation_b.id}")

        self.assertEqual(sort_b_response.status_code, 200)
        self.assertNotIn(b"Blocked parking position", sort_b_response.data)
        self.assertIn(b"No alerts.", sort_b_response.data)
        self.assertIn(b'<span class="motherbrain-alert-count">0</span>', sort_b_response.data)

    def test_motherbrain_alert_tray_scopes_legacy_parking_alert_keys(self):
        operation_a = self._parking_operation()
        operation_b = self._operation(sort_date=date(2026, 6, 19), sort_name="night")
        db.session.add(operation_b)
        db.session.flush()
        db.session.add(
            MotherBrainAlert(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                alert_key=f"parking-physical:{operation_a.id}:legacy-conflict",
                severity="critical",
                title="Legacy parking conflict",
                message="Old alert should remain tied to its operation key.",
                related_url=f"/motherbrain/parking-plan/{operation_a.id}",
                related_label="VIEW PARKING PLAN",
                permission_key="motherbrain.parking_conflicts.view",
                active=True,
            )
        )
        db.session.commit()

        sort_a_response = self.client.get(f"/motherbrain/operations/{operation_a.id}")
        sort_b_response = self.client.get(f"/motherbrain/operations/{operation_b.id}")

        self.assertEqual(sort_a_response.status_code, 200)
        self.assertEqual(sort_b_response.status_code, 200)
        self.assertIn(b"Legacy parking conflict", sort_a_response.data)
        self.assertIn(b"VIEW PARKING PLAN", sort_a_response.data)
        self.assertNotIn(b"Legacy parking conflict", sort_b_response.data)
        self.assertIn(b"No alerts.", sort_b_response.data)

    def test_motherbrain_restricted_alerts_respect_future_permission_key(self):
        from app.services.motherbrain_alerts import motherbrain_alert_context

        db.session.add(
            MotherBrainAlert(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                severity="critical",
                title="Restricted parking conflict",
                message="Future parking conflict detail.",
                permission_key="motherbrain.parking_conflicts.view",
            )
        )
        db.session.commit()

        denied = motherbrain_alert_context(
            self.rfd_gateway,
            can_view_permission=lambda _permission_key: False,
        )
        allowed = motherbrain_alert_context(
            self.rfd_gateway,
            can_view_permission=lambda _permission_key: True,
        )

        self.assertFalse(denied["has_alerts"])
        self.assertEqual(denied["count"], 0)
        self.assertTrue(allowed["has_alerts"])
        self.assertEqual(allowed["count"], 1)
        self.assertEqual(allowed["alerts"][0].title, "Restricted parking conflict")

    def test_parking_rules_page_renders_and_persists_settings(self):
        operation = self._parking_operation()
        arrival_key = parking_schedule_rule_key("arrival", "UPS0948", "SDF")
        departure_key = parking_schedule_rule_key("departure", "UPS1076", "EWR")
        self._add_master(
            mission_type="arrival",
            flight_number="UPS0948",
            origin="SDF",
            destination="RFD",
        )
        self._add_master(
            mission_type="departure",
            flight_number="UPS1076",
            origin="RFD",
            destination="EWR",
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Parking Rules", response.data)
        self.assertIn(b"ARRIVAL PREFERRED PARKING", response.data)
        self.assertIn(b"ARRIVAL REQUIRED PARKING", response.data)
        self.assertIn(b"DEPARTURE PREFERRED PARKING", response.data)
        self.assertIn(b"DEPARTURE REQUIRED PARKING", response.data)
        self.assertIn(b"UPS0948 / SDF", response.data)
        self.assertIn(b"UPS1076 / EWR", response.data)
        self.assertIn(b"Required parking is a HARD rule.", response.data)
        self.assertIn(b"Preferred parking is a SOFT rule.", response.data)
        self.assertIn(b"SELECT MASTER PLAN ROW", response.data)
        self.assertIn(b"SELECT RAMP OR POSITION", response.data)
        self.assertNotIn(b"SAVE PARKING RULES", response.data)
        self.assertIn(b"SAVE DEFAULTS / OTHER RULES", response.data)
        self.assertIn(b'data-parking-rule-section="arrival_parking_preference"', response.data)
        self.assertIn(b'data-parking-rule-section="arrival_parking_requirement"', response.data)
        self.assertIn(b'data-parking-rule-section="departure_parking_preference"', response.data)
        self.assertIn(b'data-parking-rule-section="departure_parking_requirement"', response.data)
        self.assertIn(b'name="save_row" value="arrival_parking_preference:new"', response.data)
        self.assertIn(b'name="save_row" value="arrival_parking_requirement:new"', response.data)
        self.assertIn(b'name="save_row" value="departure_parking_preference:new"', response.data)
        self.assertIn(b'name="save_row" value="departure_parking_requirement:new"', response.data)
        self.assertNotIn(b"ORIGIN RAMP RULES", response.data)
        self.assertNotIn(b"ORIGIN RAMP REQUIREMENTS", response.data)
        self.assertNotIn(b"ORIGIN RAMP RESTRICTIONS", response.data)
        self.assertNotIn(b"ORIGIN RAMP PREFERENCES", response.data)
        self.assertIn(b"AIRCRAFT TYPE RESTRICTIONS", response.data)
        self.assertIn(b"AIRCRAFT TYPE PREFERENCES", response.data)
        self.assertIn(b"BLOCKED PARKING POSITIONS", response.data)
        self.assertIn(b'<select name="new_blocked_parking_position_subject"', response.data)
        self.assertIn(b'<option value="A01"', response.data)
        self.assertIn(b'<option value="R01"', response.data)
        self.assertNotIn(b'placeholder="D1, D01, R1, A9, A10"', response.data)
        self.assertIn(b"OPTIMIZER DEFAULTS", response.data)
        self.assertIn(b"PHYSICAL PARKING RULES", response.data)
        self.assertIn(b"OPTIMIZER RULE REPORT", response.data)
        self.assertIn(b"HARD RULES", response.data)
        self.assertIn(b"SOFT RULES", response.data)
        self.assertIn(b"CURRENT SETTINGS", response.data)
        self.assertIn(b"Ramp balancing: active soft rule", response.data)
        self.assertIn(b"Preferred Max Per Ramp", response.data)
        self.assertIn(b"active soft limit when set", response.data)
        self.assertIn(b"757 preferred on 04/08 positions", response.data)
        self.assertIn(b"Avoid 04/08 when valid alternatives exist", response.data)
        self.assertIn(b"Blocked-position relief for 04/08", response.data)
        self.assertIn(b"Deice spacing: active soft rule", response.data)
        self.assertIn(b"skipped automatically when needed", response.data)
        self.assertIn(b"Inbound ETA same-ramp spacing: active soft rule", response.data)
        self.assertIn(b"01-04 / 05-08 side balance: active soft rule", response.data)
        self.assertIn(b"Arrival preferred parking", response.data)
        self.assertIn(b"Arrival required parking", response.data)
        self.assertIn(b"Departure preferred parking", response.data)
        self.assertIn(b"Departure required parking", response.data)
        self.assertNotIn(b"757 preference for 04/08: planned / inactive", response.data)
        self.assertNotIn(b"Avoid 04/08: planned / inactive", response.data)
        self.assertIn(b"Hard-blocked parking positions", response.data)
        self.assertIn(
            b"Aircraft Type Restrictions are HARD / NOT ALLOWED rules.",
            response.data,
        )
        self.assertIn(
            b"A restriction row means not allowed on this ramp.",
            response.data,
        )
        self.assertNotIn(b"NOT ALLOWED, not allowed", response.data)
        self.assertNotIn(b"allows allows", response.data.lower())
        self.assertIn(
            b"Aircraft Type Preferences are SOFT optimizer guidance.",
            response.data,
        )
        self.assertIn(b'<select name="new_aircraft_type_ramp_restriction_subject"', response.data)
        self.assertIn(b'<select name="new_aircraft_type_ramp_preference_subject"', response.data)
        self.assertIn(b'<option value="A300"', response.data)
        self.assertIn(b'<option value="747"', response.data)
        self.assertIn(b'<option value="757"', response.data)
        self.assertIn(b'<option value="767"', response.data)
        self.assertIn(b"09/10 throat parking is optional, with 10 filled before 9.", response.data)
        self.assertIn(f'href="/motherbrain/parking-plan/{operation.id}"'.encode(), response.data)

        save_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                "operation_id": str(operation.id),
                "include_remote_default": "1",
                "deice_spacing_threshold_minutes": "22",
                "inbound_same_ramp_spacing_minutes": "7",
                "preferred_max_per_ramp": "6",
                "new_arrival_parking_preference_subject": arrival_key,
                "new_arrival_parking_preference_ramp": "A01",
                "new_arrival_parking_requirement_subject": arrival_key,
                "new_arrival_parking_requirement_ramp": "A",
                "new_departure_parking_preference_subject": departure_key,
                "new_departure_parking_preference_ramp": "B",
                "new_departure_parking_requirement_subject": departure_key,
                "new_departure_parking_requirement_ramp": "B01",
                "new_aircraft_type_ramp_restriction_subject": "767",
                "new_aircraft_type_ramp_restriction_ramp": "R",
                "new_aircraft_type_ramp_preference_subject": "a300",
                "new_aircraft_type_ramp_preference_ramp": "THROAT",
                "new_blocked_parking_position_subject": "d1",
            },
        )

        self.assertEqual(save_response.status_code, 302)
        settings = MotherBrainParkingSettings.query.filter_by(
            gateway_id=self.rfd_gateway.id,
        ).one()
        self.assertTrue(settings.include_remote_default)
        self.assertFalse(settings.include_throat_default)
        self.assertEqual(settings.deice_spacing_threshold_minutes, 22)
        self.assertEqual(settings.inbound_same_ramp_spacing_minutes, 7)
        self.assertEqual(settings.preferred_max_per_ramp, 6)
        rules = {
            (
                rule.rule_category,
                rule.subject_type,
                rule.subject_value,
                rule.ramp_code,
                rule.rule_behavior,
            )
            for rule in MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
            ).all()
        }
        self.assertIn(
            ("arrival_parking_preference", "arrival_plan", arrival_key, "A01", "preferred"),
            rules,
        )
        self.assertIn(
            ("arrival_parking_requirement", "arrival_plan", arrival_key, "A", "required"),
            rules,
        )
        self.assertIn(
            ("departure_parking_preference", "departure_plan", departure_key, "B", "preferred"),
            rules,
        )
        self.assertIn(
            ("departure_parking_requirement", "departure_plan", departure_key, "B01", "required"),
            rules,
        )
        self.assertIn(
            ("aircraft_type_ramp_restriction", "aircraft_type", "767", "R", "forbidden"),
            rules,
        )
        self.assertIn(
            ("aircraft_type_ramp_preference", "aircraft_type", "A300", "THROAT", "preferred"),
            rules,
        )
        self.assertIn(
            ("blocked_parking_position", "position", "D01", "D", "forbidden"),
            rules,
        )
        arrival_requirement_rule = MotherBrainParkingRule.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            rule_category=ARRIVAL_PARKING_REQUIREMENT,
            subject_value=arrival_key,
            ramp_code="A",
        ).one()

        reload_response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(f'value="{arrival_key}"'.encode(), reload_response.data)
        self.assertIn(f'value="{departure_key}"'.encode(), reload_response.data)
        self.assertIn(
            f'value="arrival_parking_requirement:{arrival_requirement_rule.id}"'.encode(),
            reload_response.data,
        )
        self.assertIn(b'name="new_arrival_parking_requirement_subject"', reload_response.data)
        self.assertIn(b"value=\"A01\"", reload_response.data)
        self.assertIn(b"value=\"B01\"", reload_response.data)
        self.assertIn(b"value=\"767\"", reload_response.data)
        self.assertIn(b"value=\"D01\"", reload_response.data)
        self.assertIn(b"value=\"22\"", reload_response.data)
        self.assertIn(b"value=\"7\"", reload_response.data)
        self.assertIn(b"Inbound Same-Ramp Spacing", reload_response.data)
        self.assertIn(b"value=\"6\"", reload_response.data)
        self.assertIn(b"Preferred Max Per Ramp", reload_response.data)

    def test_parking_rules_page_renders_and_persists_building_lineup_belt_preferences(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"BUILDING LINEUP BELT PARKING PREFERENCES", response.data)
        self.assertEqual(
            [pair["pair_key"] for pair in BUILDING_LINEUP_PARKING_BELT_PAIRS],
            [
                "1/4",
                "4/6",
                "6/9",
                "9/13",
                "13/17",
                "17/21",
                "21/24",
                "24/26",
                "26/29",
                "29/32",
                "32/34",
            ],
        )
        for pair in BUILDING_LINEUP_PARKING_BELT_PAIRS:
            self.assertIn(f'data-belt-pair="{pair["pair_key"]}"'.encode(), response.data)
        self.assertNotIn(b'data-belt-pair="34/37"', response.data)
        self.assertIn(b"Remote only applies when Remote parking is enabled.", response.data)
        section_html = self._html_section(
            response.data.decode("utf-8"),
            "parking-rule-section-building-lineup-belt-preferences",
        )
        self.assertNotIn(">ACTION<", section_html)
        self.assertNotIn('name="building_lineup_belt_preference_pair"', section_html)
        self.assertNotIn("parking-belt-preference-save\" name=\"building_lineup_belt_preference_pair", section_html)
        self.assertEqual(section_html.count("SAVE BUILDING LINEUP PREFERENCES"), 1)
        css = stylesheet_source()
        preferences_row_rule = re.search(
            r"\.parking-belt-preferences-row\s*\{(?P<body>.*?)\n\}",
            css,
            re.DOTALL,
        ).group("body")
        self.assertIn(
            "grid-template-columns: minmax(74px, 0.72fr) repeat(6, minmax(76px, 1fr));",
            preferences_row_rule,
        )
        self.assertNotIn("minmax(82px, 0.72fr)", preferences_row_rule)

        save_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(
                operation,
                {
                    "4/6": ["A", "B"],
                    "17/21": ["C", "D"],
                },
            ),
        )

        self.assertEqual(save_response.status_code, 302)
        self.assertTrue(
            save_response.location.endswith("#parking-rule-section-building-lineup-belt-preferences")
        )
        preferences = active_belt_pair_preference_map(self.rfd_gateway)
        self.assertEqual(preferences["4/6"], ("A", "B"))
        self.assertEqual(preferences["17/21"], ("C", "D"))
        saved_rows = {
            (rule.subject_value, rule.ramp_code, rule.rule_behavior)
            for rule in MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            ).all()
        }
        self.assertIn(("4/6", "A", BELT_PAIR_PREFERENCE_BEHAVIOR), saved_rows)
        self.assertIn(("4/6", "B", BELT_PAIR_PREFERENCE_BEHAVIOR), saved_rows)
        self.assertIn(("17/21", "C", BELT_PAIR_PREFERENCE_BEHAVIOR), saved_rows)
        self.assertIn(("17/21", "D", BELT_PAIR_PREFERENCE_BEHAVIOR), saved_rows)

        reload_response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="A" checked', reload_response.data)
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="B" checked', reload_response.data)
        self.assertIn(b'name="building_lineup_belt_preference_17_21" value="C" checked', reload_response.data)
        self.assertIn(b'name="building_lineup_belt_preference_17_21" value="D" checked', reload_response.data)

    def test_parking_rules_belt_preference_bulk_save_reload_update_and_clear(self):
        operation = self._parking_operation()
        db.session.commit()

        first_save = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(operation, {"4/6": ["A"]}),
        )

        self.assertEqual(first_save.status_code, 302)
        self.assertTrue(
            first_save.location.endswith(
                "#parking-rule-section-building-lineup-belt-preferences"
            )
        )
        first_reload = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="A" checked', first_reload.data)
        self.assertNotIn(b'name="building_lineup_belt_preference_4_6" value="B" checked', first_reload.data)

        second_save = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(operation, {"4/6": ["A", "B"]}),
        )

        self.assertEqual(second_save.status_code, 302)
        second_reload = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="A" checked', second_reload.data)
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="B" checked', second_reload.data)

        update_save = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(operation, {"4/6": ["C"]}),
        )

        self.assertEqual(update_save.status_code, 302)
        self.assertEqual(active_belt_pair_preference_map(self.rfd_gateway)["4/6"], ("C",))
        update_reload = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertNotIn(b'name="building_lineup_belt_preference_4_6" value="A" checked', update_reload.data)
        self.assertNotIn(b'name="building_lineup_belt_preference_4_6" value="B" checked', update_reload.data)
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="C" checked', update_reload.data)

        clear_save = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(operation, {}),
        )

        self.assertEqual(clear_save.status_code, 302)
        self.assertEqual(active_belt_pair_preference_map(self.rfd_gateway)["4/6"], ())
        clear_reload = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertNotIn(b'name="building_lineup_belt_preference_4_6" value="C" checked', clear_reload.data)

    def test_parking_rules_belt_preference_bulk_save_clears_complete_grid(self):
        operation = self._parking_operation()
        self._belt_preference("4/6", "A")
        self._belt_preference("6/9", "B")
        self._belt_preference("17/21", "C")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(operation, {}),
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            ).count(),
            0,
        )
        preferences = active_belt_pair_preference_map(self.rfd_gateway)
        for pair in BUILDING_LINEUP_PARKING_BELT_PAIRS:
            self.assertEqual(preferences[pair["pair_key"]], ())

    def test_parking_rules_belt_preference_bulk_save_preserves_other_belt_pairs(self):
        operation = self._parking_operation()
        self._belt_preference("6/9", "D")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(
                operation,
                {
                    "4/6": ["A", "B"],
                    "6/9": ["D"],
                },
            ),
        )

        self.assertEqual(response.status_code, 302)
        preferences = active_belt_pair_preference_map(self.rfd_gateway)
        self.assertEqual(preferences["4/6"], ("A", "B"))
        self.assertEqual(preferences["6/9"], ("D",))

    def test_parking_rules_belt_preference_bulk_save_isolates_other_parking_rules(self):
        operation = self._parking_operation()
        settings = MotherBrainParkingSettings(
            gateway_id=self.rfd_gateway.id,
            gateway_code=self.rfd_gateway.code,
            include_remote_default=False,
            include_throat_default=False,
            deice_spacing_threshold_minutes=15,
            inbound_same_ramp_spacing_minutes=5,
            preferred_max_per_ramp=None,
        )
        existing_rule = self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.add(settings)
        db.session.commit()

        data = self._belt_preferences_bulk_post_data(operation, {"4/6": ["A", "B"]})
        data.update(
            {
                "include_remote_default": "1",
                "include_throat_default": "1",
                "deice_spacing_threshold_minutes": "99",
                "inbound_same_ramp_spacing_minutes": "88",
                "preferred_max_per_ramp": "77",
                "rule_ids": [str(existing_rule.id)],
                f"delete_rule_{existing_rule.id}": "1",
                "new_aircraft_type_ramp_restriction_subject": "767",
                "new_aircraft_type_ramp_restriction_ramp": "R",
            }
        )
        response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=data,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(active_belt_pair_preference_map(self.rfd_gateway)["4/6"], ("A", "B"))
        reloaded_settings = MotherBrainParkingSettings.query.filter_by(
            gateway_id=self.rfd_gateway.id,
        ).one()
        self.assertFalse(reloaded_settings.include_remote_default)
        self.assertFalse(reloaded_settings.include_throat_default)
        self.assertEqual(reloaded_settings.deice_spacing_threshold_minutes, 15)
        self.assertEqual(reloaded_settings.inbound_same_ramp_spacing_minutes, 5)
        self.assertIsNone(reloaded_settings.preferred_max_per_ramp)
        self.assertIsNotNone(db.session.get(MotherBrainParkingRule, existing_rule.id))
        self.assertEqual(
            MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=AIRCRAFT_TYPE_RAMP_RESTRICTION,
                subject_value="767",
                ramp_code="R",
            ).count(),
            0,
        )

    def test_parking_rules_belt_preferences_are_gateway_scoped_and_idempotent(self):
        operation = self._parking_operation()
        dfw_gateway = Gateway(code="DFW", name="NeoDFW", is_active=True)
        db.session.add(dfw_gateway)
        db.session.flush()
        self._belt_preference("4/6", "E", gateway=dfw_gateway)
        db.session.commit()

        for _index in range(2):
            response = self.client.post(
                f"/motherbrain/parking-rules?operation_id={operation.id}",
                data=self._belt_preferences_bulk_post_data(operation, {"4/6": ["A", "B"]}),
            )
            self.assertEqual(response.status_code, 302)

        self.assertEqual(active_belt_pair_preference_map(self.rfd_gateway)["4/6"], ("A", "B"))
        self.assertEqual(active_belt_pair_preference_map(dfw_gateway)["4/6"], ("E",))
        saved = MotherBrainParkingRule.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            rule_category=BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            subject_type=BELT_PAIR_SUBJECT_TYPE,
            subject_value="4/6",
        ).all()
        self.assertEqual(len(saved), 2)
        self.assertEqual({row.ramp_code for row in saved}, {"A", "B"})

    def test_parking_rules_belt_preference_rejects_invalid_pair_and_ignores_invalid_ramps(self):
        operation = self._parking_operation()
        self._belt_preference("6/9", "D")
        db.session.commit()

        invalid_pair_data = self._belt_preferences_bulk_post_data(operation, {"6/9": ["D"]})
        invalid_pair_data["building_lineup_belt_preference_2_5"] = ["A"]
        invalid_pair_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=invalid_pair_data,
        )
        invalid_ramp_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                **self._belt_preferences_bulk_post_data(operation, {"6/9": ["D"]}),
                "building_lineup_belt_preference_4_6": ["Z"],
            },
        )

        self.assertEqual(invalid_pair_response.status_code, 302)
        self.assertEqual(invalid_ramp_response.status_code, 302)
        preferences = active_belt_pair_preference_map(self.rfd_gateway)
        self.assertEqual(preferences["4/6"], ())
        self.assertEqual(preferences["6/9"], ("D",))
        invalid_rows = MotherBrainParkingRule.query.filter(
            MotherBrainParkingRule.gateway_id == self.rfd_gateway.id,
            MotherBrainParkingRule.rule_category == BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            MotherBrainParkingRule.subject_value.in_(["2/5", "4/6"]),
        ).all()
        self.assertEqual(invalid_rows, [])

    def test_parking_rules_belt_preference_csrf_protected_post_persists(self):
        operation = self._parking_operation()
        db.session.commit()
        self.app.config["CSRF_PROTECT_TESTING"] = True

        page = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        token = self._csrf_token(page)
        data = self._belt_preferences_bulk_post_data(operation, {"4/6": ["A", "B"]})
        data["csrf_token"] = token
        response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=data,
        )
        reload_response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")

        self.assertEqual(response.status_code, 302)
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="A" checked', reload_response.data)
        self.assertIn(b'name="building_lineup_belt_preference_4_6" value="B" checked', reload_response.data)

    def test_parking_optimizer_uses_belt_preferences_saved_through_route_after_fresh_load(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX", aircraft_type="757")
        self._lineup_destination("runout_1", east_destination_1="LAX")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data=self._belt_preferences_bulk_post_data(operation, {"4/6": ["A", "B"]}),
        )
        db.session.expire_all()
        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(response.status_code, 302)
        self.assertEqual(suggestion["building_lineup_belt_pair"], "4/6")
        self.assertEqual(suggestion["building_lineup_preferred_ramps"], ("A", "B"))
        self.assertTrue(suggestion["building_lineup_belt_preference_applied"])

    def test_parking_rules_belt_preference_empty_and_invalid_values_do_not_save(self):
        operation = self._parking_operation()
        self._belt_preference("4/6", "A")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                **self._belt_preferences_bulk_post_data(operation),
                "building_lineup_belt_preference_4_6": ["Z"],
                "building_lineup_belt_preference_2_5": ["A"],
            },
        )

        self.assertEqual(
            MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            ).count(),
            0,
        )
        self.assertEqual(active_belt_pair_preference_map(self.rfd_gateway)["4/6"], ())

    def test_parking_rules_belt_preference_schema_sync_is_idempotent(self):
        self._belt_preference("4/6", "A")
        db.session.commit()

        sync_local_sqlite_schema(self.app)
        sync_local_sqlite_schema(self.app)
        db.session.commit()

        saved = MotherBrainParkingRule.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            rule_category=BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            subject_type=BELT_PAIR_SUBJECT_TYPE,
            subject_value="4/6",
            ramp_code="A",
        ).all()
        self.assertEqual(len(saved), 1)

    def test_parking_rules_row_save_persists_rule_without_resetting_defaults(self):
        operation = self._parking_operation()
        arrival_key = parking_schedule_rule_key("arrival", "UPS0948", "SDF")
        self._add_master(
            mission_type="arrival",
            flight_number="UPS0948",
            origin="SDF",
            destination="RFD",
        )
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                include_remote_default=True,
                include_throat_default=True,
                deice_spacing_threshold_minutes=22,
                inbound_same_ramp_spacing_minutes=7,
                preferred_max_per_ramp=6,
            )
        )
        db.session.commit()

        save_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                "operation_id": str(operation.id),
                "new_arrival_parking_requirement_subject": arrival_key,
                "new_arrival_parking_requirement_ramp": "A01",
                "new_arrival_parking_requirement_note": "Gate preference",
                "save_row": "arrival_parking_requirement:new",
            },
        )

        self.assertEqual(save_response.status_code, 302)
        saved_rule = MotherBrainParkingRule.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            rule_category=ARRIVAL_PARKING_REQUIREMENT,
            subject_value=arrival_key,
            ramp_code="A01",
        ).one()
        self.assertEqual(saved_rule.rule_behavior, "required")
        self.assertEqual(saved_rule.note, "Gate preference")

        settings = MotherBrainParkingSettings.query.filter_by(
            gateway_id=self.rfd_gateway.id,
        ).one()
        self.assertTrue(settings.include_remote_default)
        self.assertTrue(settings.include_throat_default)
        self.assertEqual(settings.deice_spacing_threshold_minutes, 22)
        self.assertEqual(settings.inbound_same_ramp_spacing_minutes, 7)
        self.assertEqual(settings.preferred_max_per_ramp, 6)

        reload_response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(
            f'value="arrival_parking_requirement:{saved_rule.id}"'.encode(),
            reload_response.data,
        )
        self.assertIn(b'name="new_arrival_parking_requirement_subject"', reload_response.data)

    def test_parking_rules_dropdowns_use_dark_theme_styles(self):
        css = stylesheet_source()

        self.assertIn(".parking-rules-row select", css)
        self.assertIn("background-image:", css)
        self.assertIn(".parking-rules-table select option", css)
        self.assertIn("background: #05070a;", css)
        self.assertIn("body.motherbrain-desktop-nav-page .parking-rules-page", css)
        self.assertIn("width: min(100%, 1680px);", css)
        self.assertIn("body.motherbrain-desktop-nav-page .parking-rules-page .table-wrap", css)
        self.assertIn("overflow-x: visible;", css)
        self.assertIn("body.motherbrain-desktop-nav-page .parking-rules-table.wide-data-table", css)
        self.assertIn("table-layout: fixed;", css)
        self.assertIn("body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-page", css)
        self.assertIn("body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-table td", css)
        self.assertIn("grid-template-columns: minmax(76px, 0.42fr) minmax(0, 1fr);", css)

    def test_parking_rules_sort_by_ramp_and_restore_rule_context_after_actions(self):
        operation = self._parking_operation()
        first_rule = self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "767",
            "B",
        )
        second_rule = self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "747",
            "A",
        )
        third_rule = self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "757",
            "A",
        )
        db.session.commit()

        context = parking_rules_context(self.rfd_gateway, operation=operation)
        ordered_rules = context["rules_by_category"][AIRCRAFT_TYPE_RAMP_RESTRICTION]
        self.assertEqual(
            [rule.id for rule in ordered_rules],
            [second_rule.id, third_rule.id, first_rule.id],
        )

        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(f'id="parking-rule-{second_rule.id}"'.encode(), response.data)
        self.assertIn(b'data-parking-rules-form', response.data)
        self.assertIn(b'data-parking-rule-anchor', response.data)
        self.assertIn(b'data-parking-rule-ramp', response.data)

        save_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                "operation_id": str(operation.id),
                "rule_ids": str(third_rule.id),
                f"subject_value_{third_rule.id}": third_rule.subject_value,
                f"ramp_code_{third_rule.id}": third_rule.ramp_code,
                f"active_{third_rule.id}": "1",
                f"note_{third_rule.id}": "Saved in place",
                "return_to": f"parking-rule-{third_rule.id}",
            },
            follow_redirects=False,
        )
        self.assertEqual(save_response.status_code, 302)
        self.assertEqual(
            save_response.headers["Location"],
            f"/motherbrain/parking-rules?operation_id={operation.id}#parking-rule-{third_rule.id}",
        )

        delete_response = self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                "operation_id": str(operation.id),
                "rule_ids": str(second_rule.id),
                f"delete_rule_{second_rule.id}": "1",
                "return_to": f"parking-rule-{third_rule.id}",
            },
            follow_redirects=False,
        )
        self.assertEqual(delete_response.status_code, 302)
        self.assertEqual(
            delete_response.headers["Location"],
            f"/motherbrain/parking-rules?operation_id={operation.id}#parking-rule-{third_rule.id}",
        )
        self.assertIsNone(db.session.get(MotherBrainParkingRule, second_rule.id))

    def test_parking_rules_desktop_rows_use_compact_structure(self):
        css = stylesheet_source()

        self.assertIn(
            "body.motherbrain-desktop-nav-page .parking-rules-card {",
            css,
        )
        self.assertIn("min-height: 30px;", css)
        self.assertIn("padding: 5px 6px;", css)
        self.assertIn("scroll-margin-top: 104px;", css)
        self.assertIn("flex-wrap: nowrap;", css)

    def test_mobile_parking_rules_page_has_no_horizontal_table_layout_hooks(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        css = stylesheet_source()

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"motherbrain-parking-rules-page", response.data)
        self.assertIn(b"Aircraft Type Restrictions", response.data)
        self.assertIn(b"Blocked Parking Positions", response.data)
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-card .table-wrap {\n"
            "        width: 100%;\n"
            "        overflow-x: hidden;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-table,\n"
            "    body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-table tbody,\n"
            "    body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-table tr,\n"
            "    body.mobile-app-chrome.motherbrain-parking-rules-page .parking-rules-table td {\n"
            "        display: block;",
            css,
        )

    def test_parking_rules_blocked_positions_normalize_and_reload(self):
        operation = self._parking_operation()
        db.session.commit()

        cases = ("D1", "R1", "A9", "A10")
        for raw_position in cases:
            self.client.post(
                f"/motherbrain/parking-rules?operation_id={operation.id}",
                data={"new_blocked_parking_position_subject": raw_position},
            )

        saved = {
            rule.subject_value
            for rule in MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=BLOCKED_PARKING_POSITION,
            ).all()
        }
        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")

        self.assertEqual(saved, {"D01", "R01", "A09", "A10"})
        self.assertIn(b"Active Blocked Positions", response.data)
        self.assertIn(b"D01", response.data)
        self.assertIn(b"R01", response.data)
        self.assertIn(b"A09", response.data)
        self.assertIn(b"A10", response.data)

    def test_parking_rules_blocked_position_select_rejects_comma_entry(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        self.assertIn(b'<select name="new_blocked_parking_position_subject"', response.data)
        self.assertNotIn(b'placeholder="D1, D01, R1, A9, A10"', response.data)

        self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={"new_blocked_parking_position_subject": "D01,D02"},
        )

        self.assertEqual(
            MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=BLOCKED_PARKING_POSITION,
            ).count(),
            0,
        )

    def test_parking_rules_legacy_origin_restrictions_do_not_render_editor(self):
        legacy_restriction = MotherBrainParkingRule(
            gateway_id=self.rfd_gateway.id,
            gateway_code=self.rfd_gateway.code,
            rule_category=ORIGIN_RAMP_RESTRICTION,
            subject_type="origin",
            subject_value="DFW",
            ramp_code="E",
            rule_behavior="forbidden",
            active=True,
        )
        db.session.add(legacy_restriction)
        db.session.add(
            MotherBrainParkingRule(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                rule_category=ORIGIN_RAMP_PREFERENCE,
                subject_type="origin",
                subject_value="ONT",
                ramp_code="A",
                rule_behavior="preferred",
                active=True,
            )
        )
        db.session.commit()

        response = self.client.get("/motherbrain/parking-rules")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ARRIVAL PREFERRED PARKING", response.data)
        self.assertIn(b"DEPARTURE REQUIRED PARKING", response.data)
        self.assertNotIn(b"ORIGIN RAMP REQUIREMENTS", response.data)
        self.assertNotIn(b"value=\"ONT\"", response.data)
        self.assertNotIn(b"ORIGIN RAMP RESTRICTIONS", response.data)
        self.assertNotIn(b"value=\"DFW\"", response.data)

        save_response = self.client.post(
            "/motherbrain/parking-rules",
            data={
                "rule_ids": [str(legacy_restriction.id)],
                f"delete_rule_{legacy_restriction.id}": "1",
                "new_origin_ramp_restriction_subject": "PHL",
                "new_origin_ramp_restriction_ramp": "B",
            },
        )

        self.assertEqual(save_response.status_code, 302)
        self.assertIsNotNone(db.session.get(MotherBrainParkingRule, legacy_restriction.id))
        self.assertIsNone(
            MotherBrainParkingRule.query.filter_by(
                gateway_id=self.rfd_gateway.id,
                rule_category=ORIGIN_RAMP_RESTRICTION,
                subject_value="PHL",
            ).first()
        )

    def test_parking_aircraft_type_resolver_maps_tail_digits(self):
        cases = {
            "N123UP": "A300",
            "N312UP": "767",
            "N412UP": "757",
            "N512UP": "747",
            "N612UP": "747",
            "N912UP": "767",
            "TAIL": "UNKNOWN",
            "N712UP": "UNKNOWN",
            "": "UNKNOWN",
        }

        for tail_number, expected_type in cases.items():
            with self.subTest(tail_number=tail_number):
                self.assertEqual(
                    resolve_parking_aircraft_type_from_tail(tail_number),
                    expected_type,
                )

    def test_parking_rules_view_permission_is_enforced(self):
        ensure_default_permission_rules()
        view_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_rules.view",
        ).one()
        view_rule.minimum_role = "master"
        db.session.commit()
        self._login_motherbrain_role("ParkingRulesSimulator", "simulator")

        response = self.client.get("/motherbrain/parking-rules")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/rfd", response.headers["Location"])

    def test_parking_rules_edit_permission_is_enforced(self):
        ensure_default_permission_rules()
        view_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_rules.view",
        ).one()
        edit_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_rules.edit",
        ).one()
        view_rule.minimum_role = "simulator"
        edit_rule.minimum_role = "master"
        db.session.commit()
        self._login_motherbrain_role("ParkingRulesViewOnly", "simulator")

        get_response = self.client.get("/motherbrain/parking-rules")
        self.assertEqual(get_response.status_code, 200)
        self.assertIn(b"VIEW ONLY", get_response.data)
        self.assertNotIn(b"SAVE PARKING RULES", get_response.data)
        self.assertNotIn(b"parking-rule-row-save", get_response.data)
        self.assertNotIn(b"SAVE BUILDING LINEUP PREFERENCES", get_response.data)

        post_response = self.client.post(
            "/motherbrain/parking-rules",
            data={
                "include_remote_default": "1",
                "new_arrival_parking_requirement_subject": "UPS0948|SDF",
                "new_arrival_parking_requirement_ramp": "A",
            },
        )

        self.assertEqual(post_response.status_code, 302)
        self.assertEqual(MotherBrainParkingRule.query.count(), 0)

        bulk_post_response = self.client.post(
            "/motherbrain/parking-rules",
            data={
                "building_lineup_belt_preferences_present": "1",
                "save_building_lineup_belt_preferences": "1",
                "building_lineup_belt_preference_4_6": ["A", "B"],
            },
        )

        self.assertEqual(bulk_post_response.status_code, 302)
        self.assertEqual(MotherBrainParkingRule.query.count(), 0)

    def test_parking_rules_edit_permission_defaults_to_simulator(self):
        ensure_default_permission_rules()
        edit_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_rules.edit",
        ).one()
        self.assertEqual(edit_rule.minimum_role, "simulator")

        self._login_motherbrain_role("ParkingRulesDefaultSimulator", "simulator")
        get_response = self.client.get("/motherbrain/parking-rules")
        self.assertEqual(get_response.status_code, 200)
        self.assertNotIn(b"SAVE PARKING RULES", get_response.data)
        self.assertIn(b"parking-rule-row-save", get_response.data)
        self.assertIn(b"SAVE DEFAULTS / OTHER RULES", get_response.data)

        post_response = self.client.post(
            "/motherbrain/parking-rules",
            data={
                "new_arrival_parking_requirement_subject": "UPS0948|SDF",
                "new_arrival_parking_requirement_ramp": "A",
            },
        )

        self.assertEqual(post_response.status_code, 302)
        saved_rule = MotherBrainParkingRule.query.filter_by(
            gateway_id=self.rfd_gateway.id,
            rule_category=ARRIVAL_PARKING_REQUIREMENT,
            subject_value="UPS0948|SDF",
            ramp_code="A",
        ).one()
        self.assertEqual(saved_rule.rule_behavior, "required")

    def test_parking_rules_default_permissions_block_lower_roles_from_saving(self):
        ensure_default_permission_rules()
        view_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_rules.view",
        ).one()
        edit_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_rules.edit",
        ).one()
        self.assertEqual(view_rule.minimum_role, "simulator")
        self.assertEqual(edit_rule.minimum_role, "simulator")

        self._login_motherbrain_role("ParkingRulesDefaultOperator", "operator")

        get_response = self.client.get("/motherbrain/parking-rules")
        self.assertEqual(get_response.status_code, 302)
        self.assertIn("/rfd", get_response.headers["Location"])

        post_response = self.client.post(
            "/motherbrain/parking-rules",
            data={
                "new_arrival_parking_requirement_subject": "UPS0948|SDF",
                "new_arrival_parking_requirement_ramp": "A",
            },
        )

        self.assertEqual(post_response.status_code, 302)
        self.assertEqual(MotherBrainParkingRule.query.count(), 0)

    def test_parking_optimizer_permission_keys_render_in_permission_matrix(self):
        ensure_default_permission_rules()

        response = self.client.get("/motherbrain/permissions")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"motherbrain.parking_rules.view", response.data)
        self.assertIn(b"motherbrain.parking_rules.edit", response.data)
        self.assertIn(b"motherbrain.parking_optimizer.run", response.data)
        self.assertIn(b"motherbrain.parking_optimizer.apply", response.data)
        self.assertIn(b"motherbrain.parking_conflicts.view", response.data)

    def test_parking_tail_visibility_is_not_removed_by_mission_cancellation(self):
        operation = self._parking_operation()
        arrival, departure = self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{arrival.id}/cancel",
            follow_redirects=True,
        )
        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{departure.id}/cancel",
            follow_redirects=True,
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("N457UP", html)
        self.assertIn('data-occupied-tail="N457UP"', html)
        self.assertIn("MISSION CANCELLED", html)
        self.assertIn("PARKED TAILS WITHOUT ACTIVE MISSION", html)
        self.assertIn("parking-summary-grid", html)
        self.assertIn("TOTAL TAILS", html)
        self.assertIn("ASSIGNED", html)
        self.assertIn("UNPARKED TAILS", html)
        self.assertNotIn("CHECK ASSIGNMENTS", html)
        self.assertNotIn("NOT PARKED ACTIVE MISSIONS", html)

    def test_parking_tail_oos_action_marks_red_and_keeps_assignment_and_mission_active(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/tail-status",
            data={"tail_number": "N457UP", "operational_status": "oos"},
            follow_redirects=True,
        )
        db.session.refresh(arrival)
        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(tail_state.is_out_of_service)
        self.assertEqual(tail_state.operational_status, "oos")
        self.assertFalse(hasattr(arrival, "operational_status"))
        self.assertNotEqual(arrival.arrival_status, "cancelled")
        self.assertEqual(assignment.position_code, "A01")
        self.assertEqual(assignment.lane_number, 1)
        self.assertIn('data-tail-oos="1"', html)
        self.assertIn('data-tail-operational-status="oos"', html)
        self.assertIn("parking-tail-card is-oos", html)
        self.assertIn("parking-badge parking-badge-oos", html)
        self.assertIn(">OOS</span>", html)
        self.assertIn(">EDIT</button>", html)
        self.assertIn('name="operational_status" value="normal"', html)
        self.assertNotIn('name="operational_status" value="spare"', html)
        self.assertIn('name="operational_status" value="hot"', html)
        self.assertNotIn("MARK OOS", html)
        self.assertNotIn("RESTORE / GREEN", html)
        self.assertIn('data-occupied-tail="N457UP"', html)
        status_html = html.split('class="parking-status-panel', 1)[1].split(
            'class="parking-layout"',
            1,
        )[0]
        self.assertIn("OOS / RED TAILS WITH ACTIVE MISSIONS", status_html)
        self.assertIn("N457UP", status_html)
        self.assertIn("A01-1", status_html)
        self.assertIn("ARR57", status_html)
        self.assertIn("DEP57", status_html)

    def test_newly_assigned_tail_defaults_green_not_oos(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        card_html = self._parking_tail_card_html(html, "N457UP")

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-tail-oos="0"', card_html)
        self.assertIn('data-tail-operational-status="normal"', card_html)
        self.assertNotIn(" is-oos", card_html)
        self.assertNotIn("parking-badge-oos", card_html)
        self.assertNotIn("OOS / RED", card_html)
        self.assertNotIn("RESTORE / GREEN", card_html)
        self.assertNotIn("MARK OOS", card_html)
        self.assertIn(">EDIT</button>", card_html)

    def test_parked_tail_card_renders_compact_desktop_arr_tail_dep_layout(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N125UP",
            arrival_local=datetime(2026, 6, 18, 23, 9),
            departure_local=datetime(2026, 6, 19, 3, 14),
            origin="PHL",
            destination="DFW",
        )
        self._parking_assignment(operation, "N125UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        card_html = self._parking_tail_card_html(html, "N125UP")
        desktop_html = card_html.split('class="parking-tail-placed-desktop"', 1)[1].split(
            'class="parking-tail-placed-mobile"',
            1,
        )[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn("parking-tail-route-line parking-tail-arrival-line", desktop_html)
        self.assertIn("ARR", desktop_html)
        self.assertIn("PHL", desktop_html)
        self.assertIn("23:19", desktop_html)
        self.assertIn('class="parking-tail-number">N125UP</strong>', desktop_html)
        self.assertIn("parking-tail-route-line parking-tail-departure-line", desktop_html)
        self.assertIn("DEP", desktop_html)
        self.assertIn("DFW", desktop_html)
        self.assertIn("03:14", desktop_html)
        self.assertNotIn("ARR25", desktop_html)
        self.assertNotIn("DEP25", desktop_html)
        self.assertIn(">EDIT</button>", card_html)
        self.assertNotIn("MARK OOS", card_html)

    def test_known_oos_tail_state_renders_oos_badge_and_restore_control(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        tail_state.is_out_of_service = True
        tail_state.operational_status = "oos"
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        card_html = self._parking_tail_card_html(html, "N457UP")

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-tail-oos="1"', card_html)
        self.assertIn('data-tail-operational-status="oos"', card_html)
        self.assertIn("parking-tail-card is-oos", card_html)
        self.assertIn("parking-badge parking-badge-oos", card_html)
        self.assertIn(">OOS</span>", card_html)
        self.assertIn(">EDIT</button>", card_html)
        self.assertNotIn("RESTORE / GREEN", card_html)
        self.assertNotIn("MARK OOS", card_html)

    def test_parking_tail_restore_green_does_not_restore_cancelled_mission(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/tail-status",
            data={"tail_number": "N457UP", "operational_status": "oos"},
        )
        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{arrival.id}/cancel",
            follow_redirects=True,
        )

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/tail-status",
            data={"tail_number": "N457UP", "operational_status": "normal"},
            follow_redirects=True,
        )
        db.session.refresh(arrival)
        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertFalse(tail_state.is_out_of_service)
        self.assertEqual(tail_state.operational_status, "normal")
        self.assertEqual(arrival.arrival_status, "cancelled")
        self.assertEqual(assignment.position_code, "A01")
        self.assertIn(">EDIT</button>", html)
        self.assertNotIn("MARK OOS", html)
        self.assertNotIn("RESTORE / GREEN", html)
        self.assertIn('data-occupied-tail="N457UP"', html)

    def test_mission_cancel_and_restore_do_not_change_parking_tail_oos_status(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/tail-status",
            data={"tail_number": "N457UP", "operational_status": "oos"},
        )

        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{arrival.id}/cancel",
            follow_redirects=True,
        )
        after_cancel = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/{arrival.id}/restore",
            follow_redirects=True,
        )
        db.session.refresh(after_cancel)
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertTrue(after_cancel.is_out_of_service)
        self.assertEqual(after_cancel.operational_status, "oos")
        self.assertEqual(assignment.position_code, "A01")
        self.assertEqual(assignment.lane_number, 1)
        self.assertIn("parking-tail-card is-oos", html)
        self.assertIn('data-occupied-tail="N457UP"', html)

    def test_parking_plan_unattached_tail_label_renders_for_parked_tail_without_mission(self):
        operation = self._parking_operation()
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N999UP",
                ramp_code="A",
                position_code="A01",
                lane_number=1,
            )
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        slot_html = html.split('data-occupied-tail="N999UP"', 1)[1].split(
            "</article>",
            1,
        )[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn("N999UP", slot_html)
        self.assertIn("UNATTACHED TAIL", slot_html)
        self.assertIn('data-occupied-tail="N999UP"', html)
        status_html = html.split('class="parking-status-panel', 1)[1].split(
            'class="parking-layout"',
            1,
        )[0]
        self.assertIn("PARKED TAILS WITHOUT ACTIVE MISSION", status_html)
        self.assertIn("N999UP", status_html)
        self.assertIn("A01-1", status_html)
        self.assertIn("UNATTACHED TAIL", status_html)
        self.assertIn('href="#PARKING-TAIL-N999UP"', status_html)

    def test_parking_plan_hides_redundant_status_panel_for_unparked_tails(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertNotIn('class="parking-status-panel', html)
        self.assertIn("UNPARKED TAILS", html)
        self.assertIn("N349UP", html)
        self.assertIn("ONT", html)
        self.assertNotIn("CHECK ASSIGNMENTS", html)
        self.assertNotIn("UNASSIGNED TAILS", html)
        self.assertNotIn("NOT PARKED ACTIVE MISSIONS", html)

    def test_parking_plan_hides_status_panel_when_all_assigned_and_clean(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertNotIn('class="parking-status-panel', html)
        self.assertIn("UNPARKED TAILS", html)
        self.assertIn("All current-sort tails are assigned", html)
        self.assertNotIn("NO PARKING CONFLICTS", html)

    def test_parking_status_helper_detects_duplicate_conflicts(self):
        tail_rows = [
            {"tail": "N111UP", "assigned_position": "A01-1"},
            {"tail": "N222UP", "assigned_position": ""},
        ]
        assignments = [
            SimpleNamespace(
                tail_number="N111UP",
                ramp_code="A",
                position_code="A01",
                lane_number=1,
            ),
            SimpleNamespace(
                tail_number="N111UP",
                ramp_code="B",
                position_code="B02",
                lane_number=2,
            ),
            SimpleNamespace(
                tail_number="N333UP",
                ramp_code="A",
                position_code="A01",
                lane_number=1,
            ),
        ]

        status = parking_status_for_rows(tail_rows, assignments)

        self.assertEqual(status["summary"]["total_tails_needing_parking"], 2)
        self.assertEqual(status["summary"]["assigned_tails"], 1)
        self.assertEqual(status["summary"]["unassigned_tails"], 1)
        self.assertEqual(status["unassigned_tails"], ["N222UP"])
        self.assertEqual(status["conflict_count"], 2)
        self.assertTrue(status["has_conflicts"])
        self.assertEqual(status["duplicate_tail_conflicts"][0]["tail"], "N111UP")
        self.assertEqual(
            status["duplicate_tail_conflicts"][0]["locations"],
            ["A01 Slot 1", "B02 Slot 2"],
        )
        self.assertEqual(
            status["duplicate_tail_conflicts"][0]["anchor"],
            "PARKING-TAIL-N111UP",
        )
        self.assertEqual(
            status["duplicate_slot_conflicts"][0]["position"],
            "A01 Slot 1",
        )
        self.assertEqual(
            status["duplicate_slot_conflicts"][0]["tails"],
            ["N111UP", "N333UP"],
        )
        self.assertEqual(
            status["duplicate_slot_conflicts"][0]["anchor"],
            "PARKING-POSITION-A01",
        )

    def test_parking_validator_allows_manual_normal_bank_out_of_fill_order(self):
        operation = self._parking_operation()
        for tail, position in (
            ("N457UP", "A03"),
            ("N458UP", "D03"),
            ("N459UP", "D06"),
        ):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A03")
        self._parking_assignment(operation, "N458UP", "D03")
        self._parking_assignment(operation, "N459UP", "D06")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertNotIn("A03 cannot be used until A01, A02 are filled.", messages)
        self.assertNotIn("D03 cannot be used until D01, D02 are filled.", messages)
        self.assertNotIn("D06 cannot be used until D05 are filled.", messages)
        self.assertFalse(any(conflict.reason == "normal_bank_fill_order" for conflict in conflicts))

    def test_configurable_parking_rules_default_on_render_and_persist_independently(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-rules?operation_id={operation.id}")
        settings = MotherBrainParkingSettings.query.filter_by(
            gateway_id=self.rfd_gateway.id
        ).one()

        self.assertTrue(settings.prevent_767_adjacent_to_a300)
        self.assertTrue(settings.force_767_to_position_4_8)
        self.assertTrue(settings.prevent_a300_in_position_5)
        self.assertIn(b"PREVENT 767 ADJACENT TO A300", response.data)
        self.assertIn(b"FORCE 767 TO POSITION 4/8", response.data)
        self.assertIn(b"PREVENT A300 IN POSITION 5", response.data)

        self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                "operation_id": str(operation.id),
                "parking_rule_settings_present": "1",
                "force_767_to_position_4_8": "1",
                "prevent_a300_in_position_5": "1",
            },
        )
        db.session.refresh(settings)
        self.assertFalse(settings.prevent_767_adjacent_to_a300)
        self.assertTrue(settings.force_767_to_position_4_8)
        self.assertTrue(settings.prevent_a300_in_position_5)

        self.client.post(
            f"/motherbrain/parking-rules?operation_id={operation.id}",
            data={
                "operation_id": str(operation.id),
                "parking_rule_settings_present": "1",
                "prevent_767_adjacent_to_a300": "1",
                "force_767_to_position_4_8": "1",
                "prevent_a300_in_position_5": "1",
            },
        )
        db.session.refresh(settings)
        self.assertTrue(settings.prevent_767_adjacent_to_a300)
        self.assertTrue(settings.force_767_to_position_4_8)
        self.assertTrue(settings.prevent_a300_in_position_5)

    def test_parking_rule_schema_sync_backfills_existing_settings_to_on(self):
        db.session.execute(text("DROP TABLE motherbrain_parking_settings"))
        db.session.execute(
            text(
                "CREATE TABLE motherbrain_parking_settings ("
                "id INTEGER PRIMARY KEY, "
                "gateway_id INTEGER NOT NULL, "
                "gateway_code VARCHAR(8) NOT NULL, "
                "include_remote_default BOOLEAN NOT NULL DEFAULT 0, "
                "include_throat_default BOOLEAN NOT NULL DEFAULT 0, "
                "deice_spacing_threshold_minutes INTEGER NOT NULL DEFAULT 15, "
                "preferred_max_per_ramp INTEGER, "
                "inbound_same_ramp_spacing_minutes INTEGER NOT NULL DEFAULT 5, "
                "created_at DATETIME, "
                "updated_at DATETIME"
                ")"
            )
        )
        db.session.execute(
            text(
                "INSERT INTO motherbrain_parking_settings "
                "(id, gateway_id, gateway_code) VALUES (1, :gateway_id, :gateway_code)"
            ),
            {"gateway_id": self.rfd_gateway.id, "gateway_code": self.rfd_gateway.code},
        )
        db.session.commit()

        sync_local_sqlite_schema(self.app)
        db.session.commit()
        values = db.session.execute(
            text(
                "SELECT prevent_767_adjacent_to_a300, force_767_to_position_4_8, "
                "prevent_a300_in_position_5 FROM motherbrain_parking_settings WHERE id = 1"
            )
        ).one()

        self.assertEqual(values, (1, 1, 1))

    def test_parking_validator_detects_parking_rules_blocked_position(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "D01")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]
        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertIn("D01 is blocked by Parking Rules.", messages)
        self.assertIn(b"D01 is blocked by Parking Rules.", response.data)
        self.assertEqual(
            MotherBrainAlert.query.filter_by(
                title="Blocked parking position",
                active=True,
            ).count(),
            1,
        )

    def test_parking_validator_allows_manual_remote_out_of_fill_order(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "R03", ramp_code="R")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertNotIn("R03 cannot be used until R01, R02 are filled.", messages)
        self.assertFalse(any(conflict.reason == "remote_fill_order" for conflict in conflicts))

    def test_parking_validator_detects_767_invalid_normal_anchor(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                force_767_to_position_4_8=False,
            )
        )
        for tail, position, aircraft_type in (
            ("N451UP", "A01", "757"),
            ("N452UP", "A02", "757"),
            ("N453UP", "A03", "757"),
            ("N964UP", "A04", "757"),
        ):
            self._parking_pair(operation, tail, aircraft_type=aircraft_type, destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn(
            "767 at A04 is invalid because 767 aircraft cannot anchor at 04.",
            messages,
        )

    def test_parking_validator_enforces_767_a300_separation_in_both_assignment_orders(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N123UP", aircraft_type="757")
        self._parking_pair(operation, "N967UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "A03")
        db.session.commit()

        reverse_response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N123UP",
                "ramp_code": "A",
                "position_code": "A02",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(reverse_response.status_code, 409)
        self.assertIn(
            "A300 cannot be parked at A02 because A03 is occupied by a 767 footprint.",
            reverse_response.get_json()["message"],
        )

        confirmed = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N123UP",
                "ramp_code": "A",
                "position_code": "A02",
                "lane_number": "1",
                "confirm_rule_override": "1",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(confirmed.status_code, 200)

        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]
        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn("767 cannot be parked at A03 because A02 contains an A300.", messages)

    def test_parking_rules_allow_767_footprint_separation_and_special_04_anchor(self):
        operation = self._parking_operation()
        settings = MotherBrainParkingSettings(
            gateway_id=self.rfd_gateway.id,
            gateway_code=self.rfd_gateway.code,
            prevent_a300_in_position_5=False,
        )
        db.session.add(settings)
        for tail, position in (
            ("N451UP", "A01"),
            ("N123UP", "A02"),
            ("N967UP", "A04"),
            ("N124UP", "B01"),
            ("N968UP", "B03"),
            ("N125UP", "C05"),
            ("N969UP", "C07"),
            ("N452UP", "D05"),
            ("N126UP", "D06"),
            ("N970UP", "D08"),
            ("N171UP", "E02"),
            ("N971UP", "D03"),
        ):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        db.session.commit()

        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]
        messages = [
            conflict.message
            for conflict in validate_parking_physical_rules(operation, tail_rows=tail_rows)
        ]

        self.assertNotIn("767 at A04 is invalid because 767 aircraft cannot anchor at 04.", messages)
        self.assertNotIn("767 at D08 is invalid because 767 aircraft cannot anchor at 08.", messages)
        self.assertFalse(
            any("767 / A300 separation" in conflict.title for conflict in validate_parking_physical_rules(operation, tail_rows=tail_rows))
        )

    def test_parking_rules_block_forced_767_anchor_and_a300_position_five(self):
        operation = self._parking_operation()
        for tail, position in (("N451UP", "A01"), ("N452UP", "A02"), ("N967UP", "A03"), ("N123UP", "B05")):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        db.session.commit()

        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]
        messages = [
            conflict.message
            for conflict in validate_parking_physical_rules(operation, tail_rows=tail_rows)
        ]

        self.assertIn(
            "767 cannot be parked at A03 while A01, A02 are occupied. Use A04.",
            messages,
        )
        self.assertIn(
            "A300 cannot be parked at B05 while the Position 5 restriction is enabled.",
            messages,
        )

    def test_parking_rules_force_767_to_special_04_and_08_anchors(self):
        operation = self._parking_operation()
        for tail, position in (
            ("N451UP", "A01"),
            ("N452UP", "A02"),
            ("N453UP", "B05"),
            ("N454UP", "B06"),
        ):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N968UP", aircraft_type="757")
        db.session.commit()

        first_blocked = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N967UP",
                "ramp_code": "A",
                "position_code": "A03",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        first_allowed = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N967UP",
                "ramp_code": "A",
                "position_code": "A04",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        second_blocked = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N968UP",
                "ramp_code": "B",
                "position_code": "B07",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        second_allowed = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N968UP",
                "ramp_code": "B",
                "position_code": "B08",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(first_blocked.status_code, 409)
        self.assertIn("Use A04.", first_blocked.get_json()["message"])
        self.assertEqual(first_allowed.status_code, 200)
        self.assertEqual(second_blocked.status_code, 409)
        self.assertIn("Use B08.", second_blocked.get_json()["message"])
        self.assertEqual(second_allowed.status_code, 200)

    def test_parking_rules_block_manual_a300_position_five(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N123UP", aircraft_type="757")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N123UP",
                "ramp_code": "C",
                "position_code": "C05",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.get_json()["message"],
            "A300 cannot be parked at C05 while the Position 5 restriction is enabled.",
        )

    def test_parking_rule_toggles_disable_only_their_own_conflicts(self):
        operation = self._parking_operation()
        settings = MotherBrainParkingSettings(
            gateway_id=self.rfd_gateway.id,
            gateway_code=self.rfd_gateway.code,
        )
        db.session.add(settings)
        for tail, position in (
            ("N123UP", "A02"),
            ("N967UP", "A03"),
            ("N451UP", "B01"),
            ("N452UP", "B02"),
            ("N968UP", "B03"),
            ("N124UP", "C05"),
        ):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        db.session.commit()

        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]
        def active_reasons():
            return {
                conflict.reason
                for conflict in validate_parking_physical_rules(operation, tail_rows=tail_rows)
            }

        settings.prevent_767_adjacent_to_a300 = False
        db.session.commit()
        reasons = active_reasons()
        self.assertNotIn("prevent_767_adjacent_to_a300", reasons)
        self.assertIn("force_767_to_position_4_8", reasons)
        self.assertIn("a300_position_5_restriction", reasons)

        settings.prevent_767_adjacent_to_a300 = True
        settings.force_767_to_position_4_8 = False
        db.session.commit()
        reasons = active_reasons()
        self.assertIn("prevent_767_adjacent_to_a300", reasons)
        self.assertNotIn("force_767_to_position_4_8", reasons)
        self.assertIn("a300_position_5_restriction", reasons)

        settings.force_767_to_position_4_8 = True
        settings.prevent_a300_in_position_5 = False
        db.session.commit()
        reasons = active_reasons()
        self.assertIn("prevent_767_adjacent_to_a300", reasons)
        self.assertIn("force_767_to_position_4_8", reasons)
        self.assertNotIn("a300_position_5_restriction", reasons)

    def test_parking_rule_conflict_requires_confirmation_before_manual_override(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N123UP", aircraft_type="757")
        self._parking_pair(operation, "N967UP", aircraft_type="757", destination="SDF")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N123UP",
                "ramp_code": "A",
                "position_code": "A02",
                "lane_number": "1",
            },
        )

        conflict = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N967UP",
                "ramp_code": "A",
                "position_code": "A03",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        confirmed = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N967UP",
                "ramp_code": "A",
                "position_code": "A03",
                "lane_number": "1",
                "confirm_rule_override": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(conflict.status_code, 409)
        self.assertTrue(conflict.get_json()["requires_confirmation"])
        self.assertIn("A02 contains an A300", conflict.get_json()["message"])
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(
            self._parking_assignment_for_tail(operation, "N967UP").position_code,
            "A03",
        )

    def test_parking_validator_echo_767_positions_do_not_use_two_slot_footprint(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N901UP", aircraft_type="757", destination="PHL")
        self._parking_pair(operation, "N902UP", aircraft_type="757")
        self._parking_pair(operation, "N903UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N901UP", "E01", ramp_code="E")
        self._parking_assignment(operation, "N902UP", "E02", ramp_code="E")
        self._parking_assignment(operation, "N903UP", "E03", ramp_code="E")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertNotIn(
            "767 at E02 is invalid because 767 aircraft cannot anchor at 02.",
            messages,
        )
        self.assertNotIn("E02 is blocked by 767 parked at E01.", messages)
        self.assertNotIn("E03 is blocked by 767 parked at E02.", messages)
        self.assertFalse(messages)

    def test_parking_validator_echo_allows_a300_767_and_clear_04_08(self):
        operation = self._parking_operation()
        for tail, position in (("N123UP", "E01"), ("N968UP", "E04"), ("N969UP", "E08")):
            self._parking_pair(operation, tail, destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position, ramp_code="E")
        self._parking_pair(operation, "N967UP", destination="E02")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N967UP",
                "ramp_code": "E",
                "position_code": "E02",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._parking_assignment_for_tail(operation, "N967UP").position_code,
            "E02",
        )
        self.assertFalse(
            any(conflict.reason == "prevent_767_adjacent_to_a300" for conflict in conflicts)
        )
        self.assertFalse(
            any(conflict.reason == "echo_767_clearance" for conflict in conflicts)
        )

    def test_echo_767_and_neighbor_can_be_assigned_in_either_order(self):
        operation = self._parking_operation()
        pairs = (("N457UP", "E03"), ("N967UP", "E04"),
                 ("N367UP", "E08"), ("N316UP", "E07"))
        for tail, position in pairs:
            self._parking_pair(operation, tail, destination=position)
        db.session.commit()

        for tail, position in pairs:
            response = self.client.post(
                f"/motherbrain/parking-plan/{operation.id}/assign",
                data={"tail_number": tail, "ramp_code": "E", "position_code": position,
                      "lane_number": "1"}, headers={"Accept": "application/json"},
            )
            self.assertEqual(response.status_code, 200)
        context = parking_plan_context(self.rfd_gateway, operation=operation)
        self.assertEqual(context["parking_status"]["physical_conflicts"], [])
        for tail, position in pairs:
            self.assertEqual(self._parking_assignment_for_tail(operation, tail).position_code, position)

    def test_echo_obsolete_alert_retires_while_independent_block_stays_active(self):
        operation = self._parking_operation()
        for tail, position in (("N316UP", "E07"), ("N367UP", "E08")):
            self._parking_pair(operation, tail, destination=position)
            self._parking_assignment(operation, tail, position)
        self._parking_rule(BLOCKED_PARKING_POSITION, "position", "E08", "E", behavior="forbidden")
        historical = MotherBrainAlert(
            gateway_id=self.rfd_gateway.id, gateway_code="RFD", sort_date_operation_id=operation.id,
            scope="motherbrain", alert_key=f"parking-physical:{operation.id}:echo-767-clearance-e08-n367up-e07-must-remain-clear-while-767-n367up-is-parked-at-e08",
            title="Echo 767 clearance conflict", active=True,
            message="E07 must remain clear while 767 N367UP is parked at E08.",
        )
        db.session.add(historical)
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"E07 must remain clear", response.data)
        self.assertIn(b"E08 is blocked by Parking Rules.", response.data)
        self.assertFalse(db.session.get(MotherBrainAlert, historical.id).active)
        self.assertEqual(MotherBrainAlert.query.filter_by(sort_date_operation_id=operation.id,
                         title="Blocked parking position", active=True).count(), 1)
        self.assertEqual(self._parking_assignment_for_tail(operation, "N316UP").position_code, "E07")
        self.assertEqual(self._parking_assignment_for_tail(operation, "N367UP").position_code, "E08")

    def test_parking_validator_allows_767_anchors_except_04_and_08(self):
        operation = self._parking_operation()
        for tail, position in (
            ("N966UP", "B06"),
            ("N977UP", "C07"),
            ("N964UP", "D04"),
            ("N968UP", "D08"),
        ):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position, ramp_code=position[0])
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertNotIn(
            "767 at B06 is invalid because 767 aircraft cannot anchor at 06.",
            messages,
        )
        self.assertNotIn(
            "767 at C07 is invalid because 767 aircraft cannot anchor at 07.",
            messages,
        )
        self.assertIn(
            "767 at D04 is invalid because 767 aircraft cannot anchor at 04.",
            messages,
        )
        self.assertIn(
            "767 at D08 is invalid because 767 aircraft cannot anchor at 08.",
            messages,
        )

    def test_parking_validator_detects_slot_occupied_while_blocked_by_767(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N457UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "A01")
        self._parking_assignment(operation, "N457UP", "A02")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn("A02 is blocked by 767 parked at A01.", messages)

    def test_parking_validator_remote_767_does_not_block_adjacent_remote(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N457UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "R01", ramp_code="R")
        self._parking_assignment(operation, "N457UP", "R02", ramp_code="R")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertNotIn("R02 is blocked by 767 parked at R01.", messages)
        self.assertFalse(messages)

    def test_parking_validator_throat_767_does_not_block_another_slot(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N457UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "A10")
        self._parking_assignment(operation, "N457UP", "A09")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertNotIn("A09 is blocked by 767 parked at A10.", messages)
        self.assertFalse(messages)

    def test_parking_validator_detects_09_used_without_10(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A09")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn("A09 cannot be used unless A10 is also parked.", messages)

    def test_parking_validator_detects_09_without_clear_full_bank(self):
        operation = self._parking_operation()
        assignments = (
            ("N091UP", "A09", "757"),
            ("N101UP", "A10", "757"),
            ("N001UP", "A01", "757"),
            ("N005UP", "A05", "757"),
        )
        for tail, position, aircraft_type in assignments:
            self._parking_pair(operation, tail, aircraft_type=aircraft_type, destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn(
            "A09 can only be used when a full A01-A04 or A05-A08 bank is clear.",
            messages,
        )

    def test_parking_validator_detects_10_without_clear_partial_bank(self):
        operation = self._parking_operation()
        assignments = (
            ("N101UP", "A01", "757"),
            ("N102UP", "A02", "757"),
            ("N105UP", "A05", "757"),
            ("N106UP", "A06", "757"),
            ("N110UP", "A10", "757"),
        )
        for tail, position, aircraft_type in assignments:
            self._parking_pair(operation, tail, aircraft_type=aircraft_type, destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn(
            "A10 can only be used when A02-A04 or A06-A08 are clear.",
            messages,
        )

    def test_parking_validator_detects_slot_2_used_with_empty_slot_1(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A01", lane_number=2)
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn("A01 Slot 2 cannot be used while A01 Slot 1 is empty.", messages)

    def test_parking_validator_detects_slot_2_before_slot_1_departure(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 18, 22, 0),
            departure_local=datetime(2026, 6, 19, 1, 30),
        )
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 19, 1, 0),
            departure_local=datetime(2026, 6, 19, 3, 0),
            destination="SDF",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01", lane_number=1)
        self._parking_assignment(operation, "N002UP", "A01", lane_number=2)
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn(
            "A01 Slot 2 cannot be used because Slot 1 departure 01:30 is after Slot 2 arrival 01:10.",
            messages,
        )

    def test_parking_validator_detects_slot_2_unknown_slot_1_departure(self):
        operation = self._parking_operation()
        arrival = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="ARR001",
            assigned_tail_number="N001UP",
            planned_datetime_local=datetime(2026, 6, 18, 22, 0),
            planned_datetime_utc=datetime(2026, 6, 19, 3, 0),
        )
        state = SortDateTailState(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number="N001UP",
            aircraft_type="757",
            aircraft_type_source="manual",
        )
        db.session.add_all([arrival, state])
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 19, 1, 0),
            departure_local=datetime(2026, 6, 19, 3, 0),
            destination="SDF",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01", lane_number=1)
        self._parking_assignment(operation, "N002UP", "A01", lane_number=2)
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertIn(
            "A01 Slot 2 cannot be used because A01 Slot 1 has no known departure time.",
            messages,
        )

    def test_parking_plan_page_does_not_display_manual_fill_order_conflicts(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A03")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"A03 cannot be used until A01, A02 are filled.", response.data)
        self.assertNotIn(b"Parking fill order conflict", response.data)

    def test_parking_eta_order_validator_allows_manual_normal_bank_01_04_order(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 19, 0, 10),
            destination="A01",
        )
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 19, 0, 12),
            destination="A02",
        )
        self._parking_pair(
            operation,
            "N003UP",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A03",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        self._parking_assignment(operation, "N002UP", "A02")
        self._parking_assignment(operation, "N003UP", "A03")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertFalse(any("Parking ETA order conflict" in conflict.title for conflict in conflicts))
        self.assertFalse(any("A03 cannot arrive before A01/A02 are parked." in message for message in messages))

    def test_parking_eta_order_validator_allows_manual_normal_bank_05_08_order(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N005UP",
            arrival_local=datetime(2026, 6, 18, 23, 30),
            destination="A05",
        )
        self._parking_pair(
            operation,
            "N006UP",
            arrival_local=datetime(2026, 6, 18, 23, 0),
            destination="A06",
        )
        db.session.flush()
        self._parking_assignment(operation, "N005UP", "A05")
        self._parking_assignment(operation, "N006UP", "A06")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertFalse(any("Parking ETA order conflict" in conflict.title for conflict in conflicts))
        self.assertFalse(any("A06 cannot arrive before A05 are parked." in message for message in messages))

    def test_parking_eta_order_validator_respects_767_blocked_fill_positions(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N967UP",
            aircraft_type="757",
            arrival_local=datetime(2026, 6, 19, 0, 10),
            destination="A01",
        )
        self._parking_pair(
            operation,
            "N003UP",
            aircraft_type="757",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A03",
        )
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "A01")
        self._parking_assignment(operation, "N003UP", "A03")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertFalse(any("Parking ETA order conflict" in conflict.title for conflict in conflicts))
        self.assertFalse(any("A03 cannot arrive before A01/A02 are parked." in message for message in messages))

    def test_parking_eta_order_validator_allows_manual_remote_order(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 18, 23, 30),
            destination="R01",
        )
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 18, 23, 35),
            destination="R02",
        )
        self._parking_pair(
            operation,
            "N003UP",
            arrival_local=datetime(2026, 6, 18, 23, 0),
            destination="R03",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "R01", ramp_code="R")
        self._parking_assignment(operation, "N002UP", "R02", ramp_code="R")
        self._parking_assignment(operation, "N003UP", "R03", ramp_code="R")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertFalse(any("Parking ETA order conflict" in conflict.title for conflict in conflicts))
        self.assertFalse(any("R03 ETA order conflict: R03 arrives before R01/R02." in message for message in messages))

    def test_parking_eta_order_validator_allows_manual_09_before_10_order(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N010UP",
            arrival_local=datetime(2026, 6, 18, 23, 30),
            destination="A10",
        )
        self._parking_pair(
            operation,
            "N009UP",
            arrival_local=datetime(2026, 6, 18, 23, 0),
            destination="A09",
        )
        db.session.flush()
        self._parking_assignment(operation, "N010UP", "A10")
        self._parking_assignment(operation, "N009UP", "A09")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertFalse(any("Parking ETA order conflict" in conflict.title for conflict in conflicts))
        self.assertFalse(any("A09 ETA order conflict: A09 cannot arrive before A10." in message for message in messages))

    def test_parking_eta_order_validator_is_midnight_aware(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A01",
        )
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 18, 23, 45),
            destination="A02",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        self._parking_assignment(operation, "N002UP", "A02")
        db.session.commit()
        tail_rows = parking_plan_context(self.rfd_gateway, operation=operation)["tail_rows"]

        conflicts = validate_parking_physical_rules(operation, tail_rows=tail_rows)
        messages = [conflict.message for conflict in conflicts]

        self.assertFalse(any("Parking ETA order conflict" in conflict.title for conflict in conflicts))
        self.assertFalse(any("N002UP at A02 ETA 23:55" in message for message in messages))

    def test_parking_plan_page_does_not_display_manual_eta_order_conflicts(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 19, 0, 10),
            destination="A01",
        )
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A02",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        self._parking_assignment(operation, "N002UP", "A02")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertNotIn(b"Parking ETA order conflict", response.data)
        self.assertNotIn(b"N002UP at A02 ETA 00:10", response.data)

    def test_parking_eta_order_alerts_do_not_render_for_manual_assignments(self):
        operation = self._parking_operation()
        _late_arrival, _late_departure = self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 19, 0, 10),
            destination="A01",
        )
        _early_arrival, _early_departure = self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A02",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        self._parking_assignment(operation, "N002UP", "A02")
        db.session.commit()

        first_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        second_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertNotIn(b"Parking ETA order conflict", first_response.data)
        self.assertNotIn(b"Parking ETA order conflict", second_response.data)
        self.assertEqual(
            MotherBrainAlert.query.filter_by(
                title="Parking ETA order conflict",
                active=True,
            ).count(),
            0,
        )

    def test_parking_validation_alert_tray_syncs_and_does_not_duplicate(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "D01")
        db.session.commit()

        first_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        second_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        active_alerts = MotherBrainAlert.query.filter_by(active=True).all()

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(len(active_alerts), 1)
        self.assertIn(b"Blocked parking position", second_response.data)
        self.assertIn(b"D01 is blocked by Parking Rules.", second_response.data)
        self.assertEqual(active_alerts[0].permission_key, "motherbrain.parking_conflicts.view")
        self.assertEqual(active_alerts[0].sort_date_operation_id, operation.id)

    def test_parking_validation_alert_clears_when_conflict_is_resolved(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        rule = self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "D01")
        db.session.commit()

        self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertEqual(MotherBrainAlert.query.filter_by(active=True).count(), 1)

        rule.active = False
        db.session.commit()
        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(MotherBrainAlert.query.filter_by(active=True).count(), 0)
        self.assertEqual(MotherBrainAlert.query.count(), 1)
        self.assertNotIn(b"D01 is blocked by Parking Rules.", response.data)

    def test_parking_optimizer_ortools_dependency_imports(self):
        from ortools.sat.python import cp_model

        self.assertEqual(cp_model.CpModel().__class__.__name__, "CpModel")

    def test_parking_optimizer_preview_returns_suggestions_without_writing(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertEqual(SortDateParkingAssignment.query.count(), 0)
        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(preview["suggested_assignments"][0]["tail"], "N457UP")
        self.assertEqual(preview["suggested_assignments"][0]["label"], "A01 Slot 1")

    def test_parking_optimizer_balances_across_normal_ramps_when_possible(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        for index in range(5):
            self._parking_pair(
                operation,
                f"N40{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 20),
                destination=f"D{index}",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        ramps = {row["position"][:1] for row in preview["suggested_assignments"]}
        reasons = " ".join(row["reason"] for row in preview["suggested_assignments"])

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(len(preview["suggested_assignments"]), 5)
        self.assertEqual(ramps, {"A", "B", "C", "D", "E"})
        self.assertIn("Ramp balancing considered across Alpha, Bravo, Charlie, Delta, and Echo.", reasons)

    def test_parking_optimizer_preferred_max_per_ramp_affects_scoring(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                preferred_max_per_ramp=1,
            )
        )
        for index in range(2):
            self._parking_pair(
                operation,
                f"N41{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                destination=f"D{index}",
            )
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "A",
            behavior="preferred",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        ramps = [row["position"][:1] for row in preview["suggested_assignments"]]
        reasons = " ".join(row["reason"] for row in preview["suggested_assignments"])

        self.assertEqual(preview["runtime_toggles"]["preferred_max_per_ramp"], 1)
        self.assertEqual(len(preview["suggested_assignments"]), 2)
        self.assertEqual(ramps.count("A"), 1)
        self.assertIn("Preferred Max Per Ramp 1 considered as a soft limit.", reasons)

    def test_parking_optimizer_spreads_close_inbound_etas_across_ramps(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=5,
            )
        )
        self._parking_pair(
            operation,
            "N410UP",
            arrival_local=datetime(2026, 6, 18, 23, 0),
            departure_local=datetime(2026, 6, 19, 2, 0),
        )
        self._parking_pair(
            operation,
            "N411UP",
            arrival_local=datetime(2026, 6, 18, 23, 2),
            departure_local=datetime(2026, 6, 19, 2, 20),
            destination="SDF",
        )
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "A",
            behavior="preferred",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}
        reasons = " ".join(row["reason"] for row in preview["suggested_assignments"])

        self.assertEqual(preview["runtime_toggles"]["inbound_same_ramp_spacing_minutes"], 5)
        self.assertEqual(preview["runtime_toggles"]["inbound_spacing_status"], "applied")
        self.assertNotEqual(
            suggestions["N410UP"]["position"][:1],
            suggestions["N411UP"]["position"][:1],
        )
        self.assertIn("Inbound ETA spacing checked", reasons)

    def test_parking_optimizer_allows_close_inbound_same_ramp_when_unavoidable(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=5,
            )
        )
        for index in range(2):
            self._parking_pair(
                operation,
                f"N42{index}UP",
                arrival_local=datetime(2026, 6, 18, 23, 0) + timedelta(minutes=index * 2),
                departure_local=datetime(2026, 6, 19, 2, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"D{index}",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        ramps = {row["position"][:1] for row in preview["suggested_assignments"]}

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(len(preview["suggested_assignments"]), 2)
        self.assertEqual(ramps, {"A"})

    def test_parking_optimizer_prefers_normal_ramp_side_balance(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
                prevent_a300_in_position_5=False,
            )
        )
        for index in range(4):
            self._parking_pair(
                operation,
                f"N10{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        positions = [row["position"] for row in preview["suggested_assignments"]]
        lower_count = sum(1 for position in positions if int(position[1:]) <= 4)
        upper_count = sum(1 for position in positions if 5 <= int(position[1:]) <= 8)
        reasons = " ".join(row["reason"] for row in preview["suggested_assignments"])

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(len(positions), 4)
        self.assertEqual(lower_count, 2)
        self.assertEqual(upper_count, 2)
        self.assertIn("01-04 / 05-08 side balance considered", reasons)

    def test_parking_optimizer_prefers_three_two_side_split_for_five_aircraft(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
                prevent_a300_in_position_5=False,
            )
        )
        for index in range(5):
            self._parking_pair(
                operation,
                f"N12{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        positions = [row["position"] for row in preview["suggested_assignments"]]
        lower_count = sum(1 for position in positions if int(position[1:]) <= 4)
        upper_count = sum(1 for position in positions if 5 <= int(position[1:]) <= 8)

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(len(positions), 5)
        self.assertEqual({lower_count, upper_count}, {2, 3})

    def test_parking_optimizer_counts_fixed_tails_toward_side_balance(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
                prevent_a300_in_position_5=False,
            )
        )
        for index, position in enumerate(("A01", "A02")):
            tail = f"N13{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"F{index}",
                aircraft_type="A300",
            )
            self._parking_assignment(operation, tail, position)
        for index in range(2, 4):
            self._parking_pair(
                operation,
                f"N13{index}UP",
                arrival_local=datetime(2026, 6, 18, 23, 0) + timedelta(minutes=index * 20),
                departure_local=datetime(2026, 6, 19, 2, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        positions = {row["position"] for row in preview["suggested_assignments"]}

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(positions, {"A05", "A06"})

    def test_hot_origin_rfd_fixed_tail_does_not_eta_block_alpha_openings(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
            )
        )
        self._parking_pair(
            operation,
            "N101UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 1, 50),
            origin="RFD",
            destination="MEM",
            aircraft_type="A300",
        )
        for index in range(4):
            self._parking_pair(
                operation,
                f"N14{index}UP",
                arrival_local=datetime(2026, 6, 18, 23, 0) + timedelta(minutes=index),
                departure_local=datetime(2026, 6, 19, 2, 0) + timedelta(minutes=index * 10),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.flush()
        hot_state = SortDateTailState.query.filter_by(tail_number="N101UP").one()
        hot_state.operational_status = "hot"
        self._parking_assignment(operation, "N101UP", "A01")
        db.session.commit()

        page_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        card_html = self._parking_tail_card_html(page_response.data.decode(), "N101UP")
        preview = self._parking_optimizer_preview(operation)
        locked = {row["tail"]: row for row in preview["locked_assignments"]}
        suggested_positions = [row["position"] for row in preview["suggested_assignments"]]

        self.assertNotIn("ARR", card_html)
        self.assertNotIn("DEP", card_html)
        self.assertEqual(locked["N101UP"]["label"], "A01 Slot 1")
        self.assertEqual(locked["N101UP"]["reason"], "HOT parked tail fixed.")
        self.assertTrue(any(position in {"A02", "A03", "A04"} for position in suggested_positions))
        self.assertFalse(all(position in {"A05", "A06", "A07", "A08"} for position in suggested_positions))

    def test_parking_plan_hot_9xxx_tail_shows_real_outbound_departure(self):
        operation = self._parking_operation()
        hot_positioning = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS9329",
            origin="RFD",
            destination="RFD",
            assigned_tail_number="N409UP",
            planned_datetime_local=datetime(2026, 6, 19, 0, 5),
            planned_datetime_utc=datetime(2026, 6, 19, 5, 5),
        )
        normal_outbound = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="UPS1382",
            origin="RFD",
            destination="MEM",
            assigned_tail_number="N409UP",
            planned_datetime_local=datetime(2026, 6, 19, 1, 51),
            planned_datetime_utc=datetime(2026, 6, 19, 6, 51),
        )
        db.session.add_all(
            [
                hot_positioning,
                normal_outbound,
                SortDateTailState(
                    sort_date=operation.sort_date,
                    gateway_code=operation.gateway_code,
                    sort_name=operation.sort_name,
                    tail_number="N409UP",
                    aircraft_type="767",
                    operational_status="hot",
                ),
            ]
        )
        self._parking_assignment(operation, "N409UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        card_html = self._parking_tail_card_html(response.data.decode(), "N409UP")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("ARR", card_html)
        self.assertIn("DEP", card_html)
        self.assertIn("MEM", card_html)
        self.assertIn("UPS1382", card_html)
        self.assertNotIn("UPS9329", card_html)

    def test_blocked_d01_does_not_block_delta_two_three_four(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
            )
        )
        expected_positions = {}
        for index, position in enumerate(("D02", "D03", "D04")):
            arrival, _departure = self._parking_pair(
                operation,
                f"N15{index}UP",
                arrival_local=datetime(2026, 6, 18, 23, 0) + timedelta(minutes=index * 5),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 10),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
            expected_positions[f"N15{index}UP"] = position
            self._parking_rule(
                ARRIVAL_PARKING_REQUIREMENT,
                "arrival_plan",
                parking_schedule_rule_key("arrival", arrival.flight_number, "ONT"),
                position,
                behavior="required",
            )
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row["position"] for row in preview["suggested_assignments"]}

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(suggestions, expected_positions)
        self.assertNotIn("D01", suggestions.values())

    def test_blocked_d05_does_not_block_delta_six_through_ten(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
            )
        )
        expected_positions = {}
        for index, position in enumerate(("D06", "D07", "D08", "D10", "D09")):
            arrival, _departure = self._parking_pair(
                operation,
                f"N16{index}UP",
                arrival_local=datetime(2026, 6, 18, 23, 0) + timedelta(minutes=index * 5),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 10),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
            expected_positions[f"N16{index}UP"] = position
            self._parking_rule(
                ARRIVAL_PARKING_REQUIREMENT,
                "arrival_plan",
                parking_schedule_rule_key("arrival", arrival.flight_number, "ONT"),
                position,
                behavior="required",
            )
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D05",
            "D",
            behavior="forbidden",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation, include_throat=True)
        suggestions = {row["tail"]: row["position"] for row in preview["suggested_assignments"]}

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(suggestions, expected_positions)
        self.assertNotIn("D05", suggestions.values())

    def test_parking_optimizer_allows_side_imbalance_when_unavoidable(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                inbound_same_ramp_spacing_minutes=0,
            )
        )
        for index in range(3):
            self._parking_pair(
                operation,
                f"N11{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"D{index}",
                aircraft_type="A300",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        for position in ("A05", "A06", "A07", "A08"):
            self._parking_rule(
                BLOCKED_PARKING_POSITION,
                "position",
                position,
                "A",
                behavior="forbidden",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        positions = [row["position"] for row in preview["suggested_assignments"]]

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(len(positions), 3)
        self.assertTrue(all(position in {"A01", "A02", "A03"} for position in positions))

    def test_parking_optimizer_can_exceed_preferred_max_when_needed(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                preferred_max_per_ramp=1,
            )
        )
        for index in range(6):
            self._parking_pair(
                operation,
                f"N42{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 15),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index * 15),
                destination=f"D{index}",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        ramp_counts = {}
        for row in preview["suggested_assignments"]:
            ramp_counts[row["position"][:1]] = ramp_counts.get(row["position"][:1], 0) + 1

        self.assertEqual(len(preview["suggested_assignments"]), 6)
        self.assertEqual(set(ramp_counts), {"A", "B", "C", "D", "E"})
        self.assertEqual(max(ramp_counts.values()), 2)

    def test_parking_optimizer_hard_requirement_overrides_ramp_balance(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                preferred_max_per_ramp=1,
            )
        )
        for index in range(3):
            self._parking_pair(
                operation,
                f"N43{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 20),
                origin="ONT",
                destination=f"D{index}",
            )
        self._parking_rule(
            ORIGIN_RAMP_PREFERENCE,
            "origin",
            "ONT",
            "A",
            behavior="required",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        ramps = {row["position"][:1] for row in preview["suggested_assignments"]}

        self.assertEqual(len(preview["suggested_assignments"]), 3)
        self.assertEqual(ramps, {"A"})

    def test_parking_optimizer_required_arrival_rule_forces_matching_ramp(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(
            operation,
            "N410UP",
            origin="SDF",
            destination="EWR",
        )
        self._parking_rule(
            ARRIVAL_PARKING_REQUIREMENT,
            "arrival_plan",
            parking_schedule_rule_key("arrival", arrival.flight_number, "SDF"),
            "B",
            behavior="required",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(suggestion["tail"], "N410UP")
        self.assertTrue(suggestion["position"].startswith("B"))

    def test_parking_optimizer_required_arrival_rule_reports_unassigned_when_blocked(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(
            operation,
            "N411UP",
            origin="SDF",
            destination="EWR",
        )
        arrival_key = parking_schedule_rule_key("arrival", arrival.flight_number, "SDF")
        self._parking_rule(
            ARRIVAL_PARKING_REQUIREMENT,
            "arrival_plan",
            arrival_key,
            "A01",
            behavior="required",
        )
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "A01",
            "A",
            behavior="forbidden",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        unresolved = {row["tail"]: row for row in preview["unassigned_tails"]}

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(preview["suggested_assignments"], [])
        self.assertIn("N411UP", unresolved)
        self.assertIn("Arrival required parking rule", unresolved["N411UP"]["reason"])

    def test_parking_optimizer_preferred_arrival_rule_influences_scoring_only(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(
            operation,
            "N412UP",
            origin="SDF",
            destination="EWR",
        )
        self._parking_rule(
            ARRIVAL_PARKING_PREFERENCE,
            "arrival_plan",
            parking_schedule_rule_key("arrival", arrival.flight_number, "SDF"),
            "C",
            behavior="preferred",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertTrue(suggestion["position"].startswith("C"))
        self.assertIn("Arrival", suggestion["reason"])
        self.assertIn("prefers ramp C", suggestion["reason"])

    def test_parking_optimizer_required_departure_rule_forces_matching_ramp(self):
        operation = self._parking_operation()
        _arrival, departure = self._parking_pair(
            operation,
            "N413UP",
            origin="SDF",
            destination="EWR",
        )
        self._parking_rule(
            DEPARTURE_PARKING_REQUIREMENT,
            "departure_plan",
            parking_schedule_rule_key("departure", departure.flight_number, "EWR"),
            "D",
            behavior="required",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertEqual(suggestion["tail"], "N413UP")
        self.assertTrue(suggestion["position"].startswith("D"))

    def test_parking_optimizer_preferred_departure_rule_influences_scoring_only(self):
        operation = self._parking_operation()
        _arrival, departure = self._parking_pair(
            operation,
            "N414UP",
            origin="SDF",
            destination="EWR",
        )
        self._parking_rule(
            DEPARTURE_PARKING_PREFERENCE,
            "departure_plan",
            parking_schedule_rule_key("departure", departure.flight_number, "EWR"),
            "E",
            behavior="preferred",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(preview["solver_status"], "OPTIMAL")
        self.assertTrue(suggestion["position"].startswith("E"))
        self.assertIn("Departure", suggestion["reason"])
        self.assertIn("prefers ramp E", suggestion["reason"])

    def test_parking_optimizer_prefers_757_on_four_eight_over_other_aircraft_when_valid(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
                prevent_a300_in_position_5=False,
            )
        )
        for index, position in enumerate(("A01", "A02", "A03")):
            tail = f"N40{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 5),
                departure_local=datetime(2026, 6, 19, 0, 30) + timedelta(minutes=index * 5),
                origin="SDF",
                destination=position,
            )
            self._parking_assignment(operation, tail, position, "A")
        self._parking_pair(
            operation,
            "N457UP",
            arrival_local=datetime(2026, 6, 18, 23, 0),
            departure_local=datetime(2026, 6, 19, 1, 30),
            origin="ONT",
            destination="LAX",
        )
        self._parking_pair(
            operation,
            "N157UP",
            arrival_local=datetime(2026, 6, 18, 23, 10),
            departure_local=datetime(2026, 6, 19, 1, 40),
            origin="ONT",
            destination="SDF",
        )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        by_tail = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(by_tail["N457UP"]["position"], "A04")
        self.assertEqual(by_tail["N157UP"]["position"], "A05")
        self.assertIn("757 preferred on 04/08 position.", by_tail["N457UP"]["reason"])

    def test_parking_optimizer_avoids_four_eight_when_other_valid_positions_exist(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        for index, position in enumerate(("A01", "A02", "A03")):
            tail = f"N41{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 5),
                destination=position,
            )
            self._parking_assignment(operation, tail, position, "A")
        self._parking_pair(operation, "N157UP", origin="ONT", aircraft_type="A300")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = next(row for row in preview["suggested_assignments"] if row["tail"] == "N157UP")

        self.assertNotIn(suggestion["position"], {"A04", "A08", "B04", "B08", "C04", "C08", "D04", "D08", "E04", "E08"})

    def test_parking_optimizer_four_eight_is_soft_and_can_be_exceeded_when_needed(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        for index, position in enumerate(("A01", "A02", "A03", "A05", "A06", "A07", "A08")):
            tail = f"N42{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 5),
                destination=position,
            )
            self._parking_assignment(operation, tail, position, "A")
        self._parking_pair(operation, "N157UP", origin="ONT", aircraft_type="A300")
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = next(row for row in preview["suggested_assignments"] if row["tail"] == "N157UP")

        self.assertEqual(suggestion["position"], "A04")

    def test_parking_optimizer_blocked_positions_reduce_four_eight_avoidance_for_ramp(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        for index, position in enumerate(("D01", "D02", "D03", "D05", "D06", "D07", "D08")):
            tail = f"N43{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=index * 5),
                destination=position,
            )
            self._parking_assignment(operation, tail, position, "D")
        self._parking_pair(operation, "N157UP", origin="ONT", aircraft_type="A300")
        self._parking_rule(BLOCKED_PARKING_POSITION, "position", "D10", "D", behavior="forbidden")
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "D", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = next(row for row in preview["suggested_assignments"] if row["tail"] == "N157UP")

        self.assertEqual(suggestion["position"], "D04")
        self.assertIn("04/08 used because this ramp has blocked positions.", suggestion["reason"])

    def test_parking_optimizer_four_eight_scoring_is_position_only(self):
        self.assertEqual(_four_eight_slot_score("757", "A04", "A", 2, 0), (0, []))
        self.assertEqual(_four_eight_slot_score("757", "R04", "R", 1, 0), (0, []))
        self.assertEqual(_four_eight_slot_score("757", "A09", "A", 1, 0), (0, []))
        self.assertEqual(_four_eight_slot_score("757", "A10", "A", 1, 0), (0, []))

    def test_parking_optimizer_does_not_use_slot_2_when_slot_1_available(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N401UP",
            arrival_local=datetime(2026, 6, 18, 22, 0),
            departure_local=datetime(2026, 6, 18, 23, 0),
        )
        self._parking_pair(
            operation,
            "N402UP",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            departure_local=datetime(2026, 6, 19, 1, 0),
            destination="SDF",
        )
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "A",
            behavior="preferred",
        )
        db.session.flush()
        self._parking_assignment(operation, "N401UP", "A01", lane_number=1)
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = {row["tail"]: row for row in preview["suggested_assignments"]}["N402UP"]

        self.assertEqual(suggestion["position"], "A02")
        self.assertEqual(suggestion["lane"], 1)

    def test_parking_optimizer_uses_slot_2_only_after_slot_1_exhausted(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        for index in range(1, 9):
            tail = f"N40{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=20 * index),
                departure_local=datetime(2026, 6, 18, 23, 0),
                origin="ONT",
                destination=f"D{index}",
            )
            db.session.flush()
            self._parking_assignment(operation, tail, f"A{index:02d}", lane_number=1)
        self._parking_pair(
            operation,
            "N409UP",
            arrival_local=datetime(2026, 6, 19, 1, 0),
            departure_local=datetime(2026, 6, 19, 3, 0),
            origin="ONT",
            destination="SDF",
        )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}
        slot_2_suggestions = [row for row in suggestions.values() if row["lane"] == 2]

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(len(slot_2_suggestions), 1)
        self.assertEqual(slot_2_suggestions[0]["tail"], "N409UP")
        self.assertIn("Slot 2 used because no valid Slot 1 position remained", slot_2_suggestions[0]["reason"])

    def test_parking_optimizer_rejects_slot_2_when_slot_1_departs_after_arrival(self):
        operation = self._parking_operation()
        for index in range(1, 9):
            tail = f"N41{index}UP"
            self._parking_pair(
                operation,
                tail,
                arrival_local=datetime(2026, 6, 18, 22, 0),
                departure_local=datetime(2026, 6, 19, 2, 0),
                origin="ONT",
                destination=f"D{index}",
            )
            db.session.flush()
            self._parking_assignment(operation, tail, f"A{index:02d}", lane_number=1)
        self._parking_pair(
            operation,
            "N429UP",
            arrival_local=datetime(2026, 6, 19, 1, 0),
            departure_local=datetime(2026, 6, 19, 3, 0),
            origin="ONT",
            destination="SDF",
        )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        unresolved = {row["tail"]: row for row in preview["unassigned_tails"]}

        self.assertNotIn("N429UP", {row["tail"] for row in preview["suggested_assignments"]})
        self.assertIn("Slot 2 timing conflict.", unresolved["N429UP"]["reason"])

    def test_parking_optimizer_rejects_slot_2_when_slot_1_departure_unknown(self):
        operation = self._parking_operation()
        for index in range(1, 9):
            tail = f"N42{index}UP"
            arrival = self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number=f"ARR{index}",
                assigned_tail_number=tail,
                planned_datetime_local=datetime(2026, 6, 18, 22, 0),
                planned_datetime_utc=datetime(2026, 6, 19, 3, 0),
                origin="ONT",
            )
            state = SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number=tail,
                aircraft_type="757",
                aircraft_type_source="manual",
            )
            db.session.add_all([arrival, state])
            db.session.flush()
            self._parking_assignment(operation, tail, f"A{index:02d}", lane_number=1)
        self._parking_pair(
            operation,
            "N439UP",
            arrival_local=datetime(2026, 6, 19, 1, 0),
            departure_local=datetime(2026, 6, 19, 3, 0),
            origin="ONT",
            destination="SDF",
        )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        unresolved = {row["tail"]: row for row in preview["unassigned_tails"]}

        self.assertNotIn("N439UP", {row["tail"] for row in preview["suggested_assignments"]})
        self.assertIn("Slot 1 departure time unknown.", unresolved["N439UP"]["reason"])

    def test_parking_optimizer_real_sized_case_suggests_partial_plan(self):
        operation = self._parking_operation()
        origins = ("ONT", "SDF", "DFW", "PHX", "LAX", "MIA")
        for index in range(26):
            self._parking_pair(
                operation,
                f"N{300 + index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=5 * index),
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=3 * index),
                origin=origins[index % len(origins)],
                destination=origins[(index + 2) % len(origins)],
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertIn(preview["solver_status"], {"OPTIMAL", "FEASIBLE"})
        self.assertEqual(preview["candidate_tail_count"], 26)
        self.assertGreater(len(preview["suggested_assignments"]), 0)
        self.assertEqual(preview["runtime_toggles"]["deice_spacing_threshold_minutes"], 15)
        self.assertEqual(preview["runtime_toggles"]["deice_scoring_status"], "applied")
        self.assertIn(
            "bounded same-ramp departure clusters",
            preview["runtime_toggles"]["deice_scoring_detail"],
        )
        self.assertEqual(
            len(preview["suggested_assignments"]) + len(preview["unassigned_tails"]),
            26,
        )
        self.assertNotIn("scoring constraints", json.dumps(preview))

    def test_parking_optimizer_zero_deice_threshold_disables_scoring(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        self._parking_pair(operation, "N401UP", departure_local=datetime(2026, 6, 19, 1, 0))
        self._parking_pair(
            operation,
            "N402UP",
            departure_local=datetime(2026, 6, 19, 1, 5),
            destination="SDF",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        reasons = " ".join(row["reason"] for row in preview["suggested_assignments"])

        self.assertIn(preview["solver_status"], {"OPTIMAL", "FEASIBLE"})
        self.assertEqual(preview["runtime_toggles"]["deice_scoring_status"], "disabled")
        self.assertIn("threshold is 0", preview["runtime_toggles"]["deice_scoring_detail"])
        self.assertNotIn("Deice spacing checked", reasons)

    def test_parking_optimizer_skips_deice_guard_without_blocking_suggestions(self):
        operation = self._parking_operation()
        for index in range(4):
            self._parking_pair(
                operation,
                f"N40{index}UP",
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index),
                destination=f"D{index}",
            )
        db.session.commit()

        with patch("app.services.parking_optimizer.DEICE_MAX_CLUSTER_COUNT", 0):
            preview = self._parking_optimizer_preview(operation)

        self.assertIn(preview["solver_status"], {"OPTIMAL", "FEASIBLE"})
        self.assertGreater(len(preview["suggested_assignments"]), 0)
        self.assertEqual(preview["runtime_toggles"]["deice_scoring_status"], "skipped")
        self.assertIn(
            "keep optimizer solve time bounded",
            preview["runtime_toggles"]["deice_scoring_detail"],
        )
        self.assertNotIn("scoring constraints", json.dumps(preview))

    def test_parking_optimizer_can_return_partial_suggestions(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757")
        self._parking_pair(operation, "N349UP", origin="SDF", aircraft_type="757", destination="SDF")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "R", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation, include_remote=False)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}
        unresolved = {row["tail"]: row for row in preview["unassigned_tails"]}

        self.assertIn("N349UP", suggestions)
        self.assertIn("N457UP", unresolved)
        self.assertIn("Remote disabled.", unresolved["N457UP"]["reason"])

    def test_parking_optimizer_unknown_status_reports_solver_diagnostic(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        from ortools.sat.python import cp_model

        class UnknownSolver:
            def __init__(self):
                self.parameters = SimpleNamespace(max_time_in_seconds=None)

            def Solve(self, model):
                return cp_model.UNKNOWN

            def StatusName(self, status):
                return "UNKNOWN"

            def WallTime(self):
                return 0.001

        with patch("app.services.parking_optimizer.cp_model.CpSolver", UnknownSolver):
            preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["solver_status"], "UNKNOWN")
        self.assertEqual(preview["suggested_assignments"], [])
        self.assertIn("solver/model time diagnostic", preview["solver_diagnostic"])
        self.assertIn("candidate positions remain after hard filters", preview["unassigned_tails"][0]["reason"])
        self.assertNotIn("scoring constraints", preview["unassigned_tails"][0]["reason"])

    def test_parking_optimizer_model_guard_reports_without_solving(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        with patch("app.services.parking_optimizer.PARKING_OPTIMIZER_MAX_STAGE_PLACEMENTS", 0):
            preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["solver_status"], "GUARDED")
        self.assertEqual(preview["suggested_assignments"], [])
        self.assertFalse(preview["can_apply_preview"])
        self.assertIn("model guard", preview["solver_diagnostic"])
        self.assertIn("candidate positions remain after hard filters", preview["unassigned_tails"][0]["reason"])
        self.assertGreater(preview["model_diagnostics"][0]["placement_count"], 0)
        self.assertIn("protect memory", preview["model_diagnostic_summary"])

    def test_parking_optimizer_candidate_guard_reports_without_building_large_model(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_pair(operation, "N458UP", aircraft_type="757", destination="SDF")
        db.session.commit()

        with patch("app.services.parking_optimizer.PARKING_OPTIMIZER_MAX_CANDIDATE_TAILS", 1):
            preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["solver_status"], "GUARDED")
        self.assertEqual(preview["candidate_tail_count"], 2)
        self.assertEqual(preview["suggested_assignments"], [])
        self.assertFalse(preview["can_apply_preview"])
        self.assertIn("candidate guard", preview["solver_diagnostic"])
        self.assertEqual(len(preview["unassigned_tails"]), 2)
        self.assertIn("protect memory", preview["model_diagnostic_summary"])

    def test_parking_optimizer_deice_pair_scan_guard_skips_scoring_only(self):
        operation = self._parking_operation()
        for index in range(3):
            self._parking_pair(
                operation,
                f"N45{index}UP",
                aircraft_type="757",
                departure_local=datetime(2026, 6, 19, 1, 0) + timedelta(minutes=index),
                destination=f"D{index}",
            )
        db.session.commit()

        with patch("app.services.parking_optimizer.DEICE_MAX_PAIR_SCAN_COUNT", 0):
            preview = self._parking_optimizer_preview(operation)

        self.assertIn(preview["solver_status"], {"OPTIMAL", "FEASIBLE"})
        self.assertGreater(len(preview["suggested_assignments"]), 0)
        self.assertEqual(preview["runtime_toggles"]["deice_scoring_status"], "skipped")
        self.assertIn("same-ramp pair scans", preview["runtime_toggles"]["deice_scoring_detail"])

    def test_parking_optimizer_solver_uses_single_worker_memory_bound(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        from ortools.sat.python import cp_model

        observed = {}

        class UnknownSolver:
            def __init__(self):
                self.parameters = SimpleNamespace(max_time_in_seconds=None)

            def Solve(self, model):
                observed["workers"] = self.parameters.num_search_workers
                observed["memory"] = self.parameters.max_memory_in_mb
                observed["time_limit"] = self.parameters.max_time_in_seconds
                return cp_model.UNKNOWN

            def StatusName(self, status):
                return "UNKNOWN"

            def WallTime(self):
                return 0.001

        with patch("app.services.parking_optimizer.cp_model.CpSolver", UnknownSolver):
            preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["solver_status"], "UNKNOWN")
        self.assertEqual(observed["workers"], 1)
        self.assertEqual(observed["memory"], 256)
        self.assertEqual(observed["time_limit"], 8.0)
        self.assertEqual(preview["model_diagnostics"][0]["search_workers"], 1)
        self.assertEqual(preview["model_diagnostics"][0]["memory_limit_mb"], 256)

    def test_parking_optimizer_solver_exception_reports_no_match_failure(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        db.session.commit()

        class FailingSolver:
            def __init__(self):
                self.parameters = SimpleNamespace(max_time_in_seconds=None)

            def Solve(self, model):
                raise RuntimeError("found no matches")

            def StatusName(self, status):
                return "ERROR"

            def WallTime(self):
                return 0

        with patch("app.services.parking_optimizer.cp_model.CpSolver", FailingSolver):
            preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["solver_status"], "ERROR")
        self.assertEqual(preview["suggested_assignments"], [])
        self.assertFalse(preview["can_apply_preview"])
        self.assertIn("Optimizer failed before proving", preview["solver_diagnostic"])
        self.assertIn("found no matches", preview["model_diagnostic_summary"])
        self.assertIn("existing assignments were preserved", preview["unassigned_tails"][0]["reason"])
        self.assertIsNotNone(self._parking_assignment_for_tail(operation, "N001UP"))

    def test_parking_optimizer_route_renders_safe_failure_report(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes.parking_optimizer_preview",
            side_effect=RuntimeError("found no matches"),
        ):
            response = self.client.post(f"/motherbrain/parking-plan/{operation.id}/optimize")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Suggest Plan failed safely", response.data)
        self.assertIn(b"Optimizer failed before solver completed", response.data)
        self.assertNotIn(b"found no matches", response.data)
        self.assertIn(b"MODEL DIAGNOSTICS", response.data)

    def test_parking_optimizer_database_details_never_reach_preview(self):
        from sqlalchemy.exc import IntegrityError
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()
        error = IntegrityError("SECRET_SQL", {"private": "PRIVATE_PARAMETER"}, Exception("PRIVATE_CONSTRAINT"))
        with patch("app.neomotherbrain.routes.parking_optimizer_preview", side_effect=error), \
             self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.client.post(f"/motherbrain/parking-plan/{operation.id}/optimize")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Optimizer failed before solver completed. Please try again.", response.data)
        for marker in (b"SECRET_SQL", b"PRIVATE_PARAMETER", b"PRIVATE_CONSTRAINT"):
            self.assertNotIn(marker, response.data)
            self.assertNotIn(marker.decode(), " ".join(logs.output))

    def test_parking_optimizer_remote_and_throat_off_still_allow_normal_ramps(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        preview = self._parking_optimizer_preview(
            operation,
            include_remote=False,
            include_throat=False,
        )

        self.assertEqual(preview["suggested_assignments"][0]["position"], "A01")

    def test_parking_optimizer_soft_avoid_rules_do_not_block_feasibility(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757")
        for ramp in ("A", "B", "C", "D", "E"):
            self._parking_rule(
                ORIGIN_RAMP_PREFERENCE,
                "origin",
                "ONT",
                ramp,
                behavior="avoid",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(
            operation,
            include_remote=False,
            include_throat=False,
        )

        self.assertIn(preview["solver_status"], {"OPTIMAL", "FEASIBLE"})
        self.assertEqual(preview["suggested_assignments"][0]["tail"], "N457UP")

    def test_parking_optimizer_preserves_locked_manual_assignments(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_pair(operation, "N349UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        tail_state.operational_status = "hot"
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        locked = {row["tail"]: row for row in preview["locked_assignments"]}
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(locked["N457UP"]["label"], "A01 Slot 1")
        self.assertEqual(locked["N457UP"]["reason"], "HOT parked tail fixed.")
        self.assertEqual(suggestions["N349UP"]["label"], "B01 Slot 1")
        self.assertEqual(SortDateParkingAssignment.query.count(), 1)

    def test_parking_optimizer_locked_invalid_assignment_reports_conflict(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "D01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        messages = [conflict["message"] for conflict in preview["conflicts"]]

        self.assertIn("D01 is blocked by Parking Rules.", messages)
        self.assertEqual(preview["locked_assignments"][0]["label"], "D01 Slot 1")

    def test_parking_optimizer_ignores_cancelled_missions(self):
        operation = self._parking_operation()
        arrival, departure = self._parking_pair(operation, "N457UP", aircraft_type="757")
        arrival.arrival_status = "cancelled"
        departure.departure_status = "cancelled"
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["suggested_assignments"], [])
        self.assertEqual(preview["unassigned_tails"], [])

    def test_parking_optimizer_remote_toggle_controls_remote_use(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "R", behavior="required")
        db.session.commit()

        off_preview = self._parking_optimizer_preview(operation, include_remote=False)
        on_preview = self._parking_optimizer_preview(operation, include_remote=True)

        self.assertEqual(off_preview["suggested_assignments"], [])
        self.assertEqual(on_preview["suggested_assignments"][0]["label"], "R01 Slot 1")

    def test_parking_optimizer_throat_toggle_controls_09_10_use(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "THROAT", behavior="required")
        db.session.commit()

        off_preview = self._parking_optimizer_preview(operation, include_throat=False)
        on_preview = self._parking_optimizer_preview(operation, include_throat=True)

        self.assertEqual(off_preview["suggested_assignments"], [])
        self.assertEqual(on_preview["suggested_assignments"][0]["label"], "A10 Slot 1")

    def test_parking_optimizer_enforces_normal_bank_fill_order(self):
        operation = self._parking_operation()
        for tail in ("N451UP", "N452UP", "N453UP"):
            self._parking_pair(operation, tail, aircraft_type="757", destination=tail)
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        positions = [row["position"] for row in preview["suggested_assignments"]]

        self.assertIn("A01", positions)
        self.assertIn("A02", positions)
        if "A03" in positions:
            self.assertTrue({"A01", "A02"}.issubset(set(positions)))

    def test_parking_optimizer_enforces_remote_fill_order(self):
        operation = self._parking_operation()
        for tail in ("N451UP", "N452UP", "N453UP"):
            self._parking_pair(operation, tail, origin="ONT", aircraft_type="757", destination=tail)
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "R", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation, include_remote=True)
        positions = [row["position"] for row in preview["suggested_assignments"]]

        self.assertIn("R01", positions)
        self.assertIn("R02", positions)
        if "R03" in positions:
            self.assertTrue({"R01", "R02"}.issubset(set(positions)))

    def test_parking_optimizer_respects_configurable_767_a300_and_04_anchor_rules(self):
        operation = self._parking_operation()
        for tail, position in (("N451UP", "A01"), ("N452UP", "A02"), ("N967UP", "A03")):
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
        db.session.flush()
        self._parking_assignment(operation, "N451UP", "A01")
        self._parking_assignment(operation, "N452UP", "A02")
        for number in range(5, 11):
            self._parking_rule(
                BLOCKED_PARKING_POSITION,
                "position",
                f"A{number:02d}",
                "A",
                behavior="forbidden",
            )
        for ramp in ("B", "C", "D", "E", "R"):
            self._parking_rule(
                AIRCRAFT_TYPE_RAMP_RESTRICTION,
                "aircraft_type",
                "767",
                ramp,
                behavior="forbidden",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(suggestions["N967UP"]["position"], "A04")

        self._parking_pair(operation, "N123UP", aircraft_type="757", destination="A02")
        db.session.flush()
        self._parking_assignment(operation, "N123UP", "A02", lane_number=2)
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}
        self.assertEqual(suggestions["N967UP"]["position"], "A04")

    def test_parking_optimizer_rejects_767_directly_adjacent_to_locked_a300(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N123UP", aircraft_type="757", destination="A01")
        self._parking_pair(operation, "N967UP", aircraft_type="757", destination="A02")
        db.session.flush()
        self._parking_assignment(operation, "N123UP", "A01")
        for number in range(3, 11):
            self._parking_rule(
                BLOCKED_PARKING_POSITION,
                "position",
                f"A{number:02d}",
                "A",
                behavior="forbidden",
            )
        for ramp in ("B", "C", "D", "E", "R"):
            self._parking_rule(
                AIRCRAFT_TYPE_RAMP_RESTRICTION,
                "aircraft_type",
                "767",
                ramp,
                behavior="forbidden",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertNotIn("N967UP", suggestions)

    def test_parking_optimizer_allows_echo_767_adjacent_to_locked_a300(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N123UP", destination="E01")
        self._parking_pair(operation, "N967UP", destination="E02")
        db.session.flush()
        self._parking_assignment(operation, "N123UP", "E01", ramp_code="E")
        for number in range(3, 11):
            self._parking_rule(
                BLOCKED_PARKING_POSITION,
                "position",
                f"E{number:02d}",
                "E",
                behavior="forbidden",
            )
        for ramp in ("A", "B", "C", "D", "R"):
            self._parking_rule(
                AIRCRAFT_TYPE_RAMP_RESTRICTION,
                "aircraft_type",
                "767",
                ramp,
                behavior="forbidden",
            )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(suggestions["N967UP"]["position"], "E02")

    def _echo_optimizer_case(self, locked_neighbors):
        operation = self._parking_operation()
        for number in (1, 2, 5, 6):
            self._parking_assignment(operation, f"N40{number}UP", f"E{number:02d}")
        for tail, position in (("N313UP", "E03"), ("N314UP", "E04"),
                               ("N317UP", "E07"), ("N318UP", "E08")):
            self._parking_pair(operation, tail)
            if locked_neighbors and position in {"E03", "E07"}:
                self._parking_assignment(operation, tail, position)
        for ramp in ("A", "B", "C", "D", "R"):
            self._parking_rule(AIRCRAFT_TYPE_RAMP_RESTRICTION, "aircraft_type", "767", ramp,
                               behavior="forbidden")
        db.session.commit()
        preview = self._parking_optimizer_preview(operation)
        expected = {"E04", "E08"} if locked_neighbors else {"E03", "E04", "E07", "E08"}
        self.assertEqual({row["position"] for row in preview["suggested_assignments"]}, expected)
        response = self.client.post(f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
                                    data=self._parking_optimizer_apply_data(operation))
        self.assertIn(response.status_code, (200, 302))
        for row in preview["suggested_assignments"]:
            self.assertEqual(self._parking_assignment_for_tail(operation, row["tail"]).position_code,
                             row["position"])

    def test_optimizer_assigns_echo_neighbors_together(self):
        self._echo_optimizer_case(locked_neighbors=False)

    def test_optimizer_fills_echo_04_and_08_beside_locked_767s(self):
        self._echo_optimizer_case(locked_neighbors=True)

    def test_parking_optimizer_767_at_normal_01_blocks_02(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N457UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "A01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertNotEqual(suggestions["N457UP"]["position"], "A02")

    def test_parking_optimizer_767_cannot_anchor_at_04_or_08(self):
        operation = self._parking_operation()
        for position in ("A01", "A02", "A03"):
            tail = f"N{position[-2:]}1UP"
            self._parking_pair(operation, tail, aircraft_type="757", destination=position)
            db.session.flush()
            self._parking_assignment(operation, tail, position, lane_number=1)
            self._parking_assignment(operation, f"X{position[-2:]}2UP", position, lane_number=2)
        self._parking_pair(operation, "N967UP", origin="ONT", aircraft_type="757", destination="SDF")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertNotIn(suggestions["N967UP"]["position"], {"A04", "A08"})

    def test_parking_optimizer_remote_767_does_not_block_adjacent_remote(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757", destination="SDF")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "R", behavior="required")
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "R01", ramp_code="R", lane_number=1)
        self._parking_assignment(operation, "XREMUP", "R01", ramp_code="R", lane_number=2)
        db.session.commit()

        preview = self._parking_optimizer_preview(operation, include_remote=True)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(suggestions["N457UP"]["position"], "R02")

    def test_parking_optimizer_throat_767_does_not_block_adjacent_throat(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757", destination="SDF")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "THROAT", behavior="required")
        for ramp in ("B", "C", "D", "E"):
            self._parking_rule(
                BLOCKED_PARKING_POSITION,
                "position",
                f"{ramp}10",
                ramp,
                behavior="forbidden",
            )
        db.session.flush()
        self._parking_assignment(operation, "N967UP", "A10", lane_number=1)
        self._parking_assignment(operation, "XTHRUP", "A10", lane_number=2)
        db.session.commit()

        preview = self._parking_optimizer_preview(operation, include_throat=True)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(suggestions["N457UP"]["position"], "A09")

    def test_parking_optimizer_enforces_10_before_9(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "THROAT", behavior="required")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation, include_throat=True)

        self.assertEqual(preview["suggested_assignments"][0]["position"], "A10")

    def test_parking_optimizer_enforces_aircraft_type_hard_restriction(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "757",
            "A",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertNotEqual(preview["suggested_assignments"][0]["position"][:1], "A")

    def test_parking_optimizer_never_suggests_blocked_position(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "A01",
            "A",
            behavior="forbidden",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        positions = {row["position"] for row in preview["suggested_assignments"]}

        self.assertNotIn("A01", positions)
        self.assertGreater(len(positions), 0)

    def test_parking_optimizer_apply_never_writes_blocked_position(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "A01",
            "A",
            behavior="forbidden",
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )
        assignment = self._parking_assignment_for_tail(operation, "N457UP")

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(assignment)
        self.assertNotEqual(assignment.position_code, "A01")

    def test_parking_optimizer_uses_tail_resolver_for_aircraft_rules(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N967UP", aircraft_type="757")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "767",
            "A",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertEqual(preview["suggested_assignments"][0]["aircraft_type"], "767")
        self.assertNotEqual(preview["suggested_assignments"][0]["position"][:1], "A")

    def test_parking_optimizer_enforces_origin_hard_restriction(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="ONT", aircraft_type="757")
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "A")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertNotEqual(preview["suggested_assignments"][0]["position"][:1], "A")

    def test_parking_optimizer_origin_ramp_requirement_is_hard(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="SDF", aircraft_type="757")
        self._parking_pair(operation, "N349UP", origin="ONT", aircraft_type="757", destination="SDF")
        self._parking_rule(
            ORIGIN_RAMP_PREFERENCE,
            "origin",
            "SDF",
            "B",
            behavior="required",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(suggestions["N457UP"]["position"][:1], "B")

    def test_parking_optimizer_origin_avoid_ramp_reduces_scoring(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="SDF", aircraft_type="757")
        self._parking_rule(
            ORIGIN_RAMP_PREFERENCE,
            "origin",
            "SDF",
            "A",
            behavior="avoid",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertNotEqual(suggestion["position"][:1], "A")
        self.assertIn("Origin SDF avoids ramp A.", suggestion["reason"])

    def test_parking_optimizer_aircraft_type_ramp_preference_affects_scoring(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "B",
            behavior="preferred",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(suggestion["position"], "B01")
        self.assertIn("Aircraft 757 prefers ramp B.", suggestion["reason"])

    def test_parking_optimizer_aircraft_type_avoid_ramp_reduces_scoring(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "A",
            behavior="avoid",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertNotEqual(suggestion["position"][:1], "A")
        self.assertIn("Aircraft 757 avoids ramp A.", suggestion["reason"])

    def test_parking_optimizer_scores_building_lineup_belt_preference_for_departure_destination(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX", aircraft_type="757")
        self._lineup_destination("runout_1", east_destination_1="LAX")
        self._belt_preference("4/6", "A")
        self._belt_preference("4/6", "B")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(suggestion["position"], "A01")
        self.assertEqual(suggestion["building_lineup_belt_pair"], "4/6")
        self.assertEqual(suggestion["building_lineup_preferred_ramps"], ("A", "B"))
        self.assertTrue(suggestion["building_lineup_belt_preference_applied"])
        self.assertIn("Building Lineup 4/6 belt preference for LAX", suggestion["reason"])

    def test_parking_optimizer_scores_middle_building_lineup_belt_pair(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="EWR", aircraft_type="757")
        self._lineup_destination("runout_5", west_destination_2="EWR")
        self._belt_preference("17/21", "C")
        self._belt_preference("17/21", "D")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(suggestion["position"], "C01")
        self.assertEqual(suggestion["building_lineup_belt_pair"], "17/21")
        self.assertEqual(suggestion["building_lineup_preferred_ramps"], ("C", "D"))
        self.assertIn("selected ramp Charlie received soft score", suggestion["reason"])

    def test_parking_optimizer_remote_belt_preference_requires_remote_enabled(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX", aircraft_type="757")
        self._lineup_destination("runout_1", east_destination_1="LAX")
        self._belt_preference("4/6", "R")
        db.session.commit()

        off_preview = self._parking_optimizer_preview(operation, include_remote=False)
        on_preview = self._parking_optimizer_preview(operation, include_remote=True)

        self.assertNotEqual(off_preview["suggested_assignments"][0]["position"][:1], "R")
        self.assertEqual(off_preview["suggested_assignments"][0]["building_lineup_belt_pair"], "4/6")
        self.assertFalse(off_preview["suggested_assignments"][0]["building_lineup_belt_preference_applied"])
        self.assertEqual(on_preview["suggested_assignments"][0]["position"], "R01")
        self.assertTrue(on_preview["suggested_assignments"][0]["building_lineup_belt_preference_applied"])

    def test_parking_optimizer_conflicting_building_lineup_destination_is_neutral(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX", aircraft_type="757")
        self._lineup_destination("runout_1", east_destination_1="LAX")
        self._lineup_destination("runout_5", east_destination_1="LAX")
        self._belt_preference("4/6", "B")
        self._belt_preference("17/21", "C")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(suggestion["position"], "A01")
        self.assertEqual(suggestion["building_lineup_belt_pair"], "")
        self.assertFalse(suggestion["building_lineup_belt_preference_applied"])
        self.assertNotIn("Building Lineup", suggestion["reason"])

    def test_parking_optimizer_explicit_departure_preference_beats_belt_preference(self):
        operation = self._parking_operation()
        _arrival, departure = self._parking_pair(
            operation,
            "N457UP",
            destination="EWR",
            aircraft_type="757",
        )
        self._lineup_destination("runout_5", west_destination_2="EWR")
        self._belt_preference("17/21", "C")
        self._parking_rule(
            DEPARTURE_PARKING_PREFERENCE,
            "departure_plan",
            parking_schedule_rule_key("departure", departure.flight_number, "EWR"),
            "E",
            behavior="preferred",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertEqual(suggestion["position"], "E01")
        self.assertIn("Departure", suggestion["reason"])
        self.assertIn("prefers ramp E", suggestion["reason"])
        self.assertFalse(suggestion["building_lineup_belt_preference_applied"])

    def test_parking_optimizer_belt_preference_falls_back_to_valid_ramp_when_unavailable(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="EWR", aircraft_type="757")
        self._lineup_destination("runout_5", west_destination_2="EWR")
        self._belt_preference("17/21", "C")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "757",
            "C",
            behavior="forbidden",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestion = preview["suggested_assignments"][0]

        self.assertNotEqual(suggestion["position"][:1], "C")
        self.assertEqual(suggestion["building_lineup_belt_pair"], "17/21")
        self.assertFalse(suggestion["building_lineup_belt_preference_applied"])

    def test_parking_optimizer_belt_preference_does_not_move_locked_hot_tail(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="EWR", aircraft_type="757")
        self._lineup_destination("runout_5", west_destination_2="EWR")
        self._belt_preference("17/21", "C")
        db.session.flush()
        SortDateTailState.query.filter_by(tail_number="N457UP").one().operational_status = "hot"
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        locked = {row["tail"]: row for row in preview["locked_assignments"]}

        self.assertEqual(preview["suggested_assignments"], [])
        self.assertEqual(locked["N457UP"]["label"], "A01 Slot 1")
        self.assertEqual(locked["N457UP"]["reason"], "HOT parked tail fixed.")

    def test_parking_optimizer_hard_restriction_overrides_soft_preference(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="SDF", aircraft_type="757")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "B",
            behavior="preferred",
        )
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_RESTRICTION,
            "aircraft_type",
            "757",
            "B",
            behavior="forbidden",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)

        self.assertNotEqual(preview["suggested_assignments"][0]["position"][:1], "B")

    def test_parking_optimizer_penalizes_same_ramp_close_deice_departures(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            departure_local=datetime(2026, 6, 19, 1, 0),
        )
        self._parking_pair(
            operation,
            "N002UP",
            departure_local=datetime(2026, 6, 19, 1, 5),
            destination="SDF",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertNotEqual(
            suggestions["N001UP"]["position"][:1],
            suggestions["N002UP"]["position"][:1],
        )
        self.assertIn("Deice spacing checked", suggestions["N001UP"]["reason"])

    def test_parking_optimizer_deice_scoring_is_ramp_level_not_slot_adjacency(self):
        operation = self._parking_operation()
        for position, departure_time in (
            ("A01", datetime(2026, 6, 19, 3, 0)),
            ("A02", datetime(2026, 6, 19, 3, 5)),
            ("A03", datetime(2026, 6, 19, 3, 10)),
            ("A04", datetime(2026, 6, 19, 1, 0)),
        ):
            tail = f"N{position[-2:]}1UP"
            self._parking_pair(
                operation,
                tail,
                departure_local=departure_time,
                destination=position,
            )
            db.session.flush()
            self._parking_assignment(operation, tail, position)
        self._parking_pair(
            operation,
            "N999UP",
            departure_local=datetime(2026, 6, 19, 1, 5),
            destination="SDF",
        )
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertNotEqual(suggestions["N999UP"]["position"][:1], "A")

    def test_parking_optimizer_uses_deice_threshold_setting(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=4,
            )
        )
        self._parking_pair(
            operation,
            "N001UP",
            departure_local=datetime(2026, 6, 19, 1, 0),
        )
        self._parking_pair(
            operation,
            "N002UP",
            departure_local=datetime(2026, 6, 19, 1, 5),
            destination="SDF",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(preview["runtime_toggles"]["deice_spacing_threshold_minutes"], 4)
        self.assertEqual(suggestions["N002UP"]["lane"], 1)
        self.assertNotEqual(suggestions["N002UP"]["label"], "A01 Slot 2")

    def test_parking_optimizer_deice_spacing_is_midnight_aware(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            departure_local=datetime(2026, 6, 18, 23, 58),
        )
        self._parking_pair(
            operation,
            "N002UP",
            departure_local=datetime(2026, 6, 19, 0, 5),
            destination="SDF",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertEqual(suggestions["N002UP"]["position"], "B01")

    def test_parking_optimizer_apply_uses_soft_scoring(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", origin="SDF", aircraft_type="757")
        self._parking_rule(
            AIRCRAFT_TYPE_RAMP_PREFERENCE,
            "aircraft_type",
            "757",
            "B",
            behavior="preferred",
        )
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        assignment = self._parking_assignment_for_tail(operation, "N457UP")
        self.assertEqual(assignment.position_code, "B01")

    def test_parking_optimizer_apply_reruns_slot_2_overflow_logic(self):
        operation = self._parking_operation()
        db.session.add(
            MotherBrainParkingSettings(
                gateway_id=self.rfd_gateway.id,
                gateway_code=self.rfd_gateway.code,
                deice_spacing_threshold_minutes=0,
            )
        )
        for index in range(1, 10):
            self._parking_pair(
                operation,
                f"N44{index}UP",
                arrival_local=datetime(2026, 6, 18, 22, 0) + timedelta(minutes=20 * index),
                departure_local=(
                    datetime(2026, 6, 18, 23, 0)
                    if index <= 8
                    else datetime(2026, 6, 19, 3, 0)
                ),
                origin="ONT",
                destination=f"D{index}",
            )
        self._parking_rule(ORIGIN_RAMP_PREFERENCE, "origin", "ONT", "A", behavior="required")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        assignments = SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=operation.id,
        ).all()
        self.assertEqual(len(assignments), 9)
        self.assertEqual(sum(1 for assignment in assignments if assignment.lane_number == 2), 1)

    def test_parking_optimizer_preview_obeys_eta_order_constraints(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            origin="SDF",
            arrival_local=datetime(2026, 6, 19, 0, 10),
            destination="A01",
        )
        self._parking_pair(
            operation,
            "N002UP",
            origin="ONT",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A02",
        )
        self._parking_rule(ORIGIN_RAMP_RESTRICTION, "origin", "ONT", "A", behavior="required")
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        db.session.commit()

        preview = self._parking_optimizer_preview(operation)
        suggestions = {row["tail"]: row for row in preview["suggested_assignments"]}

        self.assertNotEqual(suggestions["N002UP"]["position"], "A02")

    def test_parking_optimizer_apply_revalidates_eta_order_before_writing(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N001UP",
            arrival_local=datetime(2026, 6, 19, 0, 10),
            destination="A01",
        )
        self._parking_pair(
            operation,
            "N002UP",
            arrival_local=datetime(2026, 6, 19, 0, 0),
            destination="A02",
        )
        self._parking_pair(
            operation,
            "N003UP",
            arrival_local=datetime(2026, 6, 19, 0, 20),
            destination="SDF",
        )
        db.session.flush()
        self._parking_assignment(operation, "N001UP", "A01")
        self._parking_assignment(operation, "N002UP", "A02")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertIn(b"Resolve ETA order conflicts", response.data)
        self.assertIsNone(self._parking_assignment_for_tail(operation, "N003UP"))

    def test_parking_optimizer_preview_renders_on_parking_plan(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        response = self.client.post(f"/motherbrain/parking-plan/{operation.id}/optimize")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"OPTIMIZE / SUGGEST PLAN", response.data)
        self.assertIn(b"PREVIEW ONLY", response.data)
        self.assertIn(b"Candidates 1", response.data)
        self.assertIn(b"Deice 15 min / SKIPPED", response.data)
        self.assertIn(b"Deice scoring skipped", response.data)
        self.assertIn(b"SUGGESTED ASSIGNMENTS", response.data)
        self.assertIn(b"N457UP", response.data)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)

    def test_parking_optimizer_preview_renders_unresolved_reason_when_no_suggestions(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="A300")
        for ramp in ("A", "B", "C", "D", "E"):
            self._parking_rule(
                AIRCRAFT_TYPE_RAMP_RESTRICTION,
                "aircraft_type",
                "757",
                ramp,
            )
        db.session.commit()

        response = self.client.post(f"/motherbrain/parking-plan/{operation.id}/optimize")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Candidates 1", response.data)
        self.assertIn(b"UNASSIGNED / UNRESOLVED", response.data)
        self.assertIn(b"N457UP", response.data)
        self.assertIn(b"Aircraft type restricted from available ramps.", response.data)
        self.assertIn(b"Remote disabled.", response.data)

    def test_parking_optimizer_apply_permission_is_enforced(self):
        ensure_default_permission_rules()
        apply_rule = PermissionRule.query.filter_by(
            permission_key="motherbrain.parking_optimizer.apply",
        ).first()
        apply_rule.minimum_role = "grandmaster"
        db.session.commit()
        self._login_motherbrain_role("ParkingOptimizerMaster", "master")
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertIn(b"Access denied.", response.data)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)

    def test_parking_optimizer_apply_requires_confirmation(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data={},
            follow_redirects=True,
        )

        self.assertIn(b"Confirm optimizer apply", response.data)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)

    def test_parking_optimizer_apply_reruns_server_side_before_writing(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes.apply_parking_optimizer_plan",
            wraps=service_apply_parking_optimizer_plan,
        ) as apply_mock:
            response = self.client.post(
                f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
                data=self._parking_optimizer_apply_data(operation),
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(apply_mock.call_count, 1)
        self.assertEqual(self._parking_assignment_for_tail(operation, "N457UP").position_code, "A01")

    def test_parking_optimizer_apply_writes_valid_suggestions(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )
        assignment = self._parking_assignment_for_tail(operation, "N457UP")

        self.assertIn(b"Applied 1 optimizer assignment", response.data)
        self.assertEqual(assignment.position_code, "A01")
        self.assertEqual(assignment.lane_number, 1)

    def test_parking_optimizer_apply_does_not_write_when_solver_not_successful(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        with patch("app.neomotherbrain.routes.apply_parking_optimizer_plan") as apply_mock:
            apply_mock.return_value = {
                "ok": False,
                "message": "Optimizer returned UNKNOWN; no assignments were applied.",
                "preview": {"unassigned_tails": []},
                "skipped": [],
            }
            response = self.client.post(
                f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
                data=self._parking_optimizer_apply_data(operation),
                follow_redirects=True,
            )

        self.assertIn(b"Optimizer returned UNKNOWN", response.data)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)

    def test_parking_optimizer_apply_preserves_manual_locked_assignments(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_pair(operation, "N349UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        locked = self._parking_assignment_for_tail(operation, "N457UP")
        suggested = self._parking_assignment_for_tail(operation, "N349UP")
        self.assertEqual((locked.position_code, locked.lane_number), ("A01", 1))
        self.assertEqual((suggested.position_code, suggested.lane_number), ("B01", 1))

    def test_parking_optimizer_apply_does_not_overwrite_manual_assignment_created_after_preview(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()
        preview = self._parking_optimizer_preview(operation)
        preview_revision = parking_plan_revision(operation)
        self.assertEqual(preview["suggested_assignments"][0]["label"], "A01 Slot 1")
        self._parking_assignment(operation, "N457UP", "B01")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(
                operation,
                expected_plan_revision=preview_revision,
            ),
            follow_redirects=True,
        )
        assignment = self._parking_assignment_for_tail(operation, "N457UP")

        self.assertIn(b"Parking changed after this optimizer preview.", response.data)
        self.assertEqual((assignment.position_code, assignment.lane_number), ("B01", 1))

    def test_parking_optimizer_apply_does_not_create_duplicate_tail_assignments(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertEqual(
            SortDateParkingAssignment.query.filter_by(
                sort_date_operation_id=operation.id,
                tail_number="N457UP",
            ).count(),
            1,
        )

    def test_parking_optimizer_apply_ignores_cancelled_missions(self):
        operation = self._parking_operation()
        arrival, departure = self._parking_pair(operation, "N457UP", aircraft_type="757")
        arrival.arrival_status = "cancelled"
        departure.departure_status = "cancelled"
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertIn(b"No suggested assignments were available to apply.", response.data)
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)

    def test_parking_optimizer_apply_is_scoped_to_selected_operation(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        other_operation = self._operation(sort_date=date(2026, 6, 19))
        db.session.add(other_operation)
        db.session.flush()
        self._parking_pair(other_operation, "N349UP", aircraft_type="757", destination="SDF")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertIsNotNone(self._parking_assignment_for_tail(operation, "N457UP"))
        self.assertIsNone(self._parking_assignment_for_tail(other_operation, "N349UP"))

    def test_parking_optimizer_apply_surfaces_physical_validator_conflicts(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", aircraft_type="757")
        self._parking_pair(operation, "N349UP", aircraft_type="757", destination="SDF")
        self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "D01",
            "D",
            behavior="forbidden",
        )
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "D01")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data=self._parking_optimizer_apply_data(operation),
            follow_redirects=True,
        )

        self.assertIn(b"PHYSICAL PARKING RULES", response.data)
        self.assertIn(b"D01 is blocked by Parking Rules.", response.data)
        self.assertGreaterEqual(MotherBrainAlert.query.filter_by(active=True).count(), 1)

    def test_parking_plan_ramp_layout_renders_physical_rows_and_slots(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        ramp_html = html.split('class="parking-ramp-layout"', 1)[1]

        self.assertLess(ramp_html.index("ALPHA"), ramp_html.index("BRAVO"))
        self.assertLess(ramp_html.index("BRAVO"), ramp_html.index("CHARLIE"))
        self.assertLess(ramp_html.index("CHARLIE"), ramp_html.index("DELTA"))
        self.assertLess(ramp_html.index("DELTA"), ramp_html.index("ECHO"))
        self.assertLess(ramp_html.index("ECHO"), ramp_html.index("REMOTE"))
        self.assertIn('data-ramp-code="A"', html)
        self.assertIn('data-ramp-code="B"', html)
        self.assertIn('data-ramp-code="C"', html)
        self.assertIn('data-ramp-code="D"', html)
        self.assertIn('data-ramp-code="E"', html)
        self.assertIn('data-ramp-code="R"', html)
        alpha_section = ramp_html.split('data-ramp-code="A"', 1)[1].split("</article>", 1)[0]
        bravo_section = ramp_html.split('data-ramp-code="B"', 1)[1].split("</article>", 1)[0]
        charlie_section = ramp_html.split('data-ramp-code="C"', 1)[1].split("</article>", 1)[0]
        delta_section = ramp_html.split('data-ramp-code="D"', 1)[1].split("</article>", 1)[0]
        echo_section = ramp_html.split('data-ramp-code="E"', 1)[1].split("</article>", 1)[0]
        remote_section = ramp_html.split('data-ramp-code="R"', 1)[1].split("</article>", 1)[0]
        self.assertIn('data-ramp-row="1"', alpha_section)
        self.assertIn('data-ramp-column="1"', alpha_section)
        self.assertIn('data-ramp-row="1"', bravo_section)
        self.assertIn('data-ramp-column="2"', bravo_section)
        self.assertIn('data-ramp-row="2"', charlie_section)
        self.assertIn('data-ramp-column="1"', charlie_section)
        self.assertIn('data-ramp-row="2"', delta_section)
        self.assertIn('data-ramp-column="2"', delta_section)
        self.assertIn('data-ramp-row="3"', echo_section)
        self.assertIn('data-ramp-column="1"', echo_section)
        self.assertIn('data-ramp-row="3"', remote_section)
        self.assertIn('data-ramp-column="2"', remote_section)
        self.assertIn("parking-ramp-a", html)
        self.assertIn("parking-ramp-b", html)
        self.assertIn("parking-ramp-c", html)
        self.assertIn("parking-ramp-d", html)
        self.assertIn("parking-ramp-e", html)
        self.assertIn("parking-ramp-r", html)
        self.assertIn('data-ramp-layout="standard"', html)
        self.assertIn('data-ramp-layout="remote"', html)
        self.assertIn("parking-ramp-center", html)
        self.assertEqual(html.count("parking-ramp-center"), 6)
        self.assertNotIn("parking-ramp-heading", html)
        self.assertIn("parking-position-left parking-position-slot-left-1", html)
        self.assertIn("parking-position-left parking-position-slot-left-4", html)
        self.assertIn("parking-position-right parking-position-slot-right-1", html)
        self.assertIn("parking-position-right parking-position-slot-right-4", html)
        self.assertIn("parking-position-top parking-position-slot-top", html)
        self.assertIn("parking-position-bottom parking-position-slot-bottom", html)
        self.assertIn("parking-position-remote-top parking-position-slot-remote-top-left", html)
        self.assertIn("parking-position-remote-top parking-position-slot-remote-top-right", html)
        self.assertIn("parking-position-remote-bottom parking-position-slot-remote-bottom-left", html)
        self.assertIn("parking-position-remote-bottom parking-position-slot-remote-bottom-right", html)
        self.assertIn('data-position-side="left"', html)
        self.assertIn('data-position-side="top"', html)
        self.assertIn('data-position-side="bottom"', html)
        self.assertIn('data-position-slot="right-1"', html)
        self.assertIn('data-position-slot="remote-bottom-right"', html)
        remote_html = html.split('class="parking-ramp-group parking-ramp-r"', 1)[1]
        self.assertLess(remote_html.index("R04"), remote_html.index("R03"))
        self.assertLess(remote_html.index("R03"), remote_html.index("R02"))
        self.assertLess(remote_html.index("R02"), remote_html.index("R01"))

    def test_parking_plan_drag_drop_and_mobile_action_order_render(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        css = stylesheet_source()
        client_source = Path("app/static/js/parking_plan_live.js").read_text()

        self.assertIn("data-parking-lane", html)
        self.assertIn("data-parking-unassign-drop", html)
        self.assertIn("page.dataset.unassignUrl", client_source)
        self.assertIn("Parking unassign failed.", client_source)

        self.assertIn("data-parking-selection-status", html)
        self.assertIn("data-clear-selected-tail", html)
        self.assertIn("setSelectedTail", client_source)
        self.assertIn("assignTailToLane(lane, selectedTail)", client_source)
        self.assertIn("data-direct-slot-select", html)
        self.assertIn("openDirectSlotSelector", client_source)
        self.assertIn("await assignTailToLane(lane, tail)", client_source)
        self.assertIn("parking-position-label", html)
        self.assertIn('lane.classList.add("is-expanded-slot")', client_source)
        self.assertIn('data-ramp-code="A"', html)
        self.assertIn('data-position-code="A01"', html)
        self.assertIn('data-lane-number="1"', html)
        self.assertIn('data-slot-number="1"', html)
        self.assertIn('data-slot-collapsed="1"', html)
        self.assertIn("parking-lane-slot-2 is-collapsed-slot", html)
        self.assertIn("parking-slot-expand", html)
        self.assertIn('data-occupied-tail=""', html)
        self.assertIn("parking-mobile-assignment", html)
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page .parking-mobile-assignment {\n"
            "        display: none !important;",
            css,
        )
        self.assertIn("parking-mobile-slot-change", html)
        self.assertIn("data-mobile-slot-tail-picker", html)
        self.assertEqual(html.count("data-mobile-slot-tail-picker"), 1)
        self.assertEqual(html.count("data-mobile-slot-editor-trigger"), 108)
        self.assertIn("SLOT 1", html)
        self.assertIn("SLOT 2", html)
        self.assertNotIn("LANE 1", html)
        self.assertIn("REPLACE SLOT 1", client_source)
        self.assertIn("USE SLOT 2", client_source)
        self.assertIn("CHANGE TAIL", html)
        self.assertIn(">Change</button>", html)

    def test_mobile_parking_plan_renders_simple_ramp_cards_and_slot_picker(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.flush()
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        css = stylesheet_source()
        ramp_html = html.split('data-mobile-parking-ramp-cards', 1)[1]
        a01_html = html.split('id="PARKING-POSITION-A01"', 1)[1].split("</section>", 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertIn("motherbrain-parking-throat-disabled", html)
        self.assertIn("data-mobile-parking-ramp-cards", html)
        for ramp_name in ("ALPHA", "BRAVO", "CHARLIE", "DELTA", "ECHO", "REMOTE"):
            self.assertIn(ramp_name, ramp_html)
        self.assertIn("parking-mobile-slot-change-trigger", a01_html)
        self.assertIn("data-mobile-slot-editor-trigger", a01_html)
        self.assertNotIn("data-mobile-slot-tail-picker", a01_html)
        picker=document(response).one(**{'data-mobile-slot-tail-picker':None}).one('select',name='tail_number')
        self.assertEqual(len(picker.findall('option')),1)
        self.assertFalse(picker.findall('option',value='N457UP'))
        self.assertIn('data-occupied-tail="N457UP"',a01_html)
        from tests.presentation_contracts import json_script
        picker_state=json_script(self,response,'data-parking-picker-bootstrap')
        self.assertEqual(response.status_code,200)
        self.assertEqual(picker_state["all_tails"], ["N349UP", "N457UP"])
        self.assertEqual(picker_state["unassigned_tails"], ["N349UP"])
        self.assertIn("SWAP TAIL", a01_html)
        self.assertIn("populateMobileEditor", Path("app/static/js/parking_plan_live.js").read_text())
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page .parking-optimizer-panel,\n"
            "    body.mobile-app-chrome.motherbrain-parking-plan-page .parking-left-rail {\n"
            "        display: none !important;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page .parking-ramp-layout {\n"
            "        display: grid;\n"
            "        grid-template-columns: 1fr;",
            css,
        )
        self.assertIn(
            'grid-template-areas:\n'
            '            "left4 right4"\n'
            '            "left3 right3"\n'
            '            "left2 right2"\n'
            '            "left1 right1"\n'
            '            "bottom top";',
            css,
        )
        self.assertIn("gap: 90px;", css)
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page .parking-empty-lane,\n"
            "    body.mobile-app-chrome.motherbrain-parking-plan-page .parking-direct-slot-assign {\n"
            "        display: none !important;",
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page .parking-mobile-slot-change select {\n"
            "        min-width: 0;\n"
            "        width: 100%;\n"
            "        min-height: 30px;",
            css,
        )
        self.assertIn("font-size: 0.72rem;", css)
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page.motherbrain-parking-throat-disabled .parking-position-grid:not(.parking-position-grid-r) {\n"
            "        grid-template-areas:\n"
            '            "left4 right4"\n'
            '            "left3 right3"\n'
            '            "left2 right2"\n'
            '            "left1 right1";',
            css,
        )
        self.assertIn(
            "body.mobile-app-chrome.motherbrain-parking-plan-page.motherbrain-parking-throat-disabled .parking-position-slot-top,\n"
            "    body.mobile-app-chrome.motherbrain-parking-plan-page.motherbrain-parking-throat-disabled .parking-position-slot-bottom {\n"
            "        display: none !important;",
            css,
        )
        self.assertIn(
            'grid-template-areas:\n'
            '            "rtop1 rtop2"\n'
            '            "rbottom1 rbottom2";',
            css,
        )

    def test_parking_plan_empty_slot_tail_picker_uses_shared_bootstrap_data(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        client_source = Path("app/static/js/parking_plan_live.js").read_text()
        lane_html = html.split('id="PARKING-POSITION-A01"', 1)[1].split(
            'data-lane-number="2"',
            1,
        )[0]

        self.assertIn('aria-label="Change tail for A01 Slot 1"', lane_html)
        self.assertIn("data-mobile-slot-editor-trigger", lane_html)
        self.assertNotIn("parking-direct-slot-assign", lane_html)
        self.assertNotIn("data-direct-slot-input", lane_html)
        self.assertIn("parking-direct-slot-assign", html)
        self.assertIn("data-reusable-direct-slot-editor", html)
        self.assertIn('list="parking-tail-picker"', html)
        self.assertIn("data-direct-slot-select", html)
        self.assertNotIn('<option value="N457UP">N457UP</option>', lane_html)
        self.assertNotIn('<option value="N349UP">N349UP</option>', lane_html)
        self.assertEqual(html.count("data-direct-slot-options"), 1)
        self.assertEqual(html.count('<datalist id="parking-tail-picker"'), 1)
        from tests.presentation_contracts import json_script
        picker_state=json_script(self,response,'data-parking-picker-bootstrap')
        self.assertEqual(response.status_code,200)
        self.assertEqual(picker_state["all_tails"], ["N349UP", "N457UP"])
        self.assertEqual(picker_state["unassigned_tails"], ["N349UP", "N457UP"])
        self.assertIn("NeoParkingPickerOptions", client_source)
        self.assertIn("readBootstrap", client_source)
        self.assertIn("matchDirectPickerTail", client_source)
        self.assertIn("tailOptionsForDirectPicker", client_source)
        self.assertIn("assignDirectPickerTail", client_source)
        self.assertIn("has-tail-picker-match", client_source)

    def test_parking_plan_many_tails_does_not_repeat_picker_options_per_lane(self):
        operation = self._parking_operation()
        for index in range(48):
            self._parking_pair(
                operation,
                f"N{index:03d}UP",
                destination=f"D{index:02d}",
            )
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        mobile_picker_options = re.findall(
            r'data-mobile-slot-tail-picker[\s\S]*?<select name="tail_number" required>'
            r'([\s\S]*?)</select>',
            html,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(html.count("data-direct-slot-options"), 1)
        self.assertEqual(html.count("<datalist"), 1)
        self.assertEqual(len(mobile_picker_options), 1)
        self.assertTrue(all(options.count("<option") == 1 for options in mobile_picker_options))
        self.assertEqual(html.count("data-reusable-direct-slot-editor"), 1)
        self.assertEqual(html.count("data-reusable-mobile-slot-editor"), 1)
        self.assertEqual(html.count("data-mobile-slot-editor-trigger"), 108)
        self.assertLess(html.count("<option"), 500)
        self.assertLess(len(response.data), 400_000)

    def test_parking_plan_renders_single_reusable_lane_editors(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(html.count("data-parking-lane\n"), 108)
        self.assertEqual(html.count("data-reusable-direct-slot-editor"), 1)
        self.assertEqual(html.count("data-direct-slot-input"), 1)
        self.assertEqual(html.count("data-reusable-mobile-slot-editor"), 1)
        self.assertEqual(html.count("data-mobile-slot-tail-picker"), 1)
        self.assertEqual(html.count('name="expected_target_version"'), 2)
        self.assertEqual(html.count("data-mobile-slot-editor-trigger"), 108)

    def test_parking_plan_all_assigned_uses_one_reusable_swap_editor(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        self._parking_assignment(operation, "N457UP", "A01")
        self._parking_assignment(operation, "N349UP", "A02")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        from tests.presentation_contracts import json_script
        picker_state=json_script(self,response,'data-parking-picker-bootstrap')
        self.assertEqual(response.status_code,200)
        self.assertEqual(picker_state["unassigned_tails"], [])
        self.assertEqual(html.count("data-reusable-direct-slot-editor"), 1)
        self.assertEqual(html.count("data-reusable-mobile-slot-editor"), 1)
        self.assertEqual(html.count("data-mobile-slot-tail-picker"), 1)
        self.assertEqual(html.count("data-mobile-slot-editor-trigger"), 108)
        self.assertEqual(html.count("SWAP TAIL"), 2)

    def test_parking_plan_desktop_visual_clarity_css_hooks_render(self):
        css = stylesheet_source()

        self.assertIn(".parking-ramp-group", css)
        self.assertIn("border-width: 2px", css)
        self.assertIn("column-gap: 48px", css)
        self.assertIn(".parking-position-card h3", css)
        self.assertIn("font-size: 0.9rem", css)
        self.assertIn(".parking-direct-slot-assign", css)
        self.assertIn(".parking-direct-slot-assign input", css)
        self.assertIn("font-size: 0.82rem", css)
        self.assertIn(".parking-direct-slot-assign datalist option", css)
        self.assertIn(".parking-lane.is-direct-selecting.has-tail-picker-match", css)
        self.assertIn(".parking-lane.is-direct-selecting", css)
        self.assertIn(".parking-direct-slot-assign {\n        display: none !important;", css)
        self.assertIn(".parking-layout-with-sidebar", css)
        self.assertIn(".parking-left-rail", css)
        self.assertIn(".parking-layout-with-sidebar .parking-ramp-layout", css)
        self.assertIn("max-height: calc(100vh - 112px)", css)
        self.assertIn("body.motherbrain-parking-plan-page .parking-plan-page > .section-heading", css)
        self.assertIn("body.motherbrain-parking-plan-page .parking-summary-grid article", css)
        self.assertIn("min-height: 48px", css)
        self.assertIn("body.motherbrain-parking-plan-page .parking-optimizer-panel", css)
        self.assertIn("grid-template-columns: minmax(190px, 0.74fr) minmax(280px, 1fr)", css)
        self.assertIn("body.motherbrain-parking-plan-page .parking-optimizer-form", css)
        self.assertIn("body.motherbrain-parking-plan-page .parking-optimizer-results", css)

    def test_parking_plan_slot_two_collapses_until_needed(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.commit()

        empty_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        empty_html = empty_response.data.decode()
        client_source = Path("app/static/js/parking_plan_live.js").read_text()

        self.assertIn("parking-lane-slot-1", empty_html)
        self.assertIn("parking-lane-slot-2 is-collapsed-slot", empty_html)
        self.assertIn('data-slot-collapsed="1"', empty_html)
        self.assertIn("parking-slot-expand", empty_html)
        self.assertIn("Show A01 Slot 2", empty_html)

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        slot_one_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        slot_one_html = slot_one_response.data.decode()
        self.assertIn('data-slot-1-tail="N457UP"', slot_one_html)
        self.assertIn('data-slot-2-tail=""', slot_one_html)
        self.assertIn("REPLACE SLOT 1", client_source)
        self.assertIn("USE SLOT 2", client_source)

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N349UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "2",
            },
        )
        occupied_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        occupied_html = occupied_response.data.decode()
        slot_two_html = occupied_html.split('data-occupied-tail="N349UP"', 1)[0].rsplit(
            '<div',
            1,
        )[1]

        self.assertIn("parking-lane-slot-2", slot_two_html)
        self.assertNotIn("is-collapsed-slot", slot_two_html)

    def test_parking_plan_click_to_assign_hooks_render(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertIn("data-parking-selection-status", html)
        self.assertIn("data-selected-tail-label", html)
        self.assertIn("data-clear-selected-tail", html)
        self.assertIn("data-parking-tail-assigned=\"0\"", html)
        self.assertIn("data-parking-tail-assigned=\"1\"", html)
        client_source = Path("app/static/js/parking_plan_live.js").read_text()
        self.assertIn("card.dataset.parkingTailAssigned === \"1\"", client_source)
        self.assertIn("page.classList.toggle(\"has-selected-tail\"", client_source)
        self.assertIn("await assignTailToLane(lane, selectedTail)", client_source)
        self.assertIn("withConfirmation", client_source)

    def test_parking_plan_typed_assignment_controls_render_for_selected_tail(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        client_source = Path("app/static/js/parking_plan_live.js").read_text()

        self.assertIn("data-parking-typed-assign-form", html)
        self.assertIn("data-typed-position-input", html)
        self.assertIn("TYPE POSITION", html)
        self.assertIn("placeholder=\"A01\"", html)
        self.assertIn("typedForm.hidden = !selectedTail", client_source)
        self.assertIn("normalizeTypedPosition", client_source)
        self.assertIn("laneFor", client_source)
        self.assertIn("Select an unparked tail before assigning parking.", client_source)
        self.assertIn("Enter a valid parking position.", client_source)

    def test_parking_plan_typed_assignment_normalizes_position_codes(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        self._parking_pair(operation, "N171UP", destination="SDF")
        db.session.commit()

        cases = [
            ("N457UP", "A", "A1", "A01"),
            ("N349UP", "R", "R1", "R01"),
            ("N171UP", "A", "A9", "A09"),
        ]
        for tail, ramp, raw_position, normalized_position in cases:
            with self.subTest(raw_position=raw_position):
                response = self.client.post(
                    f"/motherbrain/parking-plan/{operation.id}/assign",
                    data={
                        "tail_number": tail,
                        "ramp_code": ramp,
                        "position_code": raw_position,
                        "lane_number": "1",
                    },
                    headers={"Accept": "application/json"},
                )
                self.assertEqual(response.status_code, 200)
                assignment = SortDateParkingAssignment.query.filter_by(
                    sort_date_operation_id=operation.id,
                    tail_number=tail,
                ).one()
                self.assertEqual(assignment.position_code, normalized_position)

    def test_parking_plan_typed_assignment_invalid_position_returns_error(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A99",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["message"], "Select a valid parking position.")

    def test_parking_plan_typed_assignment_occupied_slot_requires_confirmation(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A1",
                "lane_number": "1",
            },
        )

        conflict = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N349UP",
                "ramp_code": "A",
                "position_code": "A1",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        confirmed = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N349UP",
                "ramp_code": "A",
                "position_code": "A1",
                "lane_number": "1",
                "replace_occupied": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.get_json()["occupied_tail"], "N457UP")
        self.assertEqual(confirmed.status_code, 200)
        previous = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        current = SortDateParkingAssignment.query.filter_by(tail_number="N349UP").one()
        self.assertIsNone(previous.position_code)
        self.assertEqual(current.position_code, "A01")

    def test_parking_plan_live_state_has_stable_tail_slot_and_revision_data(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        assignment = self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()
        expected_revision = parking_plan_revision(operation)

        response = self.client.get(
            f"/motherbrain/parking-plan/{operation.id}/state"
        )
        payload = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["revision"], expected_revision)
        self.assertEqual(payload["operation"]["id"], operation.id)
        tail = next(row for row in payload["tails"] if row["tail_number"] == "N457UP")
        slot = next(row for row in payload["slots"] if row["id"] == "slot:A:A01:1")
        self.assertEqual(tail["id"], "tail:N457UP")
        self.assertTrue(tail["version"])
        self.assertEqual(tail["source"]["location"], "A01:1")
        self.assertEqual(tail["source"]["version"], assignment_snapshot(assignment)["version"])
        self.assertEqual(slot["occupant_tail"], "N457UP")
        self.assertEqual(slot["version"], assignment_snapshot(assignment)["version"])
        self.assertIn("refresh", payload)
        self.assertIn("tail_cards", payload["fragments"])

        with patch("app.neomotherbrain.routes.parking_plan_context") as context_mock:
            unchanged_response = self.client.get(
                f"/motherbrain/parking-plan/{operation.id}/state?revision={expected_revision}"
            )
        unchanged = unchanged_response.get_json()
        self.assertEqual(unchanged_response.status_code, 200)
        self.assertFalse(unchanged["changed"])
        self.assertEqual(unchanged["revision"], expected_revision)
        self.assertIn("refresh", unchanged)
        self.assertIn("can_edit", unchanged)
        self.assertNotIn("operation", unchanged)
        self.assertNotIn("summary", unchanged)
        self.assertNotIn("conflicts", unchanged)
        self.assertNotIn("tails", unchanged)
        self.assertNotIn("slots", unchanged)
        self.assertNotIn("fragments", unchanged)
        context_mock.assert_not_called()

    def test_parking_plan_live_state_change_runs_full_payload_pipeline(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        assignment = self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()
        original_revision = parking_plan_revision(operation)

        assignment.position_code = "A02"
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes.parking_plan_context",
            wraps=parking_plan_context,
        ) as context_mock:
            response = self.client.get(
                f"/motherbrain/parking-plan/{operation.id}/state"
                f"?revision={original_revision}"
            )

        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["changed"])
        self.assertNotEqual(payload["revision"], original_revision)
        self.assertIn("operation", payload)
        self.assertIn("summary", payload)
        self.assertIn("conflicts", payload)
        self.assertIn("tails", payload)
        self.assertIn("slots", payload)
        self.assertIn("tail_cards", payload["fragments"])
        context_mock.assert_called_once_with(
            self.rfd_gateway,
            operation=operation,
            sync_physical_alerts=False,
            bundle=ANY,
        )

    def test_parking_plan_changed_state_reuses_operational_collections(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        response, statements, commits = self._capture_request_sql(
            lambda: self.client.get(
                f"/motherbrain/parking-plan/{operation.id}/state?revision=stale"
            )
        )
        from tests.sql_contracts import RequestSql
        domain=RequestSql()
        for statement in statements:domain.append(statement)
        domain.assert_boundary(self)
        selects=[statement for statement in domain if statement.startswith('select')]

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["changed"])
        # The DB-backed live-screen status adds bounded gateway/screen lookups;
        # the operational collections themselves remain bounded below.
        self.assertLessEqual(len(selects), 18)
        self.assertEqual(commits, 0)
        self.assertLessEqual(
            sum("sort_date_parking_assignments" in statement for statement in selects),
            2,
        )
        self.assertLessEqual(
            sum("sort_date_tail_states" in statement for statement in selects),
            2,
        )
        self.assertLessEqual(
            sum("sort_date_missions" in statement for statement in selects),
            2,
        )

    def test_parking_plan_assignment_reuses_locked_and_loaded_state(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        assign_url = f"/motherbrain/parking-plan/{operation.id}/assign"

        response, statements, commits = self._capture_request_sql(
            lambda: self.client.post(
                assign_url,
                data={
                    "tail_number": "N457UP",
                    "ramp_code": "A",
                    "position_code": "A01",
                    "lane_number": "1",
                },
                headers={"Accept": "application/json"},
            )
        )
        from tests.sql_contracts import RequestSql
        domain=RequestSql()
        for statement in statements:domain.append(statement)
        domain.assert_boundary(self)
        selects=[statement for statement in domain if statement.startswith('select')]

        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(selects), 15)
        self.assertEqual(commits, 1)
        self.assertEqual(
            sum("sort_date_parking_assignments" in statement for statement in selects),
            3,
        )

    def test_parking_plan_live_state_does_not_synchronize_alert_records(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        with patch(
            "app.services.parking_plan.sync_parking_physical_alerts"
        ) as alert_sync:
            response = self.client.get(
                f"/motherbrain/parking-plan/{operation.id}/state"
            )

        self.assertEqual(response.status_code, 200)
        alert_sync.assert_not_called()

    def test_parking_plan_page_still_synchronizes_alert_records(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()

        with patch(
            "app.services.parking_plan.sync_parking_physical_alerts",
            return_value={"changed": False, "active_keys": []},
        ) as alert_sync:
            response = self.client.get(
                f"/motherbrain/parking-plan/{operation.id}"
            )

        self.assertEqual(response.status_code, 200)
        alert_sync.assert_called_once()

    def test_parking_plan_revision_tracks_all_persisted_refresh_inputs(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(
            operation,
            "N457UP",
            destination="LAX",
        )
        assignment = self._parking_assignment(operation, "N457UP", "A01")
        tail_state = SortDateTailState.query.filter_by(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number="N457UP",
        ).one()
        parking_settings = MotherBrainParkingSettings(
            gateway_id=self.rfd_gateway.id,
            gateway_code=self.rfd_gateway.code,
        )
        parking_rule = self._parking_rule(
            BLOCKED_PARKING_POSITION,
            "position",
            "B01",
            "B",
        )
        timeline_settings = SortTimelineSettings.query.filter_by(
            gateway_id=self.rfd_gateway.id
        ).one()
        db.session.add(parking_settings)
        db.session.commit()

        revision = parking_plan_revision(operation)

        def assert_revision_changes(entity, field_name, value):
            nonlocal revision
            setattr(entity, field_name, value)
            db.session.commit()
            next_revision = parking_plan_revision(operation)
            self.assertNotEqual(next_revision, revision, field_name)
            revision = next_revision

        assert_revision_changes(operation, "window_minutes", 7)
        assert_revision_changes(assignment, "position_code", "A02")
        assert_revision_changes(tail_state, "deice_status", "required")
        assert_revision_changes(
            arrival,
            "eta_datetime_utc",
            datetime(2026, 6, 19, 0, 5),
        )
        assert_revision_changes(parking_rule, "active", False)
        assert_revision_changes(
            parking_settings,
            "prevent_a300_in_position_5",
            False,
        )
        assert_revision_changes(timeline_settings, "taxi_to_ramp_minutes", 15)

        db.session.delete(assignment)
        db.session.commit()
        self.assertNotEqual(parking_plan_revision(operation), revision)

    def test_parking_plan_stale_source_move_returns_structured_conflict(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        assignment = self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()
        original = assignment_snapshot(assignment)

        assignment.position_code = "A02"
        assignment.ramp_code = "A"
        assignment.lane_number = 1
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "B",
                "position_code": "B01",
                "lane_number": "1",
                "parking_snapshot": "1",
                "expected_source_location": original["location"],
                "expected_source_version": original["version"],
                "expected_target_tail": "",
                "expected_target_version": "empty",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 409)
        conflict = response.get_json()["conflict"]
        self.assertEqual(conflict["type"], "parking_state_changed")
        self.assertEqual(conflict["reason"], "source_changed")
        self.assertFalse(conflict["can_overwrite"])
        db.session.refresh(assignment)
        self.assertEqual((assignment.position_code, assignment.lane_number), ("A02", 1))

    def test_parking_plan_newly_occupied_destination_is_concurrency_conflict(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        db.session.commit()
        source = assignment_snapshot(None)

        occupied = self._parking_assignment(operation, "N349UP", "A01")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
                "replace_occupied": "1",
                "parking_snapshot": "1",
                "expected_source_location": source["location"],
                "expected_source_version": source["version"],
                "expected_target_tail": "",
                "expected_target_version": "empty",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["conflict"]["reason"], "destination_changed")
        db.session.refresh(occupied)
        self.assertEqual(occupied.tail_number, "N349UP")
        self.assertEqual(occupied.position_code, "A01")
        self.assertIsNone(self._parking_assignment_for_tail(operation, "N457UP"))

    def test_parking_plan_integrity_race_returns_structured_conflict(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        with patch(
            "app.neomotherbrain.routes.assign_tail_to_lane",
            side_effect=IntegrityError("insert", {}, Exception("unique race")),
        ):
            response = self.client.post(
                f"/motherbrain/parking-plan/{operation.id}/assign",
                data={
                    "tail_number": "N457UP",
                    "ramp_code": "A",
                    "position_code": "A01",
                    "lane_number": "1",
                },
                headers={"Accept": "application/json"},
            )

        self.assertEqual(response.status_code, 409)
        payload = response.get_json()
        self.assertEqual(payload["conflict"]["reason"], "concurrent_write")
        self.assertTrue(payload["refresh_required"])

    def test_parking_plan_known_occupied_destination_keeps_confirmation_path(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        self._parking_pair(operation, "N349UP", destination="ONT")
        occupied = self._parking_assignment(operation, "N349UP", "A01")
        db.session.commit()
        source = assignment_snapshot(None)
        target = assignment_snapshot(occupied)

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
                "replace_occupied": "1",
                "parking_snapshot": "1",
                "expected_source_location": source["location"],
                "expected_source_version": source["version"],
                "expected_target_tail": "N349UP",
                "expected_target_version": target["version"],
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        replacement = self._parking_assignment_for_tail(operation, "N457UP")
        db.session.refresh(occupied)
        self.assertEqual((replacement.position_code, replacement.lane_number), ("A01", 1))
        self.assertIsNone(occupied.position_code)

    def test_parking_plan_stale_optimizer_preview_cannot_apply(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        old_revision = parking_plan_revision(operation)
        assignment = self._parking_assignment(operation, "N457UP", "B01")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/optimize/apply",
            data={
                "confirm_apply": "1",
                "expected_plan_revision": old_revision,
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["conflict"]["type"], "parking_optimizer_stale")
        db.session.refresh(assignment)
        self.assertEqual(assignment.position_code, "B01")

    def test_parking_plan_live_client_is_drag_safe_and_selective(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        source = Path("app/static/js/parking_plan_live.js").read_text(encoding="utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertIn("data-state-url=", html)
        self.assertIn("data-parking-revision=", html)
        self.assertIn("data-parking-slot-version=", html)
        self.assertIn("data-parking-source-version=", html)
        self.assertIn("live_screen_refresh_interval_ms", Path(
            "app/templates/neomotherbrain/parking_plan.html"
        ).read_text(encoding="utf-8"))
        self.assertIn("NeoLiveUpdates.create", source)
        self.assertIn("parkingEditIsActive()", source)
        self.assertIn("deferredPayload = payload", source)
        self.assertIn("await reconcileLatest()", source)
        self.assertIn("currentPayloadMatchesSnapshot", source)
        self.assertIn("openMobileSlotEditor", source)
        self.assertIn("prepareMobileSlotEditor(lane, tail)", source)
        self.assertIn("appendSnapshot(formData, source, target)", source)
        self.assertIn("[data-mobile-slot-tail-picker]", source)
        self.assertIn("markOptimizerStale", source)
        self.assertIn("is-parking-live-updated", source)
        self.assertNotIn("window.location.reload", source)
        self.assertNotIn("5000", source)

    def test_parking_plan_view_only_user_has_live_state_without_edit_controls(self):
        self._login_motherbrain_role("ParkingPlanViewer", "operator")
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        page_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        state_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}/state")
        denied = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(page_response.status_code, 200)
        self.assertIn(b'data-can-edit="0"', page_response.data)
        self.assertIn(b'draggable="false"', page_response.data)
        self.assertNotIn(b"parking-tail-status-button", page_response.data)
        self.assertNotIn(b"parking-mobile-assignment", page_response.data)
        self.assertNotIn(b"data-parking-typed-assign-form", page_response.data)
        self.assertNotIn(b"data-direct-slot-input", page_response.data)
        self.assertNotIn(b"data-mobile-slot-editor-trigger", page_response.data)
        self.assertEqual(state_response.status_code, 200)
        self.assertFalse(state_response.get_json()["can_edit"])
        self.assertEqual(denied.status_code, 403)

    def test_parking_plan_live_status_respects_ops_window_and_historical_sort(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        sort_setting = next(
            row for row in settings.sort_settings if row.sort_name == operation.sort_name
        )
        sort_setting.ops_window_start_local = time(22, 0)
        sort_setting.ops_window_end_local = time(4, 0)
        db.session.commit()

        active = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertIn(b'data-live-enabled="1"', active.data)
        self.assertIn(b'data-live-reason="active"', active.data)

        sort_setting.ops_window_start_local = time(0, 0)
        sort_setting.ops_window_end_local = time(1, 0)
        db.session.commit()
        outside = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertIn(b'data-live-enabled="0"', outside.data)
        self.assertIn(b'data-live-reason="outside_ops_window"', outside.data)

        historical = self._operation(sort_date=date(2026, 6, 17))
        db.session.add(historical)
        db.session.commit()
        historical_page = self.client.get(
            f"/motherbrain/parking-plan/{historical.id}"
        )
        self.assertIn(b'data-live-enabled="0"', historical_page.data)
        self.assertIn(b'data-live-reason="historical_sort"', historical_page.data)
        self.assertIn(b"Live updates off - historical sort", historical_page.data)

    def test_parking_plan_live_revision_changes_after_parking_move(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()
        initial = self.client.get(
            f"/motherbrain/parking-plan/{operation.id}/state"
        ).get_json()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
                "parking_snapshot": "1",
                "expected_source_location": "unassigned",
                "expected_source_version": "missing",
                "expected_target_tail": "",
                "expected_target_version": "empty",
            },
            headers={"Accept": "application/json"},
        )
        refreshed = self.client.get(
            f"/motherbrain/parking-plan/{operation.id}/state"
            f"?revision={initial['revision']}"
        ).get_json()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(refreshed["changed"])
        self.assertNotEqual(refreshed["revision"], initial["revision"])
        slot = next(row for row in refreshed["slots"] if row["id"] == "slot:A:A01:1")
        self.assertEqual(slot["occupant_tail"], "N457UP")

    def test_parking_plan_stale_unassign_does_not_remove_remote_move(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        assignment = self._parking_assignment(operation, "N457UP", "A01")
        db.session.commit()
        original = assignment_snapshot(assignment)

        assignment.position_code = "B01"
        assignment.ramp_code = "B"
        db.session.commit()
        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/unassign",
            data={
                "tail_number": "N457UP",
                "parking_snapshot": "1",
                "expected_source_location": original["location"],
                "expected_source_version": original["version"],
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["conflict"]["reason"], "source_changed")
        db.session.refresh(assignment)
        self.assertEqual((assignment.position_code, assignment.lane_number), ("B01", 1))

    def test_parking_plan_physical_validator_allows_typed_out_of_order_assignment(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A3",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"A03 cannot be used until A01, A02 are filled.", response.data)
        self.assertNotIn(b"Parking fill order conflict", response.data)

    def test_parking_tail_card_compact_flags_and_order_render(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N457UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 0, 40),
            origin="RFD",
            destination="LAX",
            aircraft_type="757",
        )
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/hot",
            data={"tail_number": "N457UP", "is_hot": "1"},
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        slot_html = html.split('data-occupied-tail="N457UP"', 1)[1].split(
            "</article>", 1
        )[0]

        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        self.assertEqual(tail_state.operational_status, "hot")
        self.assertIn("parking-tail-card is-hot", slot_html)
        self.assertNotIn("is-quick-turn", slot_html)
        self.assertIn("parking-tail-badges", slot_html)
        self.assertIn("parking-badge parking-badge-hot", slot_html)
        self.assertNotIn("parking-badge parking-badge-qt", slot_html)
        self.assertIn('class="parking-order">1</span>', slot_html)
        self.assertIn("N457UP", slot_html)
        self.assertNotIn("ARR ARR57 ONT-RFD 23:50", slot_html)
        self.assertNotIn("DEP DEP57 RFD-LAX 00:40", slot_html)
        self.assertNotIn("GT 0:40", slot_html)
        self.assertNotIn("757", slot_html)

    def test_hot_tail_from_non_rfd_origin_keeps_arrival_movement_display(self):
        operation = self._parking_operation()
        arrival = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="ARR42",
            origin="SDF",
            destination="RFD",
            assigned_tail_number="N542UP",
            planned_datetime_local=datetime(2026, 6, 18, 23, 40),
            planned_datetime_utc=datetime(2026, 6, 19, 4, 40),
        )
        departure = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number="DEP42",
            origin="RFD",
            destination="DFW",
            assigned_tail_number="N542UP",
            planned_datetime_local=datetime(2026, 6, 19, 1, 20),
            planned_datetime_utc=datetime(2026, 6, 19, 6, 20),
        )
        db.session.add_all(
            [
                arrival,
                departure,
                SortDateTailState(
                    sort_date=operation.sort_date,
                    gateway_code=operation.gateway_code,
                    sort_name=operation.sort_name,
                    tail_number="N542UP",
                    aircraft_type="757",
                    operational_status="hot",
                ),
            ]
        )
        self._parking_assignment(operation, "N542UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        card_html = self._parking_tail_card_html(html, "N542UP")

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-tail-operational-status="hot"', card_html)
        self.assertIn("parking-badge parking-badge-hot", card_html)
        self.assertIn("ARR42 SDF-RFD 23:40", card_html)
        self.assertIn("DEP42 RFD-DFW 01:20", card_html)

    def test_arrival_spare_tail_shows_badge_without_fake_departure(self):
        operation = self._parking_operation()
        arrival = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="ARR42",
            origin="SDF",
            destination="RFD",
            assigned_tail_number="N542UP",
            planned_datetime_local=datetime(2026, 6, 18, 23, 40),
            planned_datetime_utc=datetime(2026, 6, 19, 4, 40),
        )
        db.session.add_all(
            [
                arrival,
                SortDateTailState(
                    sort_date=operation.sort_date,
                    gateway_code=operation.gateway_code,
                    sort_name=operation.sort_name,
                    tail_number="N542UP",
                    aircraft_type="757",
                    operational_status="spare",
                ),
            ]
        )
        self._parking_assignment(operation, "N542UP", "A01")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        card_html = self._parking_tail_card_html(html, "N542UP")

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-tail-operational-status="spare"', card_html)
        self.assertIn("parking-badge parking-badge-spare", card_html)
        self.assertIn("ARR42 SDF-RFD 23:40", card_html)
        self.assertIn("ARRIVAL SPARE", card_html)
        self.assertNotIn("DEP", card_html)
        self.assertEqual(db.session.get(SortDateMission, arrival.id).assigned_tail_number, "N542UP")

    def test_departure_planning_marks_and_clears_arrival_spare_without_creating_departure(self):
        operation = self._parking_operation()
        arrival = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number="UPS0910",
            origin="SDF",
            destination="RFD",
            assigned_tail_number="N910UP",
            planned_datetime_local=datetime(2026, 6, 18, 23, 25),
            planned_datetime_utc=datetime(2026, 6, 19, 4, 25),
        )
        db.session.add_all(
            [
                arrival,
                SortDateTailState(
                    sort_date=operation.sort_date,
                    gateway_code=operation.gateway_code,
                    sort_name=operation.sort_name,
                    tail_number="N910UP",
                    aircraft_type="767",
                    aircraft_type_source="manual",
                ),
            ]
        )
        self._parking_assignment(operation, "N910UP", "A01")
        db.session.commit()

        planning = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        html = planning.data.decode()
        self.assertEqual(planning.status_code, 200)
        self.assertIn("SPARES", html)
        self.assertIn("ARRIVALS WITHOUT DEPARTURE", html)
        self.assertIn("N910UP", html)
        self.assertIn("UPS0910", html)
        self.assertIn("MARK SPARE", html)

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/mark",
            data={"tail_number": "N910UP"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            SortDateMission.query.filter_by(
                sort_date_operation_id=operation.id,
                mission_type="departure",
            ).count(),
            0,
        )
        db.session.refresh(arrival)
        self.assertEqual(arrival.assigned_tail_number, "N910UP")
        state = SortDateTailState.query.filter_by(tail_number="N910UP").one()
        self.assertEqual(state.operational_status, "spare")
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N910UP").one()
        self.assertEqual(assignment.position_code, "A01")

        marked_html = response.data.decode()
        self.assertIn("ARRIVAL SPARE", marked_html)
        self.assertIn("CLEAR SPARE", marked_html)
        candidates_html = marked_html.split("ARRIVALS WITHOUT DEPARTURE", 1)[1]
        self.assertNotIn("MARK SPARE", candidates_html)

        cleared = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/clear",
            data={"tail_number": "N910UP"},
            follow_redirects=True,
        )
        self.assertEqual(cleared.status_code, 200)
        db.session.refresh(state)
        db.session.refresh(assignment)
        self.assertEqual(state.operational_status, "normal")
        self.assertEqual(assignment.position_code, "A01")
        self.assertIn("MARK SPARE", cleared.data.decode())

    def test_standalone_spare_create_form_uses_clean_heading_and_aircraft_type_dropdown(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/alp/departure")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="planning-spares-title">SPARES</h2>', html)
        self.assertNotIn("Current-sort ramp tails intentionally held without a departure mission.", html)
        self.assertNotIn("CREATE STANDALONE SPARE", html)
        self.assertIn("CREATE SPARE", html)
        select_match = re.search(
            r'<select name="aircraft_type" required>(?P<body>.*?)</select>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(select_match)
        options = re.findall(
            r'<option value="([^"]+)">([^<]+)</option>',
            select_match.group("body"),
        )
        self.assertEqual(
            options,
            [
                ("757", "757"),
                ("767", "767"),
                ("A300", "A300"),
                ("Other", "Other"),
            ],
        )
        self.assertNotRegex(html, r'<input[^>]+name="aircraft_type"')

    def test_each_approved_aircraft_type_can_create_standalone_spare(self):
        operation = self._parking_operation()
        db.session.commit()

        for index, aircraft_type in enumerate(("757", "767", "A300", "Other"), start=1):
            response = self.client.post(
                f"/motherbrain/operations/{operation.id}/spares/create",
                data={
                    "tail_number": f"N55{index}UP",
                    "aircraft_type": aircraft_type,
                },
                follow_redirects=True,
            )

            self.assertEqual(response.status_code, 200)
            state = SortDateTailState.query.filter_by(tail_number=f"N55{index}UP").one()
            self.assertEqual(state.operational_status, "spare")
            self.assertEqual(state.aircraft_type, aircraft_type)
            self.assertEqual(state.aircraft_type_source, "manual")
            html = response.data.decode()
            self.assertIn(f"N55{index}UP", html)
            self.assertIn(aircraft_type, html)

        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id).count(), 0)

    def test_invalid_standalone_spare_aircraft_type_is_rejected(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/create",
            data={"tail_number": "N888UP", "aircraft_type": "A330"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"AC Type must be 757, 767, A300, or Other.", response.data)
        self.assertIsNone(SortDateTailState.query.filter_by(tail_number="N888UP").first())

    def test_create_and_remove_standalone_spare_without_missions(self):
        operation = self._parking_operation()
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/create",
            data={"tail_number": "n555up", "aircraft_type": "767"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id).count(), 0)
        state = SortDateTailState.query.filter_by(tail_number="N555UP").one()
        self.assertEqual(state.operational_status, "spare")
        self.assertEqual(state.aircraft_type, "767")
        self.assertEqual(state.aircraft_type_source, "manual")

        departure_html = response.data.decode()
        self.assertIn("STANDALONE SPARE", departure_html)
        self.assertIn("REMOVE SPARE", departure_html)
        self.assertIn("UNPARKED", departure_html)

        parking = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        parking_html = parking.data.decode()
        self.assertIn("N555UP", parking_html)
        self.assertIn("SPARE", parking_html)
        self.assertIn("UNPARKED TAILS", parking_html)

        arrival_planning = self.client.get(f"/motherbrain/operations/{operation.id}/alp/arrival")
        self.assertNotIn(b"N555UP", arrival_planning.data)
        departure_board = self.client.get(f"/motherbrain/operations/{operation.id}/departures")
        self.assertNotIn(b"N555UP", departure_board.data)

        removed = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/remove",
            data={"tail_number": "N555UP"},
            follow_redirects=True,
        )
        self.assertEqual(removed.status_code, 200)
        self.assertIsNone(SortDateTailState.query.filter_by(tail_number="N555UP").first())
        self.assertIsNone(SortDateParkingAssignment.query.filter_by(tail_number="N555UP").first())

    def test_standalone_spare_parking_counts_as_occupied(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N777UP", destination="DFW")
        db.session.commit()
        self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/create",
            data={
                "tail_number": "N555UP",
                "aircraft_type": "767",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N777UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn(b"N555UP", response.data)
        self.assertEqual(SortDateParkingAssignment.query.filter_by(tail_number="N555UP").count(), 1)

    def test_removing_primary_standalone_spare_promotes_secondary(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N777UP", destination="DFW")
        db.session.commit()
        created = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/create",
            data={
                "tail_number": "N555UP",
                "aircraft_type": "767",
                "position_code": "A03",
                "lane_number": "1",
            },
        )
        secondary = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N777UP",
                "ramp_code": "A",
                "position_code": "A03",
                "lane_number": "2",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(created.status_code, 302)
        self.assertEqual(secondary.status_code, 200)
        self.assertEqual(
            self._parking_assignment_for_tail(operation, "N777UP").lane_number,
            2,
        )

        removed = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/remove",
            data={"tail_number": "N555UP"},
        )

        self.assertEqual(removed.status_code, 302)
        promoted = self._parking_assignment_for_tail(operation, "N777UP")
        self.assertEqual((promoted.position_code, promoted.lane_number), ("A03", 1))

    def test_standalone_spare_duplicate_arrival_requires_mark_spare(self):
        operation = self._parking_operation()
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS0910",
                assigned_tail_number="N910UP",
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/create",
            data={"tail_number": "N910UP", "aircraft_type": "767"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Use MARK SPARE instead", response.data)
        self.assertIsNone(SortDateTailState.query.filter_by(tail_number="N910UP").first())

    def test_hot_and_spare_are_mutually_exclusive(self):
        operation = self._parking_operation()
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS0910",
                assigned_tail_number="N910UP",
            )
        )
        db.session.add(
            SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number="N910UP",
                aircraft_type="767",
                aircraft_type_source="manual",
            )
        )
        db.session.commit()

        self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/mark",
            data={"tail_number": "N910UP"},
        )
        state = SortDateTailState.query.filter_by(tail_number="N910UP").one()
        self.assertEqual(state.operational_status, "spare")

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/hot",
            data={"tail_number": "N910UP", "is_hot": "1"},
        )
        db.session.refresh(state)
        self.assertEqual(state.operational_status, "hot")

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/spares/mark",
            data={"tail_number": "N910UP"},
            follow_redirects=True,
        )
        db.session.refresh(state)
        # HOT creates a real departure mission. SPARE cannot discard or detach
        # that mission merely to change a label, even for a Grandmaster.
        self.assertEqual(state.operational_status, "hot")
        self.assertIn(b'A tail with a departure mission cannot be marked SPARE.', response.data)
        self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=operation.id,
            assigned_tail_number='N910UP', mission_type='departure').count(), 1)

    def test_creating_departure_clears_spare_tail_status(self):
        operation = self._parking_operation()
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="UPS0910",
                assigned_tail_number="N910UP",
            )
        )
        db.session.add(
            SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number="N910UP",
                aircraft_type="767",
                aircraft_type_source="manual",
                operational_status="spare",
            )
        )
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/operations/{operation.id}/missions/new",
            data=self._mission_form_data(
                mission_type="departure",
                flight_number="UPS1910",
                assigned_tail_number="N910UP",
                destination="SDF",
                departure_status="loading",
            ),
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        state = SortDateTailState.query.filter_by(tail_number="N910UP").one()
        self.assertEqual(state.operational_status, "normal")

    def test_tail_with_departure_cannot_be_marked_spare_from_parking_plan(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/tail-status",
            data={"tail_number": "N457UP", "operational_status": "spare"},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"departure mission cannot be marked SPARE", response.data)
        state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        self.assertNotEqual(state.operational_status, "spare")

    def test_motherbrain_manage_sort_menu_links_to_parking_plan(self):
        response = self.client.get("/motherbrain/manage-sort")
        html = response.data.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/motherbrain/parking-plan"', html)
        self.assertIn("Parking Plan", html)
        sidebar_html = html.split('data-motherbrain-desktop-side-nav', 1)[1].split("</aside>", 1)[0]
        self.assertLess(sidebar_html.index("Manage Sort"), sidebar_html.index("Parking Plan"))

    def test_manage_sort_parking_plan_button_links_to_selected_operation_plan(self):
        operation = self._parking_operation(now=datetime(2026, 6, 18, 10, 0))
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get("/motherbrain/manage-sort")

        self.assertEqual(response.status_code, 200)
        self.assertIn(f'href="/motherbrain/parking-plan/{operation.id}"'.encode(), response.data)

    def test_parking_plan_landing_lists_active_previous_day_overnight_sort_after_midnight(self):
        active_operation = self._parking_operation(now=datetime(2026, 6, 19, 0, 30))
        self._parking_pair(active_operation, "N457UP", destination="LAX")
        today_operation = self._operation(sort_date=date(2026, 6, 19), sort_name="day")
        db.session.add(today_operation)
        db.session.flush()
        self._parking_pair(
            today_operation,
            "N349UP",
            arrival_local=datetime(2026, 6, 19, 12, 10),
            departure_local=datetime(2026, 6, 19, 16, 0),
            destination="SDF",
        )
        db.session.commit()

        response = self.client.get("/motherbrain/parking-plan")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ACTIVE / CURRENT", response.data)
        self.assertIn(b"NIGHT", response.data)
        self.assertIn(b"SORT DATE 2026-06-18", response.data)
        self.assertIn(b"DAY", response.data)
        self.assertIn(b"SORT DATE 2026-06-19", response.data)
        self.assertIn(f'href="/motherbrain/parking-plan/{active_operation.id}"'.encode(), response.data)
        self.assertIn(f'href="/motherbrain/parking-plan/{today_operation.id}"'.encode(), response.data)

    def test_parking_plan_selected_previous_day_overnight_sort_after_midnight(self):
        operation = self._parking_operation(now=datetime(2026, 6, 19, 0, 30))
        self._parking_pair(operation, "N457UP", destination="LAX")
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn("RFD · Night Sort · 2026-06-18".encode(), response.data)
        self.assertIn(f'data-operation-id="{operation.id}"'.encode(), response.data)
        self.assertIn(b"N457UP", response.data)

    def test_parking_plan_shows_no_planned_sort_state(self):
        response = self.client.get("/motherbrain/parking-plan")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"NO PLANNED SORT OPERATIONS", response.data)
        self.assertIn(b"No planned sort operations found for this RFD local date.", response.data)
        self.assertNotIn(b"data-lane-number", response.data)

    def test_parking_assignment_saves_to_selected_operation_and_does_not_touch_master_schedule(self):
        operation = self._parking_operation(now=datetime(2026, 6, 18, 10, 0))
        self._parking_pair(operation, "N457UP")
        master = MasterFlightSchedule(
            gateway_id=self.rfd_gateway.id,
            gateway_code="RFD",
            sort_name="night",
            mission_type="departure",
            flight_number="UPS9999",
            origin="RFD",
            destination="LAX",
            active_days='["thursday"]',
            planned_time_local=time(1, 20),
            timezone="America/Chicago",
            active=True,
        )
        db.session.add(master)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        assignment = SortDateParkingAssignment.query.one()
        self.assertEqual(assignment.sort_date_operation_id, operation.id)
        self.assertEqual(assignment.position_code, "A01")
        self.assertEqual(MasterFlightSchedule.query.count(), 1)
        self.assertEqual(db.session.get(MasterFlightSchedule, master.id).destination, "LAX")

    def test_tail_can_only_be_assigned_once_and_empty_slot_two_promotes(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "B",
                "position_code": "B02",
                "lane_number": "2",
            },
        )

        assignments = SortDateParkingAssignment.query.all()
        self.assertEqual(len(assignments), 1)
        self.assertEqual(assignments[0].position_code, "B02")
        self.assertEqual(assignments[0].lane_number, 1)

    def test_moving_primary_occupant_promotes_secondary_in_old_position(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N111UP", destination="ONT")
        self._parking_pair(operation, "N222UP", destination="LAX")
        db.session.flush()
        self._parking_assignment(operation, "N111UP", "A03", lane_number=1)
        self._parking_assignment(operation, "N222UP", "A03", lane_number=2)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N111UP",
                "ramp_code": "A",
                "position_code": "A05",
                "lane_number": "1",
                "confirm_rule_override": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        moved = self._parking_assignment_for_tail(operation, "N111UP")
        promoted = self._parking_assignment_for_tail(operation, "N222UP")
        self.assertEqual((moved.position_code, moved.lane_number), ("A05", 1))
        self.assertEqual((promoted.position_code, promoted.lane_number), ("A03", 1))
        self.assertEqual(
            SortDateParkingAssignment.query.filter_by(
                sort_date_operation_id=operation.id,
                position_code="A03",
                lane_number=2,
            ).count(),
            0,
        )

    def test_unassigning_primary_occupant_promotes_secondary(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N111UP", destination="ONT")
        self._parking_pair(operation, "N222UP", destination="LAX")
        db.session.flush()
        self._parking_assignment(operation, "N111UP", "E04", ramp_code="E", lane_number=1)
        self._parking_assignment(operation, "N222UP", "E04", ramp_code="E", lane_number=2)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/unassign",
            data={"tail_number": "N111UP"},
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        removed = self._parking_assignment_for_tail(operation, "N111UP")
        promoted = self._parking_assignment_for_tail(operation, "N222UP")
        self.assertIsNone(removed.position_code)
        self.assertIsNone(removed.lane_number)
        self.assertEqual((promoted.position_code, promoted.lane_number), ("E04", 1))

    def test_primary_stays_put_when_secondary_is_removed(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N111UP", destination="ONT")
        self._parking_pair(operation, "N222UP", destination="LAX")
        db.session.flush()
        self._parking_assignment(operation, "N111UP", "A03", lane_number=1)
        self._parking_assignment(operation, "N222UP", "A03", lane_number=2)
        db.session.commit()

        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/unassign",
            data={"tail_number": "N222UP"},
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        primary = self._parking_assignment_for_tail(operation, "N111UP")
        removed = self._parking_assignment_for_tail(operation, "N222UP")
        self.assertEqual((primary.position_code, primary.lane_number), ("A03", 1))
        self.assertIsNone(removed.position_code)
        self.assertIsNone(removed.lane_number)

    def test_occupied_primary_keeps_secondary_in_slot_two(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N111UP", destination="ONT")
        self._parking_pair(operation, "N222UP", destination="LAX")
        db.session.commit()

        first = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N111UP",
                "ramp_code": "A",
                "position_code": "A03",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        second = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N222UP",
                "ramp_code": "A",
                "position_code": "A03",
                "lane_number": "2",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        primary = self._parking_assignment_for_tail(operation, "N111UP")
        secondary = self._parking_assignment_for_tail(operation, "N222UP")
        self.assertEqual((primary.position_code, primary.lane_number), ("A03", 1))
        self.assertEqual((secondary.position_code, secondary.lane_number), ("A03", 2))

    def test_promotion_keeps_echo_position_and_adjacent_occupant(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N111UP", aircraft_type="757", destination="ONT")
        self._parking_pair(operation, "N967UP", aircraft_type="767", destination="LAX")
        self._parking_pair(operation, "N333UP", aircraft_type="757", destination="SDF")
        db.session.flush()
        self._parking_assignment(operation, "N111UP", "E04", ramp_code="E", lane_number=1)
        self._parking_assignment(operation, "N967UP", "E04", ramp_code="E", lane_number=2)
        self._parking_assignment(operation, "N333UP", "E03", ramp_code="E", lane_number=1)
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/unassign",
            data={"tail_number": "N111UP"},
            headers={"Accept": "application/json"},
        )
        promoted = self._parking_assignment_for_tail(operation, "N967UP")
        self.assertEqual((promoted.position_code, promoted.lane_number), ("E04", 1))

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"E03 must remain clear", response.data)
        self.assertEqual(self._parking_assignment_for_tail(operation, "N333UP").position_code, "E03")
        self.assertFalse(MotherBrainAlert.query.filter_by(
            sort_date_operation_id=operation.id, title="Echo 767 clearance conflict", active=True
        ).count())

    def test_occupied_slot_requires_confirmation_and_replaces_previous_tail(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="ONT")
        self._parking_pair(operation, "N349UP", destination="LAX")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        conflict = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N349UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
            headers={"Accept": "application/json"},
        )
        replaced = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N349UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
                "replace_occupied": "1",
            },
            headers={"Accept": "application/json"},
        )

        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.get_json()["occupied_tail"], "N457UP")
        self.assertEqual(replaced.status_code, 200)
        previous = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        current = SortDateParkingAssignment.query.filter_by(tail_number="N349UP").one()
        self.assertIsNone(previous.position_code)
        self.assertEqual(current.position_code, "A01")
        self.assertEqual(current.lane_number, 1)

    def test_arrival_and_departure_boards_display_parking_plan_assignment(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="ONT")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        arrival_response = self.client.get(
            f"/motherbrain/operations/{operation.id}/arrivals"
        )
        departure_response = self.client.get(
            f"/motherbrain/operations/{operation.id}/departures"
        )
        self.assertEqual(arrival_response.status_code, 200)
        self.assertEqual(departure_response.status_code, 200)
        self.assertIn(b"<td>A01</td>", arrival_response.data)
        self.assertIn(b"<td>A01</td>", departure_response.data)

    def test_unassign_persists_and_boards_return_to_dash(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="ONT")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        response = self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/unassign",
            data={"tail_number": "N457UP"},
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 200)
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        self.assertIsNone(assignment.position_code)
        plan_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        arrival_response = self.client.get(
            f"/motherbrain/operations/{operation.id}/arrivals"
        )
        departure_response = self.client.get(
            f"/motherbrain/operations/{operation.id}/departures"
        )
        self.assertIn(b"UNASSIGNED", plan_response.data)
        self.assertIn(b"N457UP", plan_response.data)
        self.assertIn(b"<td>-</td>", arrival_response.data)
        self.assertIn(b"<td>-</td>", departure_response.data)
        self.assertNotIn(b"<td>A01</td>", arrival_response.data)
        self.assertNotIn(b"<td>A01</td>", departure_response.data)

    def test_boards_display_same_position_for_two_slots(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="ONT")
        self._parking_pair(operation, "N349UP", destination="LAX")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N349UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "2",
            },
        )

        arrival_response = self.client.get(
            f"/motherbrain/operations/{operation.id}/arrivals"
        )
        departure_response = self.client.get(
            f"/motherbrain/operations/{operation.id}/departures"
        )

        self.assertGreaterEqual(arrival_response.data.count(b"<td>A01</td>"), 2)
        self.assertGreaterEqual(departure_response.data.count(b"<td>A01</td>"), 2)

    def test_parking_display_is_sort_operation_specific(self):
        first_operation = self._parking_operation()
        self._parking_pair(first_operation, "N457UP", destination="ONT")
        second_operation = self._operation(
            sort_date=date(2026, 6, 18),
            sort_name="day",
        )
        db.session.add(second_operation)
        db.session.flush()
        self._parking_pair(
            second_operation,
            "N457UP",
            arrival_local=datetime(2026, 6, 18, 12, 0),
            departure_local=datetime(2026, 6, 18, 16, 0),
            destination="LAX",
        )
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{first_operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )

        assigned_response = self.client.get(
            f"/motherbrain/operations/{first_operation.id}/arrivals"
        )
        unassigned_response = self.client.get(
            f"/motherbrain/operations/{second_operation.id}/arrivals"
        )

        self.assertIn(b"<td>A01</td>", assigned_response.data)
        self.assertNotIn(b"<td>A01</td>", unassigned_response.data)
        self.assertIn(b"<td>-</td>", unassigned_response.data)

    def test_unassigned_tail_board_parking_shows_dash(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP", destination="ONT")
        db.session.commit()

        response = self.client.get(f"/motherbrain/operations/{operation.id}/arrivals")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"<td>-</td>", response.data)

    def test_unassign_and_hot_mark_unmark_work(self):
        operation = self._parking_operation()
        self._parking_pair(operation, "N457UP")
        db.session.commit()

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={
                "tail_number": "N457UP",
                "ramp_code": "A",
                "position_code": "A01",
                "lane_number": "1",
            },
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/hot",
            data={"tail_number": "N457UP", "is_hot": "1"},
        )
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        tail_state = SortDateTailState.query.filter_by(tail_number="N457UP").one()
        self.assertFalse(assignment.is_hot)
        self.assertEqual(tail_state.operational_status, "hot")

        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/unassign",
            data={"tail_number": "N457UP"},
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/hot",
            data={"tail_number": "N457UP", "is_hot": "0"},
        )
        assignment = SortDateParkingAssignment.query.filter_by(tail_number="N457UP").one()
        db.session.refresh(tail_state)
        self.assertIsNone(assignment.position_code)
        self.assertFalse(assignment.is_hot)
        self.assertEqual(tail_state.operational_status, "normal")

    def test_arrival_time_uses_sta_then_api_eta_with_taxi_offset(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(
            operation,
            "N457UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 1, 0),
        )
        db.session.commit()

        planned_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertIn(b"ONT 00:00", planned_response.data)

        arrival.eta_datetime_utc = datetime(2026, 6, 19, 5, 5)
        db.session.commit()
        api_response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertIn(b"ONT 00:15", api_response.data)
        self.assertNotIn(b"05:15", api_response.data)

    def test_arrival_time_uses_api_block_in_without_double_taxi_offset(self):
        operation = self._parking_operation()
        arrival, _departure = self._parking_pair(
            operation,
            "N457UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 1, 0),
        )
        arrival.api_assumed_arrived_time_utc = datetime(2026, 6, 19, 5, 12)
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")

        self.assertIn(b"ONT 00:12", response.data)
        self.assertNotIn(b"ONT 00:22", response.data)

    def test_ground_time_across_midnight_and_quick_turn_thresholds(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N457UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 0, 40),
            aircraft_type="757",
        )
        self._parking_pair(
            operation,
            "N447UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 0, 50),
            aircraft_type="757",
            destination="SDF",
        )
        self._parking_pair(
            operation,
            "N171UP",
            arrival_local=datetime(2026, 6, 18, 23, 50),
            departure_local=datetime(2026, 6, 19, 1, 15),
            aircraft_type="A300",
            destination="EWR",
        )
        db.session.commit()

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()

        self.assertIn("GT 0:40", html)
        self.assertIn("GT 0:50", html)
        self.assertIn("GT 1:15", html)
        self.assertIn("N457UP", html)
        self.assertIn("N171UP", html)
        self.assertIn("QT", html)
        n447_section = html.split("<strong>N447UP</strong>", 1)[1].split("</article>", 1)[0]
        self.assertNotIn("QT", n447_section)

    def test_per_ramp_departure_order_is_calculated_by_ramp(self):
        operation = self._parking_operation()
        self._parking_pair(
            operation,
            "N457UP",
            departure_local=datetime(2026, 6, 19, 1, 20),
            destination="ONT",
        )
        self._parking_pair(
            operation,
            "N349UP",
            departure_local=datetime(2026, 6, 19, 0, 55),
            destination="LAX",
        )
        self._parking_pair(
            operation,
            "N171UP",
            departure_local=datetime(2026, 6, 19, 0, 50),
            destination="EWR",
        )
        db.session.commit()
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={"tail_number": "N457UP", "ramp_code": "A", "position_code": "A01", "lane_number": "1"},
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={"tail_number": "N349UP", "ramp_code": "A", "position_code": "A02", "lane_number": "1"},
        )
        self.client.post(
            f"/motherbrain/parking-plan/{operation.id}/assign",
            data={"tail_number": "N171UP", "ramp_code": "B", "position_code": "B01", "lane_number": "1"},
        )

        response = self.client.get(f"/motherbrain/parking-plan/{operation.id}")
        html = response.data.decode()
        n349_card = html.split('data-occupied-tail="N349UP"', 1)[1].split("</article>", 1)[0]
        n457_card = html.split('data-occupied-tail="N457UP"', 1)[1].split("</article>", 1)[0]
        n171_card = html.split('data-occupied-tail="N171UP"', 1)[1].split("</article>", 1)[0]

        self.assertIn('class="parking-order">1</span>', n349_card)
        self.assertIn('class="parking-order">2</span>', n457_card)
        self.assertIn('class="parking-order">1</span>', n171_card)

    def _parking_operation(self, now=None):
        now = now or datetime(2026, 6, 18, 23, 30)
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = now
        self._set_sort_window("night", time(22, 0), time(4, 0))
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        settings.taxi_to_ramp_minutes = 10
        operation = self._operation(sort_date=date(2026, 6, 18))
        db.session.add(operation)
        db.session.flush()
        return operation

    def _capture_request_sql(self, request_callable):
        statements = []
        commit_count = [0]

        def capture_statement(
            _connection,
            _cursor,
            statement,
            _parameters,
            _context,
            _executemany,
        ):
            statements.append(" ".join(statement.strip().lower().split()))

        def capture_commit(_session):
            commit_count[0] += 1

        event.listen(db.engine, "before_cursor_execute", capture_statement)
        event.listen(Session, "after_commit", capture_commit)
        try:
            response = request_callable()
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_statement)
            event.remove(Session, "after_commit", capture_commit)
        return response, statements, commit_count[0]

    def _parking_pair(
        self,
        operation,
        tail_number,
        arrival_local=None,
        departure_local=None,
        origin="ONT",
        destination="LAX",
        aircraft_type="757",
    ):
        arrival_local = arrival_local or datetime(2026, 6, 18, 23, 50)
        departure_local = departure_local or datetime(2026, 6, 19, 1, 0)
        arrival = self._mission(
            operation=operation,
            mission_type="arrival",
            flight_number=f"ARR{tail_number[-4:-2]}",
            origin=origin,
            destination="RFD",
            assigned_tail_number=tail_number,
            planned_datetime_local=arrival_local,
            planned_datetime_utc=arrival_local.replace(tzinfo=timezone.utc).replace(tzinfo=None),
        )
        departure = self._mission(
            operation=operation,
            mission_type="departure",
            flight_number=f"DEP{tail_number[-4:-2]}",
            origin="RFD",
            destination=destination,
            assigned_tail_number=tail_number,
            planned_datetime_local=departure_local,
            planned_datetime_utc=departure_local.replace(tzinfo=timezone.utc).replace(tzinfo=None),
        )
        state = SortDateTailState(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            tail_number=tail_number,
            aircraft_type=aircraft_type,
            aircraft_type_source="manual",
        )
        db.session.add_all([arrival, departure, state])
        return arrival, departure

    def _parking_assignment(self, operation, tail_number, position_code, ramp_code=None, lane_number=1):
        assignment = SortDateParkingAssignment(
            sort_date_operation_id=operation.id,
            tail_number=tail_number,
            ramp_code=ramp_code or str(position_code)[0],
            position_code=position_code,
            lane_number=lane_number,
        )
        db.session.add(assignment)
        return assignment

    def _parking_assignment_for_tail(self, operation, tail_number):
        return SortDateParkingAssignment.query.filter_by(
            sort_date_operation_id=operation.id,
            tail_number=tail_number,
        ).first()

    def _parking_tail_card_html(self, html, tail_number):
        marker = f'data-tail-number="{tail_number}"'
        self.assertIn(marker, html)
        marker_index = html.index(marker)
        start_index = html.rfind("<article", 0, marker_index)
        end_index = html.find("</article>", marker_index)
        self.assertNotEqual(start_index, -1)
        self.assertNotEqual(end_index, -1)
        return html[start_index : end_index + len("</article>")]

    def _parking_rule(
        self,
        category,
        subject_type,
        subject_value,
        ramp_code,
        behavior="forbidden",
        gateway=None,
    ):
        gateway = gateway or self.rfd_gateway
        rule = MotherBrainParkingRule(
            gateway_id=gateway.id,
            gateway_code=gateway.code,
            rule_category=category,
            subject_type=subject_type,
            subject_value=subject_value,
            ramp_code=ramp_code,
            rule_behavior=behavior,
            active=True,
        )
        db.session.add(rule)
        return rule

    def _belt_preference(self, pair_key, ramp_code, gateway=None):
        return self._parking_rule(
            BUILDING_LINEUP_BELT_PARKING_PREFERENCE,
            BELT_PAIR_SUBJECT_TYPE,
            pair_key,
            ramp_code,
            behavior=BELT_PAIR_PREFERENCE_BEHAVIOR,
            gateway=gateway,
        )

    def _belt_preferences_bulk_post_data(self, operation, preferences=None):
        data = {
            "operation_id": str(operation.id),
            "return_to": "parking-rule-section-building-lineup-belt-preferences",
            "building_lineup_belt_preferences_present": "1",
            "save_building_lineup_belt_preferences": "1",
        }
        for pair_key, ramps in (preferences or {}).items():
            if ramps:
                data[parking_belt_preference_form_field(pair_key)] = list(ramps)
        return data

    def _html_section(self, html, section_id):
        marker = f'id="{section_id}"'
        self.assertIn(marker, html)
        marker_index = html.index(marker)
        start_index = html.rfind("<section", 0, marker_index)
        end_index = html.find("</section>", marker_index)
        self.assertNotEqual(start_index, -1)
        self.assertNotEqual(end_index, -1)
        return html[start_index : end_index + len("</section>")]

    def _csrf_token(self, response):
        match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
        self.assertIsNotNone(match)
        return match.group(1).decode("utf-8")

    def _lineup_destination(self, runout_key, **destinations):
        row = NeoErmacBuildingLineup(
            gateway_id=self.rfd_gateway.id,
            runout_key=runout_key,
            runout_name=f"{runout_key} belts",
            **destinations,
        )
        db.session.add(row)
        return row

    def _parking_optimizer_preview(
        self,
        operation,
        include_remote=False,
        include_throat=False,
    ):
        context = parking_plan_context(self.rfd_gateway, operation=operation)
        return parking_optimizer_preview(
            self.rfd_gateway,
            operation,
            include_remote=include_remote,
            include_throat=include_throat,
            tail_rows=context["tail_rows"],
        )

    def _parking_optimizer_apply_data(self, operation, **overrides):
        data = {
            "confirm_apply": "1",
            "expected_plan_revision": parking_plan_revision(operation),
        }
        data.update(overrides)
        return data

    def _master_schedule_form_data(self, **overrides):
        values = {
            "gateway_code": "RFD",
            "sort_name": "night",
            "mission_type": "departure",
            "wave": "1",
            "flight_number": "DEP001",
            "origin": "RFD",
            "destination": "SDF",
            "active_days": ["monday", "tuesday"],
            "planned_time_local": "02:10",
            "timezone": "America/Chicago",
            "preferred_parking": "",
            "pure_pull_time_local": "",
            "mix_pull_time_local": "",
            "active": True,
        }
        values.update(overrides)
        if values["mission_type"] == "departure" and "aircraft_type" not in overrides:
            values["aircraft_type"] = "757"
        active = values.pop("active")
        if active:
            values["active"] = "1"
        return values

    def _sort_timeline_form_data(self, **overrides):
        values = {
            "month_key": "2026-06",
            "monthly_api_units": "600",
            "units_per_poll": "2",
            "taxi_to_ramp_minutes": "10",
            "minimum_auto_poll_interval_minutes": "10",
            "provider_name": "",
            "api_key_env_var_name": "",
        }
        for month_number in range(1, 13):
            values[f"month_variance_{month_number}"] = "0"
        for sort_name in ("sunrise", "day", "twilight", "night"):
            values.update(
                {
                    f"{sort_name}_sort_start": "",
                    f"{sort_name}_sort_end": "",
                    f"{sort_name}_planning_start": "",
                    f"{sort_name}_ops_start": "",
                    f"{sort_name}_ops_end": "",
                    f"{sort_name}_polling_start": "",
                    f"{sort_name}_polling_end": "",
                    f"{sort_name}_google_polling_start": "",
                    f"{sort_name}_google_polling_end": "",
                    f"{sort_name}_special_poll_time": [],
                    f"{sort_name}_delete_special_poll_time": [],
                }
            )
        values.update(overrides)
        values = {
            key: value
            for key, value in values.items()
            if value is not None
        }
        return values

    def _login_motherbrain_role(self, username, role):
        self.client.post("/logout")
        user = User(username=username, role=role)
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role=role)
        db.session.commit()
        self.client.post(
            "/login",
            data={"username": username, "password": "TestPassword123!"},
        )
        return user

    def _bulk_master_schedule_form_data(self, *rows):
        data = {"row_indexes": [str(index) for index in range(len(rows))]}
        for index, overrides in enumerate(rows):
            values = self._master_schedule_form_data(**overrides)
            row_id = overrides.get("id", "")
            active_days = values.pop("active_days", [])
            active = values.pop("active", None)
            values.pop("gateway_code", None)
            values.pop("timezone", None)
            values.pop("preferred_parking", None)

            prefix = f"row_{index}_"
            data[f"{prefix}id"] = row_id
            for key, value in values.items():
                data[f"{prefix}{key}"] = value
            data[f"{prefix}active_days"] = active_days
            if active:
                data[f"{prefix}active"] = "1"
        return data

    def _mission_form_data(self, **overrides):
        values = {
            "mission_type": "departure",
            "flight_number": "DEP001",
            "origin": "RFD",
            "destination": "SDF",
            "assigned_tail_number": "",
            "planned_time_local": "02:10",
            "timezone": "America/Chicago",
            "eta_datetime_utc": "",
            "actual_block_in_datetime_utc": "",
            "actual_block_out_datetime_utc": "",
            "planned_fuel_load": "",
            "fuel_status": "",
            "departure_status": "",
            "pure_pull_time_local": "",
            "mix_pull_time_local": "",
        }
        values.update(overrides)
        return values

    def _alp_review_item_form(self, item, wave=None):
        payload = json.loads(item.raw_payload or "{}")
        airport = item.origin if item.mission_type == "arrival" else item.destination
        values = {
            "review_key": item.review_key,
            "line_number": str(payload.get("line_number") or ""),
            "flight_number": item.flight_number,
            "airport": airport or "",
            "tail_number": item.tail_number or "",
            "utc_datetime": item.revised_time_utc.isoformat(),
            "reason": payload.get("reason") or "",
            "reason_detail": payload.get("reason_detail") or "",
        }
        if wave is not None:
            values["wave"] = wave
        return values

    def _operation(self, **overrides):
        values = {
            "sort_date": date(2026, 6, 1),
            "gateway_id": self.rfd_gateway.id,
            "gateway_code": "RFD",
            "sort_name": "night",
        }
        values.update(overrides)
        return SortDateOperation(**values)

    def _set_sort_window(self, sort_name, start_time, end_time):
        settings = ensure_sort_timeline_settings(self.rfd_gateway)
        sort_setting = next(
            setting
            for setting in settings.sort_settings
            if setting.sort_name == sort_name
        )
        sort_setting.sort_window_start_local = start_time
        sort_setting.sort_window_end_local = end_time
        db.session.flush()

    def _operation_with_missions(self):
        operation = self._operation()
        db.session.add(operation)
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="arrival",
                flight_number="ARR001",
                origin="SDF",
                destination="RFD",
            )
        )
        db.session.add(
            self._mission(
                operation=operation,
                mission_type="departure",
                flight_number="DEP999",
                origin="RFD",
                destination="SDF",
            )
        )
        return operation

    def _mission(self, operation, mission_type, flight_number, **overrides):
        values = {
            "sort_date_operation": operation,
            "sort_date": operation.sort_date,
            "gateway_code": operation.gateway_code,
            "sort_name": operation.sort_name,
            "mission_type": mission_type,
            "mission_source": "manual",
            "wave": "1",
            "flight_number": flight_number.upper(),
            "origin": "SDF" if mission_type == "arrival" else "RFD",
            "destination": "RFD" if mission_type == "arrival" else "SDF",
            "planned_datetime_local": datetime(2026, 6, 1, 2, 10),
            "planned_datetime_utc": datetime(2026, 6, 1, 7, 10),
        }
        values.update(overrides)
        return SortDateMission(**values)

    def _api_review_item(self, operation, mission_type="arrival", flight_number="UPS0999", **overrides):
        if operation.id is None:
            db.session.flush()
        origin = overrides.get(
            "origin",
            "SDF" if mission_type == "arrival" else operation.gateway_code,
        )
        destination = overrides.get(
            "destination",
            operation.gateway_code if mission_type == "arrival" else "SDF",
        )
        revised_time_utc = overrides.get("revised_time_utc", datetime(2026, 6, 24, 7, 24))
        local_time = "2026-06-24 02:24"
        if isinstance(revised_time_utc, datetime):
            # The route tests only need a provider-like payload shape; review fields
            # below remain the source of truth for exact stored UTC values.
            local_time = revised_time_utc.strftime("%Y-%m-%d %H:%M")
        raw_payload = json.dumps(
            {
                "_mission_type": mission_type,
                "number": flight_number,
                "callSign": flight_number,
                "airline": {"icao": "UPS", "iata": "5X"},
                "departure": {
                    "airport": {"iata": origin},
                    "revisedTime": {"local": local_time},
                },
                "arrival": {
                    "airport": {"iata": destination},
                    "revisedTime": {"local": local_time},
                },
                "aircraft": {
                    "reg": overrides.get("tail_number", "N999UP"),
                    "model": overrides.get("aircraft_model", "B763"),
                },
                "status": overrides.get("api_status", "Scheduled"),
            },
            sort_keys=True,
        )
        values = {
            "sort_date_operation_id": operation.id,
            "gateway_id": operation.gateway_id,
            "gateway_code": operation.gateway_code,
            "sort_date": operation.sort_date,
            "sort_name": operation.sort_name,
            "mission_type": mission_type,
            "review_key": f"api:{mission_type}:{flight_number}:{origin}:{destination}",
            "review_status": "pending",
            "flight_number": flight_number,
            "call_sign": flight_number,
            "origin": origin,
            "destination": destination,
            "revised_time_utc": revised_time_utc,
            "tail_number": "N999UP",
            "aircraft_model": "B763",
            "api_status": "Scheduled",
            "raw_payload": raw_payload,
        }
        values.update(overrides)
        return FlightApiReviewItem(**values)


if __name__ == "__main__":
    unittest.main()
