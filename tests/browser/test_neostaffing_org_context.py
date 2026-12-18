"""Org Chart mutations and navigation in two browsers with disposable PostgreSQL."""

from threading import Thread
import unittest
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app.extensions import db
from app.models import PortalAppAccess, StaffingUnit
from app.services.permission_rules import ensure_default_permission_rules
from tests import test_account_foundation_postgres as fixture
from tests.test_account_security_phase1 import PASSWORD, fixture_user


@unittest.skipUnless(fixture.URI, "Requires disposable loopback PostgreSQL")
class OrgContextBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.AccountFoundationPostgresTest.setUpClass.__func__(cls)
        cls.app.config.update(CSRF_PROTECT_TESTING=True, SESSION_COOKIE_SECURE=False)
        with cls.app.app_context():
            ensure_default_permission_rules()
            db.session.commit()
        cls.server = make_server("127.0.0.1", 0, cls.app, threaded=True)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        fixture.AccountFoundationPostgresTest.tearDownClass.__func__(cls)

    def test_org_context_after_success_and_validation_failure(self):
        with sync_playwright() as playwright:
            for engine, width in (("chromium", 1440), ("webkit", 390)):
                with self.subTest(engine=engine):
                    email, source_id, target_id, other_id, root_id = self._seed()
                    with getattr(playwright, engine).launch() as browser:
                        page = browser.new_page(viewport={"width": width, "height": 700}, has_touch=width == 390)
                        page.goto(self.origin + "/login")
                        page.locator("[name=email]").fill(email)
                        page.locator("[name=password]").fill(PASSWORD)
                        page.locator("form button[type=submit]").first.click()
                        page.wait_for_url(lambda url: "/login" not in url)
                        self._exercise(page, source_id, target_id, other_id, root_id)

    def _seed(self):
        with self.app.app_context():
            suffix = uuid4().hex[:8]
            admin = fixture_user("org" + suffix, platform="grandmaster")
            db.session.add(PortalAppAccess(
                user_id=admin.id, app_code="neostaffing", status="approved", role="master", is_active=True,
            ))
            sort = StaffingUnit(unit_type="sort", name="Test Sort " + suffix)
            empty = StaffingUnit(unit_type="sort", name="Empty Root " + suffix)
            hub = StaffingUnit(unit_type="operation", name="Hub", parent=sort)
            source = StaffingUnit(unit_type="department", name="Source", parent=hub)
            target = StaffingUnit(unit_type="department", name="Target", parent=hub)
            other = StaffingUnit(unit_type="department", name="Other", parent=hub)
            fixtures = [sort, empty, hub, source, target, other]
            fixtures.extend(
                StaffingUnit(unit_type="work_area", name=f"{parent.name} Area {index:02}", parent=parent)
                for parent, count in ((source, 20), (target, 2), (other, 2))
                for index in range(count)
            )
            db.session.add_all(fixtures)
            db.session.commit()
            return admin.email, source.id, target.id, other.id, empty.id

    def _exercise(self, page, source_id, target_id, other_id, root_id):
        base = self.origin + "/neostaffing/org-chart?view=structure"
        page.goto(f"{base}&unit_id={source_id}")
        tree = page.locator("[data-org-tree]")
        inspector = page.locator("[data-org-inspector]")
        heading = inspector.locator("h2")
        source, target, other = (tree.locator(f'[data-org-branch="{unit}"]')
                                 for unit in (source_id, target_id, other_id))
        actions = inspector.locator('[data-org-section="actions"]')
        add = inspector.locator('[data-org-section="add"]')
        headcount = inspector.locator('[data-org-section="headcount"]')

        expect(tree.locator("details[open]")).to_have_count(0)
        tree.get_by_text("Hub", exact=True).first.click()
        source.locator(":scope > summary").click()
        page.reload()
        expect(source).to_be_visible()
        expect(source).to_have_attribute("open", "")
        actions.locator(":scope > summary").click()
        add.locator(":scope > summary").click()
        add.locator("[name=name]").fill("Disposable child")
        self._submit(page, add.get_by_role("button", name="+ Work Area", exact=True), "Staffing unit added.")
        expect(heading).to_have_text("Source")
        expect(actions).to_have_attribute("open", "")
        expect(add).to_have_attribute("open", "")
        expect(target).not_to_have_attribute("open", "")
        expect(other).not_to_have_attribute("open", "")

        source.get_by_role("link", name="Disposable child", exact=True).click()
        expect(heading).to_have_text("Disposable child")
        edit = actions.locator('form[action$="/update"]')
        edit.locator("[name=name]").fill("Renamed child")
        edit.locator("[name=display_order]").fill("4")
        self._submit(page, edit.get_by_role("button", name="Save Unit"), "Staffing unit updated.")
        expect(heading).to_have_text("Renamed child")
        expect(edit.locator("[name=display_order]")).to_have_value("4")
        expect(source.get_by_role("link", name="Renamed child")).to_have_attribute("aria-current", "page")

        headcount.locator(":scope > summary").click()
        headcount.locator("[name=required_headcount]").fill("5")
        save_hc = headcount.get_by_role("button", name="Save headcount")
        save_hc.scroll_into_view_if_needed()
        offset = inspector.evaluate("el => el.getBoundingClientRect().top")
        self._submit(page, save_hc, "Planned staffing updated.")
        page.wait_for_function(
            """offset => Math.abs(document.querySelector('[data-org-inspector]').getBoundingClientRect().top - offset) < 65""",
            arg=offset,
        )
        expect(headcount.locator("[name=required_headcount]")).to_have_value("5")
        expect(actions).to_have_attribute("open", "")

        edit.locator("[name=name]").fill("   ")
        self._submit(page, edit.get_by_role("button", name="Save Unit"), "Unit name is required")
        expect(edit.locator("[name=name]")).to_have_value("   ")
        expect(edit.locator("[name=name]")).to_be_focused()
        expect(edit.get_by_text("Unit name is required", exact=False)).to_have_css("color", "rgb(255, 176, 184)")
        expect(heading).to_have_text("Renamed child")
        expect(headcount).to_have_attribute("open", "")
        expect(other).not_to_have_attribute("open", "")

        edit.locator("[name=name]").fill("Renamed child")
        edit.locator("[name=parent_id]").select_option(str(target_id))
        self._submit(page, edit.get_by_role("button", name="Save Unit"), "Staffing unit updated.")
        expect(target).not_to_have_attribute("open", "")
        target.locator(":scope > summary").click()
        moved = target.get_by_role("link", name="Renamed child", exact=True)
        expect(moved).to_be_visible()
        expect(moved).to_have_attribute("aria-current", "page")
        expect(other).not_to_have_attribute("open", "")

        self._submit(page, actions.get_by_role("button", name="Deactivate", exact=True), "Staffing unit status updated.")
        expect(heading).to_have_text("Renamed child")
        expect(headcount).to_have_attribute("open", "")
        expect(target.get_by_role("link", name="Renamed child · Inactive")).to_have_attribute("aria-current", "page")

        self._submit(page, actions.get_by_role("button", name="Delete unit"), "Staffing unit deleted.")
        expect(heading).to_have_text("Target")
        expect(actions).to_have_attribute("open", "")
        expect(other).not_to_have_attribute("open", "")
        actions.get_by_role("button", name="Delete unit").click()
        expect(actions.get_by_text("Remove child units before deleting this unit.", exact=False)).to_have_css("color", "rgb(255, 176, 184)")
        expect(heading).to_have_text("Target")
        expect(actions).to_have_attribute("open", "")
        expect(other).not_to_have_attribute("open", "")

        page.goto(self.origin + "/neostaffing/menu")
        page.goto(f"{base}&unit_id={root_id}")
        expect(tree.locator("details[open]")).to_have_count(0)
        expect(actions).not_to_have_attribute("open", "")
        actions.locator(":scope > summary").click()
        self._submit(page, actions.get_by_role("button", name="Delete unit"), "Staffing unit deleted.")
        expect(tree.locator(".v11-sort-node[aria-current=page]")).to_have_count(1)
        expect(heading).not_to_have_text("Structure Inspector")

    def _submit(self, page, button, feedback):
        with page.expect_navigation(wait_until="load"):
            button.click()
        expect(page.get_by_text(feedback, exact=False)).to_be_visible()
