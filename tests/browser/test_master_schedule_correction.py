from datetime import time
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.extensions import db
from app.models import MasterFlightSchedule, NeoScorpionFuelAssignment, SortDateGoogleMissionLink, SortDateMission, SortDateOperation
from app.services.google_motherbrain_live_missions import apply_google_motherbrain_live_mission_batch
from app.services.neoermac_publication_fence import bind_coordinator, install, stamp_expression
from app.services.sort_date_operations import sync_sort_operation_with_master
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@pytest.mark.skipif(not pg.URI, reason="Requires disposable loopback PostgreSQL")
@pytest.mark.parametrize("engine,width", [("chromium", 1440), ("webkit", 390)])
def test_save_both_renumbers_on_active_sort_board(engine, width):
    case = pg.FuelEntryBrowserTest()
    try:
        case.setUp()
        with case.app.app_context():
            case.app.config.update(NEOERMAC_COORDINATED_PILOT=False,
                                   NEOERMAC_SNAPSHOT_PILOT_DIR=None,
                                   NEOERMAC_PILOT_COORDINATED_WRITES=False)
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
            gateway_id = operation.gateway_id
            role = f"canonical_guard_{uuid4().hex}"
            engine_pg = db.engine
            db.session.remove()
            with engine_pg.begin() as connection:
                connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
                install(connection)
                bind_coordinator(connection, role)

            def drop_role():
                with engine_pg.begin() as connection:
                    connection.exec_driver_sql(f"DROP ROLE {role}")

            case.addCleanup(drop_role)
            operation = db.session.get(SortDateOperation, case.operation_id)
            google_row = dict(sheet_row=33, flight_number="GXA0674", destination="MCI",
                              planned_time="03:38", effective_tail="N989CM")
            imported = apply_google_motherbrain_live_mission_batch(operation, "departure", [google_row])["results"][0]
            assert imported["created"]
            source_id = imported["mission_id"]
            # A real assignment on the Google ID must remain attached there.
            if engine == "webkit":
                db.session.add(NeoScorpionFuelAssignment(sort_date_operation_id=operation.id, sort_date_mission_id=source_id))
            db.session.commit()
            stamp = stamp_expression(gateway_id, case.operation_id)
            with engine_pg.connect() as connection:
                original_stamp = connection.scalar(stamp.select())

            # A SQL writer, with the same bound identity privileges, still fails
            # at COMMIT if it never acknowledges the handoff or canonical path.
            with pytest.raises(DBAPIError, match="without a handoff or canonical fallback"):
                with engine_pg.begin() as connection:
                    connection.execute(text(
                        "UPDATE master_flight_schedules SET active=false WHERE flight_number='UPS0674'"
                    ))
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
            assert db.session.get(SortDateMission, mission_ids["UPS0673"]).flight_number == "GXA0673"
            surviving = SortDateMission.query.filter_by(sort_date_operation_id=case.operation_id, flight_number="GXA0674").one()
            assert surviving.id == (source_id if engine == "webkit" else mission_ids["UPS0674"])
            assert surviving.assigned_tail_number == "N989CM"
            assert surviving.master_flight_schedule.id == MasterFlightSchedule.query.filter_by(flight_number="GXA0674").one().id
            assert surviving.master_template["reconciled_missions"][-1]["retained_id"] == surviving.id
            assert db.session.get(SortDateGoogleMissionLink, imported["correlation_id"]).sort_date_mission_id == surviving.id
            if engine == "webkit":
                assert NeoScorpionFuelAssignment.query.filter_by(sort_date_mission_id=source_id).count() == 1
            stale = apply_google_motherbrain_live_mission_batch(db.session.get(SortDateOperation, case.operation_id),
                "departure", [{**google_row, "flight_number":"UPS0674"}])
            assert stale["results"][0]["status"] == "skipped"
            assert not SortDateMission.query.filter_by(sort_date_operation_id=case.operation_id, flight_number="UPS0674").count()
            assert db.session.scalar(stamp.select()) != original_stamp
            assert MasterFlightSchedule.query.filter_by(flight_number="GXA0674").one().active
    finally:
        case.doCleanups()
