from datetime import time

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import MasterFlightSchedule, SortDateMission, SortDateOperation
from app.services.sort_date_operations import sync_sort_operation_with_master
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@pytest.mark.skipif(not pg.URI, reason="Requires disposable loopback PostgreSQL")
@pytest.mark.parametrize("engine,width", [("chromium", 1440), ("webkit", 390)])
def test_save_both_renumbers_on_active_sort_board(engine, width):
    case = pg.FuelEntryBrowserTest()
    try:
        case.setUp()
        with case.app.app_context():
            operation = db.session.get(SortDateOperation, case.operation_id)
            for direction, number, origin, dest, planned in (
                ("arrival", "UPS0673", "MCI", "RFD", time(23,15)),
                ("departure", "UPS0674", "RFD", "MCI", time(3,38)),
            ):
                db.session.add(MasterFlightSchedule(gateway_id=operation.gateway_id, gateway_code="RFD",
                    sort_name="night", mission_type=direction, flight_number=number, aircraft_type="757",
                    origin=origin, destination=dest, active_days=operation.sort_date.strftime("%A").lower(),
                    planned_time_local=planned))
            sync_sort_operation_with_master(operation)
            db.session.commit()
            mission_ids = {m.flight_number: m.id for m in operation.missions}
        with getattr(case.fixture.pw, engine).launch() as browser:
            page = browser.new_page(viewport={"width":width,"height":860}, is_mobile=width<500, has_touch=width<500)
            case.fixture.login(page)
            case.fixture.ready(page, "/motherbrain/master-schedule")
            for board, before, after in (("arrivals","UPS0673","GXA0673"),("departures","UPS0674","GXA0674")):
                field = page.locator(f'#master-{board} input[value="{before}"]')
                field.fill(after)
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/master-schedule")) as saved:
                page.locator("[data-master-save]").click()
            assert saved.value.status == 200
            expect(page.locator("[data-master-status]")).to_have_text("Saved")
            page.reload()
            for board, number in (("arrivals","GXA0673"),("departures","GXA0674")):
                expect(page.locator(f'#master-{board} input[value="{number}"]')).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        with case.app.app_context():
            for before, after in (("UPS0673","GXA0673"),("UPS0674","GXA0674")):
                assert db.session.get(SortDateMission, mission_ids[before]).flight_number == after
    finally:
        case.doCleanups()
