"""Exercise real clients against an isolated page, without any external server."""
from pathlib import Path
from unittest import TestCase

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / 'app/static/js'


class VisibleScreenTest(TestCase):
    def test_cached_internal_and_background_views(self):
        base = (ROOT / 'app/templates/base.html').read_text(encoding='utf-8')
        heartbeat = base.split('data-google-live-poll-heartbeat', 1)[1].split('>', 1)[1].split('</script>', 1)[0]
        html = '''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
            <meta name="physical-sort-windows" content="[[1,4102444800000]]">
            <main class="content"><section id="view" style="display: contents">
            <input id="draft" value="draft"><output id="data"></output></section></main>'''
        with sync_playwright() as pw:
            for name, width in [('chromium', 1440), ('webkit', 375)]:
                with self.subTest(engine=name), getattr(pw, name).launch() as browser:
                    page = browser.new_page(viewport={'width': width, 'height': 800}, is_mobile=width < 500)
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html'))
                    page.goto('http://127.0.0.1/')
                    page.clock.install()
                    for js in ('live_revision.js', 'live_updates.js', 'form_actions.js'):
                        page.add_script_tag(path=JS / js)
                    page.evaluate("""() => {
                        let hidden = false;
                        Object.defineProperty(document, 'hidden', {get:()=>hidden});
                        const view = document.querySelector('#view');
                        const input = document.querySelector('#draft');
                        input.focus(); input.setSelectionRange(1,4);
                        window.counts = {state:0, import:0, submitted:0};
                        window.fetch = async (url, options) => {
                            if (url==='/import') counts.import++;
                            else if (options.method==='POST') counts.submitted++;
                            else counts.state++;
                            return new Response(JSON.stringify({ok:true,revision:counts.state}));
                        };
                        window.toggle = value => {
                            hidden = value;
                            document.dispatchEvent(new Event('visibilitychange'));
                        };
                        const c = NeoLiveUpdates.create({root:view,intervalMs:5000,continuousWhileVisible:true,
                            poll:async cycle=>{
                                const r=await NeoLiveRevision.fetch('/state',{signal:cycle.signal});
                                const payload=await r.json();
                                if (cycle.current()) document.querySelector('#data').value=String(payload.revision);
                            }});
                        c.setEnabled(true);
                        window.switchView = value => view.parentNode.hidden=value;
                    }""")
                    page.evaluate("""text=>{
                        const s=document.createElement('script');
                        Object.assign(s.dataset, {endpoint:'/import',clientVersion:'3',sortEndMs:'4102444800000'});
                        s.textContent=text;document.body.append(s);
                    }""", heartbeat)
                    self.assertEqual(page.evaluate('counts'), {'state': 1, 'import': 1, 'submitted': 0})
                    page.evaluate("""() => {
                        NeoPageActions.later(()=>fetch('/save',{method:'POST'}),100);
                        switchView(true);
                    }""")
                    page.clock.run_for(70000)
                    self.assertEqual(page.evaluate('counts.state'), 1)
                    self.assertEqual(page.evaluate('counts.import'), 1)
                    self.assertEqual(page.evaluate('counts.submitted'), 0)
                    page.evaluate('switchView(false)')
                    page.clock.run_for(101)
                    self.assertEqual(page.evaluate('counts.state'), 2)
                    page.evaluate("""() => {
                        NeoPageActions.later(()=>fetch('/save',{method:'POST'}),100);
                        toggle(true);
                        dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));
                        document.dispatchEvent(new Event('freeze'));
                    }""")
                    page.clock.run_for(130000)
                    self.assertEqual(page.evaluate('counts'), {'state': 2, 'import': 1, 'submitted': 1})
                    page.evaluate("""() => {
                        document.dispatchEvent(new Event('resume'));
                        dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));
                        toggle(false); toggle(false); dispatchEvent(new Event('online'));
                    }""")
                    page.clock.run_for(101)
                    self.assertEqual(page.evaluate('counts'), {'state': 3, 'import': 1, 'submitted': 2})
                    self.assertEqual(page.locator('#draft').evaluate('(e)=>[e.value,e.selectionStart,e.selectionEnd]'),
                                     ['draft', 1, 4])
                    page.clock.run_for(5000)
                    self.assertEqual(page.evaluate('counts.state'), 4)
                    page.evaluate("dispatchEvent(new Event('neo-tv:leaving'))")
                    page.clock.run_for(75000)
                    self.assertEqual(page.evaluate('counts'), {'state': 4, 'import': 1, 'submitted': 2})
                    self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
                    self.assertEqual(errors, [])

