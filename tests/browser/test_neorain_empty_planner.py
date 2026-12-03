"""Load Planner discovery and Smart Login for authorized unassigned accounts."""
from unittest import TestCase, skipUnless
from zoneinfo import ZoneInfo

from playwright.sync_api import expect

from app.extensions import db
from app.models import GatewayMembership, GatewayNodeRole, NeoNode, User
from app.models.account_preference import AccountOperationalScreen
from tests.browser.test_neorain_operational_refinements import URI, rain_browser


@skipUnless(URI, "Requires disposable PostgreSQL.")
class EmptyLoadPlannerBrowserTest(TestCase):
    def test_unassigned_admin_and_watcher_can_open_and_remember_the_workspace(self):
        route = "/neorain/load-planner"
        with rain_browser() as host:
            fixture = host.fixture
            local = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
            for engine, width, username in (("chromium", 1600, "drawer-admin"), ("webkit", 390, "drawer-watcher")):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    page = browser.new_page(viewport={"width": width, "height": 900},
                                            is_mobile=width < 900, has_touch=width < 900)
                    page.clock.install(time=local)
                    fixture().login(page, username)
                    self.assertNotIn(route, page.url)
                    page.goto(fixture.origin + "/neorain")
                    self.assertNotIn(route, page.url)
                    links = page.locator(f'a[href="{route}"]:visible')
                    if width < 900 and not links.count():
                        page.locator("[data-drawer-toggle]").click()
                    link = links.first
                    expect(link).to_be_visible()
                    link.click()
                    expect(page).to_have_url(fixture.origin + route)
                    expect(page.get_by_text("No departures assigned to you for this Sort.")).to_be_visible()
                    self.assertEqual(page.locator(".rain-planner tbody tr, [data-planner-ack]").count(), 0)
                    response = page.request.get(f"{fixture.origin}{route}/revision?operation_id={host.operation_id}&revision=prior")
                    self.assertEqual(response.status, 200)
                    self.assertIn("No departures assigned", response.json()["html"])
                    unchanged = page.request.get(f"{fixture.origin}{route}/revision?operation_id={host.operation_id}&revision={response.json()['revision']}")
                    self.assertFalse(unchanged.json()["changed"])
                    self.assertNotIn("html", unchanged.json())
                    since = page.locator("[data-visit]").get_attribute("data-visit")
                    csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
                    remember = page.request.post(fixture.origin + "/account/operational-screen",
                        form={"visit": since, "csrf_token": csrf})
                    self.assertEqual(remember.status, 204)
                    with fixture.app.app_context():
                        user = User.query.filter_by(username=username).one()
                        self.assertEqual(db.session.get(AccountOperationalScreen, user.id).endpoint,
                                         "neorain.load_planner")
                    page.request.post(fixture.origin + "/logout", form={"csrf_token": csrf})
                    fixture().login(page, username)
                    expect(page).to_have_url(fixture.origin + route)
                    csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
                    rejected = page.request.post(fixture.origin + "/neorain/outbound/fuel-reviewed", form={
                        "csrf_token": csrf, "mission_id": host.ids["departure"], "operation_id": host.operation_id,
                        "fuel_revision": "unassigned", "acknowledged": "true",
                    })
                    self.assertEqual(rejected.status, 403)
                    if username == "drawer-watcher":
                        with fixture.app.app_context():
                            user = User.query.filter_by(username=username).one()
                            grant = GatewayNodeRole.query.join(GatewayMembership).join(NeoNode).filter(
                                GatewayMembership.user_id == user.id, NeoNode.code == "rain",
                            ).one()
                            grant.is_active = False
                            db.session.commit()
                        for path in (route, route + "/revision"):
                            denied = page.request.get(fixture.origin + path, max_redirects=0)
                            self.assertIn(denied.status, (302, 403))
                            self.assertNotIn("No departures assigned", denied.text())
                        login = page.request.get(fixture.origin + "/login", max_redirects=0)
                        self.assertNotIn(route, login.headers.get("location", ""))
                    page.close()
