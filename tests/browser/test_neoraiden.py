import re
import unittest
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from playwright.sync_api import expect
from app.extensions import db
from app.models import Gateway, LiveScreenRefreshSetting, NeoErmacDoorPull, NeoSubZeroDepartureDeiceEvent, SortDateMission, User
from tests.browser import test_mobile_drawer as fixtures
from tests.test_neoraiden import seed_sort
from tests.neoraiden_fixtures import record_pull_roster
from tests.test_neorain_sort_refresh import configure_sort_window


class CommandCenterBrowser(unittest.TestCase):
    def test_wordmark_colors_on_desktop_mobile_and_tv(self):
        fixture = fixtures.MobileDrawerBrowserTest
        fixture.setUpClass()
        self.addCleanup(fixture.tearDownClass)
        for engine in ("chromium", "webkit"):
            with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                fixture().login(page)
                for width, tv in ((1440, False), (390, False), (1440, True)):
                    page.set_viewport_size({"width": width, "height": 900})
                    fixture().ready(page, "/neoraiden" + ("?tv=1" if tv else ""))
                    board = page.locator("[data-raiden]")
                    if tv:
                        expect(board).to_have_class(re.compile("rd-tv"))
                    for theme in ("dark", "light"):
                        if board.get_attribute("data-theme") != theme:
                            board.locator("[data-theme-toggle]").click()
                        expect(board.locator(".rd-brand")).to_have_css("color", "rgb(255, 255, 255)")
                        expect(board.locator(".rd-wordmark")).to_have_css("color", "rgb(159, 201, 249)")
                        if theme == "light":
                            expect(board.locator(".rd-brand")).to_have_css("background-color", "rgb(4, 43, 88)")

    def test_authorized_navigation_refresh_and_board(self):
        fixture = fixtures.MobileDrawerBrowserTest
        fixture.setUpClass()
        self.addCleanup(fixture.tearDownClass)
        with fixture.app.app_context():
            gateway = Gateway.query.one()
            op = seed_sort(gateway)
            op_id = op.id
            record_pull_roster(op)
            mission = SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="FX101").one()
            op.window_minutes = 5
            mission.pure_pull_time_local = time(23, 52)
            mission.mix_pull_time_local = time(0, 51)
            mission_id = mission.id
            _, start = configure_sort_window(gateway, op.sort_date)
            db.session.add(LiveScreenRefreshSetting(gateway_id=gateway.id, screen_key="neoraiden.index", interval_seconds=15))
            start_utc = start.replace(tzinfo=ZoneInfo("America/Chicago")).astimezone(timezone.utc).replace(tzinfo=None)
            db.session.add(NeoSubZeroDepartureDeiceEvent(sort_date_operation_id=op_id, sort_date_mission_id=mission_id,
                tail_number=mission.assigned_tail_number, status="configured", treatment_plan="one_type_i",
                pass1_started_at_utc=start_utc))
            changing = SortDateMission(sort_date_operation_id=op.id, sort_date=op.sort_date, sort_name=op.sort_name,
                gateway_code=gateway.code, mission_type="arrival", flight_number="UPS1361",
                origin="SDF", destination=gateway.code, arrival_status="en_route", wave="1",
                planned_datetime_utc=start_utc + timedelta(minutes=55),
                eta_datetime_utc=start_utc + timedelta(minutes=50))
            overnight = SortDateMission(sort_date_operation_id=op.id, sort_date=op.sort_date, sort_name=op.sort_name,
                gateway_code=gateway.code, mission_type="arrival", flight_number="UPS0927",
                origin="SDF", destination=gateway.code, planned_datetime_utc=start_utc - timedelta(hours=20))
            db.session.add_all([changing, overnight])
            db.session.commit()
            changing_id = changing.id
            fixture.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = start
        evidence = Path("instance/browser-evidence/gateway-shell")
        evidence.mkdir(parents=True,exist_ok=True)
        for engine in ("chromium","webkit"):
            with self.subTest(engine=engine):
                browser = getattr(fixture.pw,engine).launch()
                try:
                    page = browser.new_page(viewport=dict(width=1366,height=768), service_workers="block")
                    page.clock.install(time=start.replace(tzinfo=ZoneInfo("America/Chicago")))
                    fixture().login(page,username="drawer-watcher")
                    fixture().ready(page,"/rfd")
                    for width, height in ((390,844),(1366,768)):
                        page.set_viewport_size(dict(width=width,height=height))
                        launcher = page.get_by_role("link",name="Open NeoRaiden")
                        expect(launcher).to_be_visible()
                        expect(launcher.locator(".node-word:visible")).to_have_css("color", "rgb(159, 201, 249)")
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width+1)
                        page.screenshot(path=evidence / f"launcher-{engine}-{width}.png")
                    page.get_by_role("link",name="Open NeoRaiden").click()
                    expect(page.locator("[data-raiden]")).to_be_visible()
                    page.locator("[data-sort-choice]").select_option(index=1)
                    arrivals = page.locator("#rd-arrivals [data-mission]")
                    expect(arrivals.locator(".rd-flight")).to_have_text(["UPS1361", "UPS0927"])
                    expect(arrivals.first).to_contain_text("ETA 21:50")
                    variance = page.locator(f'#rd-mission-{changing_id} [data-field="variance"]')
                    expect(variance).to_have_text("-5")
                    expect(arrivals.last).to_contain_text("STA 01:00")
                    waves = page.locator('[data-performance-wave="first_wave"] td')
                    expect(waves).to_have_text(["0", "0", "0", "0", "", "", "", ""])
                    expect(arrivals.last.locator('[data-field="variance"]')).to_be_empty()
                    departure = page.locator(f'#rd-mission-{mission_id}')
                    expect(departure.locator('[data-field="pure"] .rd-value')).to_have_text("00:02")
                    for field in ("pure", "mix"):
                        expect(departure.locator(f'[data-field="{field}"] .rd-value')).to_have_attribute("data-value-color", "on-time")
                    expect(departure.locator(".rd-deice")).to_have_attribute("data-deice-state", "deicing")
                    expect(departure.locator(".rd-deice")).to_have_css("animation-name", "rd-deice-breathe")
                    expect(page.locator("[data-countdown],[data-refresh],[data-interval]")).to_have_count(0)
                    expect(page.locator("[data-raiden]")).to_have_attribute("data-interval-ms", "15000")
                    expect(page.locator("[data-refresh-status]")).to_be_empty()
                    with page.expect_response(lambda r:"/neoraiden/state" in r.url) as first:
                        page.clock.fast_forward(15000)
                    self.assertEqual(first.value.status,304)
                    with fixture.app.app_context():
                        m=SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="FX202").one()
                        m.assigned_tail_number="N" + engine.upper()
                        m.ramp_load_completed_at_utc = start_utc + timedelta(minutes=90)
                        m = SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="UPS1361").one()
                        m.eta_datetime_utc = start_utc + timedelta(hours=4, minutes=15)
                        m.late_metrics_included_override = False
                        other = SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="UPS0927").one()
                        other.arrival_status = "en_route"
                        other.eta_datetime_utc = start_utc + timedelta(hours=3, minutes=50)
                        NeoErmacDoorPull.query.filter_by(sort_date_mission_id=mission_id, door="D4").one().actual_pure_pull_time_local = None
                        NeoErmacDoorPull.query.filter_by(sort_date_mission_id=mission_id, door="D1").one().actual_mix_pull_time_local = time(0, 58)
                        event = NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=mission_id).one()
                        event.status, event.clear_outcome = "cleared", "sprayed"
                        event.pass1_ended_at_utc = start_utc + timedelta(minutes=4)
                        event.radio_state = "complete"
                        event.radio_completed_at_utc = start_utc + timedelta(minutes=9)
                        event.radio_completed_by_user_id = User.query.filter_by(username="drawer-watcher").one().id
                        db.session.commit()
                    page.evaluate("window.raidenRefreshMarker = true")
                    with page.expect_response(lambda r:"/neoraiden/state" in r.url, timeout=22000) as updated:
                        page.clock.fast_forward(15000)
                    self.assertEqual(updated.value.status,200)
                    self.assertEqual(updated.value.request.headers["x-raiden-automatic"], "1")
                    expect(page.locator("[data-board]")).to_contain_text("N"+engine.upper())
                    expect(page.locator('#rd-departures .rd-wide-departures [data-field="ramp"] .rd-value').first).to_have_text("22:30")
                    expect(arrivals.locator(".rd-flight")).to_have_text(["UPS0927", "UPS1361"])
                    expect(arrivals.last).to_contain_text("ETA 01:15")
                    expect(variance).to_have_text("+200")
                    expect(waves).to_have_text(["1", "200", "200", "", "", "", "", ""])
                    expect(arrivals.first.locator('[data-field="variance"]')).to_have_text("-10")
                    expect(variance.locator(".rd-value")).to_have_attribute("data-value-color", "late")
                    expect(departure.locator('[data-field="pure"] .rd-value')).to_be_empty()
                    expect(departure.locator('[data-field="mix"] .rd-value')).to_have_text("00:58")
                    expect(departure.locator('[data-field="mix"] .rd-value')).to_have_attribute("data-value-color", "late")
                    expect(departure.locator(".rd-deice")).to_have_attribute("title", "Completed 21:04")
                    expect(departure.locator(".rd-deice")).to_have_css("animation-name", "none")
                    self.assertTrue(page.evaluate("window.raidenRefreshMarker"))
                    page.set_viewport_size(dict(width=390,height=844))
                    page.locator('[data-show-missions="departures"]').click()
                    pair = page.locator(f'[data-paired-mission="{mission_id}"] [data-pair="time"]')
                    expect(pair.locator('[data-field="time"]')).to_be_visible()
                    expect(pair.locator('[data-field="status"]')).to_be_visible()
                    for minutes, expected, tone in ((6, "+6", "late"), (-2, "-2", "on-time"), (0, "0", "on-time"), (None, None, None)):
                        with fixture.app.app_context():
                            m = db.session.get(SortDateMission, mission_id)
                            m.departure_status = "departed" if minutes is not None else "scheduled"
                            m.actual_block_out_datetime_utc = (m.planned_datetime_utc + timedelta(minutes=minutes)
                                                               if minutes is not None else None)
                            if minutes == -2:
                                NeoErmacDoorPull.query.filter_by(sort_date_mission_id=mission_id, door="D4").one().actual_pure_pull_time_local = time(0, 3)
                                other = SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="UPS0927").one()
                                other.wave = "1"
                            if minutes is None:
                                for door in NeoErmacDoorPull.query.filter_by(sort_date_mission_id=mission_id).filter(
                                    NeoErmacDoorPull.door.in_(("D1", "D4"))
                                ):
                                    door.no_pure_pull = door.no_mix_pull = True
                            db.session.commit()
                        with page.expect_response(lambda r:"/neoraiden/state" in r.url and r.status == 200):
                            page.clock.fast_forward(15000)
                        paired_row = page.locator(f'[data-paired-mission="{mission_id}"]')
                        marker = paired_row.get_by_role("img", name="No Return confirmed")
                        if expected is None:
                            expect(pair.locator('[data-field="time"]')).to_be_visible()
                            expect(pair.locator('[data-field="status"]')).to_have_text("scheduled")
                            expect(pair.locator('[data-field="block"]')).to_have_count(0)
                            expect(marker).to_have_count(0)
                            expect(paired_row.locator('[data-field="flight"] .rd-value')).not_to_have_attribute("data-value-color", "on-time")
                            for field in ("pure", "mix"):
                                pull = paired_row.locator(f'[data-field="{field}"] .rd-value')
                                expect(pull).to_have_text(f"NO {field.upper()}")
                                self.assertIsNone(pull.get_attribute("data-value-color"))
                        else:
                            expect(pair.locator('[data-field="time"], [data-field="status"]')).to_have_count(0)
                            expect(pair.locator('[data-field="block"]')).to_be_visible()
                            value = pair.locator('[data-field="variance"] .rd-value')
                            expect(value).to_have_text(expected)
                            expect(value).to_have_attribute("data-value-color", tone)
                            expect(paired_row.locator('[data-field="flight"] .rd-value')).to_have_attribute("data-value-color", tone)
                            expect(marker).to_be_visible()
                            if minutes == -2:
                                expect(waves).to_have_text(["1", "200", "200", "0", "", "", "", ""])
                                for field, actual in (("pure", "00:03"), ("mix", "00:58")):
                                    pull = paired_row.locator(f'[data-field="{field}"] .rd-value')
                                    expect(pull).to_have_text(actual)
                                    expect(pull).to_have_attribute("data-value-color", "late")
                    for w,h in ((1366,768),(1920,1080),(1024,768),(768,1024),(390,844)):
                        page.set_viewport_size(dict(width=w,height=h))
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), w+1)
                        if w>900:
                            page.locator(".operational-sidebar-utilities [data-operational-board-toggle]").click()
                            box=page.locator("[data-raiden]").bounding_box()
                            self.assertGreaterEqual(box["width"],w-24)
                            page.screenshot(path=evidence / f"raiden-{engine}-{w}-board.png")
                            page.locator(".operational-board-exit").click()
                        page.screenshot(path=evidence / f"raiden-{engine}-{w}.png")
                    page.set_viewport_size(dict(width=1280,height=720))
                    page.get_by_role("button",name="TV Mode",exact=True).click()
                    expect(page.locator(".rd-tv")).to_be_visible()
                    page.route("**/neoraiden/state*",lambda route:route.fulfill(status=503,body=""))
                    automatic_requests = []
                    page.on("request", lambda req: automatic_requests.append(req.url)
                            if "/neoraiden/state" in req.url else None)
                    page.clock.set_system_time((start + timedelta(hours=8)).replace(tzinfo=ZoneInfo("America/Chicago")))
                    page.clock.fast_forward(61000)
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
                    expect(page.locator("[data-refresh-status]")).to_have_text("Outside Sort hours")
                    local_clock = page.locator("[data-weather-clock]:not([data-weather-clock=UTC])")
                    expect(local_clock).to_have_text((start + timedelta(hours=8, minutes=1)).strftime("%H:%M"))
                    # A DST spring-forward discontinuity is a local display change only.
                    page.clock.set_system_time(datetime(2026, 3, 8, 7, 59, 50, tzinfo=timezone.utc))
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
                    expect(local_clock).to_have_text("01:59")
                    page.clock.fast_forward(10000)
                    expect(local_clock).to_have_text("03:00")
                    expect(page.locator('[data-weather-clock="UTC"]')).to_have_text("08:00")
                    self.assertEqual(automatic_requests, [])
                    expect(page.locator(".rd-tv")).to_be_visible()
                    page.clock.set_system_time((start + timedelta(minutes=5)).replace(tzinfo=ZoneInfo("America/Chicago")))
                    with page.expect_response(lambda r:"/neoraiden/state" in r.url and r.status == 503):
                        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
                    expect(page.locator("[data-stale]")).to_contain_text("last successful update")
                    self.assertEqual(page.locator("[data-mission]").count(),4)
                    page.unroute("**/neoraiden/state*")
                    page.route("**/neoraiden/state*",lambda route:route.fulfill(status=403,body=""))
                    with page.expect_response(lambda r:"/neoraiden/state" in r.url and r.status == 403):
                        page.clock.fast_forward(15000)
                    expect(page.locator("[data-board]")).to_be_empty()
                    expect(page.locator("[data-refresh-status]")).to_have_text("Live updates off")
                finally:
                    browser.close()
                    with fixture.app.app_context():
                        arriving = SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="UPS1361").one()
                        arriving.eta_datetime_utc = start_utc + timedelta(minutes=50)
                        arriving.late_metrics_included_override = None
                        other = SortDateMission.query.filter_by(sort_date_operation_id=op_id, flight_number="UPS0927").one()
                        other.arrival_status = other.eta_datetime_utc = other.wave = None
                        doors = NeoErmacDoorPull.query.filter_by(sort_date_mission_id=mission_id)
                        west, east = doors.filter_by(door="D4").one(), doors.filter_by(door="D1").one()
                        west.actual_pure_pull_time_local, west.no_pure_pull = time(0, 2), False
                        east.actual_mix_pull_time_local, east.no_pure_pull, east.no_mix_pull = time(0, 57), False, False
                        event = NeoSubZeroDepartureDeiceEvent.query.filter_by(sort_date_mission_id=mission_id).one()
                        event.status = "configured"
                        event.clear_outcome = event.pass1_ended_at_utc = event.radio_state = None
                        event.radio_completed_at_utc = event.radio_completed_by_user_id = None
                        db.session.commit()
