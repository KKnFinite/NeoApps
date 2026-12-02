"""Shared TV navigation against the actual routes and disposable PostgreSQL."""
from collections import Counter
from datetime import datetime, timedelta
from unittest import TestCase, skipUnless
from unittest.mock import patch

from flask import has_request_context, request
from playwright.sync_api import expect
from sqlalchemy import event

from app.extensions import db
from app.models import GatewayNodeRole, LiveScreenRefreshSetting, NeoNode, NeoSektorOperationalSetting, SortDateOperation, User
from tests.browser import test_neoscorpion_fuel_entry_postgres as fixtures
from tests.neoraiden_fixtures import busy_sort
from tests.test_neorain_sort_refresh import configure_sort_window


SCREENS = {
    "Raiden TV": ("/neoraiden", ".rd-tv"),
    "DUCC TV": ("/neosubzero/ucc", ".ucc-tv-wallboard"),
    "Routing TV": ("/neosektor/driver-routing", "#sektor-tv [data-driver-routing]"),
}


@skipUnless(fixtures.URI, "Requires disposable local PostgreSQL")
class TVSwitchBrowserTest(TestCase):
    def setUp(self):
        self.case = fixtures.FuelEntryBrowserTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.fixture = self.case.fixture
        with self.case.app.app_context():
            operation = db.session.get(SortDateOperation, self.case.operation_id)
            busy = busy_sort(operation.gateway, extra_arrivals=29, extra_departures=28)
            self.operation_id = busy.id
            self.archive_id = operation.id
            operation.archived_at_utc = datetime.combine(operation.sort_date, self.case.inside.time())
            _, opening = configure_sort_window(busy.gateway, busy.sort_date)
            self.opening = opening.replace(tzinfo=self.case.inside.tzinfo)
            self.close = self.opening + timedelta(hours=8)
            db.session.add(LiveScreenRefreshSetting(gateway_id=busy.gateway_id,
                          screen_key="neosubzero.ucc_tv", interval_seconds=15))
            db.session.add(NeoSektorOperationalSetting(gateway_id=busy.gateway_id, gateway_code=busy.gateway_code,
                          integration_mode="neo_only"))
            db.session.commit()

    def test_native_switches_at_tv_resolutions_and_no_closed_sort_requests(self):
        self.case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.close - timedelta(seconds=1)
        for engine in ("chromium", "webkit"):
            with self.subTest(engine=engine), getattr(self.fixture.pw, engine).launch() as browser:
                for width, height in ((1280, 720), (1920, 1080), (3840, 2160)):
                    size = {"width": width, "height": height}
                    with self.subTest(size=size), browser.new_context(
                            viewport=size, screen=size, service_workers="block") as context:
                        page = context.new_page()
                        self.fixture.login(page, username="drawer-watcher")
                        page.clock.install(time=self.close)
                        page.goto(self.fixture.origin + "/neoraiden?gateway=RFD&tv=1")
                        automatic, documents = [], []
                        page.on("request", lambda req: documents.append(req.url) if req.is_navigation_request()
                                else automatic.append(req.url) if "/neoraiden/state" in req.url or "/ucc/revision" in req.url else None)
                        expect(page.locator("[data-mission]:visible")).to_have_count(59)
                        page.locator("[data-theme-toggle]").click()
                        page.evaluate("window.initialDocument = document")
                        supported = page.evaluate("document.fullscreenEnabled")
                        if supported:
                            page.get_by_role("button", name="Fullscreen", exact=True).click()
                            page.wait_for_function("document.fullscreenElement === document.documentElement")
                        active = page
                        for i, target in enumerate(("DUCC TV", "Raiden TV", "DUCC TV")):
                            toolbar = active.get_by_role("group", name="TV displays")
                            expect(toolbar.get_by_role("link")).to_have_count(1)
                            toolbar.get_by_role("link", name=target).click()
                            active = page.frame_locator(".neo-tv-frame")
                            board = active.locator(SCREENS[target][1])
                            expect(board).to_be_visible()
                            self.assertEqual(len(documents), i + 1)
                            self.assertTrue(page.evaluate("window.initialDocument === document"))
                            if supported:
                                self.assertTrue(page.evaluate("document.fullscreenElement === document.documentElement"))
                            geometry = page.locator(".neo-tv-frame").bounding_box()
                            self.assertEqual(geometry, dict(x=0, y=0, **size))
                            if target == "DUCC TV":
                                expect(board.locator(".ucc-tv-ramp")).to_have_count(5)
                                if i == 0:
                                    active.get_by_role("button", name="Light appearance").click()
                                expect(board).to_have_attribute("data-ucc-tv-theme", "light")
                            else:
                                expect(board).to_have_attribute("data-theme", "light")
                                expect(active.locator("[data-mission]:visible")).to_have_count(59)
                            page.clock.fast_forward(61000)
                        print("TV_SWITCH", engine, size, "native", supported, "documents", len(documents),
                              "off_hours_requests", len(automatic), flush=True)
                        self.assertEqual(automatic, [])
                        if supported:
                            page.evaluate("document.exitFullscreen()")
                        else:
                            active.locator(".ucc-tv-exit").click()
                        expect(page.locator(".neo-tv-frame")).to_have_count(0)
                        expect(page.locator(".ucc-tv-wallboard")).to_have_count(0)

    def test_permissions_and_page_query_budget(self):
        self.case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.close
        counts = Counter()
        phase = "registered"
        with self.case.app.app_context():
            engine = db.engine

        def count(*_):
            if has_request_context() and request.endpoint in {
                    "neoraiden.index", "neosubzero.ucc", "neosektor.driver_routing"}:
                counts[(phase, request.endpoint)] += 1

        event.listen(engine, "before_cursor_execute", count)
        self.addCleanup(event.remove, engine, "before_cursor_execute", count)
        with self.fixture.pw.chromium.launch() as browser:
            page = browser.new_page(service_workers="block")
            self.fixture.login(page, username="drawer-watcher")
            for path, _ in SCREENS.values():
                page.goto(self.fixture.origin + path + "?tv=1")
            page.set_viewport_size({"width": 720, "height": 1280})
            expect(page.locator("[data-tv-destination]")).to_have_count(0)
            page.get_by_role("button", name="Fullscreen", exact=True).click()
            page.wait_for_function("Boolean(document.fullscreenElement)")
            expect(page.locator("#sektor-tv [data-driver-routing]")).to_be_visible()
            page.evaluate("document.exitFullscreen()")
            page.set_viewport_size({"width": 1280, "height": 720})
            expect(page.locator(".sektor-tv-exit")).to_be_visible()
            phase = "without toolbar permissions"
            with patch.dict(self.case.app.jinja_env.globals, tv_destinations=lambda _gateway: ()):
                for path, _ in SCREENS.values():
                    page.goto(self.fixture.origin + path + "?tv=1")
            print("TV_SWITCH_SQL", counts, flush=True)
            for endpoint in ("neoraiden.index", "neosubzero.ucc", "neosektor.driver_routing"):
                self.assertEqual(counts[("registered", endpoint)], counts[(phase, endpoint)], endpoint)

            page.goto(self.fixture.origin + f"/neoraiden?gateway=RFD&tv=1&operation_id={self.archive_id}")
            href = page.get_by_role("link", name="DUCC TV", exact=True).get_attribute("href")
            self.assertNotIn("operation_id", href)
            with self.case.app.app_context():
                watcher = User.query.filter_by(username="drawer-watcher").one()
                subzero = NeoNode.query.filter_by(code="subzero").one()
                grants = GatewayNodeRole.query.filter_by(node_id=subzero.id).all()
                for grant in grants:
                    if grant.gateway_membership.user_id == watcher.id:
                        grant.is_active = False
                db.session.commit()
            with page.expect_response(lambda response: "/neosubzero/ucc" in response.url and response.request.is_navigation_request()) as revoked:
                page.get_by_role("link", name="DUCC TV", exact=True).click()
            self.assertIn(revoked.value.status, (302, 403, 404))
            expect(page.frame_locator(".neo-tv-frame").locator(".ucc-tv-wallboard")).to_have_count(0)
            page.go_back()
            expect(page.get_by_role("link", name="DUCC TV", exact=True)).to_have_count(0)
            expect(page.get_by_role("link", name="Routing TV", exact=True)).to_have_count(0)
            page.goto(self.fixture.origin + href)
            expect(page.locator(".ucc-tv-wallboard")).to_have_count(0)

    def test_fullscreen_denial_recovery_and_history(self):
        self.case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.close
        with self.fixture.pw.chromium.launch() as browser:
            page = browser.new_page(service_workers="block")
            self.fixture.login(page, username="drawer-watcher")
            page.goto(self.fixture.origin + "/neosubzero/ucc?tv=1")
            page.evaluate("""() => { document.documentElement.requestFullscreen = () =>
                Promise.reject(new DOMException('Fullscreen denied', 'NotAllowedError')); }""")
            page.get_by_role("link", name="Raiden TV").click()
            active = page.frame_locator(".neo-tv-frame")
            expect(active.locator(".rd-tv")).to_be_visible()
            self.assertIsNone(page.evaluate("document.fullscreenElement"))
            page.evaluate("delete document.documentElement.requestFullscreen")
            active.get_by_role("button", name="Fullscreen", exact=True).click()
            page.wait_for_function("document.fullscreenElement === document.documentElement")
            page.go_back()
            expect(page.locator(".ucc-tv-wallboard")).to_be_visible()
            page.go_forward()
            expect(page.locator(".rd-tv")).to_be_visible()

    def test_target_uses_only_its_existing_in_sort_poll(self):
        inside = self.close - timedelta(minutes=2)
        self.case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = inside
        for engine in ("chromium", "webkit"):
            with self.subTest(engine=engine), getattr(self.fixture.pw, engine).launch() as browser:
                page = browser.new_page(viewport={"width": 1280, "height": 720}, service_workers="block")
                self.fixture.login(page, username="drawer-watcher")
                page.clock.install(time=inside - timedelta(seconds=10))
                page.clock.pause_at(inside)
                page.goto(self.fixture.origin + "/neoraiden?gateway=RFD&tv=1")
                requests = []
                page.on("request", lambda req: requests.append(req.url)
                        if "/neoraiden/state" in req.url or "/ucc/revision" in req.url else None)
                page.get_by_role("link", name="DUCC TV", exact=True).click()
                active = page.frame_locator(".neo-tv-frame")
                if page.evaluate("document.fullscreenEnabled"):
                    page.wait_for_function("Boolean(document.fullscreenElement)")
                active.locator("[data-ucc-tv-exit]").wait_for(state="attached")
                page.wait_for_function("document.querySelector('.neo-tv-frame').contentDocument.readyState === 'complete'")
                page.clock.run_for(32)
                expect(active.locator(".ucc-tv-wallboard")).to_be_visible()
                page.clock.fast_forward(14967)
                self.assertEqual(requests, [])
                with page.expect_response(lambda response: "/ucc/revision" in response.url) as revision:
                    page.clock.fast_forward(1)
                self.assertEqual(revision.value.status, 200)
                self.assertIn("view=tv", revision.value.url)
                self.assertEqual(len(requests), 1)
                active.get_by_role("link", name="Raiden TV", exact=True).click()
                expect(active.locator(".rd-tv")).to_be_visible()
                with page.expect_response(lambda response: "/neoraiden/state" in response.url):
                    page.clock.fast_forward(30000)
                self.assertEqual(len(requests), 2)
                self.assertIn("/neoraiden/state", requests[-1])
