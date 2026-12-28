"""Exercise a blocked-out aircraft through signed-in Dispatch and DUCC."""
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.extensions import db
from app.models import NeoSubZeroDepartureDeiceEvent, SortDateMission, SortDateOperation
from tests.browser import test_mobile_drawer as drawer
from tests.browser import test_neosubzero_operations as operations
from tests.browser import test_neosubzero_ucc as ucc


URI = os.environ.get('NEOSTAFFING_TEST_POSTGRES_URL')


@unittest.skipUnless(URI, 'Requires disposable loopback PostgreSQL')
class BlockOutBrowserTest(unittest.TestCase):
    def setUp(self):
        url = make_url(URI)
        if url.host not in {'localhost', '127.0.0.1'} or not url.database.startswith('neostaffing_test_'):
            raise RuntimeError('Refusing non-disposable PostgreSQL')
        schema = 'subzero_block_out_' + uuid4().hex
        engine = create_engine(URI)
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        def drop_schema():
            with engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))

        self.addCleanup(drop_schema)
        create_app = drawer.create_app

        def postgres_app(config):
            config.SQLALCHEMY_DATABASE_URI = URI
            config.SQLALCHEMY_ENGINE_OPTIONS = {'connect_args': {'options': f'-csearch_path={schema}'}}
            return create_app(config)

        self.case = operations.OperationsBrowserTest()
        with patch.object(drawer, 'create_app', postgres_app):
            self.case.setUpClass()
        self.addCleanup(self.case.tearDownClass)

    def exercise(self, engine, width):
        case = self.case
        block_out = datetime(2026, 10, 23, 2, 55)
        with case.app.app_context():
            mission = db.session.get(SortDateMission, case.flow_id)
            mission.actual_block_out_datetime_utc = block_out
            mission.actual_block_out_source = 'google_motherbrain'
            mission.departure_status = 'departed'
            fixture = ucc.NeoSubZeroUccTest()
            fixture.operation = db.session.get(SortDateOperation, case.operation_id)
            event = fixture._deice_event(mission, 'deice_planned')
            event.treatment_plan = 'type_i_type_iv'
            event.pass1_surface_area = 'wings_only'
            event.pass2_surface_area = 'wings_tail'
            db.session.commit()

        with getattr(case.pw, engine).launch() as browser:
            context = browser.new_context(viewport={'width': width, 'height': 900}, service_workers='block')
            context.clock.install(time=datetime(2026, 10, 23, 3, 10, tzinfo=timezone.utc))
            page = context.new_page()
            case.login(page)
            case.ready(page, f'/neosubzero/coordinator?ramp=Delta&mission={case.flow_id}')
            row = page.locator(f'[data-ops-row][data-mission-id="{case.flow_id}"]')
            expect(row).to_have_attribute('data-status', 'planned')
            expect(row.get_by_role('button', name='NEGATIVE DEICE', exact=True)).to_be_visible()
            case.submit(page, row.get_by_role('button', name='CONFIGURED', exact=True))
            expect(row).to_have_attribute('data-status', 'configured')
            for field, minute in (('pass1_start', 10), ('pass1_end', 15), ('pass2_start', 16), ('pass2_end', 20)):
                page.clock.set_system_time(datetime(2026, 10, 23, 3, minute, tzinfo=timezone.utc))
                case.submit(page, row.locator(f'[data-ops-pass-stamp="{field}"]:visible'))
            expect(row).to_have_attribute('data-status', 'fin')
            dispatch_reads = []
            page.on('request', lambda req: dispatch_reads.append(req.url) if req.method == 'GET' and
                    '/operations?' in req.url else None)
            case.submit(page, row.get_by_role('button', name='CLEAR', exact=True))
            expect(row).to_have_attribute('data-status', 'radio-pending')
            expect(row.locator('[data-radio-script]')).to_contain_text('2216')
            expect(row.locator('[data-ops-radio-section]')).to_be_focused()
            self.assertEqual(len(dispatch_reads), 1)
            disclosure = row.locator('.ops-list-chevron:visible, .ops-ramp-chevron:visible, .ops-mission-summary:visible')
            if width <= 900:
                disclosure = row.locator('.ops-mission-summary .ops-chevron')
            disclosure.click()
            expect(row.locator('[data-radio-script]')).to_be_hidden()
            with case.app.app_context():
                db.session.get(SortDateMission, case.flow_id).destination = 'TST'
                db.session.commit()
            page.clock.run_for(5500)
            expect(row.locator('.ops-outbound-metadata > :nth-child(3):visible, .ops-mission-line .ops-location:visible')).to_contain_text('TST')
            expect(row.locator('[data-radio-script]')).to_be_hidden()
            self.assertEqual(len(dispatch_reads), 2)
            disclosure.click()
            expect(row.locator('[data-radio-script]')).to_be_visible()
            self.assertEqual(len(dispatch_reads), 2)
            ducc = context.new_page()
            ucc.UccBrowserTest.ready(case, ducc, '/neosubzero/ucc?view=ramp&ramp=Delta')
            pad = ducc.locator(f'[data-ucc-deice-pad] [data-ucc-aircraft="{case.flow_id}"]')
            expect(pad).to_have_class('ucc-plane state-radio-pending')
            case.submit(page, row.get_by_role('button', name='RADIO COMPLETE', exact=True))
            expect(row).to_have_attribute('data-status', 'gone')
            expect(pad).to_have_count(0, timeout=15000)
            expect(row.get_by_role('button', name='CONFIGURED', exact=True)).to_have_count(0)
            self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth - innerWidth'), 1)
            raiden = context.new_page()
            ucc.UccBrowserTest.ready(case, raiden, f'/neoraiden?gateway=RFD&operation_id={case.operation_id}')
            badge = raiden.locator(f'#rd-mission-{case.flow_id} .rd-deice')
            expect(badge).to_have_attribute('title', 'Completed 22:20')
        with case.app.app_context():
            mission = db.session.get(SortDateMission, case.flow_id)
            event = NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=case.flow_id).one()
            self.assertEqual((mission.actual_block_out_datetime_utc, mission.departure_status), (block_out, 'departed'))
            self.assertEqual(event.radio_state, 'complete')

    def test_chromium_desktop(self):
        self.exercise('chromium', 1366)

    def test_webkit_phone(self):
        self.exercise('webkit', 390)

    def check_dispatch(self, engine, width):
        case = self.case
        push = datetime(2026, 10, 23, 2, 55)
        with case.app.app_context():
            mission = db.session.get(SortDateMission, case.flow_id)
            mission.actual_block_out_datetime_utc = push
            mission.actual_block_out_source = 'google_motherbrain'
            mission.departure_status = 'departed'
            db.session.commit()
        with getattr(case.pw, engine).launch() as browser:
            page = browser.new_page(viewport={'width': width, 'height': 900}, service_workers='block')
            page.clock.install(time=case.sort_now)
            case.login(page)
            case.ready(page, '/neosubzero/coordinator')
            order = page.locator('[data-ops-order]')
            order.select_option('static')
            page.reload()
            expect(order).to_have_value('static')
            row = page.locator(f'[data-ops-row][data-mission-id="{case.flow_id}"]')
            expect(row).to_have_attribute('data-status', 'gone')
            page.once('dialog', lambda dialog: dialog.accept())
            case.submit(page, row.locator('button[value="add_deice"]:visible'))
            expect(row).to_have_attribute('data-status', 'planned')
            expect(row.locator('button[value="add_deice"]')).to_have_count(0)
            expect(row.locator('select[name="treatment_plan"]')).to_be_visible()
            search = page.locator('[data-ops-search]')
            for layout in (['list', 'visual'] if width > 900 else ['mobile']):
                if layout == 'visual':
                    case.layout(page, layout)
                search.fill('')
                height = row.bounding_box()['height']
                search.fill('7777 n777')
                expect(row).to_have_css('outline-color', 'rgb(0, 245, 255)')
                hits = row.locator('.ops-search-hit:visible')
                expect(hits).to_have_count(2)
                for hit in hits.all():
                    expect(hit).to_have_css('color', 'rgb(255, 255, 255)')
                    expect(hit).to_have_css('background-color', 'rgb(0, 21, 29)')
                    self.assertGreaterEqual(int(hit.evaluate('el=>getComputedStyle(el).fontWeight')), 700)
                self.assertEqual(row.bounding_box()['height'], height)
            if width > 900:
                case.layout(page, 'list')
            rows = page.locator('[data-ops-row]:visible')
            sequence = lambda: rows.evaluate_all('rows=>rows.map(r=>r.dataset.missionId)')
            original = sequence()
            order.select_option('dynamic')
            case.submit(page, row.get_by_role('button', name='CONFIGURED', exact=True))
            expect(row).to_have_attribute('data-status', 'configured')
            self.assertLess(sequence().index(str(case.flow_id)), original.index(str(case.flow_id)))
            expect(row.locator('.ops-search-hit:visible')).to_have_count(2)
            order.select_option('static')
            self.assertEqual(sequence(), original)
            order.select_option('dynamic')
            details = row.locator('[data-ops-disclosure="mission-details"]')
            if not row.locator('.ops-inline-notes > summary').is_visible():
                if width > 900:
                    row.locator('[data-ops-expand-details]').click()
                else:
                    details.locator(':scope > summary').click()
            row.locator('.ops-inline-notes > summary').click()
            notes = row.get_by_role('textbox', name='Departure notes')
            notes.fill('retain this draft')
            with case.app.app_context():
                event = NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=case.flow_id).one()
                event.configured_at_utc = None
                event.status = 'deice_planned'
                db.session.commit()
            page.clock.run_for(5500)
            expect(row).to_have_attribute('data-status', 'planned', timeout=12000)
            expect(notes).to_be_focused()
            expect(notes).to_have_value('retain this draft')
            expect(row.locator('.ops-search-hit:visible')).to_have_count(2)
            self.assertEqual(sequence(), original)
        with case.app.app_context():
            mission = db.session.get(SortDateMission, case.flow_id)
            self.assertEqual(mission.actual_block_out_datetime_utc, push)
            event = NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=case.flow_id).one()
            self.assertIsNone(event.pass1_started_at_utc)

    def test_dispatch_desktop(self):
        self.check_dispatch('chromium', 1366)

    def test_dispatch_phone(self):
        self.check_dispatch('webkit', 390)

    def test_confirm_projected_queue_exception(self):
        case = self.case
        target = case.missions[1]
        with case.app.app_context():
            event = NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=target).one()
            event.treatment_plan = 'one_type_i'
            event.pass1_surface_area = 'wings_only'
            event.status = 'configured'
            event.configured_at_utc = datetime(2026, 10, 23, 5, 2)
            db.session.commit()
        with case.pw.chromium.launch() as browser:
            page = browser.new_page(viewport={'width': 1440, 'height': 900}, service_workers='block')
            page.clock.install(time=datetime(2026, 10, 23, 5, 10, tzinfo=timezone.utc))
            case.login(page)
            case.ready(page, '/neosubzero/coordinator')
            case.layout(page, 'visual')
            row = page.locator(f'[data-ops-row][data-mission-id="{target}"]')
            prompts = []
            def confirm(dialog):
                prompts.append(dialog.message)
                dialog.accept()
            page.on('dialog', confirm)
            row.locator('[data-ops-pass-stamp="pass1_start"]:visible').click(timeout=6000)
            expect(row).to_have_attribute('data-status', 'deicing')
            self.assertEqual(len(prompts), 1)
            self.assertIn('UPS201', prompts[0])
            expect(page.locator('.ops-ramp-column[data-ramp="Alpha"] [data-ops-row]').first).to_have_attribute(
                'data-mission-id', str(target))
