"""Portal-only responsive navigation; real CSRF login, synthetic retained DB."""
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
import logging
import tempfile

from playwright.sync_api import sync_playwright,expect
from werkzeug.serving import make_server
from app import create_app
from app.extensions import db
from app.models import PortalAppAccess,AccountAuthorizationState,AccountScopedRole,AccountSecurityEvent
from app.models.account_preference import AccountPreference
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.permission_rules import ensure_default_permission_rules
from tests.test_account_security_phase1 import fixture_user,PASSWORD


SIZES=((375,667),(390,844),(430,932),(960,800),(1024,768),(1280,900),(1440,900))


@contextmanager
def portal_fixture():
    fixture=Path(tempfile.mkdtemp(prefix='neoapps-portal-nav-'))/'fixture.db'
    app=create_app(type('Config',(),dict(SECRET_KEY='portal-navigation-fixture',TESTING=True,
        AUTO_BOOTSTRAP_DATABASE=False,CSRF_PROTECT_TESTING=True,SESSION_COOKIE_SECURE=False,
        AUTH_RATE_LIMIT_ENABLED=False,SQLALCHEMY_DATABASE_URI='sqlite:///'+fixture.as_posix(),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,FLIGHT_API_ENABLED=False,
        GOOGLE_MOTHERBRAIN_IMPORT_ENABLED=False,GOOGLE_MOTHERBRAIN_READER_ENABLED=False,
        LIVE_SCREEN_REFRESH_INTERVAL_MS=0)))
    with app.app_context():
        db.create_all();ensure_default_gateway_and_nodes();ensure_default_permission_rules()
        for name,role in (('portal-owner','grandmaster'),('portal-operator','watcher')):
            user=fixture_user(name,platform=role)
            user.first_name='Alexandria';user.last_name='Long Operational Coordinator Name'
            db.session.add(PortalAppAccess(user_id=user.id,app_code='neostaffing',role='operator',status='approved',is_active=True))
            if name=='portal-owner':db.session.add(AccountPreference(user_id=user.id,show_cryocheck=True))
        db.session.commit()
    server=make_server('127.0.0.1',0,app,threaded=True);thread=Thread(target=server.serve_forever,daemon=True)
    logging.getLogger('werkzeug').setLevel(logging.ERROR);thread.start()
    try:
        with patch('requests.sessions.Session.request',side_effect=AssertionError('External providers forbidden')):
            yield app,f'http://127.0.0.1:{server.server_port}',fixture
    finally:
        server.shutdown();thread.join(5)
        with app.app_context():db.session.remove();db.engine.dispose()


def login(page,origin,name):
    page.goto(origin+'/login')
    logo = page.locator('.portal-login-page .pc-wordmark')
    expect(logo).to_be_visible()
    login_paths = logo.inner_html()
    halo = page.locator('.portal-core .pc-halo')
    expect(halo).to_have_css('animation-duration', '6s')
    dots = page.locator('.portal-login-page .pc-current')
    expect(dots).to_have_count(2)
    for dot in (dots.first, dots.last):
        expect(dot).to_have_css('display', 'inline')
        expect(dot).to_have_css('animation-name', 'portal-flow')
    page.locator('.portal-motion').click()
    expect(halo).to_have_css('animation-play-state', 'paused')
    for dot in (dots.first, dots.last):
        expect(dot).to_have_css('animation-play-state', 'paused')
    page.emulate_media(reduced_motion='reduce')
    expect(halo).to_have_css('animation-name', 'none')
    expect(dots.first).to_have_css('display', 'none')
    expect(dots.last).to_have_css('display', 'none')
    expect(page.locator('.portal-motion')).to_be_hidden()
    page.emulate_media(reduced_motion='no-preference')
    page.get_by_label('Email',exact=True).fill(name+'@example.test')
    page.get_by_label('Password',exact=True).fill(PASSWORD)
    with page.expect_navigation(wait_until='domcontentloaded'):
        page.locator('form button[type=submit]').first.click()
    page.goto(origin+'/portal')
    expect(page.locator('.portal-core .pc-wordmark')).to_have_count(1)
    assert page.locator('.portal-core .pc-wordmark').inner_html() == login_paths


def capture_baseline():
    evidence=Path('instance/browser-evidence/portal-navigation/before').resolve();evidence.mkdir(parents=True,exist_ok=True)
    with portal_fixture() as (_app,origin,fixture),sync_playwright() as pw:
        (evidence/'fixture-path.txt').write_text(str(fixture),encoding='utf-8')
        for engine in ('chromium','webkit'):
            browser=getattr(pw,engine).launch()
            try:
                for width,height in SIZES:
                    context=browser.new_context(viewport={'width':width,'height':height},device_scale_factor=1)
                    page=context.new_page();login(page,origin,'portal-owner')
                    page.screenshot(path=str(evidence/f'portal-{engine}-{width}.png'),full_page=True)
                    context.close()
            finally:browser.close()


