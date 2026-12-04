"""Exercise the MotherBrain mission form in touch-enabled mobile viewports."""
from unittest import TestCase, skipUnless

from playwright.sync_api import expect

from app.extensions import db
from app.models import SortDateMission, SortDateParkingAssignment
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class MotherBrainMissionScrollTest(TestCase):
    def test_contextual_feedback_on_canonical_and_rain_mission_forms(self):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        for engine, width, url, flight, success in (
            (case.fixture.pw.chromium, 1440,
             f"/motherbrain/operations/{case.operation_id}/missions/new", "UPS8571", "Manual mission created."),
            (case.fixture.pw.webkit, 390, "/neorain/outbound/missions/new", "UPS8572", "One-off flight saved."),
        ):
            with self.subTest(engine=engine.name), engine.launch() as browser:
                page = browser.new_page(viewport={"width": width, "height": 900}, has_touch=width < 500)
                page.clock.install(time=case.inside)
                case.fixture.login(page)
                page.goto(case.fixture.origin + url)
                form = page.locator(".operation-form")
                for name, value in {
                    "flight_number": flight, "origin": "RFD", "destination": "SDF",
                    "assigned_tail_number": "N491UP", "planned_time_local_hour": "01",
                    "planned_time_local_minute": "20", "pure_pull_time_local_hour": "01",
                }.items():
                    form.locator(f'[name="{name}"]').fill(value)
                save = form.get_by_role("button", name="CREATE", exact=True)
                with page.expect_navigation() as validation:
                    save.click()
                self.assertEqual(validation.value.status, 400)
                hour = form.locator('[name="pure_pull_time_local_hour"]')
                minute = form.locator('[name="pure_pull_time_local_minute"]')
                error = form.locator("#pure_pull_time_local-error")
                expect(error).to_contain_text("Pure pull time")
                expect(error).to_have_css("color", "rgb(255, 176, 184)")
                expect(minute).to_be_focused()
                expect(hour).to_have_value("01")
                expect(form.locator('[name="flight_number"]')).to_have_value(flight)
                expect(form.locator('[name="assigned_tail_number"]')).to_have_value("N491UP")
                self.assertGreaterEqual(error.bounding_box()["y"], minute.bounding_box()["y"] + minute.bounding_box()["height"])
                minute.fill("25")
                with page.expect_navigation():
                    save.click()
                expect(page.get_by_text(success, exact=True)).to_have_css("color", "rgb(162, 242, 196)")
                with case.app.app_context():
                    mission = SortDateMission.query.filter_by(
                        sort_date_operation_id=case.operation_id, flight_number=flight).one()
                    self.assertEqual(mission.pure_pull_time_local.strftime("%H:%M"), "01:25")
                    mission_id = mission.id
                if engine.name == "webkit":
                    page.goto(case.fixture.origin + f"/neorain/outbound/missions/{mission_id}/edit")
                    draft = form.locator('[name="destination"]')
                    draft.fill("BNA")
                    with case.app.app_context():
                        mission = db.session.get(SortDateMission, mission_id)
                        mission.destination = "EWR"
                        db.session.commit()
                    with page.expect_navigation() as stale:
                        form.get_by_role("button", name="SAVE", exact=True).click()
                    self.assertEqual(stale.value.status, 409)
                    expect(form.get_by_role("alert")).to_contain_text("Mission changed")
                    expect(draft).to_have_value("BNA")
                    expect(form.get_by_role("button", name="OVERWRITE WITH MINE")).to_have_count(0)
                    with case.app.app_context():
                        self.assertEqual(db.session.get(SortDateMission, mission_id).destination, "EWR")

    def test_create_and_edit_both_directions_on_mobile(self):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        fixture = case.fixture
        base = f"/motherbrain/operations/{case.operation_id}"
        viewports = [(320, 568), (375, 667), (390, 844), (430, 932), (844, 390)]
        for browser_index, engine in enumerate((fixture.pw.chromium, fixture.pw.webkit)):
            with engine.launch() as browser:
                for size_index, (width, height) in enumerate(viewports):
                    with self.subTest(engine=engine.name, width=width, height=height):
                        page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True,
                                                has_touch=True, service_workers="block")
                        try:
                            page.set_default_timeout(8000)
                            page.clock.install(time=case.inside)
                            fixture.login(page)
                            cdp = page.context.new_cdp_session(page) if engine.name == "chromium" else None
                            for direction_index, direction in enumerate(("arrival", "departure")):
                                flight = f"UPS{8300 + 100 * browser_index + 2 * size_index + direction_index}"
                                self.exercise_form(page, cdp, fixture.origin, base, direction, flight)
                                with case.app.app_context():
                                    mission = SortDateMission.query.filter_by(
                                        sort_date_operation_id=case.operation_id, flight_number=flight).one()
                                    self.assertEqual((mission.mission_type, mission.wave), (direction, "2"))
                                    if direction == "departure":
                                        parking = SortDateParkingAssignment.query.filter_by(
                                            sort_date_operation_id=case.operation_id, tail_number="N491UP").one()
                                        self.assertEqual(parking.position_code, "D08")
                        finally:
                            page.context.close()

    def exercise_form(self, page, cdp, origin, base, direction, flight):
        new_url = origin + f"{base}/missions/new?mission_type={direction}"
        page.goto(new_url)
        self.reach_actions(page, cdp, "CREATE")
        form = page.locator(".operation-form")
        for name, value in {
            "flight_number": flight,
            "origin": " ",
            "destination": "RFD" if direction == "arrival" else "SDF",
            "assigned_tail_number": "N491UP",
            "planned_time_local_hour": "01",
            "planned_time_local_minute": "20",
            "timezone": "America/Chicago",
        }.items():
            form.locator(f'[name="{name}"]').fill(value)
        if direction == "departure":
            form.locator('[name="parking_position"]').select_option("D08")
        with page.expect_navigation() as validation:
            form.get_by_role("button", name="CREATE", exact=True).click()
        self.assertEqual(validation.value.status, 400)
        expect(form.locator('[name="flight_number"]')).to_have_value(flight)
        if direction == "departure":
            expect(form.locator('[name="parking_position"]')).to_have_value("D08")

        form.locator('[name="origin"]').fill("SDF" if direction == "arrival" else "RFD")
        timezone = form.locator('[name="timezone"]')
        timezone.fill("America/Chicago")
        expect(timezone).to_be_focused()
        # Use a shorter viewport while focus is in the text field, as when the
        # keyboard leaves less room for the form.
        viewport = page.viewport_size
        page.set_viewport_size({**viewport, "height": max(250, viewport["height"] - 200)})
        self.reach_actions(page, cdp, "CREATE")
        page.set_viewport_size(viewport)
        self.reach_actions(page, cdp, "CREATE")
        with page.expect_navigation():
            form.get_by_role("button", name="CREATE", exact=True).click()

        detail_url = page.url
        self.assertRegex(detail_url, rf"{base}/missions/\d+$")
        page.goto(detail_url + "/edit")
        self.reach_actions(page, cdp, "SAVE")
        form.locator('[name="wave"]').select_option("2")
        self.reach_actions(page, cdp, "SAVE")
        with page.expect_navigation():
            form.get_by_role("button", name="SAVE", exact=True).click()
        expect(page).to_have_url(detail_url)

    def reach_actions(self, page, cdp, action):
        self.assertTrue(page.evaluate("""() =>
            document.documentElement.scrollWidth === document.documentElement.clientWidth &&
            document.querySelector('.operation-form').scrollWidth <=
                document.querySelector('.operation-form').clientWidth
        """))
        actions = page.get_by_role("button", name=action, exact=True)
        back = page.get_by_role("link", name="BACK TO OPERATION", exact=True)
        # Successful hit testing ensures the fixed navigation is clear, and
        # Playwright never scrolls either control into view for these checks.
        hit_test = """el => {
            const r = el.getBoundingClientRect();
            return r.top >= 0 && r.bottom <= visualViewport.height &&
                el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
        }"""
        for _ in range(16):
            if actions.evaluate(hit_test) and back.evaluate(hit_test):
                return
            self.scroll_down(page, cdp)
        self.fail(f"{action} and BACK were unreachable in {page.viewport_size} at scrollY={page.evaluate('scrollY')}")

    def scroll_down(self, page, cdp):
        width = page.evaluate("innerWidth")
        height = page.evaluate("visualViewport.height")
        x = round(width / 2)
        if cdp:
            start, finish = round(height * .73), round(height * .36)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": start}]})
            for step in range(1, 9):
                y = round(start + (finish - start) * step / 8)
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y}]})
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        else:
            # Playwright exposes touch taps in mobile WebKit. PageDown
            # tests native scrolling without a DOM scroll or locator assist.
            page.keyboard.press("PageDown")
        page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
