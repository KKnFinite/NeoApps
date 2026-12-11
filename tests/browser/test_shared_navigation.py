"""Authenticated shared navigation, using only disposable browser fixtures."""
from datetime import datetime
import unittest

from playwright.sync_api import expect

from app.extensions import db
from app.models import AccountAuthorizationState, AccountSecurityEvent, Gateway, GatewayMembership, GatewayNodeRole, NeoNode, NeoSektorOperationalSetting, PortalAppAccess, User
from tests.browser.test_mobile_drawer import MobileDrawerBrowserTest


class SharedNavigationBrowserTest(unittest.TestCase):
    def test_header_drawer_sidebar_and_authority(self):
        fixture = MobileDrawerBrowserTest()
        fixture.setUpClass()
        self.addCleanup(fixture.tearDownClass)
        fixture.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 11, 23, 12)
        with fixture.app.app_context():
            admin = User.query.filter_by(username="drawer-admin").one()
            watcher = User.query.filter_by(username="drawer-watcher").one()
            user = User.query.filter_by(username="first-login").one()
            event = AccountSecurityEvent(actor_user_id=admin.id, subject_user_id=admin.id,
                                         action="scoped_authorization_activated", details={})
            db.session.add(event)
            db.session.flush()
            db.session.add(AccountAuthorizationState(id=1, active=True, security_event_id=event.id,
                                                      inventory_fingerprint="disposable"))
            rain = NeoNode.query.filter_by(code="rain").one()
            membership = GatewayMembership.query.filter_by(user_id=user.id).one()
            GatewayNodeRole.query.filter_by(gateway_membership_id=membership.id, node_id=rain.id).one().role = "master"
            PortalAppAccess.query.filter_by(user_id=watcher.id, app_code="neostaffing").one().is_active = False
            gateway = Gateway.query.filter_by(code="RFD").one()
            db.session.add(NeoSektorOperationalSetting(gateway_id=gateway.id, gateway_code="RFD", integration_mode="neo_only"))
            db.session.commit()

        for engine in ("chromium", "webkit"):
            with getattr(fixture.pw, engine).launch() as browser:
                desktop = browser.new_page(viewport={"width": 1280, "height": 800})
                desktop.add_init_script("localStorage.setItem('neoapps.neoscorpion.spear-splash.v1', 'seen')")
                fixture.login(desktop)
                fixture.ready(desktop, "/neosektor/live-counts")
                header = self.check_header(desktop, ["My Alerts", "App Switcher", "Change Characters", "Account menu"])
                sidebar = desktop.locator("[data-operational-sidebar]")
                expect(sidebar.get_by_role("link", name="Live Counts")).to_have_attribute("aria-current", "page")
                expect(sidebar.locator("details, .node-desktop-side-context")).to_have_count(0)
                self.assertNotRegex(sidebar.inner_text(), "NeoPortal|NeoGateway|Roles & Permissions")
                sidebar.get_by_role("button", name="Board View").click()
                expect(sidebar).to_be_hidden()
                desktop.get_by_role("button", name="Exit Board View").click()
                expect(sidebar).to_be_visible()
                toggle = sidebar.locator("[data-operational-sidebar-toggle]")
                toggle.click()
                expect(toggle).to_have_attribute("aria-expanded", "false")
                header.get_by_label("App Switcher").click()
                header.get_by_role("link", name="NeoStaffing").click()
                expect(desktop.locator(".v11-scope-picker")).to_be_visible()
                expect(desktop.locator("[data-operational-sidebar-toggle]")).to_have_attribute("aria-expanded", "false")
                self.check_header(desktop, ["My Alerts", "App Switcher", "Account menu"])
                fixture.ready(desktop, "/neostaffing/board")
                header = desktop.locator("[data-header-controls]:visible")
                header.get_by_label("App Switcher").click()
                header.get_by_role("link", name="NeoGateway").click()
                expect(desktop).to_have_url(fixture.origin + "/neosektor/live-counts")
                expect(toggle).to_have_attribute("aria-expanded", "false")
                header.get_by_label("App Switcher").click()
                header.get_by_role("link", name="NeoStaffing").click()
                expect(desktop).to_have_url(fixture.origin + "/neostaffing/board")
                fixture.ready(desktop, "/portal")
                self.check_header(desktop, ["My Alerts", "App Switcher", "Account menu"])
                self.check_desktop_workspaces(fixture, desktop)
                desktop.close()

                mobile = browser.new_page(viewport={"width": 320, "height": 780}, is_mobile=True, has_touch=True)
                fixture.login(mobile, "first-login")
                for path in ("/rfd", "/neorain/inbound", "/portal", "/neostaffing/menu", "/my-account"):
                    with self.subTest(engine=engine, path=path):
                        fixture.ready(mobile, path)
                        header = self.check_header(mobile, ["My Alerts", "App Switcher", "Account menu"])
                        self.assertTrue(header.evaluate("(e) => e.getBoundingClientRect().right <= innerWidth"))
                        if path != "/my-account":
                            self.assertFalse(mobile.evaluate("document.documentElement.scrollWidth > innerWidth + 1"))
                        menu = header.get_by_label("Account menu")
                        menu.click()
                        panel = header.get_by_role("navigation", name="Account actions")
                        expect(panel.get_by_text("My Account", exact=True)).to_be_visible()
                        expect(panel.get_by_text("NeoPortal", exact=True)).to_have_count(0)
                        expect(panel.get_by_role("link", name="Roles & Permissions")).to_have_count(int(path.startswith("/neorain")))
                        expect(panel.get_by_role("button", name="Logout")).to_be_visible()
                        header.get_by_label("App Switcher").click()
                        expect(panel).to_be_hidden()
                        mobile.keyboard.press("Escape")
                        expect(header.get_by_label("App Switcher")).to_be_focused()

                fixture.ready(mobile, "/neorain/inbound")
                mobile.get_by_role("button", name="Nodes", exact=True).click()
                expect(mobile.locator('[data-drawer-view="nodes"] [aria-current]')).to_be_visible()
                mobile.locator("[data-drawer-close]").click()
                mobile.get_by_role("button", name="Menu", exact=True).click()
                expect(mobile.locator('[data-drawer-view="menu"]')).not_to_contain_text("NeoPortal")
                self.assertEqual(mobile.request.get(fixture.origin + "/neosektor/permissions").status, 403)
                mobile.close()

                single = browser.new_page(viewport={"width": 320, "height": 780}, is_mobile=True, has_touch=True)
                fixture.login(single, "drawer-watcher")
                fixture.ready(single, "/rfd")
                header = self.check_header(single, ["My Alerts", "Account menu"])
                header.get_by_label("Account menu").click()
                expect(header.get_by_role("link", name="Roles & Permissions")).to_have_count(0)
                self.assertEqual(single.request.get(fixture.origin + "/account/open-app/neostaffing").status, 403)
                self.assertEqual(single.request.get(fixture.origin + "/neorain/permissions").status, 403)
                single.close()

    def check_desktop_workspaces(self, fixture, page):
        routes = {
            "/neorain/load-planner-lineup": "[data-lineup-page]",
            "/neoermac/view-outbound": ".neoermac-outbound-shell",
            "/neosektor/live-counts": "#sektor-live-display",
            "/neoscorpion/fuel-dispatch": "main.content > section",
            "/neosubzero/outbound": "[data-ops-workspace]",
            "/motherbrain/manage-sort": ".manage-sort-page",
            "/neostaffing/board": ".v11-page .v11-panel",
        }
        for path, region_selector in routes.items():
            with self.subTest(workspace=path):
                fixture.ready(page, path)
                sidebar = page.locator("[data-operational-sidebar]")
                collapse = sidebar.locator("[data-operational-sidebar-toggle]")
                if collapse.get_attribute("aria-expanded") == "false":
                    collapse.click()
                region = page.locator(region_selector).first
                for width in (1280, 1920, 2560):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.check_edge(page, sidebar, region)
                collapse.click()
                self.check_edge(page, sidebar, region)
                if path.endswith("/load-planner-lineup"):
                    self.assertAlmostEqual(page.locator(".neorain-load-planner-table").first.bounding_box()["x"],
                                           sidebar.bounding_box()["width"] + 9, delta=1)
                    sidebar.get_by_role("button", name="Board View").click()
                    expect(sidebar).to_be_hidden()
                    box = region.bounding_box()
                    exit_board = page.get_by_role("button", name="Exit Board View")
                    self.assertAlmostEqual(box["x"], 8, delta=1)
                    self.assertAlmostEqual(box["x"] + box["width"], 2552, delta=1)
                    self.assertLessEqual(exit_board.bounding_box()["y"] + exit_board.bounding_box()["height"], box["y"])
                    exit_board.click()
                    self.check_edge(page, sidebar, region)

    def check_edge(self, page, sidebar, region):
        bounds, nav = region.bounding_box(), sidebar.bounding_box()
        width = page.evaluate("document.documentElement.clientWidth")
        self.assertAlmostEqual(bounds["x"] - (nav["x"] + nav["width"]), 8, delta=1)
        self.assertAlmostEqual(width - (bounds["x"] + bounds["width"]), 8, delta=1)
        self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"))

    def check_header(self, page, labels):
        header = page.locator("[data-header-controls]:visible")
        expect(header).to_have_count(1)
        self.assertEqual(page.locator("[data-my-alerts-tray]").count(), 1)
        self.assertEqual(header.locator("summary:visible").evaluate_all(
            "(elements) => elements.map(e => e.getAttribute('aria-label') || e.textContent.trim())"), labels)
        return header
