"""The actual Add Departure entry path in Chromium and mobile WebKit."""
from datetime import date, timedelta
from unittest import TestCase, skipUnless
from zoneinfo import ZoneInfo

from playwright.sync_api import expect

from app.extensions import db
from app.models import Gateway, LiveScreenRefreshSetting, SortDateMission, SortDateOperation, SortDateParkingAssignment, User
from tests.browser import test_mobile_drawer as fixtures
from tests.test_motherbrain_block_out_authority_postgres import URI, postgres_setup
from tests.test_neorain_sort_refresh import configure_sort_window


@skipUnless(URI, "Requires disposable PostgreSQL")
class DepartureParkingBrowserTest(TestCase):
    def test_add_departure_parking_in_desktop_chromium_and_mobile_webkit(self):
        env = fixtures.MobileDrawerBrowserTest
        postgres_setup(self, fixtures, env.setUpClass)
        self.addCleanup(env.tearDownClass)
        env.app.config["LIVE_SCREEN_REFRESH_INTERVAL_MS"] = 5000
        with env.app.app_context():
            gateway = Gateway.query.filter_by(code="RFD").one()
            administrator = User.query.filter_by(username="drawer-admin").one()
            sort_date = date(2026, 11, 25)
            _, opening = configure_sort_window(gateway, sort_date)
            inside = opening.replace(tzinfo=ZoneInfo("America/Chicago")) + timedelta(minutes=15)
            env.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = inside
            operation = SortDateOperation(
                generated_by_user_id=administrator.id, gateway_id=gateway.id, gateway_code="RFD",
                sort_date=sort_date, sort_name="night", window_minutes=60,
            )
            db.session.add_all((operation, LiveScreenRefreshSetting(
                gateway_id=gateway.id, screen_key="neoraiden.index", interval_seconds=15,
            )))
            db.session.commit()
            operation_id = operation.id

        for engine, mobile, flight, tail, parking in (
            (env.pw.chromium, False, "UPS8701", "N491UP", "D08"),
            (env.pw.webkit, True, "UPS8702", "N492UP", "D09"),
        ):
            with self.subTest(engine=engine.name):
                browser = engine.launch()
                try:
                    options = env.pw.devices["iPhone 13"] if mobile else {"viewport": {"width": 1440, "height": 900}}
                    context = browser.new_context(**options, service_workers="block")
                    page = context.new_page()
                    page.clock.install(time=inside)
                    env().login(page)
                    if not mobile:
                        raiden = context.new_page()
                        raiden.clock.install(time=inside)
                        raiden.clock.pause_at(inside + timedelta(seconds=1))
                        env().ready(raiden, f"/neoraiden?gateway=RFD&operation_id={operation_id}")
                        expect(raiden.locator("[data-mission-group=departures]")).not_to_contain_text(flight)
                    env().ready(page, f"/motherbrain/operations/{operation_id}/alp/departure")
                    page.get_by_role("link", name="Add Departure").click()
                    parking_input = page.get_by_label("Parking Position", exact=False)
                    expect(parking_input).to_be_visible()
                    self.assertTrue(parking_input.evaluate("""select => select.closest('label').previousElementSibling
                        .querySelector('[name=assigned_tail_number]') !== null"""))
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    page.locator('[name="mission_type"]').select_option("arrival")
                    expect(parking_input).to_be_hidden()
                    page.locator('[name="mission_type"]').select_option("departure")
                    expect(parking_input).to_be_visible()
                    page.locator('[name="flight_number"]').fill(flight)
                    page.locator('[name="origin"]').fill("RFD")
                    page.locator('[name="destination"]').fill("SDF")
                    page.locator('[name="planned_time_local_hour"]').fill("02")
                    page.locator('[name="planned_time_local_minute"]').fill("10")
                    parking_input.select_option(parking)
                    page.get_by_role("button", name="CREATE", exact=True).click()
                    expect(page.get_by_text("Enter an assigned tail number before selecting parking.")).to_be_visible()
                    expect(parking_input).to_have_value(parking)
                    expect(page.locator('[name="flight_number"]')).to_have_value(flight)
                    page.locator('[name="assigned_tail_number"]').fill(tail)
                    page.get_by_role("button", name="CREATE", exact=True).click()
                    expect(page.get_by_text(f"{tail} parked at {parking}.", exact=False)).to_be_visible()
                    with env.app.app_context():
                        mission = SortDateMission.query.filter_by(flight_number=flight).one()
                        assignment = SortDateParkingAssignment.query.filter_by(
                            sort_date_operation_id=mission.sort_date_operation_id, tail_number=mission.assigned_tail_number,
                        ).one()
                        self.assertEqual((mission.destination, assignment.position_code), ("SDF", parking))
                    if not mobile:
                        with raiden.expect_response(lambda response: "/neoraiden/state" in response.url, timeout=10000) as refreshed:
                            raiden.bring_to_front()
                            raiden.clock.fast_forward(15000)
                        self.assertEqual(refreshed.value.status, 200)
                        self.assertEqual(refreshed.value.request.headers["x-raiden-automatic"], "1")
                        departures = raiden.locator("[data-mission-group=departures]")
                        expect(departures).to_contain_text(flight)
                        expect(departures).to_contain_text(parking)
                finally:
                    browser.close()
