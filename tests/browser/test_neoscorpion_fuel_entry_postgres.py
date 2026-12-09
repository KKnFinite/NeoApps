"""Fuel Entry reconciliation against the real routes and disposable PostgreSQL."""
import os
from datetime import date, datetime, timedelta
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from playwright.sync_api import expect
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.extensions import db
from app.models import (
    Gateway, NeoScorpionFuelAssignment, NeoScorpionFuelTankState,
    NeoScorpionFuelTruck, NeoScorpionFuelWorkState, NeoScorpionFuelingEvent,
    NeoScorpionSortFueler, NeoScorpionSortTruck, SortDateMission,
    SortDateOperation, SortDateParkingAssignment, User,
)
from tests.browser import test_mobile_drawer as fixtures
from tests.browser.neoscorpion_helpers import wait_for_fuel_saved
from tests.test_neorain_sort_refresh import configure_sort_window

URI = os.environ.get("NEOSTAFFING_TEST_POSTGRES_URL")
SCORPION = "/neoscorpion"


@skipUnless(URI, "Requires disposable local PostgreSQL")
class FuelEntryBrowserTest(TestCase):
    def test_mobile_dispatch_opens_existing_fueler_editor(self):
        dispatcher, mobile = self.open_browser(self.fixture.pw.webkit, mobile=True)
        mission_id, assignment_id = self.prepare_assignment(dispatcher, manual=True)
        path = f"{SCORPION}/fuel-dispatch/fueler-data/{assignment_id}"
        self.fixture.ready(mobile, f"{SCORPION}/fuel-dispatch")
        row = mobile.locator(f'[data-dispatch-mission-id="{mission_id}"]')
        row.locator("[data-neoscorpion-mobile-details]").tap()
        action = mobile.get_by_role("button", name="Open Fueler Data Screen")
        expect(action).to_have_attribute("data-fuel-data-open", path)
        action.tap()
        dialog = mobile.locator("[data-fuel-data-dialog]")
        card = dialog.locator("[data-fuel-data-card]")
        select = dialog.locator('[name="remaining_right"]')
        expect(select).to_be_editable()
        select.fill("6.25")
        with mobile.expect_response(lambda response: urlsplit(response.url).path == path and response.request.method == "POST") as receipt:
            card.get_by_role("button", name="Save Fuel Entry").tap()
        self.assertTrue(receipt.value.ok, receipt.value.text())
        self.assertEqual(self.visit(assignment_id)[3]["right"], (6250, None))
        expect(card).to_be_visible()

        watcher = mobile.context.browser.new_context().new_page()
        self.fixture.login(watcher, username="drawer-watcher")
        response = self.post(watcher, path, {"remaining_right": "9.0"})
        self.assertIn(response.status, (302, 403))
        self.assertEqual(self.visit(assignment_id)[3]["right"], (6250, None))

    def test_dispatch_assignment_feedback_preserves_rejected_truck(self):
        for index, engine in enumerate(("chromium", "webkit")):
            with self.subTest(engine=engine), getattr(self.fixture.pw, engine).launch() as browser:
                page = browser.new_page(viewport={"width": 1440, "height": 850}, service_workers="block")
                page.clock.install(time=self.inside)
                self.fixture.login(page)
                page.evaluate("localStorage.setItem('neoapps.neoscorpion.spear-splash.v1','seen')")
                self.fixture.ready(page, SCORPION + "/fuel-dispatch")
                flight = f"UPS860{index}"
                created = self.post(page, f"/motherbrain/operations/{self.operation_id}/missions/new", {
                    "flight_number": flight, "assigned_tail_number": f"N48{index}UP",
                    "origin": "RFD", "destination": "SDF", "planned_time_local": "03:30",
                    "mission_type": "departure",
                })
                self.assertEqual(created.status, 302)
                self.fixture.ready(page, SCORPION + "/fuel-dispatch")
                row = page.locator("[data-dispatch-mission-id]").filter(has_text=flight)
                fuel = row.locator('[name="required_fuel"]')
                fuel.fill("1.234")
                with page.expect_response(lambda r: r.url.endswith("/fuel-dispatch/autosave")) as denied:
                    fuel.blur()
                self.assertEqual(denied.value.status, 400)
                expect(fuel.locator("xpath=following-sibling::*[1]")).to_have_css("color", "rgb(255, 176, 184)")
                expect(fuel).to_have_value("1.234")
                fuel.fill("25.0")
                with page.expect_response(lambda r: r.url.endswith("/fuel-dispatch/autosave")) as saved:
                    fuel.blur()
                self.assertEqual(saved.value.status, 200)
                expect(fuel.locator("xpath=following-sibling::*[1]")).to_have_css("color", "rgb(162, 242, 196)")
                truck = row.locator('[name="assigned_truck_id"]')
                truck.evaluate("""select => {
                    select.add(new Option('Unavailable truck', '2147483646', true, true));
                    select.dispatchEvent(new Event('change', {bubbles: true}));
                }""")
                submit = row.locator("[data-dispatch-assignment-submit]")
                with page.expect_response(lambda r: r.url.endswith("/fuel-dispatch/assignment")) as failure:
                    submit.click()
                self.assertEqual(failure.value.status, 400)
                picker = truck.locator("xpath=../button")
                error = picker.locator("xpath=following-sibling::*[1]")
                expect(error).to_have_css("color", "rgb(255, 176, 184)")
                expect(error).to_contain_text("That truck is no longer selected")
                expect(picker).to_be_focused()
                expect(truck).to_have_value("2147483646")
                self.assertGreaterEqual(error.bounding_box()["y"], picker.bounding_box()["y"] + picker.bounding_box()["height"])
                truck.select_option(str(self.truck_id))
                with page.expect_response(lambda r: r.url.endswith("/fuel-dispatch/assignment")) as confirmed:
                    submit.click()
                self.assertEqual(confirmed.value.status, 200)
                expect(row.locator("[data-assignment-save-status]")).to_have_css("color", "rgb(162, 242, 196)")

    def setUp(self):
        url = make_url(URI)
        if url.host not in {"localhost", "127.0.0.1"} or not url.database.startswith("neostaffing_test_"):
            raise RuntimeError("Refusing non-disposable PostgreSQL")
        schema = "fuel_entry_" + uuid4().hex
        engine = create_engine(URI)
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        def drop_schema():
            with engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))

        self.addCleanup(drop_schema)
        create_app = fixtures.create_app

        def postgres_app(config):
            config.SQLALCHEMY_DATABASE_URI = URI
            config.SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"options": f"-csearch_path={schema}"}}
            return create_app(config)

        self.fixture = fixtures.MobileDrawerBrowserTest()
        with patch.object(fixtures, "create_app", postgres_app):
            type(self.fixture).setUpClass()
        self.addCleanup(type(self.fixture).tearDownClass)
        self.app = self.fixture.app
        with self.app.app_context():
            gateway = Gateway.query.filter_by(code="RFD").one()
            admin = User.query.filter_by(username="drawer-admin").one()
            _, opening = configure_sort_window(gateway, date.today() - timedelta(days=1))
            self.inside = opening.replace(tzinfo=ZoneInfo("America/Chicago")) + timedelta(minutes=15)
            self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.inside
            operation = SortDateOperation(
                generated_by_user_id=admin.id, gateway_id=gateway.id, gateway_code=gateway.code,
                sort_date=opening.date(), sort_name="night", window_minutes=60,
            )
            db.session.add(operation)
            db.session.flush()
            self.operation_id, self.user_id = operation.id, admin.id
            db.session.add(NeoScorpionSortFueler(sort_date_operation_id=operation.id, user_id=admin.id))
            truck = NeoScorpionFuelTruck(gateway_id=gateway.id, truck_number="501", capacity_gallons=20000)
            db.session.add(truck)
            db.session.flush()
            self.truck_id = truck.id
            db.session.add(NeoScorpionSortTruck(
                sort_date_operation_id=operation.id, fuel_truck_id=truck.id,
                status="available", starting_gallons=12000, current_gallons=12000,
            ))
            db.session.commit()

    def post(self, page, path, fields):
        return page.request.post(
            self.fixture.origin + path, form=fields,
            headers={"X-CSRFToken": page.locator('meta[name="csrf-token"]').get_attribute("content"),
                     "Accept": "application/json"},
            max_redirects=0,
        )

    def prepare_assignment(self, page, *, manual):
        flight, tail = ("UPS8633", "N459UP") if manual else ("UPS8634", "N491UP")
        if manual:
            response = self.post(page, f"/motherbrain/operations/{self.operation_id}/missions/new", {
                "flight_number": flight, "assigned_tail_number": tail, "origin": "RFD",
                "destination": "SDF", "planned_time_local": "03:30", "mission_type": "departure",
            })
            self.assertEqual(response.status, 302, response.text()[:400])
        with self.app.app_context():
            if not manual:
                db.session.add(SortDateMission(
                    sort_date_operation_id=self.operation_id, sort_date=self.inside.date(),
                    gateway_code="RFD", sort_name="night", mission_type="departure", mission_source="master",
                    flight_number=flight, origin="RFD", destination="SDF", assigned_tail_number=tail,
                    planned_datetime_utc=datetime.utcnow() + timedelta(hours=2),
                ))
                db.session.flush()
            mission = SortDateMission.query.filter_by(flight_number=flight).one()
            self.assertEqual(mission.mission_source, "manual" if manual else "master")
            mission_id = mission.id
            db.session.add(SortDateParkingAssignment(
                sort_date_operation_id=self.operation_id, tail_number=tail,
                ramp_code="D", position_code="D08" if manual else "D09", lane_number=1,
            ))
            db.session.commit()

        self.fixture.ready(page, f"{SCORPION}/fuel-dispatch")
        row = page.locator(f'[data-dispatch-mission-id="{mission_id}"]')
        expect(row.locator(".neoscorpion-dispatch-arrival .neoscorpion-dispatch-arrival-secondary")).to_have_text("Assumed Here")
        row.locator('[name="required_fuel"]').fill("25.0")
        row.locator('[name="required_fuel"]').blur()
        expect(row.locator('[name="required_fuel"]')).to_have_attribute("data-saved-lbs", "25000")
        row.locator('select[name="assigned_fueler_user_id"]').select_option(str(self.user_id))
        row.locator('select[name="assigned_truck_id"]').select_option(str(self.truck_id))
        with page.expect_response(lambda response: response.url.endswith("/fuel-dispatch/assignment")) as assigned:
            row.locator("[data-dispatch-assignment-submit]").click()
        self.assertTrue(assigned.value.ok, assigned.value.text())
        return mission_id, assigned.value.json()["assignment_id"]

    def visit(self, assignment_id):
        with self.app.app_context():
            assignment = db.session.get(NeoScorpionFuelAssignment, assignment_id)
            work = db.session.get(NeoScorpionFuelWorkState, assignment.active_work_state_id)
            tanks = NeoScorpionFuelTankState.query.filter_by(fuel_work_state_id=work.id).all()
            return work.id, work.physical_sequence_number, work.off_at_utc, {
                tank.tank_code: (tank.remaining_lbs, tank.actual_lbs) for tank in tanks
            }

    def open_browser(self, engine, *, mobile=False):
        browser = engine.launch()
        self.addCleanup(browser.close)
        options = self.fixture.pw.devices["iPhone 13"] if mobile else {"viewport": {"width": 1440, "height": 900}}
        dispatcher = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block").new_page()
        fueler = browser.new_context(**options, service_workers="block").new_page()
        for page in (dispatcher, fueler):
            page.clock.install(time=self.inside)
            self.fixture.login(page)
            page.evaluate("localStorage.setItem('neoapps.neoscorpion.spear-splash.v1','seen')")
        return dispatcher, fueler

    def test_manual_webkit_stale_preparation_preserves_draft_and_recovers(self):
        self.app.config["LIVE_SCREEN_REFRESH_INTERVAL_MS"] = 5000
        dispatcher, fueler = self.open_browser(self.fixture.pw.webkit, mobile=True)
        mission_id, assignment_id = self.prepare_assignment(dispatcher, manual=True)
        self.fixture.ready(fueler, f"{SCORPION}/fueler")
        card = fueler.locator(f'[data-fuel-assignment-id="{assignment_id}"]')
        expect(card).to_have_attribute("data-physical-work-id", "")
        fueler.clock.pause_at(self.inside + timedelta(minutes=1))
        fueler.evaluate("""() => {
            const request = window.fetch;
            window.fetch = async (url, options) => {
                if (options?.method === "POST" && /\\/assignments\\/\\d+$/.test(url)) {
                    await new Promise(resolve => { window.releaseFuelSave = resolve; });
                    window.fetch = request;
                }
                return request(url, options);
            };
        }""")
        card.locator('[name="remaining_right"]').fill("6.25")

        # Dispatcher confirmed TRUCK ON while the Fueler's unsaved draft still carried the
        # pre-visit baseline. The 409 must not replay or erase any input.
        row = dispatcher.locator(f'[data-dispatch-mission-id="{mission_id}"]')
        row.locator("[data-fuel-data-open]").click()
        preview = dispatcher.locator("[data-fuel-data-dialog]")
        preview.locator("[data-truck-on-form] button").click()
        expect(preview.locator(".neoscorpion-truck-on-row")).to_contain_text("CONFIRMED")
        revision_url = fueler.locator("[data-fuel-assignments-live]").get_attribute("data-revision-url")
        fueler.bring_to_front()
        with fueler.expect_response(lambda response: revision_url in response.url):
            fueler.clock.run_for(5500)
        expect(card).to_have_attribute("data-physical-work-id", "")
        expect(card.locator('[name="remaining_right"]')).to_have_value("6.25")
        with fueler.expect_response(lambda response: response.status == 409 and f"/assignments/{assignment_id}" in response.url):
            fueler.evaluate("window.releaseFuelSave()")
        expect(card.locator("[data-fuel-draft-review]")).to_contain_text("6.25")
        self.assertEqual(self.visit(assignment_id)[3], {})
        off = card.locator(".neoscorpion-fueler-off-form button")
        expect(off).to_be_enabled()
        off.click()
        expect(card.locator("[data-fuel-data-status]")).to_contain_text("TRUCK OFF recorded")
        self.assertIsNotNone(self.visit(assignment_id)[2])
        expect(card.locator("[data-fuel-draft-review]")).to_contain_text("6.25")
        card.get_by_role("button", name="Apply reviewed draft").click()
        fueler.clock.run_for(700)
        wait_for_fuel_saved(card)
        self.assertEqual(self.visit(assignment_id)[3]["right"], (6250, None))
        expect(card.locator('[name="remaining_right"]')).to_have_value("6.25")
        fueler.clock.resume()
        card.locator('[name="apu_running"]').select_option("no")
        card.locator('[name="remaining_left"]').fill("6.0")
        card.locator('[name="remaining_ctr"]').fill("0")
        wait_for_fuel_saved(card)
        self.complete(dispatcher, card, mission_id, assignment_id, self.visit(assignment_id)[0])

    def test_tail_replacement_keeps_the_old_draft_out_of_sequence_two(self):
        dispatcher, fueler = self.open_browser(self.fixture.pw.chromium)
        mission_id, assignment_id = self.prepare_assignment(dispatcher, manual=True)
        self.fixture.ready(fueler, f"{SCORPION}/fueler")
        card = fueler.locator(f'[data-fuel-assignment-id="{assignment_id}"]')
        fueler.clock.pause_at(self.inside + timedelta(minutes=1))
        old_baseline = card.get_attribute("data-edit-baseline")
        card.locator('[name="remaining_right"]').fill("6.25")

        first_save = self.post(dispatcher, f"{SCORPION}/fuel-dispatch/fueler-data/{assignment_id}", {
            "expected": old_baseline, "remaining_left": "3.9",
        })
        self.assertTrue(first_save.ok, first_save.text())
        old_work = self.visit(assignment_id)[0]

        edit = f"/motherbrain/operations/{self.operation_id}/missions/{mission_id}/edit"
        self.fixture.ready(dispatcher, edit)
        tail_change = self.post(dispatcher, edit, {
            "flight_number": "UPS8633", "assigned_tail_number": "N491UP", "origin": "RFD",
            "destination": "SDF", "planned_time_local": "03:30", "mission_type": "departure",
            "expected_version": dispatcher.locator('[name="expected_version"]').get_attribute("value"),
        })
        self.assertEqual(tail_change.status, 302)
        self.fixture.ready(dispatcher, f"{SCORPION}/fuel-dispatch")
        confirmed = self.post(dispatcher, f"{SCORPION}/fuel-dispatch/confirm-tail", {
            "assignment_id": str(assignment_id), "expected_cycle": "1", "expected_tail": "N491UP",
        })
        self.assertIn(confirmed.status, (200, 302))
        new_work, sequence, _, tanks = self.visit(assignment_id)
        self.assertEqual(sequence, 2)
        self.assertNotEqual(new_work, old_work)
        self.assertNotIn("right", tanks)

        with fueler.expect_response(lambda response: response.status == 409 and f"/assignments/{assignment_id}" in response.url):
            fueler.clock.run_for(700)
        next_visit = card.filter(has=fueler.locator('[aria-label="Tail N491UP"]'))
        review = next_visit.locator("[data-fuel-draft-review]")
        expect(review).to_contain_text("6.25")
        expect(review.get_by_role("button", name="Apply reviewed draft")).to_be_hidden()
        expect(next_visit.locator('[name="remaining_right"]')).to_have_value("")
        self.assertNotIn("right", self.visit(assignment_id)[3])
        with self.app.app_context():
            old = NeoScorpionFuelTankState.query.filter_by(fuel_work_state_id=old_work, tank_code="left").one()
            self.assertEqual(old.remaining_lbs, 3900)

    def test_scheduled_chromium_precise_readings_off_and_completion(self):
        dispatcher, fueler = self.open_browser(self.fixture.pw.chromium)
        mission_id, assignment_id = self.prepare_assignment(dispatcher, manual=False)
        self.fixture.ready(fueler, f"{SCORPION}/fueler")
        card = fueler.locator(f'[data-fuel-assignment-id="{assignment_id}"]')
        card.locator('[name="apu_running"]').select_option("no")
        for code, value in (("left", "6."), ("ctr", "0"), ("right", "6.25")):
            card.locator(f'[name="remaining_{code}"]').fill(value)
        card.locator('[name="remaining_right"]').blur()
        wait_for_fuel_saved(card)
        work_id, sequence, _, tanks = self.visit(assignment_id)
        self.assertEqual((sequence, tanks["left"], tanks["right"]), (1, (6000, None), (6250, None)))
        right = card.locator('[name="remaining_right"]')
        expect(right).to_have_value("6.25")
        right.fill("4.812")
        expect(card.locator("[data-fuel-data-status]")).to_contain_text("RIGHT Remaining")
        expect(right).to_have_value("4.812")
        self.assertEqual(self.visit(assignment_id)[3]["right"], (6250, None))
        fueler.clock.pause_at(self.inside + timedelta(minutes=2))
        right.fill("")
        fueler.clock.run_for(750)
        expect(card.locator("[data-fuel-data-status]")).to_contain_text("Finish editing RIGHT Remaining")
        self.assertEqual(self.visit(assignment_id)[3]["right"], (6250, None))
        right.fill("6.25")
        fueler.clock.resume()
        wait_for_fuel_saved(card)
        card.locator("[data-truck-on-form] button").click()
        off = card.locator(".neoscorpion-fueler-off-form button")
        expect(off).to_be_enabled()
        # Hold the actual autosave receipt so the OFF click takes the normal
        # queue path while the save is in flight.
        fueler.evaluate("""() => {
            const request = window.fetch;
            window.fetch = async (url, options) => {
                const response = await request(url, options);
                if (options?.method === "POST" && /\\/assignments\\/\\d+\\?/.test(url)) {
                    await new Promise(resolve => { window.releaseFuelSave = resolve; });
                    window.fetch = request;
                }
                return response;
            };
        }""")
        card.locator('[name="remaining_left"]').fill("6.05")
        fueler.wait_for_function("typeof window.releaseFuelSave === 'function'")
        off.click()
        expect(card.locator("[data-fuel-data-status]")).to_contain_text("physical action queued")
        fueler.evaluate("window.releaseFuelSave()")
        expect(card.locator("[data-fuel-data-status]")).to_contain_text("TRUCK OFF recorded")
        self.assertIsNotNone(self.visit(assignment_id)[2])
        self.assertEqual(self.visit(assignment_id)[3]["left"], (6050, None))
        self.complete(dispatcher, card, mission_id, assignment_id, work_id)

    def complete(self, dispatcher, card, mission_id, assignment_id, work_id):
        for code, value in (("left", "15.05"), ("ctr", "0"), ("right", "15.25")):
            card.locator(f'[name="actual_{code}"]').fill(value)
        card.locator('[name="transfer_fuel_gallons"]').fill("3000")
        wait_for_fuel_saved(card)
        self.assertEqual(self.visit(assignment_id)[3]["right"], (6250, 15250))
        card.locator("[data-fueler-submit-form] button").click()
        expect(card.locator("[data-fueler-submission-status]")).to_contain_text("READY FOR DISPATCHER COMPLETE")
        self.fixture.ready(dispatcher, f"{SCORPION}/fuel-dispatch")
        row = dispatcher.locator(f'[data-dispatch-mission-id="{mission_id}"]')
        with dispatcher.expect_response(lambda response: response.url.endswith("/fuel-dispatch/complete")) as completed:
            row.locator('button[formaction$="/fuel-dispatch/complete"]').click()
        self.assertTrue(completed.value.ok, completed.value.text())
        with self.app.app_context():
            event = NeoScorpionFuelingEvent.query.filter_by(fuel_assignment_id=assignment_id).one()
            self.assertEqual((event.fuel_work_state_id, event.transfer_fuel_gallons), (work_id, 3000))
            self.assertEqual(SortDateMission.query.filter_by(sort_date_operation_id=self.operation_id,
                                                             mission_type="arrival").count(), 0)
            self.assertIsNone(db.session.get(SortDateMission, mission_id).actual_block_in_datetime_utc)