class PortalNavigationBrowserTest(TestCase):
    def test_chromium_webkit_responsive_menu_header_and_permissions(self):
        evidence = Path('instance/browser-evidence/portal-navigation/after')
        evidence.mkdir(parents=True, exist_ok=True)
        with portal_fixture() as (app, origin, _), sync_playwright() as pw:
            for engine in ('chromium', 'webkit'):
                mobile = engine == 'webkit'
                sizes = ((320,568), (375,667), (390,844), (430,932), (568,320),
                         (844,390), (768,1024)) if mobile else ((960,540), (1024,768), (1366,768), (1920,1080))
                with getattr(pw, engine).launch() as browser:
                    page = browser.new_page(is_mobile=mobile, has_touch=mobile)
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    login(page, origin, 'portal-owner')
                    header = page.locator('.portal-topbar')
                    for width, height in sizes:
                        with self.subTest(engine=engine, width=width):
                            page.set_viewport_size(dict(width=width, height=height))
                            top, side, bottom = {390:(47,0,34), 430:(59,0,34), 844:(0,47,21)}.get(width, (0,0,0))
                            page.evaluate("""([top,side,bottom]) => {
                                const root = document.documentElement;
                                for (const [k,v] of Object.entries({top,left:side,right:side,bottom}))
                                    root.style.setProperty('--neo-safe-'+k, v+'px');
                                return document.fonts.ready;
                            }""", [top,side,bottom])
                            expect(page.locator('.portal-core svg')).to_be_visible()
                            expect(page.locator('.portal-core .pc-wordmark')).to_have_css('fill', 'rgb(255, 255, 255)')
                            pause = header.locator('.portal-motion')
                            pause.click()
                            expect(pause).to_have_attribute('aria-pressed', 'true')
                            expect(page.locator('.portal-launcher')).to_have_attribute('data-still', '')
                            for layer in ('.pc-halo', '.pc-light', '.pc-current'):
                                expect(page.locator(layer).first).to_have_css('animation-play-state', 'paused')
                            pause.click()
                            expect(page.locator('.pc-halo')).to_have_css('animation-play-state', 'running')
                            expect(pause).to_have_attribute('aria-pressed', 'false')
                            page.screenshot(path=str(evidence/f'portal-{engine}-{width}.png'))
                            self.assertTrue(page.evaluate("""() => {
                                const root = document.documentElement;
                                return root.scrollWidth <= innerWidth && root.scrollHeight <= innerHeight;
                            }"""))
                            limit = height - bottom
                            if mobile:
                                limit = page.locator('.neo-mobile-bottom').bounding_box()['y']
                            cards = []
                            for code in ('neogateway','neostaffing'):
                                link = page.locator(f'[data-portal-app={code}]')
                                expect(link).to_be_visible()
                                self.assertTrue(link.evaluate('e => e.scrollWidth <= e.clientWidth'))
                                self.assertTrue(link.locator('.portal-launch-copy').evaluate(
                                    'e => e.scrollWidth <= e.clientWidth + 1'))
                                box = link.bounding_box()
                                self.assertGreaterEqual(box['x'], side)
                                self.assertLessEqual(box['x']+box['width'], width-side)
                                self.assertLessEqual(box['y']+box['height'], limit)
                                cards.append(box)
                            a,b = cards
                            self.assertTrue(a['y']+a['height'] <= b['y'] or a['x']+a['width'] <= b['x'])
                            self.assertGreaterEqual(header.bounding_box()['y'], top)
                            self.assertGreaterEqual(header.bounding_box()['x'], side)
                            self.assertAlmostEqual(header.bounding_box()['x'] + header.bounding_box()['width'], width-side-12, delta=1)
                            for selector, family, weight in (
                                ('.portal-topbar summary', 'NeoFontPlain', '600'),
                                ('.portal-app-name .neo-brand span', 'NeoFontPlain' if mobile else 'NeoFont',
                                 '600' if mobile else '700')
                            ):
                                for element in page.locator(selector).all():
                                    expect(element).to_have_css('font-family', family + ', sans-serif')
                                    expect(element).to_have_css('font-weight', weight)
                            for name in ('App Switcher','My Alerts','Account menu'):
                                trigger = header.locator(f'summary[aria-label="{name}"]')
                                trigger.click()
                                panel = header.locator('details[open] > :is(nav,aside)')
                                expect(panel).to_be_visible()
                                rect = panel.bounding_box()
                                self.assertGreaterEqual(rect['x'], 0, name)
                                self.assertLessEqual(rect['x']+rect['width'], width+1, name)
                                if name == 'Account menu':
                                    expect(panel.locator('[href="/accounts"]')).to_be_visible()
                                    expect(panel.locator('[href="/my-account"]')).to_be_visible()
                                trigger.click()
                    self.assertEqual(errors, [])
                    header.locator('.neo-header-account summary').click()
                    header.locator('[href="/my-account"]').click()
                    expect(page.locator('#app-access')).to_be_attached()
                    page = browser.new_page(is_mobile=mobile, has_touch=mobile,
                                            viewport=dict(width=width,height=height))
                    login(page, origin, 'portal-operator')
                    expect(page.locator('.portal-topbar [href="/accounts"], .portal-header-button')).to_have_count(0)
            with app.app_context():
                self.assertEqual(AccountAuthorizationState.query.count(),0)
                self.assertEqual(AccountScopedRole.query.count(),0)
                self.assertEqual(AccountSecurityEvent.query.count(),0)
