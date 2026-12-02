"""Exercise Dispatcher reassignment and the replacement's own ON on loopback PostgreSQL."""
from threading import Thread
import unittest

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app.extensions import db
from app.models import NeoScorpionFuelAssignment, NeoScorpionFuelWorkState, NeoScorpionFuelingEvent
from tests import test_neoscorpion_segments_postgres as pg


@unittest.skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class AssignmentManagementBrowserTest(unittest.TestCase):
    def exercise(self, engine, before_on):
        case = pg.PhysicalSegmentPostgresTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        assignment, mission = case.assignment, case.mission
        if before_on:
            mission = case.fixture._mission("UPS9100","N492UP",25000,2)
            truck = case.fixture._nightly_truck("START")
            assignment = case.fixture._assignment(mission, truck=truck)
            assignment.assigned_fueler_user_id = case.fueler.id
        new = case.fixture._nightly_truck("REPL")
        db.session.commit()
        aid, mid, replacement = assignment.id, mission.id, new.id
        app = case.fixture.app
        app.config.update(SESSION_COOKIE_SECURE=False, LIVE_SCREEN_REFRESH_INTERVAL_MS=0)
        server = make_server("127.0.0.1",0,app,threaded=True)
        thread = Thread(target=server.serve_forever,daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as pw, getattr(pw,engine).launch() as browser:
                def login(user, width):
                    page = browser.new_page(viewport={"width":width,"height":900},service_workers="block")
                    page.goto(origin+"/login")
                    page.locator("[name=email]").fill(user.email)
                    page.locator("[name=password]").fill("TestPassword123!")
                    page.locator("button[type=submit]").click()
                    page.wait_for_url(lambda url:"/login" not in url)
                    page.evaluate("localStorage.setItem('neoapps.neoscorpion.spear-splash.v1','seen')")
                    return page
                page = login(case.dispatcher, 1440)
                page.goto(origin+"/neoscorpion/fuel-dispatch")
                toggle = page.locator(f'[data-dispatch-mission-id="{mid}"] [data-neoscorpion-dispatch-details]').first
                toggle.click()
                details = page.locator('#'+toggle.get_attribute("aria-controls"))
                details.get_by_text("ASSIGNMENT MANAGEMENT",exact=True).click()
                expect(details.get_by_role("button",name="REASSIGN FUELER")).to_be_visible()
                details.get_by_label("Replacement truck",exact=True).select_option(str(replacement))
                details.get_by_label("I confirm the current truck transferred zero fuel",exact=False).check()
                with page.expect_response(lambda r:r.url.endswith("/reassign-truck") and r.request.method=="POST") as sent:
                    details.get_by_role("button",name="REASSIGN TRUCK",exact=True).click()
                self.assertIn(sent.value.status,(200,302))
                with app.app_context():
                    current = db.session.get(NeoScorpionFuelAssignment,aid)
                    self.assertEqual(current.assigned_truck_id,replacement)
                    wid = current.active_work_state_id
                    self.assertIsNone(db.session.get(NeoScorpionFuelWorkState,wid).manual_on_at_utc)
                    self.assertEqual(NeoScorpionFuelingEvent.query.count(),0)
                fueler = login(case.fueler,390)
                fueler.goto(origin+"/neoscorpion/fueler")
                card = fueler.locator(f'[data-fuel-assignment-id="{aid}"][data-physical-work-id="{wid}"]').first
                on = card.get_by_role("button",name="TRUCK ON",exact=True)
                expect(on).to_be_enabled()
                with fueler.expect_response(lambda r:r.request.method=="POST" and r.url.endswith(f"/assignments/{aid}/on")) as saved:
                    on.click()
                self.assertIn(saved.value.status,(200,302))
                with app.app_context():
                    work = db.session.get(NeoScorpionFuelWorkState,wid)
                    self.assertEqual(work.manual_on_truck_id,replacement)
                    self.assertEqual(NeoScorpionFuelingEvent.query.count(),0)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_chromium_after_truck_on(self):
        self.exercise("chromium",False)

    def test_webkit_before_truck_on(self):
        self.exercise("webkit",True)
