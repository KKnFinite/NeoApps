"""Exercise both planning directions and the confirmation using real browser engines."""
from pathlib import Path
from unittest import TestCase, skipUnless

from playwright.sync_api import expect

from app.extensions import db
from app.models import SortDateMission, SortDateOperation
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class MissionRemovalBrowserTest(TestCase):
    def test_desktop_and_mobile_delete_only_the_confirmed_mission(self):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        fixture = case.fixture
        evidence = Path("instance/browser-evidence/issue130")
        evidence.mkdir(parents=True, exist_ok=True)
        for engine, mobile in ((fixture.pw.chromium,False), (fixture.pw.webkit,True)):
            with self.subTest(engine=engine.name), engine.launch() as browser:
                device = fixture.pw.devices["iPhone 13"] if mobile else {"viewport":{"width":1440,"height":900}}
                page = browser.new_page(**device, service_workers="block")
                page.clock.install(time=case.inside)
                fixture.login(page)
                for index, direction in enumerate(("arrival","departure")):
                    flight = "UPS" + str(7200 + index + 2*int(mobile))
                    tail = "N491UP"
                    with case.app.app_context():
                        op = db.session.get(SortDateOperation, case.operation_id)
                        mission = SortDateMission(sort_date_operation=op, sort_date=op.sort_date,
                            gateway_code="RFD", sort_name="night", mission_type=direction, mission_source="master",
                            flight_number=flight, assigned_tail_number=tail, origin="SDF" if index==0 else "RFD",
                            destination="RFD" if index==0 else "SDF", planned_datetime_utc=case.inside.replace(tzinfo=None))
                        db.session.add(mission)
                        db.session.commit()
                        mid, day = mission.id, str(op.sort_date)
                    path = f"/motherbrain/operations/{case.operation_id}/alp/{direction}"
                    fixture.ready(page,path)
                    action = page.get_by_role("link", name=f"Delete {direction} {flight}",exact=True)
                    expect(action).to_be_visible()
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    action.click()
                    expect(page.get_by_role("heading",name="Delete mission from this Sort?")).to_be_visible()
                    for value in (direction.title(),flight,tail,"SDF","RFD",day,"Night Sort",f"Mission #{mid}"):
                        expect(page.locator("main")).to_contain_text(value)
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    missing_token = page.request.post(page.url, form={
                        "confirm_mission_id": str(mid),
                        "expected_version": page.locator('input[name="expected_version"]').input_value(),
                    })
                    self.assertEqual(missing_token.status, 400)
                    self.assertEqual(missing_token.headers.get("x-neoapps-csrf-rejected"), "1")
                    page.screenshot(path=str(evidence/f"{engine.name}-{direction}.png"))
                    page.locator("input[name=expected_version]").evaluate("input => input.value = 'stale-mission'")
                    with page.expect_navigation(wait_until="load") as rejected:
                        page.get_by_role("button", name="Confirm deletion").click()
                    self.assertEqual(rejected.value.status, 409)
                    expect(page.locator("main [data-feedback-state=error]")).to_have_css(
                        "color", "rgb(255, 176, 184)")
                    expect(page.locator("main")).to_contain_text(flight)
                    page.get_by_role("link",name="Back to planning").click()
                    expect(action).to_be_visible()
                    action.click()
                    page.get_by_role("button",name="Confirm deletion").click()
                    expect(page).to_have_url(fixture.origin+path)
                    expect(action).to_have_count(0)
                    expect(page.get_by_text(f"{flight} removed from this Sort.", exact=True)).to_have_css(
                        "color", "rgb(162, 242, 196)")
                    with case.app.app_context():
                        self.assertIsNone(db.session.get(SortDateMission,mid))
                        self.assertEqual(db.session.get(SortDateOperation,case.operation_id).mission_removals[-1]["mission_id"],mid)
