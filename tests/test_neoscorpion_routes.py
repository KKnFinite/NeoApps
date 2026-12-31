from tests.css_contracts import stylesheet_source
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from app import create_app
from app.extensions import db
from app.models import (
    GatewayMembership,
    GatewayNodeRole,
    NeoNode,
    NeoScorpionFuelAssignment,
    NeoScorpionAircraftFuelSetting,
    NeoScorpionFuelingEvent,
    NeoScorpionFuelTruck,
    NeoScorpionFuelWorkState,
    NeoScorpionSettings,
    NeoScorpionSortTruck,
    NeoScorpionTailFuelState,
    SortDateMission,
    SortDateOperation,
    SortDateParkingAssignment,
    SortDateTailState,
    User,
)
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.neoscorpion import (
    CALCULATION_NOT_CONFIGURED_MESSAGE,
    assignment_planning_settings,
    display_thousands_to_lbs,
    gallons_to_lbs,
    fuel_dispatch_context,
    format_dispatch_parking_position,
    format_dispatch_thousands,
    history_context,
    fuel_report_context,
    lbs_to_display_thousands,
    lbs_to_gallons,
    visible_neoscorpion_menu_items,
)
from app.services.neoscorpion_dispatch_planning import assignment_mission_timing
from app.services.neoscorpion_quick_fuel import calculate_quick_fuel
from app.services.neoscorpion_spear_calibration import LiveCalibration
from app.services.parking_plan import set_tail_hot
from app.services.permission_rules import ensure_default_permission_rules
from app.services.password_policy import set_user_password


