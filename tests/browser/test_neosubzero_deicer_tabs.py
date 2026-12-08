"""Exercise local Deicer Management navigation against disposable staffing data."""
from unittest import TestCase, skipUnless
from unittest.mock import patch

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoSubZeroCalloutAssignment, StaffingLeadershipAssignment, User
from app.models.staffing_account_identity import StaffingAccountIdentity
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
            aviation = fixture._unit("department", "Aviation Services", ramp)
            deice = fixture._unit("work_area", "Deice", aviation)
            permanent = fixture._person("DEICE-PERM", "Permanent", "Deicer", deice)
            manager = fixture._person("DEICE-MGR", "Deice", "Manager", deice)
            manager.classification = "full_time_supervisor"
            db.session.delete(manager.work_assignments[0])
            admin = User.query.filter_by(username="drawer-admin").one()
            db.session.merge(StaffingAccountIdentity(
                user_id=admin.id, person_id=manager.id, state="linked", evidence="manual",
            ))
            db.session.add(StaffingLeadershipAssignment(
                person_id=manager.id, unit_id=aviation.id, leadership_level="department",
            ))
            db.session.commit()
            person_id = person.id
            permanent_id = permanent.id
        path = "/neosubzero/deicer-management"
        with getattr(case.fixture.pw, engine).launch() as browser:
            options = case.fixture.pw.devices["iPhone 13"] if mobile else {"viewport": {"width": 1440, "height": 900}}
            page = browser.new_page(**options, service_workers="block")
            case.fixture.login(page)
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
            row.get_by_role("button", name="ADD CALLOUT").click()
            expect(row.get_by_role("button", name="REMOVE")).to_be_visible()
            row.get_by_role("button", name="REMOVE").click()
            expect(row.get_by_role("button", name="ADD CALLOUT")).to_be_visible()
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
