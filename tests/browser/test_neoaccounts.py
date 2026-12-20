"""Exercise both shared navigation layouts with real login, CSRF and role writes."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app import create_app
from app.extensions import db
from app.models import GatewayMembership, GatewayNodeRole, NeoNode
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.permission_rules import ensure_default_permission_rules
from tests.test_account_security_phase1 import PASSWORD, fixture_user


class AccountsNavigationBrowserTest(TestCase):
    def test_current_scope_and_revocation(self):
        with TemporaryDirectory() as folder:
            fixture = Path(folder) / "accounts.db"
            app = create_app(type("Config", (), dict(
                TESTING=True, SECRET_KEY="accounts-local-only", AUTO_BOOTSTRAP_DATABASE=False,
                SQLALCHEMY_DATABASE_URI="sqlite:///" + fixture.as_posix(),
                SQLALCHEMY_TRACK_MODIFICATIONS=False, SESSION_COOKIE_SECURE=False,
                AUTH_RATE_LIMIT_ENABLED=False, CSRF_PROTECT_TESTING=True,
                CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE=datetime(2026, 11, 23, 12),
                GOOGLE_MOTHERBRAIN_IMPORT_ENABLED=False, GOOGLE_MOTHERBRAIN_READER_ENABLED=False,
                FLIGHT_API_ENABLED=False,
            )))
            with app.app_context():
                db.create_all()
                ensure_default_gateway_and_nodes()
                ensure_default_permission_rules()
                actor = fixture_user("lead", nodes={"rain": "master", "sektor": "master"}).id
                subject = fixture_user("subject").id
                db.session.commit()
                engine = db.engine
            server = make_server("127.0.0.1", 0, app, threaded=True)
            origin = f"http://127.0.0.1:{server.server_port}"
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def role(user_id, value=None):
                with app.app_context():
                    grant = (GatewayNodeRole.query.join(GatewayMembership).join(NeoNode)
                             .filter(GatewayMembership.user_id == user_id, NeoNode.code == "rain").one())
                    if value:
                        grant.role = value
                        db.session.commit()
                    return grant.role

            try:
                with sync_playwright() as pw:
                    for browser_type, width in ((pw.chromium, 1440), (pw.webkit, 390)):
                        with self.subTest(browser=browser_type.name), browser_type.launch() as browser:
                            role(actor, "master")
                            role(subject, "watcher")
                            page = browser.new_page(viewport={"width": width, "height": 844},
                                                    has_touch=width < 900, is_mobile=width < 900)
                            page.goto(origin + "/login")
                            page.locator("input[name=email]").fill("lead@example.test")
                            page.locator("input[name=password]").fill(PASSWORD)
                            with patch("app.services.auth_session_security.time") as login_clock:
                                login_clock.time.return_value = 1
                                page.locator("button[type=submit]").first.click()
                                page.wait_for_url(lambda url: "/login" not in url)
                            page.goto(origin + "/neorain/inbound")
                            header = page.locator("[data-header-controls]:visible")
                            header.get_by_label("Account menu").click()
                            header.get_by_role("link", name="Roles & Permissions").click()
                            path = origin + "/neoaccounts/neorain/roles?gateway=RFD"
                            expect(page).to_have_url(path)
                            expect(page.locator("[data-account-scope] option")).to_have_count(2)
                            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth"))
                            if width < 900:
                                page.get_by_role("button", name="Menu", exact=True).click()
                                expect(page.locator("[data-drawer-view=menu] a")).to_have_count(2)
                                page.locator("[data-drawer-close]").click()
                            else:
                                toggle = page.locator("[data-operational-sidebar-toggle]")
                                toggle.click()
                                expect(toggle).to_have_attribute("aria-expanded", "false")
                            form = page.locator(f'[data-contextual-post="scoped-role-{subject}"]')
                            form.locator("select").select_option("operator")
                            form.locator("[name=reason]").fill("Reviewed job duties")
                            prompt = page.locator("#admin-confirmation")
                            expect(prompt).to_be_hidden()
                            form.get_by_role("button", name="Save role").click()
                            expect(prompt).to_be_visible()
                            prompt.locator("input").fill("incorrect")
                            prompt.get_by_role("button", name="Confirm and continue").click()
                            expect(prompt.get_by_role("alert")).to_contain_text("not accepted")
                            expect(prompt.locator("input")).to_have_value("")
                            self.assertEqual(role(subject), "watcher")
                            prompt.get_by_role("button", name="Cancel").click()
                            expect(form.locator("[name=reason]")).to_have_value("Reviewed job duties")
                            form.get_by_role("button", name="Save role").click()
                            prompt.locator("input").fill(PASSWORD)
                            with page.expect_navigation(url=path, wait_until="load"):
                                prompt.get_by_role("button", name="Confirm and continue").click()
                            self.assertEqual(role(subject), "operator")
                            form.locator("select").select_option("simulator")
                            form.locator("[name=reason]").fill("Reviewed again")
                            role(actor, "watcher")
                            with page.expect_response(lambda r: r.request.method == "POST" and "/roles" in r.url) as result:
                                form.get_by_role("button", name="Save role").click()
                            self.assertEqual(result.value.status, 403)
                            self.assertEqual(role(subject), "operator")
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                engine.dispose()
