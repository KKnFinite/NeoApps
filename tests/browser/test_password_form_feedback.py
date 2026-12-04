"""Verify contextual password errors without echoing any submitted secret."""
from unittest import TestCase, skipUnless

from playwright.sync_api import expect

from app.extensions import db
from app.models import User
from app.services.user_tokens import PASSWORD_RESET, create_user_token
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class PasswordFeedbackBrowserTest(TestCase):
    def test_desktop_chromium(self):
        self.exercise("chromium", mobile=False)

    def test_mobile_webkit(self):
        self.exercise("webkit", mobile=True)

    def exercise(self, engine, mobile):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.app.app_context():
            user = User.query.filter_by(username="drawer-watcher").one()
            token, _ = create_user_token(user, PASSWORD_RESET)
            db.session.commit()
        options = dict(viewport={"width": 390 if mobile else 1440, "height": 900},
                       is_mobile=mobile, has_touch=mobile)
        password = "isolated river lantern passphrase"
        incorrect = "isolated incorrect demo phrase"
        with getattr(case.fixture.pw, engine).launch() as browser:
            signed_in = browser.new_page(**options)
            case.fixture.login(signed_in)
            case.fixture.ready(signed_in, "/change-password")
            current = signed_in.locator('[name="current_password"]')
            current.fill(incorrect)
            signed_in.locator('[name="password"]').fill(password)
            signed_in.locator('[name="confirm_password"]').fill(password)
            signed_in.get_by_role("button", name="Change Password").click()
            self.check_error(signed_in, current, "Current password is incorrect.", (incorrect, password))

            reset = browser.new_page(**options)
            case.fixture.ready(reset, "/reset-password/" + token)
            confirmation = reset.locator('[name="confirm_password"]')
            reset.locator('[name="password"]').fill(password)
            confirmation.fill(incorrect)
            reset.get_by_role("button", name="Update Password").click()
            self.check_error(reset, confirmation, "Passwords do not match.", (incorrect, password))
            reset.locator('[name="password"]').fill(password)
            confirmation.fill(password)
            reset.get_by_role("button", name="Update Password").click()
            receipt = reset.locator(".command-login-form").get_by_text("Password reset complete.", exact=False)
            expect(receipt).to_be_visible()
            expect(receipt).to_have_css("color", "rgb(162, 242, 196)")

    def check_error(self, page, field, text, secrets):
        expect(field).to_be_focused()
        expect(field).to_have_attribute("aria-invalid", "true")
        error = page.locator("#" + field.get_attribute("aria-describedby"))
        expect(error).to_have_text(text)
        expect(error).to_have_css("color", "rgb(255, 176, 184)")
        self.assertGreaterEqual(error.bounding_box()["y"], field.bounding_box()["y"] + field.bounding_box()["height"])
        self.assertTrue(all(value == "" for value in page.locator("input[type=password]").evaluate_all(
            "inputs => inputs.map(input => input.value)")))
        for secret in secrets:
            self.assertNotIn(secret, page.content())
