"""Real screen scripts, synthetic responses and the existing five-second GET guard."""
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


class LiveReturnPacingTest(unittest.TestCase):
    def test_navigation_and_quick_return(self):
        with sync_playwright() as pw:
            for engine in ("chromium", "webkit"):
                with self.subTest(engine=engine):
                    browser = getattr(pw, engine).launch()
                    try:
                        self.exercise(browser.new_page())
                    finally:
                        browser.close()

    def exercise(self, page):
        scripts = Path("app/static/js")
        errors, reads, accepted = [], [], {}
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.clock.install(time=datetime.fromtimestamp(100, timezone.utc))
        page.clock.pause_at(datetime.fromtimestamp(101, timezone.utc))
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
            <meta name="physical-sort-windows" content="[[0,121000]]">
            <meta name="live-poll-scope" content="synthetic">
            <script type="application/json" id="neoermac-door-config">
            {"refresh":{"auto_refresh_enabled":true,"live_screen_refresh_interval_ms":5000},
             "canEdit":false,"doorTabAlerts":[]}</script>
            <div data-door-view data-door-view-revision="r1" data-state-url="/neoermac/door-view/state">
              <input name="door"><input id="draft" value="untouched"></div>
            <div data-raiden data-state="/neoraiden/state" data-revision="r1"
                 data-windows="[[0,121000]]" data-interval-ms="5000">
              <select data-sort-choice></select><span data-success></span>
              <span data-stale></span><span data-refresh-status></span></div>
            <div data-fuel-assignments-live data-refresh-interval-ms="5000" data-panel-url="/panel"
                 data-revision-url="/neoscorpion/fuel-assignments/revision" data-operation-id="8"></div>
            <div data-fuel-dispatch-live data-refresh-interval-ms="5000" data-dispatch-can-edit="true"
                 data-revision-url="/neoscorpion/fuel-dispatch/revision" data-operation-id="8"></div>
        """))

        def admit(url, now):
            path = urlsplit(url).path
            status = 429 if now - accepted.get(path, 0) < 5000 else 200
            if status == 200:
                accepted[path] = now
            reads.append((path, now, status))
            return status

        page.expose_function("admit", admit)
        for door in ("A", "B", "C"):
            page.goto("http://127.0.0.1:38383/neoermac/door-view?door=" + door)
            page.evaluate("""() => {
                document.querySelector('[name=door]').value = location.search;
                window.fetch = async url => {
                    const status = await admit(String(url), Date.now());
                    return new Response(JSON.stringify({ok:true, revision:0, operation_id:8,
                        can_edit:true, changed:false, html:'board'}),
                        {status, headers:{'X-Neo-Live-Scope':'synthetic','Retry-After':'4'}});
                };
                window.hide = hidden => {
                    Object.defineProperty(document, 'hidden', {value:hidden, configurable:true});
                    document.dispatchEvent(new Event('visibilitychange'));
                };
            }""")
            for name in ("live_revision", "live_updates", "neoermac_live_integrity", "neoermac_door_live"):
                page.add_script_tag(path=scripts / (name + ".js"))
            page.wait_for_timeout(60)
            page.clock.run_for(1000)
        initial = reads.copy()
        for name in ("neoraiden", "neoscorpion_fuel_dispatch_live", "neoscorpion_fuel_assignments_live"):
            page.add_script_tag(path=scripts / (name + ".js"))
        page.fill("#draft", "retain")
        page.clock.run_for(5000)
        page.wait_for_timeout(80)
        page.clock.run_for(500)
        page.wait_for_timeout(80)
        page.evaluate("hide(true)")
        page.clock.run_for(500)
        page.evaluate("hide(false)")
        page.wait_for_timeout(80)
        page.clock.run_for(4500)
        page.wait_for_timeout(80)
        page.clock.run_for(250)
        page.wait_for_timeout(80)
        self.assertFalse(errors)
        self.assertEqual(initial, [], reads)
        self.assertEqual(len(accepted), 4, reads)
        for path in accepted:
            self.assertEqual([status for url, _, status in reads if url == path], [200, 200], reads)
        self.assertEqual(page.input_value("#draft"), "retain")
        # Hide again before the queued reads can start. Return only after close.
        page.evaluate("hide(true); hide(false)")
        page.clock.run_for(100)
        page.evaluate("hide(true)")
        page.clock.run_for(12000)
        page.evaluate("hide(false)")
        page.clock.run_for(6000)
        self.assertEqual(len(reads), 8, reads)
