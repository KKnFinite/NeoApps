"""Verify the same acquired count in authenticated Rain, Raiden and TV layouts."""
from datetime import timedelta
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import Mock

from PIL import Image
from playwright.sync_api import expect
from app.extensions import db
from app.models import SortDateOperation, MotherBrainGoogleIntegrationSetting as Setting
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
        payroll_reader = Mock(return_value=473)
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
                        section.get_by_role("button", name="ENABLE LOAD/UNLOAD STAFFING READS").click()
                    expect(section.get_by_role("button", name="DISABLE LOAD/UNLOAD STAFFING READS")).to_be_visible()
                    with case.app.app_context():
                        setting = Setting.query.filter_by(gateway_code="RFD", sort_name="night").one()
                        self.assertTrue(setting.ramp_staffing_reads_enabled)
                        if not mobile:
                            setting.live_polling_enabled = True
                            setting.rain_integration_mode = "neo_only"
                            setting.updated_at = slot.replace(tzinfo=None) - timedelta(hours=1)
                            op = db.session.get(SortDateOperation, case.operation_id)
                            op.generated_at_utc = slot.replace(tzinfo=None)
                            op.ramp_staffing_observation = {"payroll": {"status": "queued"}}
                            db.session.commit()
                        ramp.acquire(setting.gateway_id, payroll=True, clock=lambda:slot, reader=payroll_reader)
                        ramp.acquire(setting.gateway_id, clock=lambda:slot, reader=reader)
                    fixture.ready(page, "/neorain/rainrock?operation_id=" + str(case.operation_id))
                    table = page.get_by_role("table", name="Ramp and Hub staffing")
                    self.assertEqual(table.get_by_role("columnheader").all_text_contents(), ["Staffing", "On Payroll", "Planned to Work", "Actual Worked"])
                    self.assertEqual(table.get_by_role("rowheader").all_text_contents(), ["Ramp", "Hub"])
                    cell = page.locator('[data-rainrock-value="briefing_ramp_staffing_actual"]')
                    page.locator("[data-sort-inputs] > summary").click()
                    grid = page.get_by_role("table", name="Staffing inputs")
                    self.assertEqual(grid.get_by_role("rowheader").all_text_contents(), ["Hub", "Shift", "Load/Unload"])
                    self.assertEqual(grid.get_by_role("columnheader").all_text_contents(), ["Area", "On Payroll", "Planned to Work", "Actual Worked"])
                    expect(grid.locator("input")).to_have_count(9)
                    load = grid.get_by_role("textbox", name="Load/Unload Actual Worked")
                    expect(load).to_have_attribute("placeholder", "338")
                    expect(load).to_have_attribute("title", f"Raiden Display!P23 · final · {slot.astimezone(ramp.CENTRAL):%H:%M %Z} · 338")
                    if not mobile:
                        expect(grid.get_by_role("textbox", name="Load/Unload On Payroll")).to_have_attribute("placeholder", "473")
                    shift = 22 if mobile else 17
                    if not mobile:
                        expect(cell).to_have_text("—")
                    for label, count in (("Hub On Payroll", 150), ("Hub Actual Worked", 0),
                                         ("Shift On Payroll", 25), ("Load/Unload On Payroll", 355),
                                         ("Hub Planned to Work", 145), ("Shift Planned to Work", 20),
                                         ("Load/Unload Planned to Work", 315), ("Shift Actual Worked", shift)):
                        grid.get_by_role("textbox", name=label).fill(str(count))
                    page.locator("h1").click()
                    total = str(338 + shift)
                    expect(cell).to_have_text(total)
                    expect(page.locator('[data-rainrock-value="ramp_actual_payroll"]')).to_have_text("380")
                    expect(page.locator('[data-rainrock-value="briefing_hub_staffing_actual"]')).to_have_text("0")
                    expect(page.locator('[data-report-save-status]')).to_have_text("Auto-saves")
                    expect(page.locator('[data-rainrock-value="briefing_ramp_staffing_planned"]')).to_have_text("335")
                    if mobile:
                        for width in (320, 375, 430, 390):
                            page.set_viewport_size({"width": width, "height": 844})
                            self.assertTrue(grid.evaluate("""table => {
                                const rect = table.getBoundingClientRect();
                                return rect.left >= 0 && rect.right <= innerWidth + 1 &&
                                  [...table.querySelectorAll('input,th')].every(el =>
                                    el.getBoundingClientRect().right <= rect.right + 1 &&
                                    el.scrollWidth <= el.clientWidth + 1);
                            }"""), width)
                    self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"))
                    evidence = Path("instance/browser-evidence/issue137")
                    evidence.mkdir(parents=True, exist_ok=True)
                    grid.screenshot(path=str(evidence / f"{engine.name}-inputs.png"))
                    page.locator('[data-rainrock-report]').screenshot(path=str(evidence / f"{engine.name}-report.png"))
                    page.evaluate("""() => {
                        const render = window.html2canvas;
                        window.html2canvas = (report, options) => {
                            window.exportedStaffing = [...report.querySelectorAll('.rainrock-staffing-matrix thead th')].map(th => th.textContent);
                            window.exportedRamp = report.querySelector('[data-rainrock-value="briefing_ramp_staffing_actual"]').textContent;
                            window.exportedPlan = report.querySelector('[data-rainrock-value="briefing_ramp_staffing_planned"]').textContent;
                            return render(report, options);
                        };
                    }""")
                    with page.expect_download() as download:
                        page.locator("[data-rainrock-download]").click()
                    png = evidence / f"{engine.name}-export.png"
                    download.value.save_as(png)
                    with Image.open(png) as image:
                        self.assertEqual((image.format, image.width), ("PNG", 2400))
                    self.assertEqual(page.evaluate("window.exportedStaffing"), ["Staffing", "On Payroll", "Planned to Work", "Actual Worked"])
                    self.assertEqual(page.evaluate("window.exportedRamp.trim()"), total)
                    self.assertEqual(page.evaluate("window.exportedPlan.trim()"), "335")
                    fixture.ready(page, "/neorain/daily-briefing?operation_id=" + str(case.operation_id))
                    briefing = page.locator("#briefing-text")
                    page.evaluate("navigator.clipboard.writeText = async value => { window.copiedBriefing = value; }")
                    for detailed in (False, True):
                        page.locator("#briefing-delay-details").set_checked(detailed)
                        expect(briefing).to_contain_text(f"Ramp Staffing: 335/{total}")
                        expect(briefing).to_contain_text("Hub Staffing: 145/0")
                        page.locator("#copy-briefing").click()
                        self.assertEqual(page.evaluate("window.copiedBriefing"), briefing.inner_text())
                    fixture.ready(page, "/neoraiden?gateway=RFD&operation_id=" + str(case.operation_id))
                    metric = page.locator('[data-metric="ramp-staffing"]')
                    expect(metric.locator("dt")).to_have_text("Load/Unload")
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
                        section.get_by_role("button", name="DISABLE LOAD/UNLOAD STAFFING READS").click()
                        expect(section.get_by_role("button", name="ENABLE LOAD/UNLOAD STAFFING READS")).to_be_visible()
                        fixture.ready(page, "/neoraiden?gateway=RFD&operation_id=" + str(case.operation_id))
                        expect(metric.locator("dd")).to_contain_text("Reads off")
                finally:
                    browser.close()
        reader.assert_called_once_with()
        payroll_reader.assert_called_once_with()
