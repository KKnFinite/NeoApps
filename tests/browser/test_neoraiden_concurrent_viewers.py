"""Three independent signed-in viewers sharing the real account cadence guard."""
import json
from collections import Counter
from datetime import datetime, timedelta
from unittest import TestCase, skipUnless
from unittest.mock import patch

from flask import has_request_context, request, request_finished
from sqlalchemy import event

from app.extensions import db
from app.models import SortDateMission, SortDateOperation
from app.services.live_refresh_guard import reset_live_refresh_guard_for_testing
from tests.browser import test_neoscorpion_fuel_entry_postgres as postgres_fixture


@skipUnless(postgres_fixture.URI, "Requires disposable local PostgreSQL")
class RaidenConcurrentViewers(TestCase):
    def test_three_viewers_recover_and_stop_at_close(self):
        case = postgres_fixture.FuelEntryBrowserTest()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.app.config["TEST_LIVE_REFRESH_RATE_LIMIT_ENABLED"] = True
        reset_live_refresh_guard_for_testing()
        self.addCleanup(reset_live_refresh_guard_for_testing)
        with case.app.app_context():
            for index in range(24):
                inbound = index < 12
                db.session.add(SortDateMission(
                    sort_date_operation_id=case.operation_id, gateway_code="RFD",
                    sort_date=case.inside.date(), sort_name="night",
                    flight_number=f"UPS{1000 + index}", assigned_tail_number=f"N{300 + index}UP",
                    origin="SDF" if inbound else "RFD", destination="RFD" if inbound else "SDF",
                    mission_type="arrival" if inbound else "departure",
                ))
            db.session.commit()
            engine = db.engine

        statements = Counter()

        def count_query(*_):
            if has_request_context() and request.endpoint == "neoraiden.state":
                statements["sql"] += 1

        event.listen(engine, "before_cursor_execute", count_query)
        self.addCleanup(event.remove, engine, "before_cursor_execute", count_query)
        measured = []
        tick_seconds = 0
        current_viewer = None

        def record(sender, response, **_):
            if request.endpoint == "neoraiden.state":
                size = response.calculate_content_length() if response.status_code != 304 else 0
                measured.append((tick_seconds, current_viewer, response.status_code, size))

        request_finished.connect(record, case.app)
        self.addCleanup(request_finished.disconnect, record, case.app)
        # Sessions launched together, six minutes ending at the physical 05:00 close.
        start = case.inside.replace(hour=4, minute=54) + timedelta(days=1)
        case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = start
        chrome = case.fixture.pw.chromium.launch()
        self.addCleanup(chrome.close)
        webkit = case.fixture.pw.webkit.launch()
        self.addCleanup(webkit.close)
        viewers = []
        for name, browser, viewport in (
            ("desktop", chrome, {"width": 1440, "height": 900}),
            ("mobile", webkit, {"width": 390, "height": 844}),
            ("tv", chrome, {"width": 1920, "height": 1080}),
        ):
            page = browser.new_page(viewport=viewport, service_workers="block")
            case.fixture.login(page, username="drawer-watcher")
            page.clock.install(time=start - timedelta(minutes=1))
            page.clock.pause_at(start)
            case.fixture.ready(page, "/neoraiden?gateway=RFD")
            if name == "tv":
                page.locator("[data-tv]").press("Enter")
                page.wait_for_selector('[data-tv][aria-pressed="true"]', state="attached", timeout=5000)
            self.assertEqual(page.locator("[data-raiden]").get_attribute("data-interval-ms"), "30000")

            viewers.append((name, page))

        with patch("app.services.live_refresh_guard.monotonic", side_effect=lambda: 1000 + tick_seconds):
            for tick_seconds in range(1, 366):
                case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = start + timedelta(seconds=tick_seconds)
                if tick_seconds == 165:
                    with case.app.app_context():
                        mission = SortDateMission.query.filter_by(flight_number="UPS1001").one()
                        mission.assigned_tail_number = "N999UP"
                        db.session.commit()
                for current_viewer, page in viewers:
                    page.clock.fast_forward(1000)
                    page.evaluate("""() => {
                        const status = document.querySelector('[data-refresh-status]');
                        if (status.textContent !== 'Updating…') return;
                        return new Promise(resolve => {
                            const observer = new MutationObserver(() => {
                                if (status.textContent === 'Updating…') return;
                                observer.disconnect();
                                resolve();
                            });
                            observer.observe(status, {childList:true});
                        });
                    }""")
        counts = Counter(item[2] for item in measured)
        successes = Counter(name for _, name, status, _ in measured if status in (200, 304))
        print("RAIDEN_MEASUREMENT", json.dumps(dict(
            requests=len(measured), status=dict(counts), successes=dict(successes),
            sql=statements["sql"], body_bytes=sum(row[3] for row in measured),
        )), flush=True)
        self.assertGreater(counts[429], 0)
        self.assertTrue(all(second < 360 for second, *_ in measured))
        for name, page in viewers:
            self.assertGreaterEqual(successes[name], 10, name)
            times = [second for second, viewer, *_ in measured if viewer == name]
            self.assertTrue(all(b - a >= 30 for a, b in zip(times, times[1:])), name)
            self.assertIn("N999UP", page.locator("[data-board]").text_content())
            self.assertTrue(page.locator("[data-stale]").is_hidden(), name)
            last_success = datetime.fromisoformat(page.locator("[data-success]").get_attribute("datetime"))
            self.assertGreater(last_success, start + timedelta(minutes=5), name)
            self.assertEqual(page.locator("[data-refresh-status]").text_content(), "Outside Sort hours")

        # All three wake on a later scheduled opening after sleeping across the gap.
        periods = json.loads(viewers[0][1].locator("[data-raiden]").get_attribute("data-windows"))
        opening = datetime.fromtimestamp(periods[-1][0] / 1000, start.tzinfo)
        with case.app.app_context():
            old = db.session.get(SortDateOperation, case.operation_id)
            next_sort = SortDateOperation(gateway_id=old.gateway_id, gateway_code="RFD",
                                          sort_date=opening.date(), sort_name="night")
            db.session.add(next_sort)
            db.session.flush()
            db.session.add(SortDateMission(sort_date_operation_id=next_sort.id, sort_date=opening.date(),
                           gateway_code="RFD", sort_name="night", mission_type="departure",
                           flight_number="UPS2000", assigned_tail_number="N888UP", origin="RFD", destination="SDF"))
            db.session.commit()
        for index, (current_viewer, page) in enumerate(viewers):
            before = len(measured)
            page.clock.set_system_time(opening - timedelta(seconds=1))
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
            page.evaluate("""Object.defineProperty(document, 'hidden', {value:true, configurable:true});
                             document.dispatchEvent(new Event('visibilitychange'));""")
            wake = opening + timedelta(seconds=index * 10)
            case.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = wake
            page.clock.set_system_time(wake)
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
            self.assertEqual(len(measured), before)
            with patch("app.services.live_refresh_guard.monotonic", return_value=10000 + index * 10):
                with page.expect_response(lambda r: "/neoraiden/state?" in r.url):
                    page.evaluate("""delete document.hidden;
                                     document.dispatchEvent(new Event('visibilitychange'));
                                     window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}));""")
                page.get_by_text("N888UP", exact=True).first.wait_for(state="attached")
            self.assertEqual(len(measured), before + 1)
