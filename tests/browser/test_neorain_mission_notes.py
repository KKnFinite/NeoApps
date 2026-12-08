"""Legacy note editing in Delay Info and Rainrock's PNG visibility contract."""
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import unittest
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import expect

from app.extensions import db
from app.models import Gateway, NeoRainDelayInfo, NeoRainMissionNote, SortDateMission, SortDateOperation
from app.services.google_rain_integration_mode import set_rain_integration_mode
from tests.browser import test_neorain_compact_overrides as fixture
from tests.browser import test_mobile_drawer
from tests import test_motherbrain_block_out_authority_postgres as pg


class NeoRainMissionNotesBrowserTest(unittest.TestCase):
    @classmethod
    def _start_rain(cls):
        if not pg.URI:
            cls.rain.setUpClass()
            return

        class Cleanup:
            addCleanup = cls.addClassCleanup

        pg.postgres_setup(Cleanup(), test_mobile_drawer, cls.rain.setUpClass)

    @classmethod
    def setUpClass(cls):
        cls.rain = fixture.CompactRainBrowserTest
        cls._start_rain()
        cls.addClassCleanup(cls.rain.tearDownClass)
        cls.env = cls.rain.fixture
        cls.evidence = Path("instance/browser-evidence/issue90")
        cls.evidence.mkdir(parents=True, exist_ok=True)
        with cls.env.app.app_context():
            gateway = Gateway.query.filter_by(code="RFD").one()
            set_rain_integration_mode(gateway, "night", "neo_only")
            db.session.get(SortDateMission, cls.rain.ids["arrival"]).arrival_status = "cancelled"
            db.session.add_all([
                NeoRainMissionNote(sort_date_mission_id=cls.rain.ids["arrival"], text="Mechanical issue"),
                NeoRainDelayInfo(sort_date_mission_id=cls.rain.ids["departure"], minutes=15, code="WX", notes="Weather delay"),
                NeoRainMissionNote(sort_date_mission_id=cls.rain.ids["departure"], text="Aircraft reassigned to East ramp"),
            ])
            db.session.commit()

    def test_legacy_editor_and_report_export(self):
        for engine, width in (("chromium", 1440), ("webkit", 390)):
            with self.subTest(engine=engine), getattr(self.env.pw, engine).launch() as browser, \
                    patch("app.services.neorain_reports.read_google_recap", side_effect=AssertionError("Unexpected Google read")):
                page = browser.new_page(viewport={"width": width, "height": 880}, accept_downloads=True,
                                        is_mobile=engine == "webkit", has_touch=engine == "webkit",
                                        service_workers="block")
                at = self.rain.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
                page.clock.install(time=at - timedelta(minutes=1))
                page.clock.pause_at(at)
                self.rain().login_for_sort(page)
                self.env().ready(page, "/neorain/inbound")
                arrival_id = self.rain.ids["arrival"]
                if width > 900:
                    page.locator(f'[aria-controls="delay-info-{arrival_id}"]').click()
                    panel = page.locator(f'#delay-info-{arrival_id}')
                else:
                    mobile = page.locator(f'#mobile-flight-{arrival_id}')
                    mobile.locator('[data-neorain-mobile-row-open]').click()
                    panel = mobile.locator('[data-neorain-mobile-delay]')
                    panel.locator('summary').click()
                expect(panel.locator('.neorain-delay-existing-row')).to_have_count(1)
                expect(page.locator('[data-mission-notes]')).to_have_count(0)
                form = panel.locator('.neorain-delay-existing-row .neorain-delay-line-form')
                expect(form.locator('[name="minutes"]')).to_have_value('')
                expect(form.locator('[name="code"]')).to_have_value('')
                form.get_by_role('textbox', name='Notes', exact=True).fill('Mechanical issue; aircraft removed')
                with page.expect_response(lambda response:
                        response.url.endswith('/neorain/delay-info') and response.request.method == 'POST') as saved:
                    form.get_by_role('button', name='SAVE', exact=True).click()
                self.assertEqual(saved.value.status, 200)
                expect(panel.locator('[data-feedback-state="success"]')).to_have_text('DELAY INFO SAVED.')
                page.screenshot(path=self.evidence / f"legacy-editor-{engine}.png")
                filter_button = page.get_by_role("button", name="HIDE CANCELLED", exact=True)
                filter_button.click()
                expect(panel).to_be_hidden()
                row = page.locator(f'[data-neorain-mission-id="{arrival_id}"]:visible')
                expect(row).to_have_count(0)
                self.env().ready(page, "/neorain/outbound")
                expect(filter_button).to_have_attribute("aria-pressed", "true")
                departure_id = self.rain.ids["departure"]
                departure = page.locator(f'[data-neorain-mission-id="{departure_id}"]:visible')
                expect(departure).to_have_count(1)
                for status, visible in (("cancelled", 0), ("cancelled", 0), ("scheduled", 1)):
                    with self.env.app.app_context():
                        db.session.get(SortDateMission, departure_id).departure_status = status
                        db.session.commit()
                    with page.expect_response(lambda res: "/outbound/revision" in res.url) as poll:
                        page.clock.fast_forward(30000)
                    self.assertEqual(poll.value.status, 200)
                    expect(departure).to_have_count(visible)
                page.reload()
                expect(filter_button).to_have_attribute("aria-pressed", "true")
                expect(departure).to_have_count(1)

                self.env().ready(page, "/neorain/daily-briefing")
                preview = page.locator("#briefing-text")
                cancellation = "UPS123 — CANCELLED — Mechanical issue; aircraft removed"
                report_filter = page.get_by_role("button", name="HIDE CANCELLED", exact=True)
                expect(report_filter).to_have_attribute("aria-pressed", "true")
                expect(preview).not_to_contain_text(cancellation)
                totals = [line for line in preview.inner_text().splitlines() if " late for " in line]
                report_filter.click()
                expect(preview).to_contain_text(cancellation)
                self.assertEqual(totals, [line for line in preview.inner_text().splitlines() if " late for " in line])
                expect(preview).not_to_contain_text("Aircraft reassigned to East ramp")
                toggle = page.locator("#briefing-delay-details")
                toggle.check()
                expect(preview).to_contain_text(cancellation)
                expect(preview).to_contain_text("15 WX - Weather delay; Aircraft reassigned to East ramp")
                expect(preview).not_to_contain_text("Mission Notes")
                toggle.uncheck()
                expect(preview).to_contain_text(cancellation)
                expect(preview).not_to_contain_text("Aircraft reassigned to East ramp")

                self.env().ready(page, "/neorain/rainrock")
                cancelled = page.locator(f'[data-rainrock-flight="{arrival_id}"]')
                details = page.locator(f'[data-rainrock-flight="{self.rain.ids["departure"]}"] .rainrock-delay')
                self.assertEqual(cancelled.inner_text().strip(), cancellation)
                self.assertEqual(details.inner_text().strip(), "15 WX - Weather delay")
                page.locator("[data-rainrock-notes]").check()
                self.assertEqual(details.inner_text().strip(), "15 WX - Weather delay; Aircraft reassigned to East ramp")
                self.assertEqual(cancelled.inner_text().strip(), cancellation)
                page.clock.resume()
                page.evaluate("""() => {
                    const capture = window.html2canvas;
                    window.html2canvas = (report, options) => {
                        window.capturedDetails = report.innerText;
                        return capture(report, options);
                    };
                }""")
                with page.expect_download(timeout=25000) as download:
                    page.locator("[data-rainrock-download]").click()
                file = self.evidence / f"rainrock-{engine}.png"
                download.value.save_as(file)
                with Image.open(file) as image:
                    self.assertGreater(image.width, 900)
                    self.assertGreater(image.height, 100)
                export = page.evaluate("window.capturedDetails")
                self.assertIn("15 WX - Weather delay; Aircraft reassigned to East ramp", export)
                self.assertIn("UPS123 — CANCELLED — Mechanical issue; aircraft removed", export)

                report_filter.click()
                expect(cancelled).to_be_hidden()
                expect(details).to_be_visible()
                with page.expect_download(timeout=25000) as filtered:
                    page.locator("[data-rainrock-download]").click()
                shorter = self.evidence / f"rainrock-filtered-{engine}.png"
                filtered.value.save_as(shorter)
                self.assertNotIn(cancellation, page.evaluate("window.capturedDetails"))
                with Image.open(file) as original, Image.open(shorter) as reduced:
                    self.assertGreater(reduced.height, 100)
                    self.assertNotEqual(reduced.tobytes(), original.tobytes())
                expect(page.locator('.rainrock-no-active-flights')).to_be_visible()
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)

                operation_id = self.rain.operation_id
                try:
                    with self.env.app.app_context():
                        db.session.get(SortDateOperation, operation_id).archived_at_utc = datetime(2026, 12, 8, 11)
                        db.session.commit()
                    with patch("app.neonodes.neorain.routes.current_neorain_outbound_operation", return_value=None):
                        for tab in ("rainrock", "daily-briefing"):
                            self.env().ready(page, f"/neorain/reports?tab={tab}&operation_id={operation_id}")
                            expect(page.get_by_text("Historical Sort", exact=True)).to_be_visible()
                            expect(report_filter).to_have_attribute("aria-pressed", "true")
                            expect(page.locator("[data-auto-state-url]")).to_have_count(0)
                            if tab == "rainrock":
                                expect(cancelled).to_be_hidden()
                            else:
                                expect(preview).not_to_contain_text(cancellation)
                finally:
                    with self.env.app.app_context():
                        db.session.get(SortDateOperation, operation_id).archived_at_utc = None
                        db.session.commit()
