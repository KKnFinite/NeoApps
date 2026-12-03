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
