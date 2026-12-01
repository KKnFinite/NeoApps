"""Verify the same acquired count in authenticated Rain, Raiden and TV layouts."""
from datetime import timedelta
from unittest import TestCase, skipUnless
from unittest.mock import Mock

from PIL import Image
from playwright.sync_api import expect
from app.extensions import db
from app.models import MotherBrainGoogleIntegrationSetting as Setting
from app.services import google_ramp_staffing as ramp
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class RampBrowserTest(TestCase):
    def test_two_engines_share_one_observation_and_independent_toggle(self):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        fixture = case.fixture
        case.app.config["GOOGLE_MOTHERBRAIN_READER_ENABLED"] = True
        settings_path = "/motherbrain/system-settings/integrations"
        slot = list(ramp.slots(case.inside.date() + timedelta(days=1)))[-1]
        reader = Mock(return_value=338)
        for engine, mobile in ((fixture.pw.chromium, False), (fixture.pw.webkit, True)):
            with self.subTest(engine=engine.name):
                browser = engine.launch()
                try:
                    page = browser.new_page(viewport={"width": 390 if mobile else 1440, "height": 900},
                                            is_mobile=mobile, has_touch=mobile, service_workers="block")
                    fixture.login(page)
                    fixture.ready(page, settings_path)
                    section = page.locator('section[aria-labelledby="ramp-reads-title"]')
                    if not mobile:
                        section.get_by_role("button", name="ENABLE RAMP STAFFING READS").click()
                    expect(section.get_by_role("button", name="DISABLE RAMP STAFFING READS")).to_be_visible()
                    with case.app.app_context():
                        setting = Setting.query.filter_by(gateway_code="RFD", sort_name="night").one()
                        self.assertTrue(setting.ramp_staffing_reads_enabled)
                        if not mobile:
                            setting.live_polling_enabled = True
                            setting.rain_integration_mode = "neo_only"
                            setting.updated_at = slot.replace(tzinfo=None) - timedelta(hours=1)
                            db.session.commit()
                        ramp.acquire(setting.gateway_id, clock=lambda:slot, reader=reader)
                    fixture.ready(page, "/neorain/rainrock?operation_id=" + str(case.operation_id))
                    cell = page.locator('[data-rainrock-value="briefing_ramp_staffing_actual"]')
                    expect(cell).to_have_text("338")
                    expect(cell).to_have_attribute("title", f"Raiden Display!P23 · final · {slot.astimezone(ramp.CENTRAL):%H:%M %Z}")
                    self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"))
                    page.evaluate("""() => {
                        const render = window.html2canvas;
                        window.html2canvas = (report, options) => {
                            window.exportedRamp = report.querySelector('[data-rainrock-value="briefing_ramp_staffing_actual"]').textContent;
                            return render(report, options);
                        };
                    }""")
                    with page.expect_download() as download:
                        page.locator("[data-rainrock-download]").click()
                    with Image.open(download.value.path()) as image:
                        self.assertEqual((image.format, image.width), ("PNG", 2400))
                    self.assertEqual(page.evaluate("window.exportedRamp.trim()"), "338")
                    fixture.ready(page, "/neorain/daily-briefing?operation_id=" + str(case.operation_id))
                    expect(page.locator("#briefing-text")).to_contain_text("Ramp Staffing: 338/UNAVAILABLE")
                    fixture.ready(page, "/neoraiden?gateway=RFD&operation_id=" + str(case.operation_id))
                    metric = page.locator('[data-metric="ramp-staffing"]')
                    expect(metric.locator("dd")).to_have_text("338")
                    expect(page.locator('[data-metric="shift-staffing"] dd')).to_be_empty()
                    self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"))
                    if not mobile:
                        page.locator("[data-tv]").click()
                        expect(page.locator("[data-tv]")).to_have_attribute("aria-pressed","true")
                        expect(metric).to_be_visible()
                        expect(metric.locator("dd")).to_have_text("338")
                    else:
                        fixture.ready(page, settings_path)
                        section.get_by_role("button", name="DISABLE RAMP STAFFING READS").click()
                        expect(section.get_by_role("button", name="ENABLE RAMP STAFFING READS")).to_be_visible()
                        fixture.ready(page, "/neoraiden?gateway=RFD&operation_id=" + str(case.operation_id))
                        expect(metric.locator("dd")).to_contain_text("Reads off")
                finally:
                    browser.close()
        reader.assert_called_once_with()
