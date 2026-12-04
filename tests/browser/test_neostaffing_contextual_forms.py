"""Signed-in feedback checks with local synthetic Staffing data."""
import unittest

from playwright.sync_api import expect

from tests.browser.test_mobile_drawer import MobileDrawerBrowserTest


class StaffingContextualFormsTest(unittest.TestCase):
    def test_holiday_rule_error_preserves_draft_then_commits_in_both_browsers(self):
        fixture = MobileDrawerBrowserTest
        fixture.setUpClass()
        self.addCleanup(fixture.tearDownClass)
        for engine, width in (("chromium", 1440), ("webkit", 390)):
            with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                page = browser.new_page(viewport={"width": width, "height": 900}, service_workers="block")
                fixture().login(page)
                fixture().ready(page, "/neostaffing/settings")
                form = page.locator(".neostaffing-settings-add")
                name = form.locator('[name="name"]')
                day = form.locator('[name="day_of_month"]')
                title = f"Local feedback holiday {engine}"
                name.fill(title)
                form.locator('[name="month"]').select_option("2")
                day.fill("31")
                with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/floating-holidays")) as rejected:
                    form.get_by_role("button", name="ADD RULE").click()
                self.assertEqual(rejected.value.status, 422)
                expect(day.locator("xpath=following-sibling::*[1]")).to_have_css("color", "rgb(255, 176, 184)")
                expect(day).to_be_focused()
                expect(day).to_have_value("31")
                expect(name).to_have_value(title)
                expect(form.locator('[name="month"]')).to_have_value("2")
                # Select a distinct valid date for each browser using the same DB.
                day.fill("27" if engine == "chromium" else "28")
                form.get_by_role("button", name="ADD RULE").click()
                expect(page.get_by_text("Floating Holiday rule saved.", exact=True)).to_have_css("color", "rgb(162, 242, 196)")
                expect(page.locator(f'.neostaffing-settings-holidays [name="name"][value="{title}"]')).to_have_count(1)
