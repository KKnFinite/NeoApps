"""Real-page mobile drawer regression tests. No production records or auth bypass.
Run: python -m unittest tests.browser.test_mobile_drawer -v
Install dev browsers: pip install -r tests/requirements-browser.txt
                      python -m playwright install chromium webkit
"""
import logging
import json
import base64
import os
import re
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

from app import create_app
from app.extensions import db
from app.models import AccountAccessRequest, PortalAppAccess, SortDateMission, SortDateOperation, User
from app.services.access_control import ensure_default_gateway_and_nodes, backfill_default_gateway_node_roles
from app.services.password_policy import set_user_password
from app.services.permission_rules import ensure_default_permission_rules
from app.services.page_assets import CSS_SEQUENCE


class MobileDrawerBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="neo-drawer-test-")
        cls.evidence = Path(os.environ.get("NEO_BROWSER_EVIDENCE", "instance/browser-evidence/mobile-drawer")).resolve()
        cls.evidence.mkdir(parents=True, exist_ok=True)
        config = type("BrowserConfig", (), {
            "SECRET_KEY": "local-browser-fixture-only",
            "TESTING": True, "CSRF_PROTECT_TESTING": True,
            "SESSION_COOKIE_SECURE": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///" + str(Path(cls.temp.name, "fixture.db")).replace("\\", "/"),
            "SQLALCHEMY_TRACK_MODIFICATIONS": False,
            "GOOGLE_MOTHERBRAIN_IMPORT_ENABLED": False,
            "GOOGLE_MOTHERBRAIN_READER_ENABLED": False,
            "GOOGLE_MOTHERBRAIN_SERVICE_ACCOUNT_JSON": None,
            "GOOGLE_SERVICE_ACCOUNT_JSON": None,
            "FLIGHT_API_ENABLED": False, "LIVE_SCREEN_REFRESH_INTERVAL_MS": 0,
            "NEOAPPS_MEMORY_DIAGNOSTICS_ENABLED": False,
        })
        cls.external = patch("requests.sessions.Session.request", side_effect=AssertionError("External integrations disabled in browser fixture"))
        cls.external.start()
        cls.app = create_app(config)
        with cls.app.app_context():
            db.create_all()
            ensure_default_gateway_and_nodes()
            ensure_default_permission_rules()
            for name, role in (("drawer-admin", "grandmaster"), ("drawer-watcher", "watcher"),
                               ("first-login", "watcher")):
                user = User(username=name, email=name + "@example.test", role=role, email_verified_at=datetime.now(),
                            first_name="Alexandria", last_name="Long Operational Dispatcher Name")
                set_user_password(user, "BrowserFixture123!")
                db.session.add(user)
                db.session.flush()
                backfill_default_gateway_node_roles(user, role=role)
                db.session.add(PortalAppAccess(user_id=user.id, app_code="neostaffing",
                                              status="approved", role=role, is_active=True))
            db.session.commit()
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        cls.server = make_server("127.0.0.1", 0, cls.app, threaded=True)
        # Join outstanding fixture requests before disposing SQLite on Windows.
        cls.server.daemon_threads = False
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"
        cls.pw = sync_playwright().start()

    @classmethod
    def tearDownClass(cls):
        cls.pw.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cls.external.stop()
        cls.temp.cleanup()

    def login(self, page, username="drawer-admin", *, path="/login"):
        page.goto(self.origin + path)
        page.locator('input[name="email"]').fill(username + "@example.test")
        page.locator('input[name="password"]').fill("BrowserFixture123!")
        page.locator('button[type="submit"]').first.click()
        page.wait_for_url(lambda url: "/login" not in url, wait_until="domcontentloaded")

    def ready(self, page, path):
        response = page.goto(self.origin + path)
        self.assertEqual(response.status, 200)
        page.evaluate("""async () => {
            await document.fonts.load('16px NeoFont');
            await document.fonts.ready;
            await Promise.all(Array.from(document.images).map(img => {
                img.loading = 'eager';
                return img.decode().catch(() => {});
            }));
        }""")
        self.assertTrue(page.evaluate("document.fonts.check('16px NeoFont')"))

    def geometry(self, page):
        page.locator("[data-mobile-drawer]").evaluate("async (el) => { await Promise.all(el.getAnimations().map(a => a.finished)); }")
        result = page.evaluate("""() => {
            const panel = document.querySelector('[data-mobile-drawer]');
            const nav = document.querySelector('.neo-mobile-bottom').getBoundingClientRect();
            const title = panel.querySelector('.neo-drawer-identity strong');
            const range = document.createRange(); range.selectNodeContents(title);
            const text = range.getBoundingClientRect(), bounds = title.getBoundingClientRect();
            return {
                panelOverflow:panel.scrollWidth > panel.clientWidth + 1,
                pageOverflow:document.documentElement.scrollWidth > innerWidth + 1,
                nameFits:text.left >= bounds.left - 1 && text.right <= bounds.right + 1,
                oneLine:text.height <= parseFloat(getComputedStyle(title).lineHeight) + 1,
                font:getComputedStyle(title).fontFamily,
                navVisible:nav.bottom <= innerHeight && nav.left >= 0 && nav.right <= innerWidth,
                backgroundInactive:document.querySelector('.shell').inert,
                navInactive:!!document.querySelector('[data-drawer-toggle]').closest('[inert]'),
                closeUncovered:(() => { const b=panel.querySelector('[data-drawer-close]'), r=b.getBoundingClientRect(); return b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)); })(),
            };
        }""")
        self.assertFalse(result["panelOverflow"], result)
        self.assertFalse(result["pageOverflow"], result)
        self.assertTrue(result["nameFits"], result)
        self.assertTrue(result["oneLine"], result)
        self.assertIn("NeoFont", result["font"])
        self.assertTrue(result["navVisible"], result)
        self.assertTrue(result["backgroundInactive"], result)
        self.assertFalse(result["navInactive"], result)
        self.assertTrue(result["closeUncovered"], result)

    def exercise(self, page, engine, path, width, height):
        self.ready(page, path)
        self.assertEqual(page.locator("[data-mobile-drawer]").count(), 1)
        expect(page.locator("[data-mobile-drawer]")).to_be_hidden()
        self.assertEqual(page.locator("[data-mobile-shell-menu-panel], [data-gateway-mobile-drawer], [data-operational-mobile-drawer]").count(), 0)
        toggle = page.locator("[data-drawer-toggle]")
        product = page.locator('.neo-mobile-product-name, [data-mobile-topbar] .mobile-topbar-brand').filter(visible=True).first
        if path == '/portal':
            expect(page.locator('[data-mobile-topbar] .mobile-topbar-node-icon')).to_be_visible()
            self.assertEqual(product.count(), 0)
        else:
            self.assertTrue(product.evaluate("""el => {
            const r=document.createRange(); r.selectNodeContents(el);
            const t=r.getBoundingClientRect(), b=el.getBoundingClientRect();
            return getComputedStyle(el).fontFamily.includes('NeoFont') && t.width <= b.width + 1 &&
                t.right <= innerWidth - 8 && t.height <= parseFloat(getComputedStyle(el).lineHeight) + 1;
            }"""), "Complete one-line NeoFont header")
        alerts = page.locator('[data-operational-mobile-header] summary, [data-gateway-mobile-header] summary, [data-mobile-topbar] [data-motherbrain-alert-toggle]').filter(visible=True)
        if alerts.count():
            bounds = alerts.first.bounding_box()
            self.assertLessEqual(bounds['x'] + bounds['width'], width - 3, 'Alerts remain within header')
        # Last real Gateway card must scroll above BOTH dock and decorative fade.
        if path == "/rfd":
            page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
            page.wait_for_function("scrollY >= document.documentElement.scrollHeight - innerHeight - 1")
            if width == 320:
                self.assertGreater(page.evaluate('scrollY'), 0)
            last = page.locator('.gateway-node-grid > :last-child').bounding_box()
            dock = page.locator('.neo-mobile-bottom').bounding_box()
            self.assertLessEqual(last['y'] + last['height'], dock['y'] - 20 + 1)
            page.screenshot(path=str(self.evidence / f"{engine}-gateway-scrolled-{width}.png"))
        if width == 390:
            # Only use the real page's scrollable space; no artificial mock content.
            room = page.evaluate("document.documentElement.scrollHeight - innerHeight")
            if room > 100:
                # scrollY changes synchronously, but the direction-aware header
                # samples scroll events in requestAnimationFrame. Let the top
                # reset render before issuing the opposite scroll; otherwise
                # both events can coalesce and look like one upward movement.
                page.evaluate("""async () => {
                    scrollTo(0, 0);
                    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                }""")
                page.wait_for_function("scrollY === 0")
                page.evaluate("scrollTo(0, 90)")
                page.wait_for_function("document.body.className.includes('mobile-header-hidden')")
                page.evaluate("scrollTo(0, 40)")
                page.wait_for_function("!document.body.className.includes('mobile-header-hidden')")
        page.evaluate("scrollTo(0, 130)")
        saved = page.evaluate("scrollY")
        toggle.click()
        panel = page.locator("[data-mobile-drawer]")
        expect(panel).to_be_visible()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(toggle).to_contain_text("Close")
        expect(page.locator("[data-mobile-navigation]")).to_have_attribute("aria-modal", "true")
        self.geometry(page)
        # Tab wraps across top close, menu content and the persistent bottom CLOSE.
        toggle.focus()
        page.keyboard.press("Tab")
        expect(page.locator("[data-drawer-close]")).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(toggle).to_be_focused()
        # Last action is reachable above bottom controls, including short landscapes.
        logout = panel.locator('form[action="/logout"] button')
        logout.scroll_into_view_if_needed()
        self.assertLessEqual(logout.bounding_box()["y"] + logout.bounding_box()["height"],
                             page.locator(".neo-mobile-bottom").bounding_box()["y"])
        if width in (320, 390, 740):
            panel.evaluate("(el) => el.scrollTop = 0")
            suffix = "" if width == 390 else f"-{width}"
            page.screenshot(path=str(self.evidence / f"{engine}-{path.strip('/').replace('/', '-')}-open{suffix}.png"))
        toggle.click()
        expect(panel).to_be_hidden()
        expect(toggle).to_be_focused()
        self.assertAlmostEqual(page.evaluate("scrollY"), saved, delta=1)
        self.assertFalse(page.locator(".shell").evaluate("(el) => el.inert"))
        for dismissal in ("top", "escape", "backdrop", "swipe"):
            toggle.click()
            if dismissal == "top":
                page.locator("[data-drawer-close]").click()
            elif dismissal == "escape":
                page.keyboard.press("Escape")
            elif dismissal == "backdrop":
                page.locator("[data-drawer-backdrop]").click(position={"x":2, "y":80})
            else:
                target = panel.locator(".neo-drawer-identity")
                target.dispatch_event("pointerdown", {"pointerType":"touch","isPrimary":True,"pointerId":7,"clientX":100,"clientY":150})
                target.dispatch_event("pointerup", {"pointerType":"touch","isPrimary":True,"pointerId":7,"clientX":210,"clientY":153})
            expect(panel).to_be_hidden()
        toggle.click()
        target = panel.locator(".neo-drawer-identity")
        for event, x, y in (("pointerdown",100,150),("pointermove",105,190),("pointerup",210,230)):
            target.dispatch_event(event, {"pointerType":"touch","isPrimary":True,"pointerId":8,"clientX":x,"clientY":y})
        expect(panel).to_be_visible()
        # Exercise native scrolling as well as the directional gesture classifier.
        panel.evaluate("async (el) => { await Promise.all(el.getAnimations().map(a => a.finished)); }")
        panel.evaluate("(el) => el.scrollTop = 0")
        if panel.evaluate("(el) => el.scrollHeight > el.clientHeight + 20"):
            bounds = panel.bounding_box()
            page.mouse.move(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
            page.mouse.wheel(0, 100)
            page.wait_for_function("document.querySelector('[data-mobile-drawer]').scrollTop > 0")
            expect(panel).to_be_visible()
        page.keyboard.press("Escape")
        nodes = page.locator("[data-drawer-nodes]")
        nodes.click()
        expect(panel.locator('[data-drawer-view="nodes"]')).to_be_visible()
        expect(panel.locator('[data-drawer-view="menu"]')).to_be_hidden()
        expect(nodes).to_have_attribute('aria-expanded', 'true')
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(nodes).to_contain_text('Close')
        self.assertEqual(panel.locator('[data-character-switcher], [data-drawer-view="nodes"] form').count(), 0)
        self.assertGreater(panel.locator('.neo-drawer-node-link').count(), 0)
        locked = page.locator('body').get_attribute('style')
        toggle.click()
        expect(panel.locator('[data-drawer-view="nodes"]')).to_be_hidden()
        expect(panel.locator('[data-drawer-view="menu"]')).to_be_visible()
        expect(nodes).to_have_attribute('aria-expanded', 'false')
        expect(toggle).to_have_attribute('aria-expanded', 'true')
        self.assertEqual(page.locator('body').get_attribute('style'), locked)
        expect(page.locator('[data-drawer-close]')).to_be_focused()
        nodes.click()
        self.assertEqual(page.locator('body').get_attribute('style'), locked)
        panel.evaluate("async el => { await Promise.all(el.getAnimations().map(a => a.finished)); }")
        self.assertTrue(panel.locator('[data-drawer-view="menu"]').evaluate('el => el.inert'))
        self.assertTrue(panel.locator('.neo-drawer-node-links').evaluate('el => el.scrollWidth <= el.clientWidth'))
        page.screenshot(path=str(self.evidence / f"{engine}-{path.strip('/')}-nodes-{width}.png"))
        nodes.click()
        expect(panel).to_be_hidden()
        expect(nodes).to_be_focused()
        self.assertAlmostEqual(page.evaluate('scrollY'), saved, delta=1)
        nodes.click()
        page.keyboard.press("Escape")
        expect(nodes).to_be_focused()
        if width == 390:
            page.screenshot(path=str(self.evidence / f"{engine}-{path.strip('/').replace('/', '-')}-closed.png"))
        # Clean up if the page transitions to desktop with drawer open.
        toggle.click()
        page.set_viewport_size({"width":1920,"height":1080})
        expect(panel).to_be_hidden()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        self.assertFalse(page.locator(".shell").evaluate("(el) => el.inert"))
        self.assertNotEqual(page.locator("body").evaluate("(el) => el.style.position"), "fixed")
        page.set_viewport_size({"width":width,"height":height})

    def test_raiden_mobile_header_clears_status_bar(self):
        for engine in ("chromium", "webkit"):
            with getattr(self.pw, engine).launch() as browser:
                page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True,
                                        has_touch=True, service_workers="block")
                self.login(page)
                self.ready(page, "/neoraiden")
                header = page.locator("[data-operational-mobile-header]")
                for width, inset in ((390, 47), (393, 59), (320, 20), (430, 0)):
                    with self.subTest(engine=engine, width=width, inset=inset):
                        page.set_viewport_size({"width": width, "height": 844})
                        page.evaluate("n => document.documentElement.style.setProperty('--neo-safe-top', n+'px')", inset)
                        controls = header.locator(".operational-mobile-identity, summary:visible")
                        self.assertGreaterEqual(controls.count(), 2)
                        for item in controls.all():
                            box = item.bounding_box()
                            self.assertGreaterEqual(box["y"], inset)
                            self.assertLessEqual(box["y"] + box["height"], header.bounding_box()["height"])
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                        account = header.locator(".neo-header-account summary")
                        account.click()
                        expect(header.locator(".neo-header-account nav")).to_be_visible()
                        account.click()

    def run_engine(self, engine):
        browser = getattr(self.pw, engine).launch()
        context = browser.new_context(viewport={"width":390,"height":844}, has_touch=True)
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(self.origin) or route.request.url.startswith("data:") else route.abort())
        page = context.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            self.login(page)
            for width, height in ((320,700),(390,844),(390,760)):
                page.set_viewport_size({"width":width,"height":height})
                for path in ("/portal", "/rfd", "/motherbrain"):
                    with self.subTest(engine=engine, width=width, height=height, path=path):
                        self.exercise(page, engine, path, width, height)
            # Explicit safe-area contract emulation (not a physical iPhone assertion).
            page.set_viewport_size({"width":390,"height":844})
            self.ready(page, "/motherbrain")
            page.add_style_tag(content=":root { --neo-safe-top:47px; --neo-safe-bottom:34px; --neo-safe-left:7px; --neo-safe-right:7px; }")
            page.locator("[data-drawer-toggle]").click()
            self.geometry(page)
            self.assertGreaterEqual(page.locator("[data-drawer-close]").bounding_box()["y"], 47)
            page.screenshot(path=str(self.evidence / f"{engine}-safe-area-open.png"))
            self.assertEqual(page.locator("[data-mobile-drawer] [data-operational-board-toggle]").count(), 0)
            page.keyboard.press("Escape")
            # Navigation from the modal returns a fully usable page.
            page.locator("[data-drawer-toggle]").click()
            page.locator(".neo-mobile-bottom a").click()
            page.wait_for_load_state("load")
            expect(page.locator("[data-mobile-drawer]")).to_be_hidden()
            self.assertFalse(page.locator(".shell").evaluate("(el) => el.inert"))
            # Reduced motion retains dismissal without an animated slide.
            page.emulate_media(reduced_motion="reduce")
            page.locator("[data-drawer-toggle]").click()
            self.assertEqual(page.locator("[data-mobile-drawer]").evaluate("(el) => getComputedStyle(el).animationName"), "none")
            page.keyboard.press("Escape")
            page.emulate_media(reduced_motion="no-preference")
            desktop = browser.new_context(viewport={"width":1920,"height":1080})
            desktop.route("**/*", lambda route: route.continue_() if route.request.url.startswith(self.origin) else route.abort())
            desktop_page = desktop.new_page()
            desktop_page.set_default_timeout(8000)
            self.login(desktop_page)
            baseline_ref = os.environ.get("NEO_COMPARE_BASELINE")
            if baseline_ref:
                baseline_css = subprocess.check_output(["git", "show", baseline_ref + ":app/static/css/base.css"], text=True)
                self.ready(desktop_page, "/neoscorpion")
                measure = """() => ['[data-operational-sidebar]','[data-operational-topbar]'].map(s => {
                    const e=document.querySelector(s), c=getComputedStyle(e);
                    return {rect:e.getBoundingClientRect().toJSON(),transform:c.transform,display:c.display};
                })"""
                current_desktop = desktop_page.evaluate(measure)
                fragment_paths = {'/static/css/' + row['file'] for row in CSS_SEQUENCE}
                def original_cascade(route):
                    path = urlsplit(route.request.url).path
                    if path in fragment_paths:
                        route.fulfill(body=baseline_css if path.endswith('/base.css') else '', content_type='text/css')
                    else:
                        route.continue_()
                desktop.route("**/static/css/*?*", original_cascade)
                self.ready(desktop_page, "/neoscorpion")
                self.assertEqual(current_desktop, desktop_page.evaluate(measure), "Desktop geometry changed from baseline")
                desktop.unroute("**/static/css/*?*", original_cascade)
            self.ready(desktop_page, "/motherbrain")
            expect(desktop_page.locator("[data-operational-sidebar]")).to_be_visible()
            desktop_page.screenshot(path=str(self.evidence / f"{engine}-desktop-before-collapse.png"))
            desktop_page.locator("[data-operational-sidebar-toggle]").click()
            self.assertIn("operational-sidebar-collapsed", desktop_page.locator("body").get_attribute("class"))
            desktop_page.screenshot(path=str(self.evidence / f"{engine}-desktop-sidebar.png"))
            self.ready(desktop_page, "/neostaffing")
            staffing_nav = desktop_page.get_by_role("navigation", name="Mobile Staffing workspaces", include_hidden=True)
            expect(staffing_nav).to_be_hidden()
            desktop_page.set_viewport_size({"width":390,"height":844})
            expect(staffing_nav).to_be_visible()
            desktop_page.screenshot(path=str(self.evidence / f"{engine}-staffing-mobile-dock.png"))
            menu = staffing_nav.get_by_role("link", name="Menu")
            expect(menu).to_have_attribute("href", "/neostaffing/menu")
            menu.click()
            expect(staffing_nav.get_by_role("link", name="Menu")).to_have_attribute("aria-current", "page")
            desktop.close()
            # Restricted real account and server permission filtering.
            context.clear_cookies()
            self.login(page, "drawer-watcher")
            self.ready(page, "/portal")
            page.locator("[data-drawer-toggle]").click()
            self.assertEqual(page.locator('[data-mobile-drawer] a[href="/portal/manage"]').count(), 0)
            page.keyboard.press("Escape")
            self.ready(page, "/motherbrain")
            page.locator("[data-drawer-toggle]").click()
            self.assertEqual(page.locator('[data-mobile-drawer] a[href="/motherbrain/system-settings"]').count(), 0)
            self.assertEqual(errors, [])
        finally:
            context.close()
            browser.close()

    def test_chromium(self):
        self.run_engine("chromium")

    def test_stationary_dock_lifecycle(self):
        measure = '''() => {
            const dock=document.querySelector('.neo-mobile-bottom');
            const rect=e=>{const r=e.getBoundingClientRect();return [r.x,r.y,r.width,r.height];};
            return {dock:rect(dock),controls:[...dock.querySelectorAll('a,button')].map(e=>({
                control:rect(e),icon:rect(e.querySelector('svg')),labelY:e.querySelector('span').getBoundingClientRect().y}))};
        }'''
        for engine in ('chromium','webkit'):
            browser=getattr(self.pw,engine).launch()
            context=browser.new_context(viewport={'width':390,'height':760},has_touch=True)
            context.route(lambda url:not url.startswith(self.origin),lambda route:route.abort())
            page=context.new_page()
            try:
                self.login(page)
                # Existing Gateway page provides genuine scrollable content.
                self.ready(page,'/rfd')
                page.evaluate('scrollTo(0,150)')
                page.wait_for_function('scrollY>0')
                saved=page.evaluate('scrollY')
                base=page.evaluate(measure)
                evidence={'closed':base}
                for label,selector in [('menu-open','[data-drawer-toggle]'),('menu-close','[data-drawer-toggle]'),
                                       ('nodes-open','[data-drawer-nodes]'),('nodes-to-menu','[data-drawer-toggle]'),
                                       ('menu-to-nodes','[data-drawer-nodes]'),('nodes-close','[data-drawer-nodes]')]:
                    page.locator(selector).click()
                    actual=page.evaluate(measure)
                    evidence[label]=actual
                    self.assertEqual(actual,base, label)
                    self.assertAlmostEqual(page.evaluate('scrollY'),saved,delta=1)
                    self.assertNotEqual(page.locator('body').evaluate('e=>e.style.position'),'fixed')
                    if page.locator('[data-mobile-drawer]').is_visible():
                        self.assertTrue(page.locator('.shell').evaluate('e=>e.inert'))
                        page.mouse.move(2,200)
                        page.mouse.wheel(0,200)
                        page.wait_for_timeout(100)
                        self.assertAlmostEqual(page.evaluate('scrollY'),saved,delta=1)
                (self.evidence/f'{engine}-dock-geometry.json').write_text(json.dumps(evidence,indent=2))
                # Reuse existing focus, scrolling, swipe, Escape and breakpoint checks.
                self.exercise(page,engine,'/rfd',390,760)
                # A compact menu legitimately fits at 760px. Use a genuinely
                # short viewport to exercise scroll/boundary behavior.
                page.set_viewport_size({'width':390,'height':400})
                self.ready(page,'/motherbrain')
                page.locator('[data-drawer-nodes]').click()
                panel=page.locator('[data-mobile-drawer]')
                panel.evaluate('async e=>{await Promise.all(e.getAnimations().map(a=>a.finished));}')
                self.assertTrue(panel.evaluate('e=>e.scrollHeight>e.clientHeight'))
                panel.evaluate('e=>e.scrollTop=0')
                page.mouse.move(200,300)
                page.mouse.wheel(0,120)
                page.wait_for_function("document.querySelector('[data-mobile-drawer]').scrollTop>0")
                # Cancelable touch events exercise the iOS boundary guard, not OS gestures.
                guarded=page.evaluate('''() => {
                    const p=document.querySelector('[data-mobile-drawer]');
                    const drag=(el,start,end)=>{
                        // WebKit does not expose the Touch constructor on this host.
                        const touch=(type,y)=>{const e=new Event(type,{bubbles:true,cancelable:true});
                            Object.defineProperty(e,'touches',{value:[{identifier:1,target:el,clientY:y}]});return e;};
                        el.dispatchEvent(touch('touchstart',start));
                        const move=touch('touchmove',end);
                        el.dispatchEvent(move);return move.defaultPrevented;
                    };
                    p.scrollTop=0;const top=drag(p,100,130);
                    p.scrollTop=p.scrollHeight;const bottom=drag(p,130,100);
                    p.scrollTop=20;const middle=drag(p,130,120);
                    return {top,bottom,middle,backdrop:drag(document.querySelector('[data-drawer-backdrop]'),130,100)};
                }''')
                self.assertEqual(guarded,dict(top=True,bottom=True,middle=False,backdrop=True))
                page.keyboard.press('Escape')
            finally:
                context.close()
                browser.close()

    def test_ermac_outbound_dock_stays_outside_flight_scroll(self):
        with self.app.app_context():
            gateway = ensure_default_gateway_and_nodes()
            start = datetime(2026, 11, 10, 1)
            operation = SortDateOperation(gateway_id=gateway.id, gateway_code=gateway.code,
                                          sort_date=start.date(), sort_name="night", window_minutes=60)
            db.session.add(operation)
            db.session.flush()
            for index in range(40):
                departure = start + timedelta(minutes=index * 3)
                db.session.add(SortDateMission(
                    sort_date_operation_id=operation.id, gateway_code=gateway.code, sort_date=start.date(),
                    sort_name="night", mission_type="departure", mission_source="manual",
                    flight_number=f"UPS{1000 + index}", origin=gateway.code, destination="SDF",
                    timezone="America/Chicago", planned_datetime_local=departure,
                    planned_datetime_utc=departure + timedelta(hours=6), planned_source="manual",
                ))
            db.session.commit()
            operation_id = operation.id

        with patch("app.services.neoermac_view_outbound._current_operation",
                   side_effect=lambda _gateway: db.session.get(SortDateOperation, operation_id)):
            for engine in ("chromium", "webkit"):
                with self.subTest(engine=engine):
                    browser = getattr(self.pw, engine).launch()
                    try:
                        page = browser.new_page(**self.pw.devices["iPhone 13"])
                        page.route(lambda url: not url.startswith(self.origin), lambda route: route.abort())
                        self.login(page)
                        self.ready(page, "/neoermac/view-outbound")
                        rows = page.locator(".neoermac-outbound-mobile-row")
                        expect(rows).to_have_count(40)
                        dock = page.locator(".neo-mobile-bottom")
                        scroller = page.locator("[data-mobile-page-scroll]")
                        viewport_bottom = page.evaluate("visualViewport.height")
                        base = dock.bounding_box()
                        self.assertAlmostEqual(base["y"] + base["height"], viewport_bottom, delta=1)

                        if engine == "chromium":
                            page.mouse.move(180, 360)
                            page.mouse.wheel(0, 420)
                        else:
                            scroller.evaluate("el => el.scrollTo(0, 420)")
                        page.wait_for_function("document.querySelector('[data-mobile-page-scroll]').scrollTop > 100")
                        expect(page.locator("body")).to_have_class(
                            re.compile(r"\boperational-mobile-header-hidden\b"))
                        self.assertEqual(page.evaluate("scrollY"), 0)
                        self.assertEqual(dock.bounding_box(), base)

                        saved = scroller.evaluate("el => el.scrollTop")
                        page.locator("[data-drawer-toggle]").tap()
                        expect(page.locator("[data-mobile-drawer]")).to_be_visible()
                        page.locator("[data-drawer-close]").tap()
                        self.assertEqual(scroller.evaluate("el => el.scrollTop"), saved)
                        self.assertEqual(dock.bounding_box(), base)

                        scroller.evaluate("el => el.scrollTop = el.scrollHeight")
                        last = rows.last.bounding_box()
                        self.assertLessEqual(last["y"] + last["height"], base["y"])
                        self.assertEqual(dock.bounding_box(), base)
                        self.assertEqual(page.evaluate("scrollY"), 0)

                        page.set_viewport_size({"width": 390, "height": 620})
                        resized = dock.bounding_box()
                        self.assertAlmostEqual(resized["y"] + resized["height"],
                                               page.evaluate("visualViewport.height"), delta=1)
                    finally:
                        browser.close()

    def test_portal_whole_card_actions(self):
        browser=self.pw.chromium.launch()
        context=browser.new_context(viewport={'width':390,'height':760})
        context.route(lambda url:not url.startswith(self.origin),lambda route:route.abort())
        page=context.new_page()
        try:
            with self.app.app_context():
                user = User(username="portal-requester", email="portal-requester@example.test",
                            role="watcher", email_verified_at=datetime.now())
                set_user_password(user, "BrowserFixture123!")
                db.session.add(user)
                db.session.flush()
                backfill_default_gateway_node_roles(user, role="watcher")
                user_id = user.id
                db.session.add(PortalAppAccess(user_id=user_id, app_code="neostaffing",
                                              status="approved", role="watcher", is_active=True))
                db.session.commit()
            self.login(page,'portal-requester')
            self.ready(page,'/portal')
            cards=page.locator('.portal-launch-card')
            self.assertTrue(cards.evaluate_all("es=>es.every(e=>e.tagName==='A'&&!e.querySelector('a,button,input,select'))"))
            page.locator('[data-portal-app="neogateway"]').click(position={'x':5,'y':5})
            page.wait_for_url(self.origin+'/rfd')
            with self.app.app_context():
                access=PortalAppAccess.query.filter_by(user_id=user_id,app_code='neostaffing').one()
                access.status='denied'
                db.session.commit()
            self.ready(page,'/portal')
            expect(page.locator('[data-portal-app="neostaffing"]')).to_have_count(0)
            token=page.locator('meta[name="csrf-token"]').get_attribute('content')
            self.assertTrue(token)
            denied=context.request.post(self.origin+'/portal/request-access',form={'app_code':'neostaffing'})
            self.assertEqual(denied.status,400)
            posted=context.request.post(self.origin+'/portal/request-access',form={'app_code':'neostaffing'},headers={'X-CSRFToken':token},max_redirects=0)
            self.assertEqual(posted.status,303)
            self.assertEqual(posted.headers['location'],'/my-account#app-access')
            # N01: a normal request cannot undo an administrator's denial.
            expect(page.locator('[data-portal-app="neostaffing"]')).to_have_count(0)
            self.assertEqual(context.request.get(self.origin+'/neostaffing',max_redirects=0).status,302)
            with self.app.app_context():
                access=PortalAppAccess.query.filter_by(user_id=user_id,app_code='neostaffing').one()
                self.assertEqual(access.status,'denied')
                self.assertEqual(AccountAccessRequest.query.filter_by(user_id=user_id).count(),0)
                # Separate controlled fixture: inactive prior approval may request review,
                # while remaining unauthorized until explicit administrator approval.
                access.status='approved';access.is_active=False;db.session.commit()
            self.ready(page,'/portal')
            expect(page.locator('[data-portal-app="neostaffing"]')).to_have_count(0)
            self.ready(page, '/my-account')
            form = page.locator('#app-access form').filter(has=page.locator('input[value="neostaffing"]'))
            form.get_by_label('Reason for access').fill('Staffing coverage for the Night Sort')
            form.get_by_role('button', name='Request access').click()
            expect(page.get_by_text('neostaffing · Pending', exact=True)).to_be_visible()
            page.screenshot(path=str(self.evidence / "chromium-my-account-pending.png"))
            self.assertEqual(context.request.get(self.origin+'/neostaffing',max_redirects=0).status,302)
            for width in (390,1440):
                page.set_viewport_size({'width':width,'height':900})
                self.ready(page,'/portal')
                expect(page.locator('[data-portal-app="neostaffing"]')).to_have_count(0)
                expect(page.locator('[data-portal-app="neogateway"]')).to_be_visible()
            with self.app.app_context():
                access=PortalAppAccess.query.filter_by(user_id=user_id,app_code='neostaffing').one()
                self.assertEqual((access.status, access.is_active), ('approved',False))
                request = AccountAccessRequest.query.filter_by(user_id=user_id, app_code='neostaffing').one()
                self.assertEqual(request.state,'pending')
                self.assertEqual(request.reason,'Staffing coverage for the Night Sort')
        finally:
            context.close()
            browser.close()

    def test_neoapps_square_identity_surfaces(self):
        browser = self.pw.chromium.launch()
        context = browser.new_context()
        context.route(lambda url: not url.startswith(self.origin), lambda route: route.abort())
        page = context.new_page()
        try:
            self.login(page)
            icon_path = 'images/icons/neoapps/inapp/neoapps-inapp-128.png'
            expected = Path('app/static', icon_path).read_bytes()
            for width,height in ((390,844),(1920,1080)):
                page.set_viewport_size({'width':width,'height':height})
                for path in ('/portal','/rfd','/motherbrain'):
                    with self.subTest(width=width,path=path):
                        self.ready(page,path)
                        header = page.locator(('[data-mobile-topbar]' if path=='/portal' else '.gateway-mobile-header' if path=='/rfd' else '.operational-mobile-header') if width<=900 else '.gateway-shell-topbar' if path=='/rfd' else '[data-operational-topbar]' if path=='/motherbrain' else '.topbar').first
                        expect(header).to_be_visible()
                        icons = header.locator(f'img[src*="{icon_path}"]')
                        # Operational mobile headers keep their node-specific logo.
                        if path != '/motherbrain':
                            self.assertEqual(icons.count(),1)
                            icon=header.locator('img[alt="NeoApps"]').first
                            expect(icon).to_be_in_viewport(ratio=1)
                            self.assertEqual(context.request.get(icon.evaluate('e=>e.src')).body(),expected)
                            self.assertTrue(icon.evaluate('e=>{const r=e.getBoundingClientRect();return e.naturalWidth===128&&e.naturalHeight===128&&Math.abs(r.width-r.height)<1&&r.width<=48;}'))
                            baseline = os.environ.get('NEO_COMPARE_BASELINE')
                            if baseline:
                                geometry = header.bounding_box()
                                current_src = icon.get_attribute('src')
                                previous = subprocess.check_output(['git','show',baseline+':app/static/'+icon_path])
                                icon.evaluate('(e,src)=>{e.src=src;return e.decode();}', 'data:image/png;base64,'+base64.b64encode(previous).decode())
                                self.assertEqual(header.bounding_box(),geometry)
                                icon.evaluate('(e,src)=>{e.src=src;return e.decode();}',current_src)
                        else:
                            if width<=900:
                                self.assertIn('newlogo_motherbrain',header.locator('img').first.get_attribute('src'))
                            else:
                                # The operational desktop identity is text;
                                # images inside Change Characters are not its logo.
                                expect(header.locator('.operational-node-identity')).to_have_attribute('aria-label','NeoMotherBrain home')
                        page.screenshot(path=str(self.evidence / f'neoapps-icon-{path.strip("/")}-{width}.png'))
        finally:
            context.close()
            browser.close()

    def test_share_qr_contrast_and_copy_link(self):
        browser = self.pw.chromium.launch()
        context = browser.new_context(viewport={'width':390,'height':844},
                                      permissions=['clipboard-read','clipboard-write'])
        context.route(lambda url: not url.startswith(self.origin), lambda route: route.abort())
        page = context.new_page()
        try:
            self.login(page)
            self.ready(page, '/portal')
            page.locator('[data-drawer-toggle]').click()
            page.locator('.neo-drawer-share summary').click()
            qr = page.locator('.neo-drawer-share img')
            qr.scroll_into_view_if_needed()
            qr.evaluate('e=>e.decode()')
            expect(qr).to_be_in_viewport(ratio=1)
            pixels = qr.evaluate('''e => {
                const c=document.createElement('canvas'); c.width=c.height=220;
                const ctx=c.getContext('2d'); ctx.drawImage(e,0,0,220,220);
                const p=ctx.getImageData(0,0,220,220).data;
                const white=(x,y)=>{const i=(y*220+x)*4;return p[i]===255&&p[i+1]===255&&p[i+2]===255&&p[i+3]===255;};
                return {opaque:[...p].filter((v,i)=>i%4===3).every(v=>v===255),
                    whiteEdges:Array.from({length:220},(_,i)=>white(i,0)&&white(i,219)&&white(0,i)&&white(219,i)).every(Boolean),
                    black:[...p].some((v,i)=>i%4===0&&v===0&&p[i+1]===0&&p[i+2]===0),
                    clean:[e,e.parentElement].every(n=>{const s=getComputedStyle(n);return s.opacity==='1'&&s.filter==='none'&&s.mixBlendMode==='normal';})};
            }''')
            self.assertEqual(pixels, dict(opaque=True,whiteEdges=True,black=True,clean=True))
            self.assertTrue(qr.evaluate('''e=>{const r=e.getBoundingClientRect();return [[1,1],[r.width-1,1],[1,r.height-1],[r.width-1,r.height-1]].every(([x,y])=>document.elementFromPoint(r.left+x,r.top+y)===e);}'''))
            page.screenshot(path=str(self.evidence/'chromium-share-qr-390.png'))
            qr.screenshot(path=str(self.evidence/'share-qr-black-white.png'))
            page.locator('[data-drawer-copy-link]').click()
            expect(page.locator('[data-drawer-copy-status]')).to_have_text('Link copied')
            self.assertEqual(page.evaluate('navigator.clipboard.readText()'), self.origin + '/nodes/')
        finally:
            context.close()
            browser.close()

    def test_portal_launcher(self):
        for engine, sizes in (('chromium', ((320,700),(390,844),(390,760),(1920,1080))), ('webkit', ((320,700),(390,844),(390,760)))):
            browser = getattr(self.pw, engine).launch()
            context = browser.new_context()
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(self.origin) else route.abort())
            page = context.new_page()
            page.set_default_timeout(8000)
            try:
                self.login(page)
                for width, height in sizes:
                    with self.subTest(engine=engine,width=width,height=height):
                        page.set_viewport_size({'width':width,'height':height})
                        self.ready(page, '/portal')
                        header = page.locator('[data-mobile-topbar]' if width <= 900 else '.portal-topbar')
                        brand = header.locator('.mobile-topbar-node-icon-link' if width <= 900 else '.portal-header-home')
                        self.assertEqual(brand.inner_text().strip(), '')
                        expect(brand).to_be_visible()
                        expect(brand).to_have_attribute('href', '/portal')
                        expect(brand.locator('img')).to_be_visible()
                        self.assertEqual(page.locator('[data-portal-app]').count(), 2)
                        self.assertEqual(page.locator('[data-portal-app="neobid"]').count(), 0)
                        self.assertTrue(page.locator('.portal-launcher-hero img').evaluate(
                            "e => e.complete && e.naturalWidth > 0 && new URL(e.currentSrc).pathname.endsWith(innerWidth<=900 ? '/neoapps_login_mobile.webp' : '/neoapps_portal_desktop.webp')"))
                        result = page.evaluate('''() => {
                            const cards=[...document.querySelectorAll('.portal-launch-card')];
                            const hero=document.querySelector('.portal-launcher-hero img'), h=hero.getBoundingClientRect();
                            return {overflow:document.documentElement.scrollWidth>innerWidth,
                                intact:getComputedStyle(hero).objectFit===(innerWidth<=900?'cover':'contain') && Math.abs(h.width-innerWidth)<1,
                                names:cards.every(c=>{const e=c.querySelector('.portal-app-name'),r=document.createRange();r.selectNodeContents(e);const t=r.getBoundingClientRect(),b=c.getBoundingClientRect();return getComputedStyle(e).fontFamily.includes('NeoFont') && t.right<b.right-8 && t.height<=parseFloat(getComputedStyle(e).lineHeight)+1;}),
                                layout:innerWidth>900 ? Math.abs(cards[0].offsetTop-cards[1].offsetTop)<1 : cards[1].offsetTop>cards[0].offsetTop};
                        }''')
                        self.assertEqual(result, {'overflow':False,'intact':True,'names':True,'layout':True})
                        self.assertTrue(page.evaluate('''() => {
                            const e=document.querySelector('.portal-launcher-hero img'), b=e.getBoundingClientRect();
                            const artHeight=(innerWidth<=900?Math.max:Math.min)(b.height,b.width*e.naturalHeight/e.naturalWidth);
                            const artTop=b.top+(innerWidth<=900?(b.height-artHeight)/2:0);
                            return document.querySelector('.portal-launcher-apps').getBoundingClientRect().top >= artTop+artHeight*(innerWidth<=900?.51:.75);
                        }'''))
                        self.assertFalse(page.evaluate('document.documentElement.scrollHeight>innerHeight+1'))
                        self.assertTrue(page.locator('.portal-launch-action').evaluate_all("es=>es.every(e=>getComputedStyle(e).fontFamily.includes('NeoFont') && e.getBoundingClientRect().bottom<=innerHeight)"))
                        for card in page.locator('.portal-launch-card').all():
                            expect(card).to_be_in_viewport(ratio=1)
                        page.screenshot(path=str(self.evidence / f'{engine}-portal-fit-{width}-{height}.png'))
                        page.screenshot(path=str(self.evidence / f'{engine}-portal-launcher-{width}.png'), full_page=width>900)
                        if width <= 900:
                            self.assertTrue(page.locator('.neo-mobile-bottom :is(a,button)').evaluate_all("es=>es.every(e=>getComputedStyle(e).fontFamily.includes('NeoFont'))"))
                            page.evaluate('scrollTo(0,document.documentElement.scrollHeight)')
                            page.wait_for_function('scrollY >= document.documentElement.scrollHeight-innerHeight-1')
                            action=page.locator('.portal-launch-action').last.bounding_box()
                            dock=page.locator('.neo-mobile-bottom').bounding_box()
                            self.assertLessEqual(action['y']+action['height'],dock['y']-20)
                            page.screenshot(path=str(self.evidence / f'{engine}-portal-launcher-bottom-{width}.png'))
                            page.locator('[data-drawer-nodes]').click()
                            self.assertEqual(page.locator('.neo-mobile-bottom').bounding_box(),dock)
                            expect(page.locator('[data-drawer-view="nodes"]')).to_be_visible()
                            page.locator('[data-drawer-toggle]').click()
                            self.assertEqual(page.locator('.neo-mobile-bottom').bounding_box(),dock)
                            expect(page.locator('[data-drawer-view="menu"]')).to_be_visible()
                            expect(page.locator('[data-drawer-view="nodes"]')).to_be_hidden()
                            self.assertEqual(page.locator('[data-mobile-drawer] [data-operational-board-toggle]').count(),0)
                            page.keyboard.press('Escape')
                            self.assertEqual(page.locator('.neo-mobile-bottom').bounding_box(),dock)
            finally:
                context.close()
                browser.close()

    def test_login_hero(self):
        for engine, sizes in (('chromium', ((320,700),(390,844),(390,760),(1920,1080))), ('webkit', ((390,844),(390,760)))):
            browser = getattr(self.pw, engine).launch()
            context = browser.new_context()
            # Do not intercept local 401 navigation responses; block external traffic only.
            context.route(lambda url: not url.startswith(self.origin), lambda route: route.abort())
            page = context.new_page()
            page.set_default_timeout(8000)
            try:
                for width, height in sizes:
                    page.set_viewport_size({'width':width,'height':height})
                    self.ready(page, '/login')
                    hero = page.locator('.portal-login-hero img')
                    self.assertTrue(hero.evaluate("e => e.complete && e.naturalWidth>0 && new URL(e.currentSrc).pathname.endsWith(innerWidth<=900 ? '/neoapps_login_mobile.webp' : '/neoapps_login_desktop.webp')"))
                    box = hero.bounding_box()
                    self.assertAlmostEqual(box['width'], width, delta=1)
                    self.assertEqual(hero.evaluate('e=>getComputedStyle(e).objectFit'), 'contain')
                    form = page.locator('.command-login-form')
                    art_height = hero.evaluate('e=>Math.min(e.clientHeight,e.clientWidth*e.naturalHeight/e.naturalWidth)')
                    self.assertGreaterEqual(form.bounding_box()['y'], box['y']+art_height*(.52 if width<=900 else .67))
                    self.assertFalse(page.evaluate('document.documentElement.scrollHeight>innerHeight+1'))
                    self.assertTrue(page.locator('.command-enter-button strong, .command-link-row a').evaluate_all("es=>es.every(e=>getComputedStyle(e).fontFamily.includes('NeoFont'))"))
                    expect(form).to_be_in_viewport(ratio=1)
                    self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                    # Login identity is an email address, but username is the
                    # correct password-manager autocomplete token for sign-in.
                    expect(page.locator('#dashboard-email')).to_have_attribute('type','email')
                    expect(page.locator('#dashboard-email')).to_have_attribute('autocomplete','username')
                    expect(page.locator('#dashboard-password')).to_have_attribute('autocomplete','current-password')
                    page.evaluate('scrollTo(0,0)')
                    page.screenshot(path=str(self.evidence / f'{engine}-login-hero-{width}-{height}.png'), full_page=True)
                    page.get_by_role('link', name='Forgot Password').scroll_into_view_if_needed()
                    expect(page.get_by_role('link', name='Forgot Password')).to_be_in_viewport()
                page.set_viewport_size({'width':390,'height':844})
                self.ready(page, '/login')
                page.locator('#dashboard-email').fill('first-login@example.test')
                page.locator('#dashboard-password').fill('IncorrectPassword123!')
                # A rejected POST returns 401 at the same URL, not a redirect.
                # Wait for that response explicitly rather than click's navigation heuristic.
                with page.expect_response(lambda r: r.url == self.origin + '/login' and r.request.method == 'POST', timeout=30000) as rejected:
                    page.locator('button[type="submit"]').click(no_wait_after=True)
                self.assertEqual(rejected.value.status, 401)
                expect(page.locator('.flash')).to_be_visible()
                self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                page.evaluate('scrollTo(0,0)')
                page.screenshot(path=str(self.evidence / f'{engine}-login-error-390.png'), full_page=True)
                # This multi-app account has never visited an operational screen.
                self.login(page, 'first-login')
                self.assertEqual(urlsplit(page.url).path, '/portal')
            finally:
                context.close()
                browser.close()

    def test_gateway_hero(self):
        for engine, sizes in (('chromium', ((320,700),(390,844),(1920,1080))), ('webkit', ((390,844),))):
            browser = getattr(self.pw, engine).launch()
            context = browser.new_context()
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(self.origin) else route.abort())
            page = context.new_page()
            page.set_default_timeout(8000)
            try:
                self.login(page)
                for width, height in sizes:
                    with self.subTest(engine=engine,width=width):
                        page.set_viewport_size({'width':width,'height':height})
                        self.ready(page, '/rfd')
                        self.assertEqual(page.locator('.gateway-dashboard-hero img').count(),1)
                        self.assertTrue(page.locator('.gateway-dashboard-hero img').evaluate("e => e.complete && e.naturalWidth>0 && e.currentSrc.includes(innerWidth<=900 ? 'hero_gateway' : 'neo_gateway_red_energy_portal_fade') && getComputedStyle(e).objectFit==='cover'"))
                        self.assertTrue(page.evaluate('''() => [...document.querySelectorAll('.gateway-node-name')].filter(e=>e.getClientRects().length).every(e=>{
                            const range=document.createRange(); range.selectNodeContents(e);
                            const r=range.getBoundingClientRect(), c=e.closest('.gateway-node-card').getBoundingClientRect();
                            return r.left>=c.left && r.right<=c.right-2 && r.height<=parseFloat(getComputedStyle(e).fontSize)*1.6;
                        })'''))
                        self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                        self.assertEqual(page.locator('.gateway-node-grid > *').count(),6)
                        hero=page.locator('.gateway-dashboard-hero').bounding_box()
                        if width<=900:
                            self.assertLessEqual(hero['height'], 153)
                            controls=page.locator('.gateway-page-mobile-context')
                            expect(controls).to_be_visible()
                            self.assertLessEqual(hero['y']+hero['height'],controls.bounding_box()['y'])
                            expect(controls.locator('a').first).to_have_attribute('href','/rfd')
                        else:
                            self.assertLessEqual(hero['height'],153)
                            grid = page.locator('.gateway-node-grid').bounding_box()
                            self.assertLessEqual(grid['y'] + grid['height'],height)
                            expect(page.locator('[data-gateway-shell-header]')).to_be_visible()
                        page.screenshot(path=str(self.evidence / f'{engine}-gateway-hero-{width}.png'))
                        if width<=900:
                            page.evaluate('scrollTo(0,document.documentElement.scrollHeight)')
                            page.wait_for_function('scrollY >= document.documentElement.scrollHeight-innerHeight-1')
                            last=page.locator('.gateway-node-grid > :last-child').bounding_box()
                            dock=page.locator('.neo-mobile-bottom').bounding_box()
                            self.assertLessEqual(last['y']+last['height'],dock['y']-20+1)
                            page.screenshot(path=str(self.evidence / f'{engine}-gateway-hero-bottom-{width}.png'))
            finally:
                context.close()
                browser.close()

    def test_desktop_only_board_view(self):
        browser = self.pw.chromium.launch()
        context = browser.new_context(viewport={"width":390,"height":844})
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(self.origin) else route.abort())
        page = context.new_page()
        key = 'neoapps.operational-shell.board.v1:/motherbrain'
        active = lambda: page.locator('body').evaluate("el => el.classList.contains('operational-board-view')")
        try:
            self.login(page)
            page.evaluate('(key) => localStorage.setItem(key, "on")', key)
            self.ready(page, '/motherbrain')
            self.assertFalse(active())
            self.assertEqual(page.evaluate('(key) => localStorage.getItem(key)', key), 'on')
            self.assertEqual(page.locator('[data-mobile-drawer] [data-operational-board-toggle]').count(), 0)
            expect(page.locator('.operational-board-exit')).to_be_hidden()
            page.locator('[data-drawer-toggle]').click()
            expect(page.locator('[data-drawer-view="menu"]')).to_be_visible()
            page.locator('[data-drawer-nodes]').click()
            expect(page.locator('[data-drawer-view="nodes"]')).to_be_visible()
            page.locator('[data-drawer-nodes]').click()
            expect(page.locator('[data-mobile-drawer]')).to_be_hidden()
            page.set_viewport_size({'width':1920,'height':1080})
            page.wait_for_function("document.body.classList.contains('operational-board-view')")
            expect(page.locator('.operational-board-exit')).to_be_visible()
            page.locator('.operational-board-exit').click()
            self.assertFalse(active())
            self.assertEqual(page.evaluate('(key) => localStorage.getItem(key)', key), 'off')
            page.locator('[data-operational-sidebar] [data-operational-board-toggle]').click()
            self.assertTrue(active())
            page.set_viewport_size({'width':900,'height':844})
            page.wait_for_function("!document.body.classList.contains('operational-board-view')")
            expect(page.locator('.operational-board-exit')).to_be_hidden()
            expect(page.locator('.neo-mobile-bottom')).to_be_visible()
            self.assertEqual(page.evaluate('(key) => localStorage.getItem(key)', key), 'on')
            # Even a programmatic click on a hidden desktop control is inert on mobile.
            page.locator('.operational-board-exit').dispatch_event('click')
            self.assertFalse(active())
            self.ready(page, '/motherbrain')
            self.assertFalse(active())
            page.set_viewport_size({'width':1920,'height':1080})
            page.wait_for_function("document.body.classList.contains('operational-board-view')")
        finally:
            context.close()
            browser.close()

    def test_webkit(self):
        self.run_engine("webkit")