class NeoScorpionRoutesTest(unittest.TestCase):
    def setUp(self):
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
                "CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE": datetime(2026, 6, 25, 22, 0),
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.gateway = ensure_default_gateway_and_nodes()
        ensure_default_permission_rules()
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_fuel_unit_conversions(self):
        self.assertEqual(display_thousands_to_lbs("50.5"), 50500)
        self.assertEqual(display_thousands_to_lbs("13.6"), 13600)
        self.assertEqual(lbs_to_display_thousands(50500), Decimal("50.5"))
        self.assertEqual(gallons_to_lbs(100, 6.7), 670)
        self.assertEqual(lbs_to_gallons(670, 6.7), 100)

    def test_quick_fuel_supported_tails_and_incomplete_inputs(self):
        expected = {"N123UP": ("A300", 6), "N456UP": ("B757", 3),
                    "N367UP": ("B767ER", 3), "N567UP": ("B747-400", 7),
                    "N667UP": ("B747-8", 7)}
        for tail, (aircraft_type, tank_count) in expected.items():
            with self.subTest(tail=tail):
                result = calculate_quick_fuel(self.gateway, {"tail_number": tail})
                self.assertTrue(result["ok"])
                self.assertEqual(result["aircraft_type"], aircraft_type)
                self.assertEqual(len(result["tank_rows"]), tank_count)
                self.assertIsNone(result["totals"]["planned"])
                self.assertIsNone(result["totals"]["estimated_gallons"])
        for tail in ("", "N000UP", "?456UP", "N4"):
            self.assertFalse(calculate_quick_fuel(self.gateway, {"tail_number": tail})["ok"])

    def test_quick_fuel_reuses_planning_apu_and_configured_density_without_writes(self):
        db.session.add_all([
            NeoScorpionSettings(gateway_id=self.gateway.id, fuel_density_lbs_per_gallon=5),
            NeoScorpionAircraftFuelSetting(gateway_id=self.gateway.id, aircraft_type="B757",
                apu_rate_thousand_lbs_per_hour=Decimal("0.4")),
        ])
        db.session.commit()
        form = {"tail_number": "N456UP", "required_fuel": "30.0",
                "remaining_left": "5.0", "remaining_ctr": "5.0", "remaining_right": "5.0",
                "actual_left": "10.0", "actual_ctr": "10.0", "actual_right": "10.0",
                "apu_running": "no", "transfer_fuel_gallons": "3000"}
        result = calculate_quick_fuel(self.gateway, form)
        self.assertEqual(result["totals"]["remaining"], "15.0")
        self.assertEqual(result["totals"]["planned"], "30.0")
        self.assertEqual(result["totals"]["actual"], "30.0")
        self.assertEqual(result["totals"]["neo_fuel"], "30.0")
        self.assertEqual(result["totals"]["uplift"], "15.0")
        self.assertEqual(result["totals"]["estimated_gallons"], 3000)
        self.assertEqual(result["totals"]["transfer_gallons"], 3000)
        self.assertFalse(db.session.new or db.session.dirty)

        apu_form = {**form, "apu_running": "yes", "apu_source_tank_code": "ctr",
                    "departure_local": "2026-06-25T14:00"}
        automatic = calculate_quick_fuel(self.gateway, apu_form,
                                         now_utc=datetime(2026, 6, 25, 18))
        self.assertEqual(automatic["apu"]["automatic"], "0.4")
        self.assertEqual(automatic["totals"]["fuel_load"], "30.4")
        self.assertEqual(automatic["totals"]["neo_fuel"], "29.6")
        self.assertEqual(automatic["totals"]["estimated_gallons"], 3080)
        missing_time = calculate_quick_fuel(self.gateway, {**apu_form, "departure_local": ""})
        self.assertIsNone(missing_time["totals"]["planned"])
        self.assertIsNone(missing_time["totals"]["estimated_gallons"])
        self.assertTrue(any("departure time" in issue for issue in missing_time["issues"]))
        past_time = calculate_quick_fuel(self.gateway, {**apu_form,
                    "departure_local": "2026-06-25T12:00"},
                    now_utc=datetime(2026, 6, 25, 18))
        self.assertIsNone(past_time["totals"]["planned"])
        self.assertTrue(any("Departure has passed" in issue for issue in past_time["issues"]))
        manual = calculate_quick_fuel(self.gateway, {**apu_form, "departure_local": "",
                    "apu_override_enabled": "1", "apu_override_allowance": "0.55"})
        self.assertEqual(manual["apu"]["allowance"], "0.55")
        self.assertEqual(manual["totals"]["fuel_load"], "30.55")
        self.assertEqual(manual["totals"]["estimated_gallons"], 3110)

    def test_quick_fuel_route_is_available_to_watcher_without_a_sort_and_does_not_write(self):
        self._login_approved_user(role="watcher")
        page = self.client.get("/neoscorpion/quick-fuel")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"data-quick-fuel", page.data)
        self.assertIn(b"Quick Fuel", page.data)
        self.assertIn(b"Fuel Load", page.data)
        self.assertIn(b"Target Onboard", page.data)
        response = self.client.post("/neoscorpion/quick-fuel/calculate",
            data={"tail_number": "N456UP", "required_fuel": "30.0", "apu_running": "no",
                  "remaining_left": "5.0", "remaining_ctr": "5.0", "remaining_right": "5.0"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["totals"]["required"], "30.0")
        self.assertEqual(NeoScorpionFuelAssignment.query.count(), 0)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(), 0)
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_unauthenticated_users_cannot_access_neoscorpion_pages(self):
        for path in (
            "/neoscorpion",
            "/neoscorpion/quick-fuel",
            "/neoscorpion/fuel-dispatch",
            "/neoscorpion/fueler",
            "/neoscorpion/truck-manager",
            "/neoscorpion/settings",
            "/neoscorpion/reports",
            "/neoscorpion/reports/fuel",
            "/neoscorpion/history",
        ):
            with self.subTest(path=path):
                response = self.client.get(path, follow_redirects=False)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login", response.location)

    def test_dashboard_and_rfd_launch_render_neoscorpion_links(self):
        self._login_approved_user(role="master")

        dashboard = self.client.get("/neoscorpion")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"neoscorpion-dashboard-shell", dashboard.data)
        self.assertIn(b"node-desktop-nav-page", dashboard.data)
        self.assertIn(b"data-node-desktop-side-nav", dashboard.data)
        self.assertIn(b'data-node-desktop-shell="scorpion"', dashboard.data)
        desktop_sidebar = dashboard.data.split(b"data-node-desktop-side-nav", 1)[1].split(b"</aside>", 1)[0]
        self.assertNotIn(b">Dashboard</span>", desktop_sidebar)
        self.assertIn(b"<summary>More Tools</summary>", desktop_sidebar)
        self.assertRegex(desktop_sidebar, rb'src="[^"]*/newlogo_scorpion\.(?:webp|png)[?"]')
        self.assertNotIn(b"neoscorpion-128x128.png", desktop_sidebar)
        self.assertIn(b'<small>DASHBOARD</small>', dashboard.data)
        self.assertIn(b"neo-brand-title__node--scorpion", dashboard.data)
        self.assertRegex(dashboard.data, rb'src="[^"]*/neoscorpion-256x256\.(?:webp|png)[?"]')
        self.assertIn(b"data-node-desktop-dashboard", dashboard.data)
        self.assertIn(b'data-node-dashboard="scorpion"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="dispatch"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="quick-fuel"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="fueler"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="trucks"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="settings"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="reports"', dashboard.data)
        self.assertIn(b'data-node-dashboard-tile="history"', dashboard.data)
        self.assertIn(b'href="/neoscorpion/fuel-dispatch"', dashboard.data)
        self.assertIn(b"Fuel Dispatch", dashboard.data)
        self.assertIn(b"Fueler", dashboard.data)
        self.assertIn(b"Truck Manager", dashboard.data)
        self.assertIn(b"Settings", dashboard.data)
        self.assertIn(b"Reports", dashboard.data)
        self.assertIn(b"Fuel History", dashboard.data)

    def test_neoscorpion_menu_order_is_operational_and_permission_filtered(self):
        labels = [
            item.label
            for item in visible_neoscorpion_menu_items(lambda _permission: True)
        ]
        self.assertEqual(
            labels,
            [
                "Dashboard",
                "Fuel Dispatch",
                "Fueling Board",
                "Truck Driver",
                "Truck Manager",
                "Fueler",
                "Quick Fuel",
                "Reports",
                "Fuel History",
                "Hanzo",
                "Settings",
            ],
        )
        restricted = [
            item.label
            for item in visible_neoscorpion_menu_items(
                lambda permission: permission != "neoscorpion.hanzo.view"
            )
        ]
        self.assertNotIn("Hanzo", restricted)
        self.assertIn("Quick Fuel", [item.label for item in visible_neoscorpion_menu_items(lambda _permission: False)])

    def test_mobile_topbar_uses_complete_short_labels_without_ellipsis(self):
        self._login_approved_user(role="master")

        expected_labels = {
            "/neoscorpion/fuel-dispatch": "FUEL DISPATCH",
            "/neoscorpion/fueler": "FUELER",
            "/neoscorpion/truck-manager": "TRUCK MANAGER",
            "/neoscorpion/settings": "SETTINGS",
            "/neoscorpion/reports": "REPORTS",
            "/neoscorpion/reports/fuel": "REPORTS",
            "/neoscorpion/history": "FUEL HISTORY",
        }

        for path, label in expected_labels.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(
                    f'<small>{label}</small>'.encode(),
                    response.data,
                )

        hub = self.client.get("/rfd")
        self.assertEqual(hub.status_code, 200)
        self.assertIn(b'href="/neoscorpion"', hub.data)
        self.assertIn(b'src="/static/images/logos/newlogo_scorpion.png"', hub.data)

    def test_settings_model_routes_smoke_after_spear_contract(self):
        self._login_approved_user(role="master")

        pages = {}
        for path in (
            "/neoscorpion",
            "/neoscorpion/fuel-dispatch",
            "/neoscorpion/fueler",
            "/neoscorpion/settings",
            "/neoscorpion/settings/spear",
            "/neoscorpion/hanzo",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                pages[path] = response

        self.assertIn(b"SPEAR Fleet Optimizer", pages["/neoscorpion/settings/spear"].data)
        self.assertIn(b"SPEAR \xc2\xb7 READY", pages["/neoscorpion/fuel-dispatch"].data)
        self.assertIn(
            b'href="/neoscorpion/settings/spear"',
            pages["/neoscorpion/fuel-dispatch"].data,
        )

    def test_fuel_dispatch_assembles_owned_data(self):
        user = self._login_approved_user(role="simulator")
        operation, mission = self._add_current_departure(
            flight_number="UPS901",
            tail_number="N123UP",
            destination="ONT",
            planned_fuel_load=50500,
        )
        self._add_current_departure(
            flight_number="UPS902",
            tail_number="N456UP",
            destination="EWR",
        )
        self._add_current_arrival(
            operation,
            flight_number="UPS801",
            tail_number="N123UP",
            origin="PHL",
            eta_datetime_utc=datetime(2026, 6, 26, 3, 10),
            arrival_status="en_route",
        )
        truck = NeoScorpionFuelTruck(
            gateway_id=self.gateway.id,
            truck_number="TRUCK 7",
            remaining_fuel_gallons=3400,
            vendor_driver_name="Vendor Driver",
        )
        db.session.add(truck)
        db.session.flush()
        db.session.add(
            NeoScorpionSortTruck(
                sort_date_operation_id=operation.id,
                fuel_truck_id=truck.id,
                status="available",
                starting_gallons=3400,
                current_gallons=3400,
            )
        )
        db.session.add(
            NeoScorpionFuelAssignment(
                sort_date_operation_id=operation.id,
                sort_date_mission_id=mission.id,
                assigned_fueler_user_id=user.id,
                assigned_truck_id=truck.id,
                review_status="assigned",
            )
        )
        db.session.add(
            NeoScorpionTailFuelState(
                sort_date_operation_id=operation.id,
                tail_number="N123UP",
                inbound_fuel_lbs=13600,
                fob_lbs=14100,
                apu_lbs=300,
            )
        )
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N123UP",
                ramp_code="D",
                position_code="07",
                lane_number=1,
            )
        )
        db.session.commit()

        with patch(
            "app.services.neoscorpion.current_sort_operation", return_value=operation
        ):
            response = self.client.get("/neoscorpion/fuel-dispatch")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS901", response.data)
        self.assertIn(b"UPS902", response.data)
        self.assertIn(b"N123UP", response.data)
        self.assertIn(b"N456UP", response.data)
        # Unknown synthetic tail cannot manufacture an aircraft type.
        from tests.html_contracts import document
        root=document(response)
        self.assertIn('N123UP',root.text)
        self.assertIn(b"ONT", response.data)
        self.assertIn(b"EWR", response.data)
        self.assertIn(b"22:10", response.data)
        self.assertIn(b"En Route", response.data)
        self.assertIn(b"data-neoscorpion-dispatch-details", response.data)
        self.assertIn(b"neoscorpion-dispatch-detail-row", response.data)
        self.assertIn(b"D07", response.data)
        self.assertIn(b'value="50.5"', response.data)
        self.assertIn(b'value="13.6"', response.data)
        self.assertEqual(root.one(**{'data-dispatch-mission-id':str(mission.id)}).one(**{'data-dispatch-actual':None}).text,'-')
        # Retained tail summary is unchanged, but is not a current verified Actual.
        self.assertEqual(NeoScorpionTailFuelState.query.filter_by(tail_number='N123UP').one().fob_lbs,14100)
        self.assertIn(b"TRUCK 7", response.data)
        self.assertIn(b"3400 gal", response.data)
        self.assertIn(b"5,507 gal", response.data)
        self.assertNotIn(b"ACTUAL INBOUND", response.data)
        self.assertNotIn(b"APU INCOMPLETE", response.data)
        self.assertNotIn(b">UNKNOWN<", response.data)
        self.assertNotIn(b">INCOMPLETE<", response.data)
        self.assertEqual(root.one(**{'data-dispatch-mission-id':str(mission.id)}).one(**{'data-dispatch-apu-effective':None}).text,'APU: -')
        self.assertNotIn(CALCULATION_NOT_CONFIGURED_MESSAGE.encode(), response.data)

        header = response.data.split(b"<thead>", 1)[1].split(b"</thead>", 1)[0]
        for earlier, later in (
            (b"Tail", b"Arrival"),
            (b"Arrival", b"Dest / Flight"),
            (b"Dest / Flight", b"Parking / ETD"),
            (b"Parking / ETD", b"Inbound"),
            (b"Inbound", b"Fuel Load"),
            (b"Fuel Load", b"Neo Fuel"),
            (b"Neo Fuel", b"Actual / APU"),
            (b"Neo Fuel", b"T/F / Est Gal"),
            (b"Status", b"Action"),
            (b"Action", b"Details"),
        ):
            self.assertLess(header.index(earlier), header.index(later))

    def test_fuel_dispatch_menu_overlay_and_compact_detail_hooks(self):
        root = Path(self.app.root_path)
        template = (root / "templates" / "neonodes" / "neoscorpion" / "fuel_dispatch.html").read_text(encoding="utf-8")
        template += "\n" + "\n".join(p.read_text(encoding='utf-8') for p in
            (root / 'templates/neonodes/neoscorpion').glob('_dispatch*.html'))
        template += "\n" + (root / 'templates/neonodes/neoscorpion/_fuel_dispatch_panel.html').read_text(encoding='utf-8')
        menu = (root / "templates" / "neonodes" / "neoscorpion" / "_menu.html").read_text(encoding="utf-8")
        overlay = (root / "static" / "js" / "neoscorpion_menu_overlay.js").read_text(encoding="utf-8")
        dispatch_js = (root / "static" / "js" / "neoscorpion_fuel_dispatch_live.js").read_text(encoding="utf-8")
        css = stylesheet_source()

        self.assertIn('data-neoscorpion-dispatch-details aria-expanded="false"', template)
        self.assertIn('data-neoscorpion-dispatch-detail-row hidden', template)
        self.assertIn('WHY SPEAR?', template)
        self.assertIn('data-dispatch-autosave data-autosave-field="required_fuel"', template)
        self.assertIn('data-dispatch-autosave data-autosave-field="inbound_fuel"', template)
        self.assertLess(template.index('name="inbound_fuel"'), template.index('name="required_fuel"'))
        self.assertIn('class="neoscorpion-dispatch-tail"', template)
        self.assertIn('class="neoscorpion-dispatch-etd-parking"', template)
        self.assertNotIn("PARKING {{ row.parking_position", template)
        self.assertIn('class="neoscorpion-dispatch-actual-apu"', template)
        self.assertIn('neoscorpion-dispatch-transfer-estimate ', template)
        owned=(root / 'templates/neonodes/neoscorpion/_dispatch_mission_rows.html').read_text(encoding='utf-8')
        flight=owned.split('<td class="neoscorpion-dispatch-flight">',1)[1].split('</td>',1)[0]
        self.assertLess(flight.index('{{ row.destination }}'),flight.index('{{ row.mission.flight_number }}'))
        self.assertIn('data-dispatch-apu-editor', template)
        self.assertIn('data-dispatch-assignment-submit', template)
        self.assertNotIn('data-dispatch-board-toggle', template)
        self.assertNotIn('data-dispatch-board-area', template)
        shared_shell = (root / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn('data-operational-board-toggle', shared_shell)
        self.assertIn('operational_shell_supports_board_view', shared_shell)
        self.assertIn('className = "neoscorpion-dispatch-combobox"', dispatch_js)
        self.assertIn("preserveDispatchScroll", dispatch_js)
        self.assertIn(".neoscorpion-dispatch-tail .neoscorpion-spear-risk { display:block", css)
        self.assertIn("text-align:center", css)
        self.assertIn('name="assigned_fueler_user_id"', template)
        self.assertIn('name="assigned_truck_id"', template)
        self.assertNotIn('name="review_status"', template)
        self.assertIn('<td class="neoscorpion-dispatch-actual-apu ', owned)
        self.assertNotIn(".neoscorpion-dispatch-actual-apu { display: grid;", css)
        self.assertIn(".neoscorpion-dispatch-primary-row {", css)
        self.assertIn("border-bottom: 1px solid rgba(240, 211, 122, .40);", css)
        self.assertIn('data-neoscorpion-menu-toggle aria-expanded="false"', menu)
        self.assertIn('data-neoscorpion-menu-scrim', menu)
        self.assertIn('event.key === "Escape"', overlay)
        self.assertIn('neoscorpion-menu-open', overlay)

    def test_dispatch_display_formatting_is_compact_and_stable(self):
        self.assertEqual(format_dispatch_thousands(52000), "52.0")
        self.assertEqual(format_dispatch_thousands(31400), "31.4")
        self.assertEqual(format_dispatch_parking_position("E", "EE06"), "E06")
        self.assertEqual(format_dispatch_parking_position("B", "BB08"), "B08")
        self.assertEqual(format_dispatch_parking_position("A", "A03"), "A03")
        self.assertEqual(format_dispatch_parking_position("AB", "12"), "AB12")

    def test_ready_for_fuel_does_not_emit_a_dispatch_flash(self):
        self._login_approved_user(role="simulator")
        with patch(
            "app.neonodes.neoscorpion.routes.mark_ready_for_fuel",
            return_value=SimpleNamespace(changed=True),
        ):
            response = self.client.post(
                "/neoscorpion/fuel-dispatch/ready-for-fuel",
                data={"assignment_id": "1"},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"READY FOR FUEL RECORDED.", response.data)
        self.assertNotIn(b"READY FOR FUEL WAS ALREADY RECORDED.", response.data)

    def test_spear_pause_preserves_manual_dispatch(self):
        self._login_approved_user(role="simulator")
        self._add_current_departure(flight_number="UPS901", tail_number="N123UP", destination="ONT")
        self.app.config["SPEAR_PROCESSING_ENABLED"] = False
        with patch("app.services.neoscorpion.build_spear_plan") as build, patch(
                "app.services.neoscorpion.build_live_calibration") as calibrate:
            response = self.client.get("/neoscorpion/fuel-dispatch")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"UPS901", response.data)
            self.assertIn(b'data-spear-recommendations-enabled="false"', response.data)
            self.assertEqual(self.client.get("/neoscorpion/fuel-dispatch/live-panel?spear_only=1").status_code, 409)
        build.assert_not_called()
        calibrate.assert_not_called()

    def test_optional_spear_failures_rebuild_manual_fuel_dispatch(self):
        self._login_approved_user(role="simulator")
        operation, mission = self._add_current_departure(
            flight_number="UPS901",
            tail_number="N123UP",
            destination="ONT",
            planned_fuel_load=50500,
        )
        self._add_current_arrival(
            operation,
            tail_number="N123UP",
            eta_datetime_utc=datetime(2026, 6, 26, 3, 10),
        )
        db.session.add(NeoScorpionTailFuelState(
            sort_date_operation_id=operation.id,
            tail_number="N123UP",
            inbound_fuel_lbs=13600,
        ))
        db.session.commit()

        with patch(
            "app.services.neoscorpion.current_sort_operation", return_value=operation
        ):
            context = fuel_dispatch_context(self.gateway)

        self.assertEqual(context["rows"][0]["mission"].id, mission.id)
        self.assertIsNotNone(context["spear_plan"])

        failures = (
            (
                "recommendations",
                "app.services.neoscorpion._attach_spear_plan",
                RuntimeError("recommendation fixture failure"),
            ),
            (
                "calibration",
                "app.services.neoscorpion.build_live_calibration",
                RuntimeError("calibration fixture failure"),
            ),
            (
                "plan",
                "app.services.neoscorpion.build_spear_plan",
                RuntimeError("plan fixture failure"),
            ),
            (
                "presentation",
                "app.services.neoscorpion._attach_spear_plan",
                RuntimeError("presentation fixture failure"),
            ),
            (
                "database",
                "app.services.neoscorpion.build_live_calibration",
                SQLAlchemyError("calibration query fixture failure"),
            ),
        )
        for label, target, error in failures:
            with self.subTest(stage=label), patch(
                "app.services.neoscorpion.current_sort_operation", return_value=operation
            ), patch(target, side_effect=error):
                failed = fuel_dispatch_context(self.gateway)
                response = self.client.get("/neoscorpion/fuel-dispatch")

            self.assertEqual(failed["rows"][0]["mission"].id, mission.id)
            self.assertIsNone(failed["spear_plan"])
            self.assertTrue(failed["spear_unavailable"])
            self.assertEqual(
                failed["spear_indicator"]["label"], "SPEAR · UNAVAILABLE"
            )
            self.assertIsNone(failed["rows"][0]["assignment_recommendation"])
            self.assertIsNone(failed["rows"][0]["spear_step"])
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"UPS901", response.data)
            self.assertIn(b"SPEAR \xc2\xb7 UNAVAILABLE", response.data)

    def test_fuel_dispatch_renders_populated_spear_calibration(self):
        from tests import test_neoscorpion_spear as spear_fixtures
        from app.services.neoscorpion_spear import SpearSettings, build_spear_plan
        self._login_approved_user(role="simulator")
        operation, _mission = self._add_current_departure(
            flight_number="UPS901",
            tail_number="N123UP",
            destination="ONT",
            planned_fuel_load=50500,
        )
        self._add_current_arrival(
            operation,
            tail_number="N123UP",
            eta_datetime_utc=datetime(2026, 6, 26, 3, 10),
        )
        summary = {
            "active_count": 1,
            "collecting_count": 0,
            "label": "SPEAR CALIBRATION · 1 ACTIVE",
            "items": (
                LiveCalibration(
                    metric="setup_minutes",
                    scope_key="B757",
                    configured=Decimal("5"), observed=Decimal("7"),
                    effective=Decimal("6"),
                    samples=3,
                    excluded_samples=0, first_observation_utc=None,
                    most_recent_observation_utc=None, observations=(), excluded_observations=(),
                ),
            ),
        }
        settings = NeoScorpionSettings(gateway_id=self.gateway.id)
        db.session.add(settings)
        for mode, using in (("observe", "5"), ("apply", "6")):
            settings.spear_live_calibration_mode = mode
            db.session.commit()
            plan = build_spear_plan(
                [spear_fixtures._row(_mission.id)], operation=operation,
                planning_settings=spear_fixtures._PlanningSettings(),
                spear_settings=SpearSettings(live_calibration_mode=mode),
                nightly_fuelers=(spear_fixtures._fueler(),),
                nightly_trucks=(spear_fixtures._truck(),), now_utc=spear_fixtures.NOW,
                calibrations={("setup_minutes", "B757"): summary["items"][0]},
            )
            with (
                self.subTest(mode=mode),
                patch("app.services.neoscorpion.current_sort_operation", return_value=operation),
                patch("app.services.neoscorpion.calibration_summary", return_value=summary),
                patch("app.services.neoscorpion.build_spear_plan", return_value=plan),
            ):
                response = self.client.get("/neoscorpion/fuel-dispatch")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"SPEAR CALIBRATION \xc2\xb7 1 ACTIVE", response.data)
            self.assertIn(b"Setup Minutes \xc2\xb7 B757", response.data)
            self.assertIn(f"LIVE CALIBRATION · {mode.upper()}".encode(), response.data)
            self.assertIn(b"WHY SPEAR?", response.data)
            self.assertIn(b"Observed 7 min", response.data)
            self.assertIn(b"Calibration Candidate 6 min", response.data)
            self.assertIn(f"Recommendation Using {using} min".encode(), response.data)
            if mode == 'observe':
                self.assertIn(b"recommendations use configured baselines", response.data)

    def test_standalone_spear_calibration_renders_empty_items(self):
        self._login_approved_user(role="master")
        with patch("app.neonodes.neoscorpion.routes.fuel_dispatch_context", return_value={
            "operation": None,
            "spear_calibration": {"label": "SPEAR CALIBRATION · COLLECTING", "items": []},
        }):
            response = self.client.get("/neoscorpion/settings/spear/calibration")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Collecting qualifying completed current-sort work.", response.data)

    def test_standalone_spear_calibration_renders_populated_items(self):
        self._login_approved_user(role="master")
        item = LiveCalibration(
            metric="setup_minutes", scope_key="B757", configured=Decimal("5"),
            observed=Decimal("7"), effective=Decimal("6"), samples=3, excluded_samples=0,
            first_observation_utc=None, most_recent_observation_utc=None,
            observations=(), excluded_observations=(),
        )
        settings = NeoScorpionSettings(gateway_id=self.gateway.id)
        db.session.add(settings)
        db.session.commit()
        for mode, using in (("observe", "5"), ("apply", "6")):
            settings.spear_live_calibration_mode = mode
            db.session.commit()
            with self.subTest(mode=mode), patch("app.neonodes.neoscorpion.routes.fuel_dispatch_context", return_value={
                "operation": None,
                "spear_calibration": {"label": "SPEAR CALIBRATION · 1 ACTIVE", "items": [item]},
            }):
                response = self.client.get("/neoscorpion/settings/spear/calibration")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Setup Minutes · B757".encode(), response.data)
            self.assertIn(b"Configured 5", response.data)
            self.assertIn(b"Observed 7", response.data)
            self.assertIn(b"Calibration Candidate 6", response.data)
            self.assertIn(f"Recommendation Using {using}".encode(), response.data)
            self.assertIn(f"LIVE CALIBRATION · {mode.upper()}".encode(), response.data)
            self.assertIn(b"3 qualifying", response.data)
            settings_page = self.client.get('/neoscorpion/settings/spear')
            self.assertIn(f'<option value="{mode}" selected>'.encode(), settings_page.data)
            self.assertIn(b'name="learning_capture_enabled"', settings_page.data)

    def test_vault_test_posts_to_test_route_without_saving_settings(self):
        self._login_approved_user(role="master")
        with (
            patch(
                "app.neonodes.neoscorpion.routes.test_learning_vault_connection",
                return_value=True,
            ) as test_vault,
            patch(
                "app.neonodes.neoscorpion.routes.save_spear_settings"
            ) as save_settings,
        ):
            response = self.client.post(
                "/neoscorpion/settings/spear/vault/test",
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn("/neoscorpion/settings/spear", response.location)
        test_vault.assert_called_once_with()
        save_settings.assert_not_called()

    def test_fuel_dispatch_includes_hot_departure_and_preserves_std(self):
        self._login_approved_user(role="simulator")
        operation, mission = self._add_current_departure(
            flight_number="UPS901",
            tail_number="N123UP",
            destination="ONT",
        )
        expected_std = mission.planned_datetime_local

        set_tail_hot(operation, "N123UP", True)
        db.session.commit()
        marked = self.client.get("/neoscorpion/fuel-dispatch")
        set_tail_hot(operation, "N123UP", False)
        db.session.commit()
        restored = self.client.get("/neoscorpion/fuel-dispatch")
        db.session.refresh(mission)

        self.assertEqual(mission.planned_datetime_local, expected_std)
        self.assertNotEqual(mission.departure_status, "cancelled")
        self.assertIn(b"UPS901", marked.data)
        self.assertIn(b"23:30", marked.data)
        self.assertIn(b"UPS901", restored.data)
        self.assertIn(b"23:30", restored.data)

    def test_fuel_dispatch_excludes_standalone_spare_tail(self):
        self._login_approved_user(role="simulator")
        operation, _mission = self._add_current_departure(
            flight_number="UPS901",
            tail_number="N123UP",
            destination="ONT",
        )
        db.session.add(
            SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number="N555UP",
                aircraft_type="767",
                aircraft_type_source="manual",
                operational_status="spare",
            )
        )
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=operation.id,
                tail_number="N555UP",
                ramp_code="A",
                position_code="A01",
                lane_number=1,
            )
        )
        db.session.commit()

        response = self.client.get("/neoscorpion/fuel-dispatch")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS901", response.data)
        self.assertNotIn(b"N555UP", response.data)

    def test_fueler_sees_only_assigned_missions_and_a300_tank_layout(self):
        user = self._login_approved_user(role="operator")
        operation, first = self._add_current_departure("UPS301", "N123UP", "SDF")
        _operation, second = self._add_current_departure("UPS302", "N456UP", "EWR")
        other = User(username="other_fueler", email="other@example.test", role="watcher")
        set_user_password(other, "TestPassword123!")
        db.session.add(other)
        db.session.flush()
        db.session.add_all(
            [
                NeoScorpionFuelAssignment(
                    sort_date_operation_id=operation.id,
                    sort_date_mission_id=first.id,
                    assigned_fueler_user_id=user.id,
                ),
                NeoScorpionFuelAssignment(
                    sort_date_operation_id=operation.id,
                    sort_date_mission_id=second.id,
                    assigned_fueler_user_id=other.id,
                ),
            ]
        )
        db.session.commit()

        response = self.client.get("/neoscorpion/fueler")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"UPS301", response.data)
        self.assertNotIn(b"UPS302", response.data)
        for tank_code in ("l_out", "l_in", "ctr", "r_in", "r_out", "tt"):
            self.assertIn(f'name="remaining_{tank_code}"'.encode(), response.data)
            self.assertIn(f'name="actual_{tank_code}"'.encode(), response.data)
        self.assertIn(b"A300", response.data)

    def test_truck_manager_can_add_vendor_driver_truck(self):
        self._login_approved_user(role="simulator")

        response = self.client.post(
            "/neoscorpion/truck-manager",
            data={
                "action": "save_truck",
                "truck_number": "truck 12",
                "capacity_gallons": "8000",
                "remaining_fuel_gallons": "6200",
                "vendor_driver_name": "Casey Vendor",
                "description": "North pad",
                "is_active": "1",
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        truck = NeoScorpionFuelTruck.query.filter_by(truck_number="TRUCK 12").one()
        self.assertEqual(truck.remaining_fuel_gallons, 6200)
        self.assertEqual(truck.vendor_driver_name, "Casey Vendor")
        self.assertIn(b"TRUCK 12", response.data)
        # Master legacy name is retained; it is not a claimed current-sort driver.
        from app.models import NeoScorpionTruckDriver
        self.assertEqual(NeoScorpionTruckDriver.query.count(), 0)
        self.assertNotIn(b'DRIVER: Casey Vendor', response.data)

    def test_settings_shell_saves_thresholds(self):
        self._login_approved_user(role="master")
        from app.services.neoscorpion_admin_forms import settings_baseline

        response = self.client.post(
            "/neoscorpion/settings",
            data={
                "fuel_density_lbs_per_gallon": "6.8",
                "settings_baseline": settings_baseline(self.gateway,'save_settings'),
                "red_assignment_alert_threshold_minutes": "25",
                "fob_difference_threshold_lbs": "500",
                "tf_vs_estimated_threshold_lbs": "750",
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        settings = NeoScorpionSettings.query.filter_by(gateway_id=self.gateway.id).one()
        self.assertEqual(settings.fuel_density_lbs_per_gallon, 6.8)
        self.assertEqual(settings.red_assignment_alert_threshold_minutes, 25)
        self.assertEqual(settings.fob_difference_threshold_lbs, 500)
        self.assertEqual(settings.tf_vs_estimated_threshold_lbs, 750)
        self.assertIn(b"Red Assignment Alert Threshold (minutes)", response.data)
        self.assertNotIn(b"Pulse Ready Assignments", response.data)
        self.assertIn(b"Detailed aircraft-specific fuel calculations are not configured yet.", response.data)

    def test_assignment_alert_threshold_validation_and_permission(self):
        from app.services.neoscorpion_admin_forms import settings_baseline
        self._login_approved_user(role="operator")
        denied = self.client.post("/neoscorpion/settings", data={
            "red_assignment_alert_threshold_minutes": "15",
        })
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(NeoScorpionSettings.query.count(), 0)
        self._login_approved_user(role="master")
        for value in ("", "-1", "1.5", "oops"):
            with self.subTest(value=value):
                invalid = self.client.post("/neoscorpion/settings", data={
                    "settings_baseline": settings_baseline(self.gateway,'save_settings'),
                    "red_assignment_alert_threshold_minutes": value,
                })
                self.assertEqual(invalid.status_code, 400)
                self.assertIn(b"nonnegative whole number", invalid.data)
                self.assertEqual(NeoScorpionSettings.query.count(), 0)
        valid = self.client.post("/neoscorpion/settings", data={
            "settings_baseline": settings_baseline(self.gateway,'save_settings'),
            "red_assignment_alert_threshold_minutes": "0",
        })
        self.assertEqual(valid.status_code, 302)
        self.assertEqual(NeoScorpionSettings.query.one().red_assignment_alert_threshold_minutes, 0)

    def test_assignment_planning_settings_defaults_validation_and_readiness(self):
        from app.services.neoscorpion_admin_forms import settings_baseline
        initial = assignment_planning_settings(self.gateway)
        self.assertEqual(initial.setup_minutes, Decimal("10"))
        self.assertEqual(initial.finishing_minutes, Decimal("5"))
        self.assertEqual(initial.eta_safety_buffer_minutes, Decimal("5"))
        self.assertTrue(all(
            initial.pump_rate_for(aircraft_type) == Decimal("300")
            for aircraft_type in ("B757", "A300", "B767ER", "B747-400", "B747-8")
        ))
        self.assertTrue(initial.is_complete_for("B757"))
        self.assertEqual(NeoScorpionSettings.query.count(), 0)
        default_timing = assignment_mission_timing(
            mission=SimpleNamespace(
                actual_block_in_datetime_utc=datetime(2026, 8, 20, 1, 0),
                eta_datetime_utc=None,
                planned_datetime_utc=datetime(2026, 8, 20, 3, 0),
            ),
            operation=SimpleNamespace(window_minutes=60),
            aircraft_type="B757",
            planning_demand_gallons=1500,
            planning_settings=initial,
        )
        self.assertEqual(default_timing.total_duration_minutes, Decimal("20"))

        user = self._login_approved_user(role="master")
        valid_data = {
            "action": "save_assignment_planning_settings",
            "settings_baseline": settings_baseline(self.gateway,'save_assignment_planning_settings'),
            "assignment_setup_minutes": "12.5",
            "assignment_finishing_minutes": "8",
            "assignment_eta_safety_buffer_minutes": "0",
            "assignment_pump_rate_b757": "120.5",
            "assignment_pump_rate_a300": "121",
            "assignment_pump_rate_b767er": "122",
            "assignment_pump_rate_b747_400": "123",
            "assignment_pump_rate_b747_8": "124",
            "max_lateral_imbalance_b757_lbs": "1000",
            "max_lateral_imbalance_a300_lbs": "1100",
            "max_lateral_imbalance_b767er_lbs": "1200",
            "max_lateral_imbalance_b747_400_lbs": "1300",
            "max_lateral_imbalance_b747_8_lbs": "1400",
        }
        response = self.client.post("/neoscorpion/settings", data=valid_data)
        self.assertEqual(response.status_code, 302)
        settings = NeoScorpionSettings.query.filter_by(gateway_id=self.gateway.id).one()
        self.assertEqual(settings.assignment_setup_minutes, Decimal("12.50"))
        self.assertEqual(settings.assignment_finishing_minutes, Decimal("8.00"))
        self.assertEqual(settings.assignment_eta_safety_buffer_minutes, Decimal("0.00"))
        self.assertEqual(settings.updated_by_user_id, user.id)
        self.assertEqual(NeoScorpionAircraftFuelSetting.query.count(), 5)
        configured = assignment_planning_settings(self.gateway)
        self.assertEqual(configured.pump_rate_for("B757"), Decimal("120.50"))
        aircraft_rows = {
            row.aircraft_type: row
            for row in NeoScorpionAircraftFuelSetting.query.filter_by(
                gateway_id=self.gateway.id
            ).all()
        }
        self.assertEqual(
            aircraft_rows["B757"].max_lateral_imbalance_lbs,
            1000,
        )
        self.assertEqual(
            aircraft_rows["A300"].max_lateral_imbalance_lbs,
            1100,
        )
        self.assertTrue(configured.is_complete_for("B757"))
        self.assertTrue(configured.is_complete_for("B747-8"))

        for field_name, value, expected in (
            ("assignment_setup_minutes", "-1", "Setup Time cannot be negative"),
            ("assignment_finishing_minutes", "-1", "Finishing Time cannot be negative"),
            ("assignment_pump_rate_b757", "0", "B757 pump rate must be greater than zero"),
            ("assignment_pump_rate_a300", "-1", "A300 pump rate must be greater than zero"),
            (
                "max_lateral_imbalance_b757_lbs",
                "-1",
                "B757 lateral imbalance must be a whole number of pounds",
            ),
        ):
            invalid = self.client.post(
                "/neoscorpion/settings",
                data={"action": "save_assignment_planning_settings", field_name: value,
                    "settings_baseline": settings_baseline(self.gateway,'save_assignment_planning_settings')},
            )
            self.assertEqual(invalid.status_code, 400)
            self.assertIn(expected.encode(), invalid.data)

    def test_assignment_planning_settings_permission_is_enforced(self):
        self._login_approved_user(role="operator")
        response = self.client.post(
            "/neoscorpion/settings",
            data={
                "action": "save_assignment_planning_settings",
                "assignment_setup_minutes": "10",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(NeoScorpionSettings.query.count(), 0)

    def test_history_placeholder_is_permission_protected(self):
        self._login_approved_user(role="operator")

        response = self.client.get("/neoscorpion/history")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Completed fuel history is ready", response.data)

    def test_reports_menu_and_fuel_report_keep_each_persisted_event(self):
        user = self._login_approved_user(role="master")
        operation, mission = self._add_current_departure(
            flight_number="UPS777",
            tail_number="N700UP",
            destination="SDF",
            planned_fuel_load=50000,
        )
        truck = NeoScorpionFuelTruck(
            gateway_id=self.gateway.id,
            truck_number="REPORT-1",
        )
        db.session.add(truck)
        db.session.flush()
        assignment = NeoScorpionFuelAssignment(
            sort_date_operation_id=operation.id,
            sort_date_mission_id=mission.id,
            assigned_fueler_user_id=user.id,
            assigned_truck_id=truck.id,
            confirmed_tail_number="N701UP",
        )
        db.session.add(assignment)
        db.session.flush()
        old_tail_work = NeoScorpionFuelWorkState(
            fuel_assignment_id=assignment.id,
            tail_number="N700UP",
        )
        new_tail_work = NeoScorpionFuelWorkState(
            fuel_assignment_id=assignment.id,
            tail_number="N701UP",
        )
        db.session.add_all([old_tail_work, new_tail_work])
        db.session.flush()
        db.session.add_all(
            [
                NeoScorpionFuelingEvent(
                    sort_date_operation_id=operation.id,
                    fuel_assignment_id=assignment.id,
                    fuel_work_state_id=old_tail_work.id,
                    tail_number="N700UP",
                    fuel_truck_id=truck.id,
                    sequence_number=1,
                    event_type="fuel",
                    cycle_number=1,
                    started_at_utc=datetime(2026, 6, 26, 1, 0),
                    ended_at_utc=datetime(2026, 6, 26, 1, 10),
                    transfer_fuel_gallons=100,
                    fueler_user_id=user.id,
                    required_fuel_lbs=50000,
                    neo_fuel_lbs=49000,
                ),
                NeoScorpionFuelingEvent(
                    sort_date_operation_id=operation.id,
                    fuel_assignment_id=assignment.id,
                    fuel_work_state_id=old_tail_work.id,
                    tail_number="N700UP",
                    fuel_truck_id=truck.id,
                    sequence_number=2,
                    event_type="uplift",
                    cycle_number=2,
                    started_at_utc=datetime(2026, 6, 26, 1, 30),
                    ended_at_utc=datetime(2026, 6, 26, 1, 35),
                    transfer_fuel_gallons=20,
                    fueler_user_id=user.id,
                    required_fuel_lbs=52000,
                    neo_fuel_lbs=51500,
                ),
                NeoScorpionFuelingEvent(
                    sort_date_operation_id=operation.id,
                    fuel_assignment_id=assignment.id,
                    fuel_work_state_id=new_tail_work.id,
                    tail_number="N701UP",
                    fuel_truck_id=truck.id,
                    sequence_number=1,
                    event_type="fuel",
                    cycle_number=3,
                    started_at_utc=datetime(2026, 6, 26, 2, 0),
                    ended_at_utc=datetime(2026, 6, 26, 2, 12),
                    transfer_fuel_gallons=80,
                    fueler_user_id=user.id,
                    required_fuel_lbs=50000,
                    neo_fuel_lbs=50000,
                ),
            ]
        )
        mission.assigned_tail_number = "N701UP"
        db.session.commit()

        context = fuel_report_context(self.gateway)
        self.assertEqual(context["fuel_report_summary"]["event_count"], 3)
        self.assertEqual(context["fuel_report_summary"]["fuel_count"], 2)
        self.assertEqual(context["fuel_report_summary"]["uplift_count"], 1)
        self.assertEqual(context["fuel_report_summary"]["total_transfer_gallons"], 200)
        self.assertEqual(
            [row["tail_number"] for row in context["fuel_report_rows"]],
            ["N700UP", "N700UP", "N701UP"],
        )

        reports = self.client.get("/neoscorpion/reports")
        self.assertEqual(reports.status_code, 200)
        self.assertIn(b"Fuel Report", reports.data)
        fuel_report = self.client.get("/neoscorpion/reports/fuel")
        self.assertEqual(fuel_report.status_code, 200)
        self.assertEqual(fuel_report.data.count(b"UPS777"), 3)
        self.assertEqual(fuel_report.data.count(b"N700UP"), 2)
        self.assertEqual(fuel_report.data.count(b"N701UP"), 1)
        self.assertIn(b"UPLIFT", fuel_report.data)
        self.assertIn(b"REPORT-1", fuel_report.data)
        self.assertIn(b"200 GAL", fuel_report.data)
        self.assertIn(b"DOWNLOAD PDF", fuel_report.data)
        pdf = self.client.get("/neoscorpion/reports/fuel?format=pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF-"))
        self.assertIn("attachment", pdf.headers["Content-Disposition"])


    def test_history_context_query_count_is_bounded_for_many_assignments(self):
        for size in (1,30):
            with self.subTest(assignments=size):
                fixture=type(self)();fixture.setUp()
                try:fixture._assert_history_query_budget(size)
                finally:fixture.tearDown()

    def _assert_history_query_budget(self,size):
        operation, first_mission = self._add_current_departure(
            flight_number="UPS700",
            tail_number="N700UP",
        )
        first_mission.fuel_status = "complete"
        assignments = [
            NeoScorpionFuelAssignment(
                sort_date_operation_id=operation.id,
                sort_date_mission_id=first_mission.id,
                review_status="complete",
            )
        ]
        for index in range(1, size):
            mission = SortDateMission(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                sort_date_operation_id=operation.id,
                mission_type="departure",
                mission_source="manual",
                flight_number=f"UPS{700 + index}",
                origin=operation.gateway_code,
                destination="SDF",
                timezone="America/Chicago",
                planned_datetime_local=datetime(2026, 6, 25, 23, 30),
                planned_datetime_utc=datetime(2026, 6, 26, 4, 30),
                planned_source="manual",
                assigned_tail_number=f"N7{index:02d}UP",
                tail_source="manual",
                fuel_status="complete",
                departure_status="loading",
            )
            db.session.add(mission)
            db.session.flush()
            assignments.append(
                NeoScorpionFuelAssignment(
                    sort_date_operation_id=operation.id,
                    sort_date_mission_id=mission.id,
                    review_status="complete",
                )
            )
        db.session.add_all(assignments)
        db.session.commit()

        gateway_id = self.gateway.id
        gateway_model = type(self.gateway)
        db.session.remove()
        gateway = db.session.get(gateway_model, gateway_id)
        statements = []

        def capture(_connection, _cursor, statement, _params, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            context = history_context(gateway)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)

        self.assertEqual(len(context["completed_rows"]), size)
        # Current-sort eligibility plus batched visit/provenance collections.
        # New history predicates must not turn any of these into per-row reads.
        expected={'sort_timeline_settings':1,'gateway_sort_matrix':2,'sort_date_operations':1,
            'neoscorpion_fuel_assignments':1,'neoscorpion_fuel_work_states':2,'sort_date_tail_states':1,
            'neoscorpion_tail_fuel_states':1,'neoscorpion_tail_notes':1,'sort_date_parking_assignments':1,
            'neoscorpion_sort_trucks':1,'sort_date_missions':2,'sort_date_google_mission_links':1,
            'neoscorpion_fuel_trucks':1,'neoscorpion_direct_entries':1,'neoscorpion_fuel_audit_entries':1,
            'neoscorpion_fueling_events':1}
        from collections import Counter
        import re
        tables=Counter(re.search(r'\bFROM\s+(\w+)',sql,re.I).group(1) for sql in statements)
        self.assertEqual(dict(tables),expected)
        self.assertEqual(len(statements),sum(expected.values()))
        self.assertEqual(sum("FROM neoscorpion_fuel_assignments " in sql for sql in statements), 1)

    def _login_approved_user(self, role="watcher"):
        user = User(
            username=f"neoscorpion_{role}_user",
            email=f"neoscorpion_{role}@example.test",
            role="watcher",
        )
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()

        membership = GatewayMembership(
            user_id=user.id,
            gateway_id=self.gateway.id,
            status="approved",
            is_active=True,
        )
        db.session.add(membership)
        db.session.flush()

        scorpion = NeoNode.query.filter_by(code="scorpion").one()
        db.session.add(
            GatewayNodeRole(
                gateway_membership_id=membership.id,
                node_id=scorpion.id,
                role=role,
                is_active=True,
            )
        )
        db.session.commit()

        self.client.post(
            "/login",
            data={"email": user.email, "password": "TestPassword123!"},
            follow_redirects=False,
        )
        return user

    def _add_current_departure(
        self,
        flight_number="UPS900",
        tail_number="N123UP",
        destination="SDF",
        planned_fuel_load=None,
    ):
        operation = SortDateOperation.query.filter_by(
            gateway_code=self.gateway.code,
            sort_name="night",
        ).first()
        if not operation:
            creator = User(username="manual_sort_creator", role="watcher", is_active=False)
            set_user_password(creator, "TestPassword123!")
            db.session.add(creator)
            db.session.flush()
            operation = SortDateOperation(
                generated_by_user_id=creator.id,
                gateway_id=self.gateway.id,
                sort_date=date(2026, 6, 25),
                gateway_code=self.gateway.code,
                sort_name="night",
                window_minutes=360,
            )
            db.session.add(operation)
            db.session.flush()

        mission = SortDateMission(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            sort_date_operation_id=operation.id,
            mission_type="departure",
            mission_source="manual",
            flight_number=flight_number,
            origin=operation.gateway_code,
            destination=destination,
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 25, 23, 30),
            planned_datetime_utc=datetime(2026, 6, 26, 4, 30),
            planned_source="manual",
            assigned_tail_number=tail_number,
            tail_source="manual",
            planned_fuel_load=planned_fuel_load,
            fuel_status="waiting",
            departure_status="loading",
        )
        db.session.add(mission)
        db.session.add(
            SortDateTailState(
                sort_date=operation.sort_date,
                gateway_code=operation.gateway_code,
                sort_name=operation.sort_name,
                tail_number=tail_number,
                aircraft_type="A300" if tail_number == "N123UP" else "757",
                aircraft_type_source="derived",
            )
        )
        db.session.commit()
        return operation, mission

    def _add_current_arrival(
        self,
        operation,
        flight_number="UPS800",
        tail_number="N123UP",
        origin="PHL",
        eta_datetime_utc=None,
        arrival_status="scheduled",
    ):
        mission = SortDateMission(
            sort_date=operation.sort_date,
            gateway_code=operation.gateway_code,
            sort_name=operation.sort_name,
            sort_date_operation_id=operation.id,
            mission_type="arrival",
            mission_source="manual",
            flight_number=flight_number,
            origin=origin,
            destination=operation.gateway_code,
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 25, 21, 30),
            planned_datetime_utc=datetime(2026, 6, 26, 2, 30),
            planned_source="manual",
            eta_datetime_utc=eta_datetime_utc,
            eta_source="manual" if eta_datetime_utc else "unknown",
            assigned_tail_number=tail_number,
            tail_source="manual",
            fuel_status="waiting",
            arrival_status=arrival_status,
        )
        db.session.add(mission)
        db.session.commit()
        return mission


if __name__ == "__main__":
    unittest.main()
