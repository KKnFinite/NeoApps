"""Painted scrollbars, including the viewport and a nested two-axis test surface."""
from io import BytesIO
from pathlib import Path
import unittest

from PIL import Image, ImageColor
from playwright.sync_api import sync_playwright


class NodeScrollbarTest(unittest.TestCase):
    def test_touch_viewport_has_no_horizontal_pan(self):
        css = Path("app/static/css/base.css").read_text(encoding="utf-8")
        with sync_playwright() as pw:
            for engine in (pw.chromium, pw.webkit):
                with engine.launch() as browser:
                    for width in (320, 375, 390, 430):
                        with self.subTest(engine=engine.name, width=width):
                            page = browser.new_page(viewport={"width": width, "height": 844},
                                                    is_mobile=True, has_touch=True)
                            page.set_content(f"""<!doctype html>
                                <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
                                <style>{css}</style><body class="blueprint-neorain">
                                <div style="width:100%;height:2400px"></div></body>""")
                            page.evaluate("window.scrollTo(90, 150)")
                            page.wait_for_function("scrollY === 150")
                            self.assertEqual(page.evaluate("scrollX"), 0)
                            self.assertEqual(page.evaluate("visualViewport.width"), width)
                            page.close()

    def test_painted_palette_and_native_scrolling(self):
        css = Path("app/static/css/base.css").read_text(encoding="utf-8")
        with sync_playwright() as pw:
            for engine in (pw.chromium, pw.webkit):
                options = {"ignore_default_args": ["--hide-scrollbars"]} if engine == pw.chromium else {}
                with engine.launch(**options) as browser:
                    page = browser.new_page(viewport={"width": 410, "height": 200})
                    page.set_content(f"""<!doctype html><style>{css}</style>
                        <body><div style="height:800px"></div>
                        <section tabindex="0" style="position:fixed;left:0;top:0;
                            width:170px;height:170px;overflow:auto">
                            <div style="width:410px;height:500px"></div>
                        </section></body>""")
                    for node in ("rain", "scorpion", "reptile", "sektor", "ermac",
                                 "staffing", "motherbrain", "raiden", "subzero"):
                        with self.subTest(engine=engine.name, node=node):
                            self.check_palette(page, node)
                    panel = page.locator("section")
                    panel.evaluate("el => el.scrollTo(99, 140)")
                    self.assertEqual(panel.evaluate("el => [el.scrollLeft, el.scrollTop]"), [99, 140])
                    panel.focus()
                    page.keyboard.press("ArrowDown")
                    page.wait_for_function("document.querySelector('section').scrollTop > 140")
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                    if engine == pw.chromium:
                        page.emulate_media(forced_colors="active")
                        self.assertFalse(page.evaluate(
                            "getComputedStyle(document.body).getPropertyValue('--scroll-thumb')"
                        ))

    def check_palette(self, page, node):
        page.evaluate("node => document.body.className = 'blueprint-neo' + node", node)
        accent = page.evaluate(
            "node => getComputedStyle(document.body).getPropertyValue('--node-' + node + '-primary')", node
        )
        accent = ImageColor.getrgb(accent.strip())

        def assert_mix(pixel, proportion, surface):
            for value, primary, base in zip(pixel, accent, ImageColor.getrgb(surface)):
                self.assertAlmostEqual(value, primary * proportion + base * (1 - proportion), delta=2)

        # Raiden's theme lives inside the shell and must repaint the page rail too.
        page.locator("section").evaluate("(el, node) => el.classList.toggle('raiden', node === 'raiden')", node)
        for theme in ("dark", "light"):
            page.locator("section").evaluate("(el, value) => el.dataset.theme = value", theme)
            page.mouse.move(280, 100)
            image = Image.open(BytesIO(page.screenshot())).convert("RGB")
            self.assertEqual(image.getpixel((165, 19)), image.getpixel((19, 165)))
            if theme == "dark" or node == "raiden":
                self.assertEqual(image.getpixel((165, 19)), image.getpixel((405, 19)))
                self.assertEqual(image.getpixel((165, 120)), image.getpixel((405, 180)))
            if theme == "dark":
                assert_mix(image.getpixel((165, 120)), .15, "#111114")
                assert_mix(image.getpixel((165, 19)), .68, "#f4f7fb")
            else:
                assert_mix(image.getpixel((165, 120)), .23, "#f4f7fb")
                assert_mix(image.getpixel((165, 19)), .45, "#050506")
            page.mouse.move(165, 19)
            hovered = Image.open(BytesIO(page.screenshot())).convert("RGB").getpixel((165, 19))
            self.assertGreater(sum(hovered), sum(image.getpixel((165, 19))))
