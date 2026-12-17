"""Mobile refresh must not pull someone reading the summary into the flight list."""
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright


class TestRaidenSummaryScroll(unittest.TestCase):
    def test_summary_and_momentum(self):
        with sync_playwright() as pw:
            for engine in (pw.chromium, pw.webkit):
                with self.subTest(browser=engine.name), engine.launch() as browser:
                    page = browser.new_page(viewport={"width": 390, "height": 820},
                                            is_mobile=True, has_touch=True)
                    page.set_content("""<meta name="viewport" content="width=device-width">
                    <style>body{margin:0}td{height:32px}table{border-spacing:0}</style>
                    <section data-raiden>
                      <button data-theme-toggle></button><input data-search>
                      <span data-tv-context></span><span data-current-sort></span><div data-stale></div>
                      <div data-board><div style="height:540px" data-sort-context="Night"></div>
                      <div class="rd-mobile-views">Arrivals</div>
                      <table class="rd-missions"><tbody></tbody></table></div>
                    </section>""")
                    page.evaluate("""() => {
                        window.NeoLiveUpdates = {watch() {}, displayed: () => true};
                        const root = document.querySelector('[data-raiden]');
                        const board = root.querySelector('[data-board]');
                        const rows = Array.from({length:40}, (_,i) =>
                            '<tr class="rd-mission" data-mission="'+i+'"><td>Flight '+i+'</td></tr>');
                        board.querySelector('tbody').innerHTML = rows.join('');
                        window.moveFirst = () => {
                            const copy = board.cloneNode(true);
                            const body = copy.querySelector('tbody');
                            body.append(body.firstElementChild);
                            root.dispatchEvent(new CustomEvent('raiden:updated',{detail:copy.innerHTML}));
                        };
                    }""")
                    page.add_script_tag(path=str(Path(__file__).resolve().parents[2] /
                                                 "app/static/js/neoraiden_workspace.js"))
                    page.evaluate("window.scrollTo(0, 180)")
                    page.evaluate("moveFirst()")
                    self.assertEqual(page.evaluate("window.scrollY"), 180)
                    self.assertEqual(page.locator("td").first.inner_text(), "Flight 1")
                    # When most of the screen is flights, a one-row insertion
                    # must not displace the first flight even with tabs in view.
                    page.evaluate("window.scrollTo(0, 400)")
                    first = page.locator("td").first.element_handle()
                    before = first.bounding_box()["y"]
                    page.evaluate("""() => {
                        const root = document.querySelector('[data-raiden]');
                        const copy = root.querySelector('[data-board]').cloneNode(true);
                        const body = copy.querySelector('tbody');
                        body.prepend(body.lastElementChild);
                        root.dispatchEvent(new CustomEvent('raiden:updated',{detail:copy.innerHTML}));
                    }""")
                    self.assertAlmostEqual(first.bounding_box()["y"], before, delta=1)
                    page.evaluate("""() => {
                        window.scrollTo(0, 840);
                        document.dispatchEvent(Object.assign(new Event('touchend'), {touches:[]}));
                        window.scrollTo(0, 770);
                        moveFirst();
                    }""")
                    self.assertEqual(page.evaluate("window.scrollY"), 770)
