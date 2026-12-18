from types import SimpleNamespace
import unittest

from flask import request

from app import create_app
from app.services.browser_titles import browser_tab_title
from app.services.shell_metadata import resolve_shell_metadata


class ShellMetadataTest(unittest.TestCase):
    def setUp(self):
        config = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test-shell-metadata-secret",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            },
        )
        self.app = create_app(config, auto_bootstrap=False)

    def metadata_for_path(self, path):
        with self.app.test_request_context(path):
            return resolve_shell_metadata(
                request,
                is_authenticated=True,
                user_last_name="Kessler",
                default_gateway_code="RFD",
            )

    def test_representative_routes_keep_existing_shell_labels(self):
        cases = {
            "/portal": ("PORTAL", "apps", "NeoApps", "NeoPortal | NeoApps"),
            "/rfd": ("RFD", "gateway", "NeoGateway", "RFD | NeoGateway"),
            "/motherbrain/parking-plan": (
                "Parking",
                "motherbrain",
                "NeoMotherBrain",
                "Parking Plan | NeoMotherBrain",
            ),
            "/neoermac/building-lineup": (
                "LINEUP",
                "ermac",
                "NeoErmac",
                "Building Lineup | NeoErmac",
            ),
            "/neosektor/live-counts": (
                "COUNTS",
                "sektor",
                "NeoSektor",
                "Live Counts | NeoSektor",
            ),
            "/neoscorpion/fuel-dispatch": (
                "DISPATCH",
                "scorpion",
                "NeoScorpion",
                "Fuel Dispatch | NeoScorpion",
            ),
            "/neostaffing/people": (
                "People",
                "staffing",
                "NeoStaffing",
                "People | NeoStaffing",
            ),
        }

        for path, (label, key, name, title) in cases.items():
            with self.subTest(path=path):
                with self.app.test_request_context(path):
                    metadata = resolve_shell_metadata(
                        request,
                        is_authenticated=True,
                        user_last_name="Kessler",
                        default_gateway_code="RFD",
                    )
                    self.assertEqual(browser_tab_title(request), title)
                self.assertEqual(metadata["mobile_shell_label"], label)
                self.assertEqual(metadata["mobile_shell_key"], key)
                self.assertEqual(metadata["mobile_shell_name"], name)

    def test_nested_node_pages_keep_desktop_and_mobile_labels(self):
        cases = {
            "/neosektor/settings": ("SETTINGS", "DASHBOARD"),
            "/neoermac/door-view": ("DOOR VIEW", "DOORS"),
            "/neoscorpion/fuel-dispatch": ("FUEL DISPATCH", "DISPATCH"),
        }

        for path, (desktop_label, mobile_label) in cases.items():
            with self.subTest(path=path):
                metadata = self.metadata_for_path(path)
                self.assertEqual(metadata["node_current_label"], desktop_label)
                self.assertEqual(metadata["mobile_shell_label"], mobile_label)

        staffing = self.metadata_for_path("/neostaffing/people")
        self.assertEqual(staffing["neostaffing_current_label"], "People")
        self.assertEqual(staffing["mobile_shell_label"], "People")

    def test_scorpion_report_labels_do_not_fall_back_to_dashboard(self):
        for path in ('/neoscorpion/reports', '/neoscorpion/reports/fuel',
                     '/neoscorpion/reports/prof', '/neoscorpion/reports/truck-rolldown'):
            with self.subTest(path=path):
                metadata = self.metadata_for_path(path)
                self.assertEqual(metadata['node_current_label'], 'REPORTS')
                self.assertEqual(metadata['mobile_shell_label'], 'REPORTS')
                self.assertEqual(metadata['mobile_shell_key'], 'scorpion')
        self.assertEqual(self.metadata_for_path('/neoscorpion')['mobile_shell_label'], 'DASHBOARD')
        from app.services.shell_metadata import _neoscorpion_labels
        self.assertEqual(_neoscorpion_labels('/neoscorpion/reports-other'), ('DASHBOARD', 'DASHBOARD'))

    def test_ballmat_side_and_motherbrain_page_labels_remain_route_specific(self):
        east = self.metadata_for_path("/neosektor/ballmat?side=east")
        parking = self.metadata_for_path("/motherbrain/parking-plan")

        self.assertTrue(east["is_neosektor_ebm_page"])
        self.assertFalse(east["is_neosektor_wbm_page"])
        self.assertEqual(east["node_current_label"], "EBM")
        self.assertEqual(parking["node_current_label"], "Parking Plan")
        self.assertEqual(parking["mobile_shell_label"], "Parking")

    def test_coming_soon_node_identity_and_unknown_fallback_remain_stable(self):
        future_request = SimpleNamespace(
            path="/neoreptile",
            blueprint="neoreptile",
            endpoint="neoreptile.index",
            args={},
        )
        future_metadata = resolve_shell_metadata(
            future_request,
            is_authenticated=True,
            default_gateway_code="RFD",
        )
        unknown_request = SimpleNamespace(
            path="/unknown-page",
            blueprint=None,
            endpoint=None,
            args={},
        )
        unknown_metadata = resolve_shell_metadata(
            unknown_request,
            is_authenticated=True,
            default_gateway_code="RFD",
        )

        self.assertTrue(future_metadata["uses_node_header"])
        self.assertEqual(future_metadata["node_header_key"], "reptile")
        self.assertEqual(future_metadata["mobile_shell_name"], "NeoReptile")
        self.assertFalse(unknown_metadata["uses_node_header"])
        self.assertEqual(unknown_metadata["mobile_shell_label"], "PORTAL")
        self.assertEqual(unknown_metadata["mobile_home_endpoint"], "auth.portal_dashboard")

    def test_google_live_poll_heartbeat_is_limited_to_operational_gateway_pages(self):
        operational_paths = (
            "/motherbrain/parking-plan/1",
            "/motherbrain/operations/1/alp/arrival",
            "/neoermac/view-outbound",
            "/neosektor/tunnel-conductor",
            "/neoscorpion/fuel-dispatch",
        )
        non_operational_paths = (
            "/login",
            "/portal",
            "/rfd",
            "/motherbrain",
            "/motherbrain/parking-plan",
            "/motherbrain/parking-rules",
            "/neoermac",
            "/neoscorpion",
            "/neosektor",
            "/neostaffing/people",
            "/motherbrain/master-schedule",
            "/motherbrain/master-schedule/1/edit",
            "/motherbrain/gateway-matrix",
            "/motherbrain/sort-timeline",
            "/motherbrain/system-settings/integrations",
            "/motherbrain/flight-api-test",
            "/neoermac/settings",
            "/neoermac/finalized",
            "/neosektor/settings",
            "/neoscorpion/settings/spear",
            "/neoscorpion/history",
            "/unknown-page",
        )

        for path in operational_paths:
            with self.subTest(path=path):
                self.assertTrue(
                    self.metadata_for_path(path)["uses_google_live_poll_heartbeat"]
                )

        for path in non_operational_paths:
            with self.subTest(path=path):
                self.assertFalse(
                    self.metadata_for_path(path)["uses_google_live_poll_heartbeat"]
                )

        rain_request = SimpleNamespace(
            path="/neorain/outbound",
            blueprint="neorain",
            endpoint="neorain.outbound",
            args={},
        )
        self.assertTrue(
            resolve_shell_metadata(
                rain_request,
                is_authenticated=True,
                default_gateway_code="RFD",
            )["uses_google_live_poll_heartbeat"]
        )
        for path, endpoint in (
            ("/neorain/inbound", "neorain.inbound"),
            ("/neorain/load-planner-lineup", "neorain.load_planner_lineup"),
            ("/neorain/settings", "neorain.settings"),
        ):
            with self.subTest(path=path):
                placeholder_request = SimpleNamespace(
                    path=path,
                    blueprint="neorain",
                    endpoint=endpoint,
                    args={},
                )
                self.assertFalse(
                    resolve_shell_metadata(
                        placeholder_request,
                        is_authenticated=True,
                        default_gateway_code="RFD",
                    )["uses_google_live_poll_heartbeat"]
                )

    def test_base_template_consumes_context_metadata_without_path_classifier(self):
        with open("app/templates/base.html", encoding="utf-8") as template_file:
            template = template_file.read()

        self.assertNotIn("{% set motherbrain_current_label", template)
        self.assertNotIn("{% set node_header_key", template)
        self.assertNotIn("{% set neosektor_current_label", template)
        self.assertIn("{{ node_current_label }}", template)
        self.assertIn("{{ mobile_shell_label }}", template)

    def test_base_template_uses_one_shared_csrf_heartbeat_without_scope_payload(self):
        from tests import test_local_launch_navigation as fixtures
        from tests.presentation_contracts import asset_source
        host=fixtures.LocalLaunchNavigationTest();host.setUp();self.addCleanup(host.tearDown)
        host._asset_test_login()
        host.app.config['CSRF_PROTECT_TESTING']=True
        from unittest.mock import patch
        with patch('app.services.google_motherbrain_live_poll_execution.google_motherbrain_live_poll_preflight',
                   return_value={'status': 'eligible', 'sort_end_ms': 1800000000000}):
            response=host.client.get('/neoscorpion/fuel-dispatch')
        root=__import__('tests.html_contracts',fromlist=['document']).document(response)
        self.assertEqual(len(root.findall('script',**{'data-google-live-poll-heartbeat':None})),1)
        heartbeat=root.one('script',**{'data-google-live-poll-heartbeat':None})
        self.assertTrue(heartbeat.attrs.get('nonce'))
        self.assertNotIn('operation_id',heartbeat.text);self.assertNotIn('sort_date',heartbeat.text)
        csrf=asset_source(self,response,'js/csrf.js',tag='script')
        self.assertIn("headers.set('X-CSRF-Token', token())",csrf)
        self.assertIn("const token = () => meta.content",csrf)
        self.assertTrue(root.one('meta',name='csrf-token').attrs['content'])
        for needle in ('window.__neoGoogleLivePollHeartbeatActive','const HEARTBEAT_MIN_DELAY_MS = 55_000',
            'const HEARTBEAT_JITTER_MS = 10_000','payload?.continue_heartbeat === false',
            '[400, 401, 403, 410].includes(response.status)','runHeartbeat();'):
            self.assertIn(needle,heartbeat.text)
        self.assertEqual(heartbeat.text.count('window.setTimeout'),1)
        self.assertNotIn('google_range',heartbeat.text);self.assertNotIn('body:',heartbeat.text)


if __name__ == "__main__":
    unittest.main()
