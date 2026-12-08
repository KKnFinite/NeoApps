"""Focused current Sektor layout/state smoke checks with isolated synthetic data."""
import json
import subprocess
import unittest
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.sync_api import expect
from tests.browser import test_ballmat_spotters_mobile, test_mobile_drawer
from app.extensions import db
from app.models import NeoSektorOperationalSetting, NeoErmacUldRequest, SortDateOperation
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.neosektor_live_counts import apply_standalone_compat_values
from tests.test_neosektor_integration_modes import _complete_sheet_values


class SektorUIPassTest(unittest.TestCase):
    def test_contextual_operational_feedback_on_desktop_and_phone(self):
        from tests.test_neorain_sort_refresh import configure_sort_window

        fixture = test_mobile_drawer.MobileDrawerBrowserTest
        fixture.setUpClass()
        self.addCleanup(fixture.tearDownClass)
        with fixture.app.app_context():
            gateway = ensure_default_gateway_and_nodes()
            db.session.add(NeoSektorOperationalSetting(gateway_id=gateway.id,
                gateway_code=gateway.code, integration_mode='neo_only'))
            sort_date = date(2026, 10, 22)
            _, opening = configure_sort_window(gateway, sort_date)
            physical_now = opening.replace(tzinfo=ZoneInfo('America/Chicago')) + timedelta(hours=1)
            fixture.app.config['CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE'] = physical_now
            operation = SortDateOperation(sort_date=sort_date, gateway_id=gateway.id,
                gateway_code=gateway.code, sort_name='night')
            db.session.add(operation)
            db.session.flush()
            apply_standalone_compat_values(gateway, _complete_sheet_values())
            request_row = NeoErmacUldRequest(gateway_id=gateway.id, sort_date_operation_id=operation.id,
                door='D34', a2_count=7, a1_count=2, amp_count=1)
            db.session.add(request_row)
            db.session.commit()
            request_id = request_row.id

        for engine, width in (('chromium', 1440), ('webkit', 390)):
            with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                page = browser.new_page(viewport={'width': width, 'height': 900}, service_workers='block')
                page.clock.install(time=physical_now)
                fixture().login(page)
                fixture().ready(page, '/neosektor/tunnel-conductor')
                wave = page.locator('[data-tunnel-wave-input]:visible').first
                wave_row = wave.locator("..")
                before = wave_row.bounding_box()["height"]
                with page.expect_response(lambda r: r.url.endswith('/tunnel-conductor/wave') and r.status == 200):
                    wave.evaluate('(input) => { input.value = "7"; input.dispatchEvent(new Event("change", {bubbles: true})); }')
                expect(wave).to_have_value('7')
                expect(wave_row.locator('[data-feedback-state="success"]')).to_have_count(0)
                self.assertAlmostEqual(wave_row.bounding_box()["height"], before, delta=1)
                page.route('**/tunnel-conductor/wave', lambda route: route.fulfill(status=400,
                    json={'ok': False, 'error': 'Rejected fixture update.'}))
                with page.expect_response(lambda r: r.url.endswith('/tunnel-conductor/wave') and r.status == 400):
                    wave.evaluate('(input) => { input.value = "8"; input.dispatchEvent(new Event("change", {bubbles: true})); }')
                rejected = wave.locator('xpath=following-sibling::*[1]')
                expect(rejected).to_have_css('color', 'rgb(255, 176, 184)')
                expect(rejected).to_contain_text('Entered: 8.')
                page.unroute('**/tunnel-conductor/wave')
                page.route('**/tunnel-conductor/wave', lambda route: route.abort("failed"))
                wave.evaluate('(input) => { input.value = "9"; input.dispatchEvent(new Event("change", {bubbles: true})); }')
                expect(rejected).to_contain_text("Left to arrive update failed")
                page.unroute('**/tunnel-conductor/wave')
                bay = page.locator('[data-discharge-status]:visible').first
                card = bay.locator("..")
                baseline = card.bounding_box()["height"]
                bay_label = "Empty" if bay.input_value() != "0" else "Overflowing"
                with page.expect_response(lambda r: '/tunnel-conductor/ballmat' in r.url and r.ok):
                    bay.press("Home" if bay_label == "Empty" else "End")
                expect(card.locator("strong")).to_have_text(bay_label)
                expect(card.locator('[data-feedback-state="success"]')).to_have_count(0)
                self.assertAlmostEqual(card.bounding_box()["height"], baseline, delta=1)

                for side, path in (("east", "ebm"), ("west", "wbm")):
                    fixture().ready(page, f'/neosektor/{path}')
                    count = page.locator('[data-bm-input][data-bm-value="first:total"]' if width < 900
                                         else f'[data-ballmat-side="{side}"] [data-wave-count]').first
                    before = count.locator("..").bounding_box()["height"]
                    if width < 900:
                        count.fill('-1')
                        count.blur()
                        expect(count.locator('xpath=following-sibling::*[1]')).to_have_css('color', 'rgb(255, 176, 184)')
                        expect(count).to_have_value('-1')
                    update_url = page.locator('#ballmat-operator').get_attribute('data-update-url')
                    with page.expect_response(lambda r: update_url in r.url and r.request.method == 'POST' and r.ok):
                        count.fill('5')
                        count.blur()
                    expect(count).to_have_value('5')
                    expect(page.locator('#ballmat-operator [data-feedback-state="success"]')).to_have_count(0)
                    self.assertAlmostEqual(count.locator("..").bounding_box()["height"], before, delta=1)

                if width < 900:
                    test_ballmat_spotters_mobile.BallmatMobileTest().request_and_approve_two_spotters(page, "west")
                    expect(page.locator('#ballmat-operator [data-feedback-state="success"]')).to_have_count(0)

                fixture().ready(page, f'/neosektor/discharge?request_id={request_id}')
                send = page.locator('[data-discharge-send]')
                a2 = send.locator('[name="send_a2_count"]')
                amp = send.locator('[name="send_amp_count"]')
                a2.fill('2')
                amp.fill('-1')
                send.get_by_role('button', name='SEND ON THE WAY').click()
                expect(amp.locator('xpath=following-sibling::*[1]')).to_have_css('color', 'rgb(255, 176, 184)')
                expect(amp).to_be_focused()
                expect(a2).to_have_value('2')
                amp.fill('0')
                a2.fill('0')
                send.get_by_role('button', name='SEND ON THE WAY').click()
                expect(send.get_by_text('Send at least one ULD.')).to_have_css('color', 'rgb(255, 176, 184)')
                a2.fill('2')
                send.get_by_role('button', name='SEND ON THE WAY').click()
                expect(page.get_by_text('ULDs for D34 marked on the way.')).to_have_css('color', 'rgb(162, 242, 196)')

                for path in ('/neosektor/driver-routing', '/neosektor/live-counts', '/neosektor/settings'):
                    fixture().ready(page, path)
                    expect(page.locator('main form[method="post" i]:not([action="/logout"])')).to_have_count(0)
                    expect(page.locator('main input:not([type=hidden]):not([readonly]):not([disabled])')).to_have_count(0)

    def test_driver_text_and_priority_visibility(self):
        """Check painted text bounds, not merely a scroll-free document."""
        for engine in ('chromium', 'webkit'):
            with self.subTest(engine=engine):
                self._check_priority_visibility(engine)

    def _check_priority_visibility(self, engine):
        Fixture = test_mobile_drawer.MobileDrawerBrowserTest
        Fixture.setUpClass()
        evidence = Fixture.evidence
        try:
            with Fixture.app.app_context():
                gateway = ensure_default_gateway_and_nodes()
                db.session.add(NeoSektorOperationalSetting(gateway_id=gateway.id,
                    gateway_code=gateway.code, integration_mode='neo_only'))
                apply_standalone_compat_values(gateway, _complete_sheet_values())
                db.session.commit()
            browser = getattr(Fixture.pw, engine).launch()
            page = browser.new_page(viewport={'width':390, 'height':844})
            Fixture().login(page)
            for width, height, tv in [(390,844,False),(1920,1080,True),
                                      (1080,1920,True),(720,1280,True),
                                      (1366,768,True),(390,844,True)]:
                with self.subTest(width=width, tv=tv):
                    page.set_viewport_size({'width':width, 'height':height})
                    Fixture().ready(page, '/neosektor/driver-routing' + ('?tv=1' if tv else ''))
                    name = f'{engine}-driver-{"tv" if tv else "normal"}-{width}x{height}'
                    page.screenshot(path=str(evidence / f'{name}.png'), full_page=True)
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width+1)
                    if tv:
                        self.assertLessEqual(page.evaluate('document.documentElement.scrollHeight'), height+1)
                        self.assertEqual(page.locator('.app-header:visible,.operational-mobile-header:visible,.topbar:visible,.live-update-controls:visible,.neo-mobile-bottom:visible').count(),0)
                        self.assertTrue(page.locator('.sektor-tv-exit').is_visible())
                    else:
                        self.assertFalse(page.locator('[data-driver-routing] .header-title').is_visible())
                        self.assertTrue(page.locator('.neosektor-driver-back').is_visible())
                    cards = page.locator('[data-driver-priority-index]:visible')
                    self.assertEqual(cards.count(), 3)
                    state_url = page.locator('[data-driver-routing]').get_attribute('data-state-url')
                    response = page.request.get(Fixture.origin + state_url)
                    self.assertEqual(response.status, 200)
                    bays = response.json()['state']['routing']['bay_priority']
                    self.assertEqual(cards.locator('[data-driver-bay-name]').all_inner_texts(),
                                     [bay['bay_name'].removeprefix('Bay ') for bay in bays])
                    if tv:
                        # Three priority cards stay on one horizontal track.
                        boxes = [cards.nth(i).bounding_box() for i in range(3)]
                        self.assertLessEqual(max(b['y'] for b in boxes)-min(b['y'] for b in boxes), 1)
                        self.assertTrue(all(boxes[i]['x']+boxes[i]['width'] <= boxes[i+1]['x']+1 for i in range(2)))
                        size = page.locator('.driver-wave-label').first.evaluate('e=>parseFloat(getComputedStyle(e).fontSize)')
                        # The TV stylesheet uses larger, orientation-specific type.
                        # Also check painted bounds below so an oversized label cannot pass.
                        self.assertGreaterEqual(size, min(94, max(28, height * .049)))
                    for index in range(cards.count()):
                        card = cards.nth(index)
                        number = card.locator('[data-driver-bay-name]')
                        self.assertRegex(number.inner_text(), r'^[1-5]$')
                        self.assertEqual(number.evaluate('e=>getComputedStyle(e).color'), 'rgb(240, 246, 250)')
                        self.assertEqual(number.evaluate('e=>getComputedStyle(e).webkitTextFillColor'), 'rgb(240, 246, 250)')
                    # A Range includes unused font ascent/descent. For single bay digits
                    # compare the actual glyph bounds to both the card and its clipping box.
                    bounds = page.locator('[data-driver-bay-name],.driver-wave-label,.driver-target-node,.driver-instruction,.driver-wave-message').evaluate_all('''es => es.filter(e=>e.getClientRects().length).map(e=>{
                        const range=document.createRange(); range.selectNodeContents(e);
                        const r=range.getBoundingClientRect();
                        const p=e.closest('[data-driver-wave],[data-driver-priority-index]').getBoundingClientRect();
                        const s=getComputedStyle(e);
                        let top=r.top, bottom=r.bottom, left=r.left, right=r.right;
                        if(e.hasAttribute('data-driver-bay-name')){
                            const ctx=document.createElement('canvas').getContext('2d');
                            ctx.font=s.fontWeight+' '+s.fontSize+' '+s.fontFamily;
                            const ink=ctx.measureText(e.textContent);
                            const baseline=r.top+ink.fontBoundingBoxAscent;
                            top=baseline-ink.actualBoundingBoxAscent;
                            bottom=baseline+ink.actualBoundingBoxDescent;
                            left=r.left-ink.actualBoundingBoxLeft;
                            right=r.left+ink.actualBoundingBoxRight;
                        }
                        const boxes=[p];
                        if(s.overflow==='hidden') boxes.push(e.getBoundingClientRect());
                        return {text:e.textContent.trim(), visible:s.visibility==='visible' && +s.opacity>0,
                            fits:right>left && bottom>top && boxes.every(box=>left>=box.left-1 &&
                                right<=box.right+1 && top>=box.top-1 && bottom<=box.bottom+1)};
                    })''')
                    self.assertTrue(bounds)
                    for result in bounds:
                        self.assertTrue(result['visible'] and result['fits'], result)
            page.set_viewport_size({'width':390, 'height':844})
            Fixture().ready(page, '/neosektor/live-counts')
            colors = page.locator('#neosektor-live-counts-panel .readonly-count').evaluate_all('es=>es.map(e=>getComputedStyle(e).color)')
            self.assertEqual(colors, ['rgb(239, 53, 71)'] * 6)
            browser.close()
        finally:
            Fixture.tearDownClass()

    def test_focused_screens(self):
        Fixture = test_mobile_drawer.MobileDrawerBrowserTest
        Fixture.setUpClass()
        evidence = Path('instance/browser-evidence/sektor-ui-pass').resolve()
        evidence.mkdir(parents=True, exist_ok=True)
        results = []
        try:
            with Fixture.app.app_context():
                gateway = ensure_default_gateway_and_nodes()
                db.session.add(NeoSektorOperationalSetting(gateway_id=gateway.id,
                    gateway_code=gateway.code, integration_mode='neo_only'))
                apply_standalone_compat_values(gateway, _complete_sheet_values())
                db.session.add(NeoErmacUldRequest(gateway_id=gateway.id, door='D34',
                    a2_count=3, a1_count=2, amp_count=1, setup_needed=True))
                db.session.commit()
            browser = Fixture.pw.chromium.launch()
            page = browser.new_page(viewport={'width':390,'height':844})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            Fixture().login(page)

            def capture(name, no_scroll=False):
                scripts = '\n'.join(page.locator('script:not([src])').all_text_contents())
                syntax = subprocess.run(['node', '--check'], input=scripts, text=True, capture_output=True)
                self.assertEqual(syntax.returncode, 0, syntax.stderr)
                result = page.evaluate('''() => ({height:document.documentElement.scrollHeight,
                    width:document.documentElement.scrollWidth, vh:innerHeight, vw:innerWidth,
                    dock:document.querySelector('.neo-mobile-bottom')?.getBoundingClientRect().bottom,
                    statusTop:document.querySelector('.live-update-controls')?.getBoundingClientRect().top,
                    headerBottom:document.querySelector('.operational-mobile-header')?.getBoundingClientRect().bottom})''')
                results.append(dict(name=name, **result))
                page.screenshot(path=str(evidence / f'{name}.png'), full_page=True)
                (evidence / 'geometry.json').write_text(json.dumps(results, indent=2))
                self.assertLessEqual(result['width'], result['vw']+1, result)
                if no_scroll:
                    self.assertLessEqual(result['height'], result['vh']+1, result)
                    self.assertAlmostEqual(result['dock'], result['vh'], delta=1)

            for side in ['ebm','wbm']:
                Fixture().ready(page, '/neosektor/'+side)
                for mode in ([1,2] if side=='ebm' else [1]):
                    if mode == 2:
                        test_ballmat_spotters_mobile.BallmatMobileTest().request_and_approve_two_spotters(page, 'east')
                    alignment = page.evaluate('''() => {
                        const y=e=>{const r=e.getBoundingClientRect();return r.y+r.height/2;};
                        return {local:[...document.querySelectorAll('.bm-local h2,.bm-count-row')].map(y),
                            other:[...document.querySelectorAll('.bm-other h2,.bm-other > div')].map(y)};
                    }''')
                    for a,b in zip(alignment['local'], alignment['other']):
                        self.assertAlmostEqual(a,b,delta=1,msg=alignment)
                    capture(f'{side}-{mode}-390x844', True)

            Fixture().ready(page, '/neosektor/live-counts')
            capture('live-counts-390x844', True)
            self.assertGreaterEqual(results[-1]['statusTop'], results[-1]['headerBottom'])
            for index in range(3):
                east=page.locator('[data-live-side="east"] .counter-card').nth(index).bounding_box()
                west=page.locator('[data-live-side="west"] .counter-card').nth(index).bounding_box()
                self.assertAlmostEqual(east['y'],west['y'],delta=1)
            self.assertEqual(page.locator('[data-live-bay]').evaluate_all('es=>es.map(e=>e.dataset.liveBay)'),['Bay 1','Bay 2','Bay 3','Bay 4','Bay 5'])
            self.assertEqual(page.locator('[data-live-route]').count(),2)
            # No arrivals have blocked in on either wave in this synthetic Sort.
            self.assertEqual(page.locator('[data-live-route="first"]').inner_text(), '1ST WAVE NOT ARRIVED')
            self.assertEqual(page.locator('[data-live-route="second"]').inner_text(), '2ND WAVE NOT ARRIVED')
            self.assertEqual(page.locator('#neosektor-live-counts-panel input').count(),0)

            Fixture().ready(page, '/neosektor/discharge')
            capture('discharge-390x844')
            self.assertGreaterEqual(results[-1]['statusTop'], results[-1]['headerBottom'])
            self.assertEqual(page.locator('.neosektor-discharge-row').count(),1)
            page.locator('.neosektor-discharge-row').click()
            page.locator('button[type="submit"]').filter(has_text='SEND ON THE WAY').wait_for()
            self.assertEqual(page.locator('.neosektor-discharge-send-panel input[type="number"]').count(),3)
            capture('discharge-detail-390x844')
            page.set_viewport_size({'width':1920,'height':1080})
            capture('discharge-desktop')
            Fixture().ready(page, '/neosektor/driver-routing')
            self.assertTrue(page.locator('.sektor-tv-entry').is_visible())
            self.assertEqual(page.locator('[data-driver-wave]').count(),2)
            capture('driver-normal-desktop')
            page.locator('.sektor-tv-entry').click()
            page.wait_for_url('**tv=1')
            page.reload()
            page.locator('.sektor-tv-exit').wait_for()
            capture('driver-tv-1920x1080')
            self.assertLessEqual(page.evaluate('document.documentElement.scrollHeight'),1081)
            self.assertEqual(page.locator('.app-header:visible,.operational-mobile-header:visible,.topbar:visible,.live-update-controls:visible,.neo-mobile-bottom:visible').count(),0)
            self.assertEqual(page.locator('[data-driver-wave]:visible').count(),2)
            board = page.locator('.neosektor-driver-board').bounding_box()
            self.assertGreater(board['height'], 1000)
            self.assertGreater(page.locator('[data-driver-wave="second"]').bounding_box()['y'], 650)
            self.assertTrue(page.locator('.sektor-tv-exit').is_visible())
            self.assertEqual(errors, [])
            browser.close()
        finally:
            Fixture.tearDownClass()
