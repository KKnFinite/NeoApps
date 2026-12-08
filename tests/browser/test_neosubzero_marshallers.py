"""Working and read-only DUCC views with real staffing and disposable PostgreSQL."""
from datetime import timedelta
from pathlib import Path
import unittest

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoSubZeroUccAssignment, SortDateOperation, StaffingDailyAttendance, StaffingPerson, StaffingUnit
from app.services.neosubzero_staffing import set_neosubzero_callout_membership, set_staffing_person_qualification
from app.services.neosubzero_ucc import UCC_RAMP_ORDER, UCC_STAFFING_SECTIONS, set_neosubzero_ucc_assignment
from tests import test_motherbrain_block_out_authority_postgres as pg
from tests.browser import test_mobile_drawer, test_neosubzero_ucc as fixtures


@unittest.skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class MarshallerBrowserTest(unittest.TestCase):
    def test_desktop_chromium(self):
        self.exercise("chromium", False)

    def test_mobile_webkit(self):
        self.exercise("webkit", True)

    def exercise(self, engine, mobile):
        case = fixtures.UccBrowserTest()
        pg.postgres_setup(self, test_mobile_drawer, case.setUpClass)
        self.addCleanup(case.tearDownClass)
        builder = fixtures.NeoSubZeroUccTest()
        with case.app.app_context():
            operation = db.session.get(SortDateOperation, case.operation_id)
            area = db.session.get(StaffingPerson, case.people[0]).work_assignments[0].work_area
            night = StaffingUnit.query.filter_by(unit_type="sort", name="Night").one()
            ramp = builder._unit("operation", "Ramp", night)
            shift = builder._unit("department", "Shift", ramp)
            door = builder._unit("work_area", "Door 1", shift)
            outsider = builder._person("MARSHAL-NOT", "Unqualified", "Employee", area)
            outsider_id = outsider.id
            callout = builder._person("MARSHAL-CALLOUT", "Qualified", "Callout-Relief-Employee", door)
            set_staffing_person_qualification(callout, "deice", True)
            set_neosubzero_callout_membership(operation, callout, True)
            callout_id = callout.id
            for index, section in enumerate(UCC_STAFFING_SECTIONS):
                person = builder._person(f"MARSHAL-{index}", "Christopher",
                    f"Long-Surname-For-Marshaller-{index}", area)
                set_staffing_person_qualification(person, "deice", True)
                set_neosubzero_ucc_assignment(operation, section, 0, "marshaller", person)
                db.session.add(StaffingDailyAttendance(
                    person_id=person.id, sort_unit_id=night.id, attendance_date=operation.sort_date,
                    sort_date_operation_id=operation.id, work_area_unit_id=area.id,
                    status="call_in" if section == "Bravo" else "here",
                ))
            db.session.commit()

        evidence = Path("instance/browser-evidence/ducc-229-230")
        evidence.mkdir(parents=True, exist_ok=True)
        with getattr(case.pw, engine).launch() as browser:
            options = case.pw.devices["iPhone 13"] if mobile else {"viewport": {"width": 1366, "height": 768}}
            page = browser.new_page(**options, service_workers="block")
            page.clock.install(time=case.sort_now - timedelta(minutes=1))
            page.clock.pause_at(case.sort_now)
            case.login(page)
            case.ready(page, "/neosubzero/ucc")
            if mobile:
                if page.locator('[data-ucc-view="staffing"]').is_visible():
                    page.locator('[data-ucc-view="staffing"]').click()
            else:
                page.locator('[data-operational-sidebar] [data-operational-board-toggle]').click()
            expect(page.locator(".ucc-marshaller")).to_have_count(7)
            expect(page.locator('[data-ucc-assignment-form]:not([data-ucc-crew-form="marshaller"])')).to_have_count(56)
            for section in UCC_STAFFING_SECTIONS:
                expect(page.locator(f'[data-ucc-editor="{section}-marshaller"]')).to_have_count(1)

            if not mobile:
                viewport = page.locator(".ucc-board-viewport")
                for width, height in ((1024, 768), (1366, 768), (1920, 1080)):
                    page.set_viewport_size({"width": width, "height": height})
                    page.clock.run_for(100)
                    geometry = viewport.evaluate("""el => {
                        const board = el.querySelector('[data-subzero-ucc]');
                        return {transform: getComputedStyle(board).transform, width: el.clientWidth,
                            scrollWidth: el.scrollWidth, height: el.clientHeight, scrollHeight: el.scrollHeight};
                    }""")
                    print(f"{width}x{height}: {geometry}")
                    self.assertEqual(geometry["transform"], "none")
                    self.assertEqual(geometry["scrollWidth"], geometry["width"])
                    self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    ramp_rows = page.locator('[data-ucc-ramp]:not([data-ucc-ramp="Remote"])').evaluate_all(
                        "ramps => ramps.map(ramp => Math.round(ramp.getBoundingClientRect().top))")
                    self.assertEqual(len(set(ramp_rows)), 2 if width == 1024 else 1)
                    for section in UCC_RAMP_ORDER:
                        ramp = page.locator(f'[data-ucc-ramp="{section}"]')
                        left, marshaller, right, pad = [ramp.locator(selector).bounding_box() for selector in
                            (".position-1", ".ucc-marshaller", ".position-4", "[data-ucc-deice-pad]")]
                        self.assertLessEqual(left["x"] + left["width"], marshaller["x"] + 1)
                        self.assertLessEqual(marshaller["x"] + marshaller["width"], right["x"] + 1)
                        self.assertLessEqual(marshaller["y"] + marshaller["height"], pad["y"] + 1)
                    page.screenshot(path=evidence / f"working-{width}x{height}.png")
                page.set_viewport_size({"width": 1366, "height": 768})
                page.mouse.move(850, 470)
                page.mouse.wheel(0, 2400)
                page.clock.run_for(200)
                page.wait_for_function("document.querySelector('.ucc-board-viewport').scrollTop > 0")
                page.locator("[data-ucc-whos-left]").scroll_into_view_if_needed()
                bottom = page.locator("[data-ucc-whos-left]").bounding_box()
                self.assertLessEqual(bottom["y"] + bottom["height"], 769)
                top = viewport.evaluate("el => el.scrollTop")
                with case.app.app_context():
                    standby = db.session.get(StaffingPerson, callout_id)
                    standby.last_name = "Relief-Employee-Updated"
                    db.session.commit()
                with page.expect_response(lambda res: "fragment=1" in res.url):
                    page.clock.fast_forward(6000)
                expect(page.locator("[data-ucc-whos-left]")).to_contain_text("Relief-Employee-Updated")
                self.assertAlmostEqual(viewport.evaluate("el => el.scrollTop"), top, delta=2)

            slot = page.locator('[data-ucc-editor="Remote-marshaller"]')
            selector = slot.get_by_role("combobox", name="Remote Marshaller", include_hidden=True)
            self.assertEqual(selector.locator(f'option[value="{outsider_id}"]').count(), 0)

            def open_picker():
                if not mobile:
                    slot.get_by_role("button", name="Edit Remote Marshaller").click()
                expect(selector).to_be_visible()

            for value in ("", str(callout_id)):
                open_picker()
                with page.expect_response(lambda res: res.url.endswith("/neosubzero/ucc") and res.request.method == "POST") as saved:
                    selector.select_option(value)
                self.assertEqual(saved.value.status, 200)
                expect(slot.locator('[data-ucc-assignment-form]')).to_have_attribute("data-current-person-id", value)
                expect(slot.locator("[data-ucc-management-save]")).to_be_hidden()
                expect(page.locator("[data-ucc-feedback]")).to_be_hidden()
                if not mobile:
                    closer = slot.get_by_role("button", name="Close crew editor")
                    if closer.is_visible():
                        closer.click()
            page.reload()
            expect(slot.locator('[data-ucc-assignment-form]')).to_have_attribute("data-current-person-id", str(callout_id))
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
            if mobile:
                page.screenshot(path=evidence / "mobile-staffing.png", full_page=True)
            else:
                page.locator(".operational-board-exit").click()
                page.locator("[data-ucc-tv-enter]").click()
                page.clock.run_for(100)
                tv = page.locator(".ucc-tv-wallboard")
                expect(tv).to_be_visible()
                expect(tv.locator("[data-ucc-marshaller-display]")).to_have_count(7)
                expect(tv.locator("[data-ucc-marshaller-display]").first).to_have_css("color", "rgb(146, 223, 166)")
                expect(tv.locator("[data-ucc-marshaller-display]").nth(1)).to_have_css("color", "rgb(255, 156, 156)")
                self.assertEqual(tv.evaluate("el => el.scrollWidth - el.clientWidth"), 0)
                self.assertEqual(tv.evaluate("el => el.clientHeight"), 768)
                page.screenshot(path=evidence / "tv-1366x768.png")

            off_hours_requests = []
            page.on("request", lambda req: off_hours_requests.append(req.url)
                    if "/ucc/revision" in req.url or "fragment=1" in req.url else None)
            page.clock.set_system_time(case.sort_now + timedelta(hours=12))
            page.clock.fast_forward(60000)
            self.assertEqual(off_hours_requests, [])

            with case.app.app_context():
                assignments = NeoSubZeroUccAssignment.query.filter_by(team_role="marshaller").all()
                self.assertEqual(len(assignments), 7)
                self.assertEqual(next(row.person_id for row in assignments if row.ramp == "Remote"), callout_id)
