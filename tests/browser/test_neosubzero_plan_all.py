import os
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoSubZeroAuditEntry, NeoSubZeroDepartureDeiceEvent, SortDateOperation
from tests.browser import test_neosubzero_block_out as fixture


@unittest.skipUnless(fixture.URI, 'Requires disposable loopback PostgreSQL')
class PlanAllBrowserTest(unittest.TestCase):
    setUp = fixture.BlockOutBrowserTest.setUp

    def exercise(self, engine, width):
        case = self.case
        with patch.dict(case.app.config, {'CSRF_PROTECT_TESTING':True}), getattr(case.pw, engine).launch() as browser:
            context = browser.new_context(viewport={'width':width,'height':900}, service_workers='block')
            context.clock.install(time=case.sort_now)
            page = context.new_page()
            case.login(page)
            case.ready(page, '/neosubzero/operations?mode=outbound&ramp=Delta')
            button = page.get_by_role('button', name='PLAN ALL', exact=True)
            expect(button).to_be_visible()
            self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth - innerWidth'), 1)
            previews, posts = [], []
            page.on('request', lambda r: posts.append(r.url) if r.method == 'POST' and '/plan-all' in r.url else None)
            def cancel(dialog):
                previews.append(dialog.message)
                dialog.dismiss()
            page.once('dialog', cancel)
            button.click()
            expect(button).to_be_enabled()
            self.assertIn('RFD · NIGHT · 2026-10-22 · ALL RAMPS', previews[0])
            self.assertIn('6 eligible departure(s)', previews[0])
            self.assertIn('Type IV — Wings + Tail', previews[0])
            self.assertEqual(posts, [])
            page.once('dialog', lambda dialog: dialog.accept())
            button.click()
            expect(page.locator('[data-ops-feedback]')).to_contain_text('PLANNED 6')
            expect(button).to_be_enabled()
            self.assertEqual(len(posts), 1)
            expect(page.locator(f'[data-ops-row][data-mission-id="{case.flow_id}"]')).to_have_attribute('data-status','planned')
            skips = page.locator('[data-ops-plan-skips]')
            skips.locator('summary').click()
            expect(skips).to_contain_text('configured')
            button.click()
            expect(page.locator('[data-ops-feedback]')).to_contain_text('No eligible departures')
            self.assertEqual(len(posts), 1)
            for path, selector, attr, expected in (
                ('/neosubzero/ucc?view=ramp&ramp=Delta', f'[data-ucc-aircraft="{case.flow_id}"]',
                 'class', 'ucc-plane state-deice-planned'),
                (f'/neoraiden?gateway=RFD&operation_id={case.operation_id}', f'#rd-mission-{case.flow_id} .rd-deice',
                 'title', 'Planned'),
            ):
                board = context.new_page()
                fixture.ucc.UccBrowserTest.ready(case, board, path)
                expect(board.locator(selector).first).to_have_attribute(attr, expected)
            unplan = page.get_by_role('button', name='UNPLAN ALL', exact=True)
            expect(unplan).to_be_visible()
            expect(button.locator('xpath=following-sibling::button')).to_have_text('UNPLAN ALL')
            page.once('dialog', lambda dialog: dialog.accept())
            unplan.click()
            expect(page.locator('[data-ops-feedback]')).to_contain_text('UNPLANNED 4')
            expect(page.locator('[data-ops-ramp]')).to_have_value('Delta')
            expect(page.locator(f'[data-ops-row][data-mission-id="{case.flow_id}"]')).to_have_attribute('data-status', 'untreated')
        with case.app.app_context():
            self.assertEqual(NeoSubZeroAuditEntry.query.filter_by(action='departure_plan_all').count(), 6)
            planned = NeoSubZeroDepartureDeiceEvent.query.filter_by(treatment_plan='type_i_type_iv').all()
            self.assertEqual(len(planned), 2)
            self.assertTrue(all(e.mission.actual_block_out_datetime_utc is not None for e in planned))
            self.assertEqual(NeoSubZeroAuditEntry.query.filter_by(action='departure_unplan_all').count(), 4)
            db.session.remove()

    def test_desktop_chromium(self):
        self.exercise('chromium', 1440)

    def test_phone_webkit(self):
        self.exercise('webkit', 390)

    def test_dispatch_summary_sticks_at_monitor_and_tv_sizes(self):
        case = self.case
        evidence = Path(os.environ.get('NEO_BROWSER_EVIDENCE', 'instance/browser-evidence/neosubzero-172'))
        evidence.mkdir(parents=True, exist_ok=True)
        with case.app.app_context():
            factory = fixture.ucc.NeoSubZeroUccTest()
            factory.operation = db.session.get(SortDateOperation, case.operation_id)
            for index in range(90):
                factory._departure(f'FIX{index:03}LONG', f'N{index:03}LONGTAIL', 'SDF', 3)
            db.session.commit()
        for engine, sizes in (('chromium', ((1024, 768), (1366, 768), (1920, 1080), (3840, 2160))),
                              ('webkit', ((320, 640), (390, 844), (1366, 768), (3840, 2160)))):
            with getattr(case.pw, engine).launch() as browser:
                page = browser.new_page(viewport=dict(width=1366, height=768), service_workers='block')
                page.clock.install(time=case.sort_now)
                case.login(page)
                case.ready(page, '/neosubzero/operations?mode=outbound')
                strip = page.locator('[data-ops-deice-data]')
                for width, height in sizes:
                    with self.subTest(engine=engine, width=width):
                        page.set_viewport_size(dict(width=width, height=height))
                        page.evaluate('scrollTo(0, 0)')
                        expect(strip).to_be_visible()
                        expect(strip).to_have_count(1)
                        expect(strip).not_to_contain_text('SORT DATA')
                        expect(strip).to_contain_text('Planned')
                        self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth - innerWidth'), 1)
                        if width > 900:
                            row = page.locator('[data-ops-row]:visible').first
                            self.assertEqual(page.locator('.ops-outbound-columns > span').all_text_contents()[:5],
                                             ['FLIGHT', 'TAIL', 'DESTINATION', 'PARKING', 'ETD'])
                            metadata = row.locator('.ops-outbound-metadata > *')
                            expect(metadata).to_have_count(5)
                            boxes = [item.bounding_box() for item in metadata.all()]
                            self.assertTrue(all(a['x'] + a['width'] <= b['x'] + 1 for a, b in zip(boxes, boxes[1:])), boxes)
                        page.mouse.move(width // 2, height // 2)
                        page.mouse.wheel(0, 650)
                        page.wait_for_function('scrollY > 250')
                        page.wait_for_function("""() => {
                            const strip = document.querySelector('[data-ops-deice-data]').getBoundingClientRect();
                            const header = document.querySelector(innerWidth > 900 ?
                                '[data-operational-topbar]' : '.operational-mobile-header').getBoundingClientRect();
                            return Math.abs(strip.top - Math.max(0, header.bottom)) <= 2;
                        }""")
                        geometry = strip.evaluate("""element => {
                            const box = element.getBoundingClientRect();
                            const header = document.querySelector(innerWidth > 900 ?
                                '[data-operational-topbar]' : '.operational-mobile-header').getBoundingClientRect();
                            const hit = document.elementFromPoint(box.left + 6, box.top + box.height / 2);
                            return {top: box.top, header: Math.max(0, header.bottom), hit: element.contains(hit)};
                        }""")
                        self.assertLessEqual(abs(geometry['top'] - geometry['header']), 2, geometry)
                        self.assertTrue(geometry['hit'], geometry)
                        if width in (390, 1366, 3840):
                            page.screenshot(path=str(evidence / f'dispatch-sticky-{engine}-{width}x{height}.png'))
                page.evaluate('scrollTo(0, 0)')
                page.locator('.operational-desktop-sidebar [data-operational-board-toggle]').click()
                expect(page.locator('[data-operational-topbar]')).to_be_hidden()
                page.mouse.move(1150, 500)
                page.mouse.wheel(0, 650)
                page.wait_for_function('scrollY > 250')
                self.assertLessEqual(abs(strip.bounding_box()['y']), 2)
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth - innerWidth'), 1)
                page.screenshot(path=str(evidence / f'dispatch-board-view-{engine}-3840x2160.png'))
                background = []
                page.on('request', lambda req: background.append(req.url) if '/operations/revision' in req.url else None)
                page.clock.set_system_time(case.sort_now + timedelta(hours=12))
                self.assertFalse(page.evaluate('window.NeoLiveUpdates.insidePhysicalSort()'))
                page.clock.fast_forward(30_000)
                self.assertEqual(background, [])
