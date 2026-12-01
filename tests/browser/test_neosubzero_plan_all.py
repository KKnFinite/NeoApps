import unittest
from unittest.mock import patch

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoSubZeroAuditEntry, NeoSubZeroDepartureDeiceEvent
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
                 'title', 'PLANNED'),
            ):
                board = context.new_page()
                fixture.ucc.UccBrowserTest.ready(case, board, path)
                expect(board.locator(selector).first).to_have_attribute(attr, expected)
        with case.app.app_context():
            self.assertEqual(NeoSubZeroAuditEntry.query.filter_by(action='departure_plan_all').count(), 6)
            planned = NeoSubZeroDepartureDeiceEvent.query.filter_by(treatment_plan='type_i_type_iv').all()
            self.assertEqual(len(planned), 6)
            self.assertTrue(all(e.pass1_surface_area == e.pass2_surface_area == 'wings_tail' for e in planned))
            db.session.remove()

    def test_desktop_chromium(self):
        self.exercise('chromium', 1440)

    def test_phone_webkit(self):
        self.exercise('webkit', 390)
