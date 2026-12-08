"""Exercise local Deicer Management navigation against disposable staffing data."""
from datetime import timedelta
from unittest import TestCase, skipUnless
from unittest.mock import patch

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoSubZeroCalloutAssignment, StaffingLeadershipAssignment, StaffingPerson, SortDateOperation, User
from app.models.staffing_account_identity import StaffingAccountIdentity
from app.services.live_collaboration import entity_version
from app.services.live_screen_refresh import save_live_screen_refresh_override
from app.services.neosubzero_staffing import DEICE_QUALIFICATION_KEY, set_staffing_person_qualification
from app.services.neosubzero_ucc import set_neosubzero_ucc_assignment
from app.services.permission_rules import permission_access
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg
from tests import test_neosubzero_ucc as ucc


@skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class DeicerManagementBrowserTest(TestCase):
    def test_desktop_chromium(self):
        self.check_tabs("chromium", mobile=False)

    def test_mobile_webkit(self):
        self.check_tabs("webkit", mobile=True)

    def check_tabs(self, engine, mobile):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.app.app_context():
            fixture = ucc.NeoSubZeroUccTest()
            night = fixture._unit("sort", "Night")
            ramp = fixture._unit("operation", "Ramp", night)
            shift = fixture._unit("department", "Shift", ramp)
            work_area = fixture._unit("work_area", "Door 1", shift)
            person = fixture._person("DEICE-195", "Sample", "Deicer", work_area)
            unqualified = fixture._person("DEICE-196", "Other", "Person", work_area)
            second = fixture._person("DEICE-197", "Other", "Deicer", work_area)
            set_staffing_person_qualification(second, DEICE_QUALIFICATION_KEY, True)
            save_live_screen_refresh_override(db.session.get(SortDateOperation, case.operation_id).gateway, 'neosubzero.ucc', '5')
            aviation = fixture._unit("department", "Aviation Services", ramp)
            deice = fixture._unit("work_area", "Deice", aviation)
            permanent = fixture._person("DEICE-PERM", "Permanent", "Deicer", deice)
            manager = fixture._person("DEICE-MGR", "Deice", "Manager", deice)
            manager.classification = "full_time_supervisor"
            db.session.delete(manager.work_assignments[0])
            retained = fixture._person("DEICE-198", "Retained", "Deicer", deice)
            set_staffing_person_qualification(retained, DEICE_QUALIFICATION_KEY, True)
            set_neosubzero_ucc_assignment(db.session.get(SortDateOperation, case.operation_id),
                                         "Alpha", 1, "driver", retained)
            set_staffing_person_qualification(retained, DEICE_QUALIFICATION_KEY, False)
            admin = User.query.filter_by(username="drawer-admin").one()
            db.session.merge(StaffingAccountIdentity(
                user_id=admin.id, person_id=manager.id, state="linked", evidence="manual",
            ))
            db.session.add(StaffingLeadershipAssignment(
                person_id=manager.id, unit_id=aviation.id, leadership_level="department",
            ))
            db.session.commit()
            person_id = person.id
            second_id = second.id
            unqualified_id = unqualified.id
            permanent_id = permanent.id
            retained_id = retained.id
        path = "/neosubzero/deicer-management"
        with getattr(case.fixture.pw, engine).launch() as browser:
            options = case.fixture.pw.devices["iPhone 13"] if mobile else {"viewport": {"width": 1440, "height": 900}}
            page = browser.new_page(**options, service_workers="block")
            case.fixture.login(page)
            page.clock.install(time=case.inside - timedelta(minutes=1))
            page.clock.pause_at(case.inside)
            case.fixture.ready(page, path)
            tabs = page.get_by_role("navigation", name="Deicer Management", include_hidden=True)
            expect(tabs).to_have_css("display", "flex")
            expect(tabs.get_by_role("link")).to_have_text(["PERMANENT", "CALL OUTS", "MANAGE ELIGIBILITY"])
            expect(page.locator("nav.neosubzero-nav")).to_be_hidden()
            self.assert_active(tabs, "PERMANENT")
            tabs.get_by_role("link", name="MANAGE ELIGIBILITY").click()
            self.assert_active(tabs, "MANAGE ELIGIBILITY")
            row = page.get_by_role("row").filter(has_text="DEICE-195")
            row.get_by_role("button", name="GRANT", exact=True).click()
            expect(row.get_by_role("button", name="REVOKE")).to_be_visible()
            tabs.get_by_role("link", name="CALL OUTS").click()
            self.assert_active(tabs, "CALL OUTS")
            expect(page.get_by_text("DEICE-196", exact=True)).to_have_count(0)
            other = page.get_by_role("row").filter(has_text="DEICE-197")
            search = page.get_by_role("searchbox", name="FIND EMPLOYEE")
            traffic = []
            page.on("request", lambda req: traffic.append(req.url) if req.is_navigation_request() or req.resource_type == "fetch" else None)
            search.fill("sAmPlE    DeIcEr")
            expect(row).to_be_visible()
            expect(other).to_be_hidden()
            search.fill("no such employee")
            expect(page.get_by_text("No employees match this search.").and_(page.locator(":visible"))).to_be_visible()
            search.fill("deic")
            expect(row).to_be_visible()
            expect(other).to_be_visible()
            self.assertEqual(traffic, [])
            search.fill("sample")
            with case.app.app_context():
                revoked = db.session.get(StaffingPerson, second_id)
                set_staffing_person_qualification(revoked, DEICE_QUALIFICATION_KEY, False)
                db.session.commit()
            with page.expect_response(lambda res: "state=1" in res.url) as live:
                page.clock.run_for(5000)
            self.assertEqual(live.value.status, 200)
            expect(other).to_have_count(0)
            expect(search).to_have_value("sample")
            expect(row).to_be_visible()
            page.get_by_role("button", name="CLEAR", exact=True).click()
            expect(search).to_have_value("")
            row.get_by_role("button", name="ADD CALLOUT").click()
            expect(row.get_by_role("button", name="REMOVE")).to_be_visible()
            with case.app.app_context():
                selected = db.session.get(StaffingPerson, person_id)
                set_staffing_person_qualification(selected, DEICE_QUALIFICATION_KEY, False)
                db.session.commit()
            page.reload()
            expect(row).to_contain_text("Deice qualification required for reassignment")
            expect(row.get_by_role("button", name="REMOVE")).to_be_visible()
            row.get_by_role("button", name="REMOVE").click()
            expect(row).to_have_count(0)
            with case.app.app_context():
                removed_version = entity_version(NeoSubZeroCalloutAssignment.query.filter_by(person_id=person_id).one())
            for rejected in (person_id, unqualified_id, second_id):
                response = page.request.post(case.fixture.origin + path + "?tab=callouts", headers={
                    "X-CSRFToken": page.locator('meta[name="csrf-token"]').get_attribute("content"),
                    "Referer": page.url,
                }, form={
                    "operation_id": str(case.operation_id), "person_id": str(rejected), "action": "add",
                    "expected_version": removed_version if rejected == person_id else "",
                })
                self.assertTrue("Choose an available Deice-qualified callout employee" in response.text(), response.url)
            with case.app.app_context():
                assignment = NeoSubZeroCalloutAssignment.query.filter_by(person_id=person_id).one()
                self.assertFalse(assignment.active)
            tabs.get_by_role("link", name="PERMANENT").click()
            self.assert_active(tabs, "PERMANENT")
            attendance = page.locator(f'[data-attendance-person="{permanent_id}"]')
            attendance.locator("select").select_option("call_in")
            expect(attendance.locator("[data-attendance-state]")).to_have_attribute("data-state", "saved")
            expect(attendance.locator("[data-attendance-state]")).to_be_hidden()
            page.reload()
            expect(attendance.locator("select")).to_have_value("call_in")

            with patch("app.neonodes.neosubzero.routes.neosubzero_weather_context",
                       return_value=fixture._weather_context_fixture()):
                case.fixture.ready(page, "/neosubzero/ucc")
                slot = page.locator(f'[data-ucc-assignment-form][data-current-person-id="{retained_id}"]')
                expect(slot).to_have_count(1)
                expect(slot.locator(f'option[value="{retained_id}"]')).to_have_attribute("disabled", "")
                self.assertEqual(page.locator(
                    f'[data-ucc-assignment-form]:not([data-current-person-id="{retained_id}"]) option[value="{retained_id}"]'
                ).count(), 0)

            viewer = browser.new_page(**options, service_workers="block")
            case.fixture.login(viewer, "drawer-watcher")
            case.fixture.ready(viewer, path + "?tab=callouts")
            viewer_tabs = viewer.get_by_role("navigation", name="Deicer Management")
            expect(viewer_tabs.get_by_role("link")).to_have_count(3)
            expect(viewer.get_by_role("button", name="ADD CALLOUT")).to_have_count(0)

            def eligibility_only(view, edit):
                if view == "neosubzero.callouts.view":
                    return {"can_view": False, "can_edit": False}
                return permission_access(view, edit)

            with patch("app.neonodes.neosubzero.routes.permission_access", side_effect=eligibility_only):
                self.assertEqual(viewer.goto(case.fixture.origin + path + "?tab=callouts").status, 403)
                case.fixture.ready(viewer, path + "?tab=eligibility")
                expect(viewer_tabs.get_by_role("link")).to_have_text(["MANAGE ELIGIBILITY"])
                self.assert_active(viewer_tabs, "MANAGE ELIGIBILITY")
                expect(viewer.get_by_role("button", name="REVOKE")).to_have_count(0)

    @staticmethod
    def assert_active(tabs, label):
        active = tabs.locator('[aria-current="page"]')
        expect(active).to_have_text(label)
        expect(active).to_have_css("border-top-color", "rgb(86, 189, 255)")
