"""Explicit radio confirmation and shared live throat on phone/desktop fixtures."""
import json
import re
import unittest
from datetime import datetime
from pathlib import Path
from playwright.sync_api import expect
from tests.browser import test_neosubzero_ucc as fixtures
from tests.browser import test_neosubzero_operations as ops
from app.services.live_screen_refresh import save_live_screen_refresh_override
from app.neonodes.neosubzero.routes import OUTBOUND_REFRESH_KEY
from app.extensions import db
from app.models import Gateway,SortDateOperation,SortDateMission,SortDateParkingAssignment,NeoSubZeroDepartureDeiceEvent,NeoSubZeroAuditEntry
from app.services.neosubzero_spray import set_neosubzero_ucc_truck

EVIDENCE=Path('instance/subzero-radio/browser')


class RadioBrowserTest(unittest.TestCase):
    def exercise(self,engine):
        case=fixtures.UccBrowserTest();case.setUpClass();browser=None;measurements=[]
        EVIDENCE.mkdir(parents=True,exist_ok=True)
        try:
            with case.app.app_context():
                operation=db.session.get(SortDateOperation,case.operation_id)
                save_live_screen_refresh_override(operation.gateway, OUTBOUND_REFRESH_KEY, "5")
                save_live_screen_refresh_override(operation.gateway, "neosubzero.ucc_tv", "5")
                fixture=fixtures.NeoSubZeroUccTest();fixture.operation=operation
                gone=fixture._departure('UPS-GONE','N-GONE','DEN',1);gone_id=gone.id
                gone.actual_block_out_datetime_utc=datetime.utcnow()
                negative=fixture._departure('UPS-NEG','N-NEG','DEN',2);neg_id=negative.id
                fixture._deice_event(negative,'negative')
                for mission,pos in ((gone,'A07'),(negative,'A08')):
                    db.session.add(SortDateParkingAssignment(sort_date_operation_id=operation.id,tail_number=mission.assigned_tail_number,ramp_code='A',position_code=pos))
                from app.services.neosubzero_departure_deice import set_neosubzero_fluid_settings
                set_neosubzero_fluid_settings(operation.gateway,'Recorded Product Type I',57,'Recorded Product IV')
                from app.services.neosubzero_trucks import manage_truck
                manage_truck(db.session.get(Gateway,operation.gateway_id),'add_truck',{'truck_number':'RADIO-10'},actor_id=None)
                set_neosubzero_ucc_truck(operation,'Alpha',1,'RADIO-10');db.session.commit()
            browser=getattr(case.pw,engine).launch()
            context=browser.new_context(viewport={'width':1920,'height':900},service_workers='block')
            context.clock.install(time=case.sort_now)
            errors=[]
            def page():
                p=context.new_page();p.on('pageerror',lambda e:errors.append(str(e)));return p
            desktop=page();case.login(desktop);case.ready(desktop,'/neosubzero/ucc')
            phone=page();phone.set_viewport_size({'width':390,'height':844});case.ready(phone,'/neosubzero/ucc?view=ramp&ramp=Alpha')
            tv = page()
            tv.add_init_script("localStorage.setItem('neoapps.neosubzero.ucc.tv-mode', '1')")
            case.ready(tv, '/neosubzero/ucc')
            wall = tv.locator('.ucc-tv-wallboard')
            expect(wall).to_be_visible()
            tv_pad = wall.locator('.ucc-tv-pad')
            dispatch = page()
            ops.OperationsBrowserTest.ready(case, dispatch, f'/neosubzero/coordinator?ramp=Alpha&mission={case.missions[0]}')
            self.assertEqual(dispatch.url, f'{case.origin}/neosubzero/operations?mode=outbound&ramp=Alpha&mission={case.missions[0]}')
            expect(dispatch.locator('[data-ops-ramp]')).to_have_value('Alpha')
            search = dispatch.locator('[data-ops-search]')
            visible = dispatch.locator('[data-ops-row]:visible')
            count = visible.count()
            search.fill(visible.first.get_attribute('data-tail').lower())
            expect(visible.first).to_have_class(re.compile('ops-search-match'))
            search.fill('missing-aircraft')
            expect(visible).to_have_count(count)
            expect(dispatch.locator('[data-ops-search-empty]')).to_be_visible()
            dispatch.locator('[data-ops-search-clear]').click()
            expect(dispatch.locator('[data-ops-row]:visible:not([data-ramp="Alpha"])')).to_have_count(0)
            first = dispatch.locator(f'[data-ops-row][data-mission-id="{case.missions[0]}"]')
            detail = first.locator('[data-ops-inline]')
            dispatch.on('dialog', lambda dialog: dialog.accept())

            def autosave(page, field, value, expected=200):
                if expected == 200 and field.input_value() == value:
                    return
                old = field.evaluate_handle('element => element.form')
                with page.expect_response(lambda r: r.url.endswith('/operations/mutate') and r.request.method == 'POST') as saved:
                    if field.evaluate("element => element.tagName === 'SELECT'"):
                        field.select_option(value)
                    else:
                        field.fill(value)
                        field.press('Tab')
                self.assertEqual(saved.value.status, expected, saved.value.text())
                if expected == 200:
                    self.assertTrue(saved.value.json()['ok'])
                    page.wait_for_function('form => !form.isConnected', arg=old)
                old.dispose()

            def treatment(pane, name):
                return pane.locator(f'.ops-outbound-pass-form [name="{name}"]:visible')

            combined = engine == 'webkit'
            fields = [('treatment_plan', 'type_i_type_iv' if combined else 'one_type_i'),
                      ('pass1_surface_area', 'wings_only'), ('pass1_start', '22:10'), ('pass1_end', '22:15')]
            if combined:
                fields.extend([('pass2_surface_area', 'wings_tail'), ('pass2_start', '22:16'), ('pass2_end', '22:20')])
            for name, value in fields:
                autosave(dispatch, treatment(detail, name), value)
            fluid = '100% Recorded Product IV Type IV' if combined else '57% Recorded Product Type I'
            start = '2216' if combined else '2210'
            readback = f"Type 1, then anti-iced with {fluid}" if combined else fluid
            ops.OperationsBrowserTest.submit(case, dispatch, first.locator('button[value="clear"]:visible'))
            script = detail.locator('[data-radio-script]')
            expect(script).to_have_text("The post de-ice check is complete. Your aircraft has been de-iced with "
                f"{readback}. Your start time is {start} local. "
                "You're clear to follow our marshaller. Rockford De-ice.")
            expect(script.locator('strong')).to_have_text([fluid, start])
            expect(script).to_have_css('font-weight', '400')
            expect(script.locator('strong').first).to_have_css('font-weight', '600')
            expect(detail.locator('button[value="radio_complete"]')).to_be_visible()
            expect(detail.locator('button[value="undo_clear"]')).to_be_hidden()
            expect(detail.locator('.ops-inline-notes')).to_be_hidden()
            first.locator('[data-ops-radio]:visible').click()
            correction = detail.locator('[data-ops-disclosure="evidence"]')
            correction.locator('summary').first.click()
            undo = correction.locator('form:has(button[value="undo_clear"])')
            expect(undo.locator('[name="correction_reason"]')).to_have_count(0)
            ops.OperationsBrowserTest.submit(case, dispatch, undo.locator('button[value="undo_clear"]'))
            expect(first).to_have_attribute('data-status', 'fin')
            expect(detail.locator('[data-ops-disclosure="evidence"] [name="pass1_end"]').first).to_have_value('22:15')
            ops.OperationsBrowserTest.submit(case, dispatch, first.locator('button[value="clear"]:visible'))
            expect(detail.locator('[data-radio-script]')).to_contain_text(start)
            expect(detail.locator('button[value="radio_complete"]')).to_be_visible()
            with case.app.app_context():
                event=NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=case.missions[0]).one()
                event_id=event.id;clear=event.cleared_at_utc;self.assertIsNone(event.radio_completed_at_utc)
                before=NeoSubZeroAuditEntry.query.count()
            for p in (desktop,phone):
                pad=p.locator('[data-ucc-ramp="Alpha"] [data-ucc-deice-pad]')
                expect(pad.locator('.state-radio-pending')).to_have_count(1,timeout=10000)
                expect(pad.locator('[data-ucc-aircraft]')).to_have_attribute('data-ucc-aircraft',str(case.missions[0]))
                if p == phone:
                    plane = p.locator('[data-ucc-mobile-projection] .ucc-tv-pad .state-radio-pending')
                    expect(plane).to_be_visible()
                    self.assertEqual(plane.locator('.ucc-tv-plane-icon').evaluate('e=>getComputedStyle(e).backgroundColor'),'rgb(240, 45, 159)')
                else:
                    self.assertEqual(pad.locator('.state-radio-pending .ucc-plane-icon').evaluate('e=>getComputedStyle(e).color'),'rgb(240, 45, 159)')
                p.screenshot(path=str(EVIDENCE/f'{engine}-ducc-{p.viewport_size["width"]}-pending.png'))
            pending = tv_pad.locator(f'.state-radio-pending[data-ucc-projected-aircraft="{case.missions[0]}"]')
            expect(pending).to_be_visible(timeout=10000)
            self.assertEqual(pending.locator('.ucc-tv-plane-icon').evaluate('e=>getComputedStyle(e).backgroundColor'), 'rgb(240, 45, 159)')
            board=page();ops.OperationsBrowserTest.ready(case,board,'/neosubzero/operations?mode=outbound')
            for width in (320,375,390,430,1366,1920):
                board.set_viewport_size({'width':width,'height':900})
                for layout in (('list','visual') if width > 900 else ('list',)):
                    if width > 900:
                        ops.OperationsBrowserTest.layout(case,board,layout)
                    row=board.locator(f'[data-ops-row][data-mission-id="{case.missions[0]}"]')
                    expect(row).to_be_visible();expect(row).to_have_attribute('data-status','radio-pending')
                    row.locator('[data-ops-radio]:visible').click()
                    expect(row.locator('[data-radio-script] strong')).to_have_text([fluid, start])
                    if width in (390, 1920):
                        board.screenshot(path=str(EVIDENCE/f'{engine}-readback-{layout}-{width}.png'))
                    row.locator('[data-ops-radio]:visible').click()
                    self.assertEqual(row.evaluate('e=>getComputedStyle(e).backgroundColor'),'rgb(240, 45, 159)')
                    expect(board.locator(f'[data-ops-row][data-mission-id="{gone_id}"]')).to_have_attribute('data-status','gone')
                    expect(board.locator(f'[data-ops-row][data-mission-id="{neg_id}"]')).to_have_attribute('data-status','negative')
                    expect(board.locator(f'[data-ops-row][data-mission-id="{case.missions[1]}"]')).to_have_attribute('data-status','planned')
                    states=board.locator('[data-ops-board]').evaluate('b=>[...b.querySelectorAll("[data-ops-row]")].filter(e=>e.getBoundingClientRect().height).map(e=>e.dataset.status)')
                    ranks=[{'radio-pending': 0, 'gone': 2}.get(s, 1) for s in states]
                    # Each visual ramp is independently ordered; this fixture's
                    # mixed states all belong to Alpha. List spans all ramps.
                    if layout=='list':self.assertEqual(ranks,sorted(ranks))
                    geometry=board.evaluate('({width:innerWidth,overflow:document.documentElement.scrollWidth-innerWidth})')
                    self.assertLessEqual(geometry['overflow'],1)
                    measurements.append(dict(engine=engine,layout=layout,**geometry))
                    if width in (390,1920):board.screenshot(path=str(EVIDENCE/f'{engine}-operations-{layout}-{width}-pending.png'))
            # Opening the readback through either screen never confirms it.
            row.locator('[data-ops-radio]:visible').click();expect(row.locator('[data-radio-script]')).to_contain_text(start)
            with case.app.app_context():
                event=db.session.get(NeoSubZeroDepartureDeiceEvent,event_id)
                self.assertIsNone(event.radio_completed_at_utc);self.assertEqual(NeoSubZeroAuditEntry.query.count(),before)
            second = board.locator(f'[data-ops-row][data-mission-id="{case.missions[1]}"]')
            second.locator('[data-ops-ramp-chevron]').click()
            form = second.locator('[data-ops-inline]')
            autosave(board, treatment(form, 'treatment_plan'), 'one_type_i')
            autosave(board, treatment(form, 'pass1_surface_area'), 'wings_only')
            autosave(board, treatment(form, 'pass1_start'), '22:16', expected=409)
            expect(treatment(form, 'pass1_start')).to_have_value('22:16')
            expect(form.locator('[data-ops-inline-feedback]')).to_contain_text('CLEAR and RADIO COMPLETE before START')
            # Synthetic MotherBrain identity change: the recorded physical tail
            # stays pink at its pad instead of advancing the next aircraft.
            with case.app.app_context():
                source=db.session.get(SortDateMission,case.missions[0])
                old_tail,old_block_out=source.assigned_tail_number,source.actual_block_out_datetime_utc
                source.assigned_tail_number='N-REPLACED';source.actual_block_out_datetime_utc=None;db.session.commit()
            for p in (desktop,phone):
                pad=p.locator('[data-ucc-ramp="Alpha"] [data-ucc-deice-pad]')
                expect(pad.locator('[data-ucc-aircraft]')).to_have_attribute('data-ucc-aircraft',f'radio-{event_id}',timeout=10000)
                expect(pad.locator('.state-radio-pending')).to_contain_text(old_tail)
            phone.locator(f'[data-ucc-mobile-projection] [data-ucc-projected-aircraft="radio-{event_id}"]').click()
            expect(phone.locator('[data-ucc-info]')).to_contain_text('Mission/tail identity changed')
            phone.screenshot(path=str(EVIDENCE/f'{engine}-ducc-identity-review.png'))
            with case.app.app_context():
                source=db.session.get(SortDateMission,case.missions[0])
                source.assigned_tail_number=old_tail;source.actual_block_out_datetime_utc=old_block_out;db.session.commit()
            expect(phone.locator('[data-ucc-ramp="Alpha"] [data-ucc-deice-pad] [data-ucc-aircraft]')).to_have_attribute('data-ucc-aircraft',str(case.missions[0]),timeout=10000)
            # A sleeping TV must recover the committed change without a reload.
            expect(pending).to_be_visible(timeout=10000)
            tv.evaluate("document.dispatchEvent(new Event('freeze'))")
            ops.OperationsBrowserTest.submit(case, dispatch, detail.locator('button[value="radio_complete"]'))
            expect(pending).to_be_visible()
            tv.evaluate("document.dispatchEvent(new Event('resume'))")
            for p in (desktop,phone):
                pad=p.locator('[data-ucc-ramp="Alpha"] [data-ucc-deice-pad] [data-ucc-aircraft]')
                expect(pad).to_have_attribute('data-ucc-aircraft',str(case.missions[1]),timeout=10000)
                expect(p.locator('[data-ucc-ramp="Alpha"] [data-ucc-queue-position="1"] [data-ucc-aircraft]')).to_have_attribute('data-ucc-aircraft',str(case.missions[2]))
            expect(board.locator(f'[data-ops-row][data-mission-id="{case.missions[0]}"]')).to_have_attribute('data-status','gone',timeout=10000)
            expect(tv_pad.locator(f'[data-ucc-projected-aircraft="{case.missions[1]}"]')).to_be_visible(timeout=10000)
            expect(wall.locator(f'[data-ucc-projected-aircraft="{case.missions[0]}"]')).to_have_count(0)
            expect(wall.locator(f'[data-ucc-projected-aircraft="radio-{event_id}"]')).to_have_count(0)
            states = board.locator('[data-ops-row][data-ramp="Alpha"]:visible').evaluate_all('rows => rows.map(row => row.dataset.status)')
            self.assertEqual(states[states.index('gone'):], ['gone'] * states.count('gone'))
            expect(treatment(form, 'pass1_start')).to_have_value('22:16')
            for p in (desktop,phone):p.screenshot(path=str(EVIDENCE/f'{engine}-ducc-{p.viewport_size["width"]}-advanced.png'))
            with case.app.app_context():
                event=db.session.get(NeoSubZeroDepartureDeiceEvent,event_id)
                self.assertEqual(event.cleared_at_utc,clear);self.assertEqual(event.radio_state,'complete')
                self.assertIsNotNone(event.radio_completed_by_user_id);self.assertIsNotNone(event.radio_completed_at_utc)
                self.assertEqual(NeoSubZeroAuditEntry.query.filter_by(action='departure_radio_complete').count(),1)
                self.assertEqual(NeoSubZeroAuditEntry.query.filter_by(action='departure_undo_clear').count(),1)
                self.assertEqual(NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=gone_id).count(),0)
            self.assertFalse(errors,errors)
        finally:
            (EVIDENCE/f'{engine}-measurements.json').write_text(json.dumps(measurements,indent=2))
            if browser:browser.close()
            case.tearDownClass()

    def test_chromium_radio_completion(self):self.exercise('chromium')
    def test_webkit_radio_completion(self):self.exercise('webkit')
