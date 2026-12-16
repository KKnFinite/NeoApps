"""Two signed-in pages on a loopback PostgreSQL Sort, with real routing clients."""
import os
from pathlib import Path
from threading import Thread
from unittest import TestCase, skipUnless
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app.extensions import db
from app.models import LiveScreenRefreshSetting, User
from app.services.live_refresh_guard import reset_live_refresh_guard_for_testing
from tests import test_neosektor_fill_west as west
from tests import test_neosektor_stop_sign_postgres as pg


@skipUnless(pg.URI, "Requires isolated loopback PostgreSQL")
class FillWestBrowserTest(TestCase):
    def test_live_driver_and_conductor(self):
        class Fixture(pg.StopSignPostgresTest):
            arrival = west.FillWestTest.arrival
            prepare = west.FillWestTest.prepare

        case = Fixture()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.prepare()
        app = case.fixture.app
        app.config.update(SESSION_COOKIE_SECURE=False, TEST_LIVE_REFRESH_RATE_LIMIT_ENABLED=True)
        db.session.add(LiveScreenRefreshSetting(gateway_id=case.gateway.id,
                       screen_key="neosektor.driver_routing", interval_seconds=5))
        db.session.commit()
        email = User.query.filter_by(username="sektor_simulator_user").one().email
        now = app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"].replace(tzinfo=ZoneInfo("America/Chicago"))
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(5)))
        self.addCleanup(reset_live_refresh_guard_for_testing)
        origin = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as pw:
            for engine in ("chromium", "webkit"):
                with self.subTest(engine=engine), getattr(pw, engine).launch() as browser:
                    reset_live_refresh_guard_for_testing()
                    with browser.new_context(service_workers="block", has_touch=True,
                                             viewport={"width": 1440, "height": 900}) as ctx:
                        ctx.clock.install(time=now)
                        conductor = ctx.new_page()
                        errors = []
                        conductor.on("pageerror", lambda e: errors.append(str(e)))
                        conductor.goto(origin + "/login")
                        conductor.locator("[name=email]").fill(email)
                        conductor.locator("[name=password]").fill("TestPassword123!")
                        conductor.locator("button[type=submit]").click()
                        conductor.wait_for_url(lambda url: "/login" not in url)
                        url = origin + "/neosektor/tunnel-conductor"
                        conductor.goto(url)
                        control = conductor.locator("[data-discharge-fill-west]")
                        expect(control).not_to_be_checked()
                        driver = ctx.new_page()
                        driver.on("pageerror", lambda e: errors.append(str(e)))
                        driver.goto(origin + "/neosektor/driver-routing")
                        first = driver.locator('[data-driver-wave="first"]').first
                        second = driver.locator('[data-driver-wave="second"]').first
                        expect(first).to_have_attribute("data-direction", "east")
                        requests = []
                        driver.on("request", lambda r: requests.append(r.url) if r.resource_type in ("xhr","fetch") else None)

                        def toggle(*, touch=False):
                            with conductor.expect_response("**/tunnel-conductor/discharge-controls") as save:
                                if touch:
                                    control.tap()
                                else:
                                    control.click()
                            self.assertEqual(save.value.status, 200)
                            expect(control).to_be_enabled()

                        toggle()
                        for wave in (first, second):
                            expect(wave).to_have_attribute("data-direction", "west", timeout=12000)
                        conductor.goto(origin + "/neosektor")
                        conductor.goto(url)
                        conductor.reload()
                        expect(control).to_be_checked()
                        for width in (1440, 390, 320):
                            conductor.set_viewport_size({"width": width, "height": 844})
                            row = conductor.locator(".tunnel-back-pickup-row")
                            row.scroll_into_view_if_needed()
                            self.assertTrue(row.evaluate("""e=>{
                              const boxes=[...e.querySelectorAll('label')].map(x=>x.getBoundingClientRect());
                              return document.documentElement.scrollWidth <= innerWidth && boxes.length===4 &&
                                boxes.every((a,i)=>a.left>=0 && a.right<=innerWidth && a.height>=44 &&
                                boxes.slice(i+1).every(b=>a.right<=b.left || a.bottom<=b.top));
                            }"""), (engine, width))
                            if os.getenv("SEKTOR_CAPTURE"):
                                row.screenshot(path=str(Path("instance") / f"west-{engine}-{width}.png"))
                        driver.set_viewport_size({"width": 390, "height": 844})
                        driver.evaluate("""() => {
                            window.setHidden = v => {
                                Object.defineProperty(document,'hidden',{configurable:true,value:v});
                                document.dispatchEvent(new Event('visibilitychange'));
                            };
                            setHidden(true);
                        }""")
                        requests.clear()
                        toggle(touch=True)
                        # Let the real server's 5 s cadence guard expire as well as
                        # the browser's interval. Advancing only JS would force a 429.
                        driver.wait_for_timeout(6200)
                        self.assertEqual(requests, [])
                        driver.evaluate("setHidden(false);setHidden(false)")
                        for wave in (first, second):
                            expect(wave).to_have_attribute("data-direction", "east", timeout=8000)
                        self.assertEqual(len([r for r in requests if "/driver-routing/state" in r]), 1)
                        self.assertFalse(driver.evaluate("document.documentElement.scrollWidth > innerWidth"))
                        self.assertEqual(errors, [])
