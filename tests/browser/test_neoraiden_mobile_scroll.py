"""Keep a live flight board scrollable in a touch-enabled browser."""
from collections import Counter
from datetime import timedelta, timezone
from unittest import TestCase, skipUnless

from flask import has_request_context, request, request_finished
from playwright.sync_api import expect
from sqlalchemy import event

from app.extensions import db
from app.models import SortDateMission
from tests.browser import test_neoscorpion_fuel_entry_postgres as pg


@skipUnless(pg.URI, "Requires disposable loopback PostgreSQL")
class RaidenMobileScrollTest(TestCase):
    def test_walk_changes_arrival_status_on_desktop_mobile_and_tv(self):
        from app.models import RampState
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        planned = case.inside.astimezone(timezone.utc).replace(tzinfo=None)
        with case.app.app_context():
            arrival = SortDateMission(
                sort_date_operation_id=case.operation_id, gateway_code="RFD",
                sort_date=case.inside.date(), sort_name="night", mission_type="arrival",
                flight_number="UPS1079", assigned_tail_number="N107UP", origin="SDF", destination="RFD",
                planned_datetime_utc=planned, actual_block_in_datetime_utc=planned, arrival_status="arrived",
            )
            db.session.add(arrival)
            db.session.commit()
            mid = arrival.id
            from app.models import SortDateOperation
            gateway_id = db.session.get(SortDateOperation, case.operation_id).gateway_id
            scope = f"sort:{case.operation_id}"

        def walk(time):
            with case.app.app_context():
                db.session.merge(RampState(gateway_id=gateway_id, scope=scope,
                    data={"missions": {str(mid): {"walk": time, "walk_tail": "N107UP"}}}))
                db.session.commit()

        for mode, engine, width in (("desktop", "chromium", 1440), ("mobile", "webkit", 390),
                                    ("tv", "chromium", 1280)):
            with self.subTest(mode=mode), getattr(case.fixture.pw, engine).launch() as browser:
                mobile = mode == "mobile"
                page = browser.new_page(viewport={"width": width, "height": 850 if mobile else 720},
                                        is_mobile=mobile, has_touch=mobile, service_workers="block")
                case.fixture.login(page)
                page.clock.install(time=case.inside - timedelta(minutes=1))
                page.clock.pause_at(case.inside)
                case.fixture.ready(page, "/neoraiden?gateway=RFD")
                if mobile:
                    page.locator('[data-show-missions="arrivals"]').tap()
                elif mode == "tv":
                    page.get_by_role("button", name="TV Mode", exact=True).click()
                row = page.locator(f'[data-mission="{mid}"]:visible, [data-paired-mission="{mid}"]:visible')
                expect(row.locator('[data-status="arrived"]')).to_be_visible()
                for time, status in (("22:14", "unloaded"), ("", "arrived")):
                    walk(time)
                    with page.expect_response(lambda response: "/neoraiden/state?" in response.url) as received:
                        page.clock.fast_forward(30000)
                    self.assertEqual(received.value.status, 200)
                    expect(row.locator(f'[data-status="{status}"]')).to_be_visible()

    def test_cancelled_departure_updates_in_place_on_desktop_mobile_and_tv(self):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        planned = case.inside.astimezone(timezone.utc).replace(tzinfo=None) + timedelta(minutes=15)
        with case.app.app_context():
            mission = SortDateMission(
                sort_date_operation_id=case.operation_id, gateway_code="RFD",
                sort_date=case.inside.date(), sort_name="night", mission_type="departure",
                flight_number="UPS0198", assigned_tail_number="N198UP", origin="RFD", destination="SDF",
                planned_datetime_utc=planned, actual_block_out_datetime_utc=planned + timedelta(minutes=5),
                ramp_load_completed_at_utc=planned - timedelta(minutes=7), fuel_status="complete",
                departure_status="departed",
            )
            db.session.add(mission)
            db.session.commit()
            mission_id = mission.id

        def set_status(status):
            with case.app.app_context():
                mission = db.session.get(SortDateMission, mission_id)
                mission.departure_status = status
                db.session.commit()
                self.assertEqual(mission.actual_block_out_datetime_utc, planned + timedelta(minutes=5))
                self.assertEqual(mission.assigned_tail_number, "N198UP")

        for mode, engine, width in (("desktop", "chromium", 1440), ("mobile", "webkit", 390),
                                    ("tv", "chromium", 1280)):
            with self.subTest(mode=mode), getattr(case.fixture.pw, engine).launch() as browser:
                set_status("departed")
                mobile = mode == "mobile"
                page = browser.new_page(viewport={"width": width, "height": 850 if mobile else 720},
                                        is_mobile=mobile, has_touch=mobile, service_workers="block")
                case.fixture.login(page)
                page.clock.install(time=case.inside - timedelta(minutes=1))
                page.clock.pause_at(case.inside)
                case.fixture.ready(page, "/neoraiden?gateway=RFD")
                if mobile:
                    page.locator('[data-show-missions="departures"]').tap()
                elif mode == "tv":
                    page.get_by_role("button", name="TV Mode", exact=True).click()
                    expect(page.get_by_role("button", name="Exit TV Mode")).to_be_visible()
                key = "data-paired-mission" if mobile else "data-mission"
                row = page.locator(f'[{key}="{mission_id}"]')
                expect(row).to_be_visible()
                expect(row).to_contain_text("N198UP")
                original = row.inner_text()
                handle = row.element_handle()
                page.evaluate("window.raidenCancellationTest = true")
                for status in ("cancelled", "departed"):
                    set_status(status)
                    with page.expect_response(lambda response: "/neoraiden/state?" in response.url) as received:
                        page.clock.fast_forward(30000)
                    self.assertEqual(received.value.status, 200)
                    if status == "cancelled":
                        label = row.locator('[data-field="time"] .rd-status[data-status="cancelled"]')
                        expect(label).to_have_text("Cancelled")
                        self.assertEqual(row.inner_text().split(), ["UPS0198", "SDF", "Cancelled"])
                        self.assertTrue(label.evaluate("""node => {
                            const probe = document.createElement('span');
                            probe.style.color = 'var(--danger)';
                            node.after(probe);
                            const matches = getComputedStyle(probe).color === getComputedStyle(node).color;
                            probe.remove();
                            return matches;
                        }"""))
                    else:
                        expect(row).to_have_text(original, use_inner_text=True)
                    self.assertTrue(page.evaluate("window.raidenCancellationTest"))
                    if mobile:
                        self.assertTrue(handle.evaluate("node => node.isConnected"))

    def test_webkit_full_board_survives_live_refresh_while_scrolling(self):
        self.run_full_board("webkit")

    def test_chromium_touch_gesture_survives_live_refresh(self):
        self.run_full_board("chromium")

    def run_full_board(self, browser_type):
        case = pg.FuelEntryBrowserTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with case.app.app_context():
            engine = db.engine
            ids = {}
            for direction, offset, size in (("arrival", 400, 29), ("departure", 700, 30)):
                missions = []
                for index in range(size):
                    inbound = direction == "arrival"
                    mission = SortDateMission(
                        sort_date_operation_id=case.operation_id, gateway_code="RFD",
                        sort_date=case.inside.date(), sort_name="night", mission_type=direction,
                        flight_number=f"UPS{offset + index:04d}", assigned_tail_number=f"N{offset + index}UP",
                        origin="SDF" if inbound else "RFD", destination="RFD" if inbound else "SDF",
                        planned_datetime_utc=case.inside.astimezone(timezone.utc).replace(tzinfo=None)
                            + timedelta(minutes=index * 5),
                    )
                    missions.append(mission)
                db.session.add_all(missions)
                db.session.flush()
                ids[direction] = [mission.id for mission in missions]
            db.session.commit()

        statements = Counter()
        responses = []

        def count_queries(*_):
            if has_request_context() and request.endpoint == "neoraiden.state":
                statements["sql"] += 1

        event.listen(engine, "before_cursor_execute", count_queries)
        self.addCleanup(event.remove, engine, "before_cursor_execute", count_queries)

        def count_responses(sender, response, **_):
            if request.endpoint == "neoraiden.state":
                responses.append(response.status_code)

        request_finished.connect(count_responses, case.app)
        self.addCleanup(request_finished.disconnect, count_responses, case.app)
        with getattr(case.fixture.pw, browser_type).launch() as browser:
            page = browser.new_page(**case.fixture.pw.devices["iPhone 13"], service_workers="block")
            page.set_default_timeout(8000)
            touch = page.context.new_cdp_session(page) if browser_type == "chromium" else None
            self.exercise_board(case, page, ids, statements, responses, touch)

    def exercise_board(self, case, page, ids, statements, responses, touch):
        case.fixture.login(page, username="drawer-watcher")
        start = case.inside
        page.clock.install(time=start - timedelta(minutes=1))
        page.clock.pause_at(start)
        case.fixture.ready(page, "/neoraiden?gateway=RFD")
        expect(page.locator("[data-raiden]")).to_have_attribute("data-interval-ms", "30000")
        held = []
        page.route("**/neoraiden/state?**", lambda route: held.append(route))

        def begin_refresh():
            prior = len(held)
            with page.expect_request(lambda req: "/neoraiden/state?" in req.url):
                page.clock.fast_forward(30000)
            expect(page.locator("[data-refresh-status]")).to_have_text("Updating…")
            page.wait_for_function("() => true")  # Dispatch the intercepted request into Python.
            self.assertEqual(len(held), prior + 1)

        def finish_refresh(status):
            with page.expect_response(lambda response: "/neoraiden/state?" in response.url) as response:
                held.pop().continue_()
            receipt = response.value
            # WebKit can expose a cached 200 when the server revalidated as 304.
            self.assertIn(receipt.status, (200, status))
            self.assertEqual(responses[-1], status)
            expect(page.locator("[data-refresh-status]")).to_be_empty()

        directions = (
            ("arrivals", "arrival", "#rd-arrivals [data-mission]", "data-mission"),
            ("departures", "departure", "#rd-departures .rd-paired [data-paired-mission]", "data-paired-mission"),
        )
        for tab, direction, selector, identity in directions:
            page.locator(f'[data-show-missions="{tab}"]').tap()
            rows = page.locator(selector)
            expect(rows).to_have_count(len(ids[direction]))
            if tab == "departures":
                expect(rows.first.locator(":scope > *")).to_have_count(7)
            self.assertTrue(rows.first.is_visible())
            self.assert_page_unlocked(page)
            self.reach_final_flight(page, rows.last)
            rows.nth(4).evaluate("row => window.scrollBy(0, row.getBoundingClientRect().top - 125)")
            begin_refresh()
            self.scroll(page, self.arrow_toward_middle(page))
            first, before = self.visible_row(page, selector)
            finish_refresh(304)
            self.assertTrue(first.evaluate("row => row.isConnected"))
            self.assertAlmostEqual(first.evaluate("row => row.getBoundingClientRect().top"), before, delta=2)

            with case.app.app_context():
                inserted = db.session.get(SortDateMission, ids[direction][-1])
                inserted.planned_datetime_utc -= timedelta(hours=4)
                inserted.assigned_tail_number = "N908UP"
                db.session.commit()
            begin_refresh()
            if touch:
                origin = page.evaluate("scrollY")
                sign = -1 if self.arrow_toward_middle(page) == "ArrowUp" else 1
                self.touch(touch, "touchStart", 470)
                for step in (15, 30, 50, 65):
                    self.touch(touch, "touchMove", 470 - sign * step)
                page.wait_for_function("([y, sign]) => sign * (scrollY - y) > 8", arg=[origin, sign])
            else:
                self.scroll(page, self.arrow_toward_middle(page))
            anchor, before = self.visible_row(page, selector)
            key = anchor.get_attribute(identity)
            finish_refresh(200)
            expect(rows.filter(has_text="N908UP")).to_have_count(1)
            expect(page.locator(f'[data-show-missions="{tab}"]')).to_have_attribute("aria-pressed", "true")
            self.assertTrue(anchor.evaluate("row => row.isConnected"), f"{tab}: changed refresh detached visible mission {key}")
            if touch:
                midway = page.evaluate("scrollY")
                for step in (80, 105, 140):
                    self.touch(touch, "touchMove", 470 - sign * step)
                self.touch(touch, "touchEnd")
                page.wait_for_function("([y, sign]) => sign * (scrollY - y) > 10", arg=[midway, sign])
            else:
                self.assertAlmostEqual(anchor.evaluate("row => row.getBoundingClientRect().top"), before, delta=2)
            self.assert_page_unlocked(page)

            page.set_viewport_size({"width": 390, "height": 625})
            self.reach_final_flight(page, rows.last)
            begin_refresh()
            finish_refresh(304)
            self.assertTrue(self.hit_test(rows.last))
            self.scroll(page, "ArrowUp", 4)
            page.set_viewport_size({"width": 390, "height": 844})

        search = page.locator("[data-search]")
        search.fill("UPS0729")
        filtered = page.locator("#rd-departures [data-paired-mission]:not([hidden])")
        expect(filtered).to_contain_text("N908UP")
        with case.app.app_context():
            db.session.get(SortDateMission, ids["departure"][-1]).assigned_tail_number = "N919UP"
            db.session.delete(db.session.get(SortDateMission, ids["departure"][10]))
            db.session.commit()
        begin_refresh()
        finish_refresh(200)
        expect(filtered).to_have_count(1)
        expect(filtered).to_contain_text("N919UP")
        expect(search).to_have_value("UPS0729")
        expect(search).to_be_focused()
        expect(page.locator('[data-show-missions="departures"]')).to_have_attribute("aria-pressed", "true")
        search.fill("")
        expect(page.locator("#rd-departures [data-paired-mission]:not([hidden])")).to_have_count(29)

        close = start.replace(hour=5, minute=0) + timedelta(days=1)
        case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = close
        page.clock.set_system_time(close)
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.clock.fast_forward(60000)
        expect(page.locator("[data-refresh-status]")).to_have_text("Outside Sort hours")
        self.assertFalse(held)
        print(f"RAIDEN_SCROLL requests={len(responses)} status={dict(Counter(responses))} sql={statements['sql']}", flush=True)
        self.assertEqual(responses, [304, 200, 304] * 2 + [200])

    @staticmethod
    def touch(session, kind, y=None):
        session.send("Input.dispatchTouchEvent", {
            "type": kind, "touchPoints": [] if y is None else [{"x": 190, "y": y}],
        })

    def assert_page_unlocked(self, page):
        self.assertTrue(page.evaluate("""() => !document.documentElement.classList.contains('neo-drawer-scroll-locked') &&
            !document.body.classList.contains('rd-projecting') &&
            document.scrollingElement.scrollHeight > document.scrollingElement.clientHeight"""))

    @staticmethod
    def hit_test(row):
        return row.evaluate("""row => {
            const rect = row.getBoundingClientRect();
            return rect.top > 0 && rect.bottom < innerHeight &&
                row.contains(document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2));
        }""")

    def reach_final_flight(self, page, row):
        for _ in range(7):
            if self.hit_test(row):
                return
            self.scroll(page, "PageDown", must_move=False)
        self.fail("The final flight was not visible and reachable with native scrolling")

    def scroll(self, page, key, count=1, *, must_move=True):
        before = page.evaluate("scrollY")
        for _ in range(count):
            page.keyboard.press(key)
        if must_move:
            page.wait_for_function("before => Math.abs(scrollY - before) > 10", arg=before)
        # Native scroll animation runs on the browser clock, not page.clock.
        page.wait_for_timeout(200)
        page.clock.run_for(100)

    @staticmethod
    def arrow_toward_middle(page):
        near_end = page.evaluate("scrollY >= (document.scrollingElement.scrollHeight - innerHeight) / 2")
        return "ArrowUp" if near_end else "ArrowDown"

    def visible_row(self, page, selector):
        row = page.evaluate_handle("""selector => Array.from(document.querySelectorAll(selector)).find(row => {
            const rect = row.getBoundingClientRect();
            return rect.height > 0 && rect.bottom > 0 && rect.top < innerHeight;
        })""", selector).as_element()
        self.assertIsNotNone(row, f"No visible mission at scrollY={page.evaluate('scrollY')}")
        return row, row.evaluate("row => row.getBoundingClientRect().top")
