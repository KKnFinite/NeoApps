"""Signed-in Dispatch and DUCC on the shared loopback PostgreSQL fixture."""
import re
import unittest
from datetime import datetime

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoSubZeroAuditEntry, SortDateMission, SortDateOperation, User
from app.neonodes.neosubzero.services import mutate_pretreat
from app.services.neosubzero_departure_deice import mutate_departure_deice
from tests.browser import test_neosubzero_block_out as pg
from tests.browser import test_neosubzero_ucc as ucc


@unittest.skipUnless(pg.URI, 'Requires disposable loopback PostgreSQL')
class SubZeroBrowserTest(unittest.TestCase):
    setUp = pg.BlockOutBrowserTest.setUp

    def test_ducc_live_activity_and_reset(self):
        case = self.case
        with case.pw.chromium.launch() as browser:
            for tv in (False, True):
                page = browser.new_page(viewport={'width': 1920, 'height': 1080}, service_workers='block')
                case.login(page)
                page.clock.install(time=case.sort_now)
                if tv:
                    page.add_init_script("localStorage.setItem('neoapps.neosubzero.ucc.tv-mode','1')")
                ucc.UccBrowserTest.ready(case, page, '/neosubzero/ucc')
                attr = 'data-ucc-projected-aircraft' if tv else 'data-ucc-aircraft'
                card = page.locator(f'[{attr}="{case.flow_id}"]:visible')
                neutral_surfaces = {}
                status_colors = {}
                for action, state in ((None, 'normal'), ('initial_contact', 'deice-planned'),
                                      ('pad', 'deice-planned'), ('reset', 'normal')):
                    if action:
                        with case.app.app_context():
                            mission = db.session.get(SortDateMission, case.flow_id)
                            if action == 'pad':
                                mission.actual_block_out_datetime_utc = datetime(2026, 10, 23, 2, 55)
                                mission.actual_block_out_source = 'google_motherbrain'
                            else:
                                mutate_departure_deice(db.session.get(SortDateOperation, case.operation_id),
                                    mission, action, {'confirm_reset': '1'},
                                    actor_id=User.query.filter_by(username='drawer-admin').one().id)
                                if action == 'reset':
                                    mission.actual_block_out_datetime_utc = None
                                    mission.actual_block_out_source = 'unknown'
                            db.session.commit()
                        page.clock.fast_forward(31000)
                    expect(card).to_have_class(re.compile('state-' + state))
                    pad = '.ucc-tv-pad' if tv else '[data-ucc-deice-pad]'
                    on_pad = action == 'pad'
                    expect(page.locator(pad).locator(card)).to_have_count(int(on_pad))
                    if not on_pad:
                        placeholder = '.ucc-tv-pad-idle .ucc-tv-plane-icon' if tv else '.ucc-pad-outline'
                        expect(page.locator(placeholder).first).to_be_visible()
                    inverted = state != 'normal' and not on_pad
                    for theme in ('dark', 'light'):
                        if tv:
                            if theme == 'light':
                                page.locator('.ucc-tv-theme').click()
                        else:
                            page.emulate_media(color_scheme=theme)
                        icon = card.locator('.ucc-plane-icon,.ucc-tv-plane-icon')
                        expect(icon).to_be_visible()
                        self.assertEqual(icon.evaluate('e=>getComputedStyle(e).boxShadow') == 'none', not inverted)
                        self.assertEqual(card.evaluate('e=>getComputedStyle(e).backgroundColor') ==
                                         'rgba(0, 0, 0, 0)', inverted)
                        if state == 'normal':
                            neutral_surfaces[theme] = card.evaluate('e=>getComputedStyle(e).backgroundColor')
                        if inverted:
                            status_colors[theme] = icon.evaluate('e=>getComputedStyle(e).boxShadow.split(")")[0] + ")"')
                        if on_pad:
                            expect(card).to_have_css('background-color', neutral_surfaces[theme])
                            expect(icon).to_have_css('background-color', status_colors[theme])
                            self.assertNotEqual(icon.evaluate('e=>getComputedStyle(e).maskImage'), 'none')
                    if tv:
                        page.locator('.ucc-tv-theme').click()
                page.close()

    def exercise(self, engine, width):
        case = self.case
        with case.app.app_context():
            operation = db.session.get(SortDateOperation, case.operation_id)
            mission = db.session.get(SortDateMission, case.flow_id)
            mutate_pretreat(operation, mission, 'save_treatment', dict(
                pass1_start='2350', pass1_end='2358', pass2_start='0003', pass2_end='0010'),
                actor_id=User.query.filter_by(username='drawer-admin').one().id)
            db.session.commit()

        with getattr(case.pw, engine).launch() as browser:
            page = browser.new_page(viewport={'width': width, 'height': 900}, service_workers='block')
            case.login(page)
            page.clock.install(time=case.sort_now)
            case.ready(page, f'/neosubzero/pretreat?mission={case.flow_id}')
            row = page.locator(f'[data-ops-row][data-mission-id="{case.flow_id}"]')
            form = row.locator('[data-ops-inline-treatment]')
            edit = row.get_by_role('button', name='EDIT TIMES')
            apply = form.locator('[data-ops-apply-correction]')
            start = form.locator('[name=pass2_start]')
            expect(row).to_have_attribute('data-status', 'fin')
            edit.click()
            start.fill('23:55')
            with page.expect_response(lambda r: r.url.endswith('/operations/mutate')) as result:
                apply.click()
            self.assertEqual(result.value.status, 409)
            expect(start).to_have_value('23:55')
            form.get_by_role('button', name='CANCEL').click()
            expect(start).to_have_value('00:03')
            expect(start).not_to_be_editable()
            edit.click()
            corrected = dict(pass1_start='23:51', pass1_end='23:59', pass2_start='00:04', pass2_end='00:11')
            for name, value in corrected.items():
                form.locator(f'[name={name}]').fill(value)
            expect(row).to_have_attribute('data-status', 'fin')
            case.submit(page, apply)
            expect(edit).to_be_visible()
            page.reload()
            expect(row).to_have_attribute('data-status', 'fin')
            for name, value in corrected.items():
                expect(form.locator(f'[name={name}]')).to_have_value(value)
            self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth-innerWidth'), 1)
            if width > 900:
                ucc.UccBrowserTest.ready(case, page, f'/neoraiden?gateway=RFD&operation_id={case.operation_id}')
                expect(page.locator(f'#rd-mission-{case.flow_id} .rd-deice')).to_have_attribute('title', 'Pretreated 00:04')
        with case.app.app_context():
            self.assertEqual(NeoSubZeroAuditEntry.query.filter_by(action='pretreat_save_treatment').count(), 2)

    def test_chromium(self):
        self.exercise('chromium', 1440)

    def test_mobile_webkit(self):
        self.exercise('webkit', 390)
