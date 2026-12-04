"""The main board saves one master row and updates its current mission."""
import unittest
from unittest import skipUnless
from datetime import date, datetime, time

from playwright.sync_api import expect
from app.extensions import db
from app.models import MasterFlightSchedule, SortDateMission, SortDateOperation
from app.services.access_control import ensure_default_gateway_and_nodes
from tests.browser import test_mobile_drawer as fixture
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


class MasterControlsBrowserTest(unittest.TestCase):
    @skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
    def test_standalone_master_schedule_feedback_and_conflict(self):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        path = "/motherbrain/master-schedule"
        for engine, width, flight in (("chromium", 1440, "UPS921"), ("webkit", 390, "UPS922")):
            with self.subTest(engine=engine), getattr(case.fixture.pw, engine).launch() as browser:
                page = browser.new_page(viewport={"width": width, "height": 850}, has_touch=width == 390)
                case.fixture.login(page)
                case.fixture.ready(page, path + "/new")
                form = page.locator(".master-schedule-single-form")
                for key, value in (("flight_number", flight), ("destination", "SDF"),
                                   ("planned_time_local_hour", "01"), ("planned_time_local_minute", "32")):
                    form.locator(f'[name="row_0_{key}"]').fill(value)
                monday = form.locator('[value="monday"]')
                monday.check()
                save = form.get_by_role("button", name="Save departure")
                with page.expect_navigation() as rejected:
                    save.click()
                self.assertEqual(rejected.value.status, 400)
                ac_type = form.locator('[name="row_0_aircraft_type"]')
                error = form.locator('[name="row_0_aircraft_type"] + .form-feedback-field')
                expect(error).to_have_css("color", "rgb(255, 176, 184)")
                expect(ac_type).to_be_focused()
                self.assertGreaterEqual(error.bounding_box()["y"], ac_type.bounding_box()["y"] + ac_type.bounding_box()["height"])
                expect(monday).to_be_checked()
                expect(form.locator('[name="row_0_planned_time_local_minute"]')).to_have_value("32")
                ac_type.select_option("757")
                with page.expect_navigation():
                    save.click()
                expect(page.get_by_text("1 master flight schedule row(s) created.", exact=True)).to_have_css(
                    "color", "rgb(162, 242, 196)"
                )
                with case.app.app_context():
                    master_id = MasterFlightSchedule.query.filter_by(flight_number=flight).one().id
                case.fixture.ready(page, f"{path}/{master_id}/edit")
                destination = form.locator('[name="row_0_destination"]')
                destination.fill("BNA")
                with case.app.app_context():
                    record = db.session.get(MasterFlightSchedule, master_id)
                    record.destination = "EWR"
                    db.session.commit()
                with page.expect_navigation() as stale:
                    save.click()
                self.assertEqual(stale.value.status, 409)
                expect(form.get_by_role("alert")).to_contain_text("changed")
                expect(destination).to_have_value("BNA")

                case.fixture.ready(page, path + "/bulk-edit")
                bulk = page.locator(".master-schedule-bulk-form")
                row = bulk.locator(f'tr:has(input[name$="_id"][value="{master_id}"])')
                minute = row.locator('[name$="_planned_time_local_minute"]')
                minute.fill("")
                row.locator('[name$="_destination"]').fill("BNA")
                with page.expect_navigation() as invalid:
                    bulk.get_by_role("button", name="Save rows").click()
                self.assertEqual(invalid.value.status, 400)
                expect(row.locator('[name$="_planned_time_local_minute"] + .form-feedback-field')).to_have_css(
                    "color", "rgb(255, 176, 184)"
                )
                expect(minute).to_be_focused()
                expect(row.locator('[name$="_destination"]')).to_have_value("BNA")
                minute.fill("32")
                with page.expect_navigation():
                    bulk.get_by_role("button", name="Save rows").click()
                expect(page.get_by_text("Master schedule saved:", exact=False)).to_have_css("color", "rgb(162, 242, 196)")

    def test_weekdays_and_active_control(self):
        env = fixture.MobileDrawerBrowserTest
        for engine, width in (("chromium", 1440), ("webkit", 390)):
            with self.subTest(engine=engine):
                env.setUpClass()
                try:
                    env.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(2026, 11, 23, 22)
                    with env.app.app_context():
                        gateway = ensure_default_gateway_and_nodes()
                        op = SortDateOperation(gateway_id=gateway.id, gateway_code="RFD", sort_date=date(2026, 11, 23), sort_name="night")
                        master = MasterFlightSchedule(gateway_id=gateway.id, gateway_code="RFD", sort_name="night",
                            mission_type="departure", flight_number="UPS901", aircraft_type="757", origin="RFD",
                            destination="EWR", active_days="tuesday", active=True, planned_time_local=time(1))
                        db.session.add_all([op, master])
                        db.session.commit()
                    browser = getattr(env.pw, engine).launch()
                    try:
                        page = browser.new_page(viewport={"width": width, "height": 850})
                        env().login(page)
                        env().ready(page, "/motherbrain/master-schedule")
                        row = page.locator("#master-departures tbody tr").first
                        monday = row.get_by_role("checkbox", name="Monday")
                        tuesday = row.get_by_role("checkbox", name="Tuesday")
                        expect(tuesday).to_be_checked()
                        expect(monday).not_to_be_checked()
                        with page.expect_response(lambda r: r.request.method == "POST" and "/master-schedule" in r.url) as saved:
                            monday.check()
                        self.assertEqual(saved.value.status, 200)
                        with env.app.app_context():
                            mission_id = SortDateMission.query.filter_by(flight_number="UPS901").one().id
                        toggle = row.locator(".master-active-control")
                        for active in (False, True):
                            with page.expect_response(lambda r: "/toggle-active" in r.url) as changed:
                                toggle.click()
                            self.assertEqual(changed.value.status, 200)
                            expect(toggle).to_have_text("Active" if active else "Inactive")
                            with env.app.app_context():
                                mission = db.session.get(SortDateMission, mission_id)
                                self.assertEqual(mission.departure_status, "scheduled" if active else "cancelled")
                        page.reload()
                        expect(monday).to_be_checked()
                        expect(tuesday).to_be_checked()
                        bounds = row.evaluate("""el => [...el.querySelectorAll('.master-weekdays label, .master-active-control, .master-cell-actions button')]
                            .map(c => c.getBoundingClientRect()).every(r => r.width > 0 && r.left >= 0 && r.right <= innerWidth + 1)""")
                        self.assertTrue(bounds, "Every weekday, Active and Delete must fit on screen")
                        page.screenshot(path=str(env.evidence / f"master-weekdays-{engine}.png"))
                    finally:
                        browser.close()
                finally:
                    env.tearDownClass()
