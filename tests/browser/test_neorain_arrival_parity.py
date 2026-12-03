"""Render the same synthetic PostgreSQL arrival in Rain and Raiden."""
from datetime import timedelta, timezone
import unittest
from zoneinfo import ZoneInfo

from playwright.sync_api import expect

from app.extensions import db
from app.models import NeoRainMissionOverride, SortDateMission, SortDateOperation, SortDateParkingAssignment
from app.services.google_rain_integration_mode import NEO_ONLY, set_rain_integration_mode
from tests.browser.test_neorain_operational_refinements import URI, rain_browser


@unittest.skipUnless(URI, "Requires disposable PostgreSQL.")
class ArrivalParityBrowserTest(unittest.TestCase):
    def test_projected_and_actual_text_colors_are_identical(self):
        with rain_browser() as host:
            fixture = host.fixture
            start = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
            utc = start.astimezone(timezone.utc).replace(tzinfo=None)
            main = host.ids["arrival"]
            with fixture.app.app_context():
                operation = db.session.get(SortDateOperation, host.operation_id)
                set_rain_integration_mode(operation.gateway, "night", NEO_ONLY)
                arrival = db.session.get(SortDateMission, main)
                arrival.flight_number = "UPS1751"
                arrival.planned_datetime_utc = utc + timedelta(minutes=20)
                arrival.wave = "1"
                connected = db.session.get(SortDateMission, host.ids["departure"])
                connected.flight_number = "UPS1752"
                connected.planned_datetime_utc = utc + timedelta(minutes=40)
                db.session.add(SortDateParkingAssignment(
                    sort_date_operation_id=operation.id, tail_number=arrival.assigned_tail_number,
                    ramp_code="A", position_code="A4", lane_number=1))
                options = dict(sort_date_operation_id=operation.id, gateway_code="RFD", sort_name="night",
                    sort_date=operation.sort_date, mission_type="arrival", mission_source="manual", origin="SDF",
                    destination="RFD", wave="2", planned_datetime_utc=utc, timezone="America/Chicago")
                unknown = SortDateMission(**options, flight_number="UPS1753", arrival_status="en_route")
                cancelled = SortDateMission(**options, flight_number="UPS1754", arrival_status="cancelled",
                                           eta_datetime_utc=utc + timedelta(minutes=10))
                db.session.add_all((unknown, cancelled))
                db.session.commit()
                unknown_id, cancelled_id = unknown.id, cancelled.id

            for engine, width in (("chromium", 1600), ("webkit", 390)):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    with fixture.app.app_context():
                        arrival = db.session.get(SortDateMission, main)
                        arrival.eta_datetime_utc = utc + timedelta(minutes=29)
                        arrival.actual_block_in_datetime_utc = None
                        arrival.actual_block_in_source = "unknown"
                        arrival.arrival_status = "en_route"
                        for override in NeoRainMissionOverride.query.filter_by(sort_date_mission_id=main):
                            override.active = False
                            override.value = None
                        db.session.commit()
                    mobile = width < 600
                    context = browser.new_context(viewport={"width": width, "height": 900},
                                                  is_mobile=mobile, has_touch=mobile)
                    rain, raiden = context.new_page(), context.new_page()
                    rain.clock.install(time=start)
                    fixture().login(rain)
                    fixture().ready(rain, "/neorain/inbound")
                    rd_url = fixture.origin + f"/neoraiden?gateway=RFD&operation_id={host.operation_id}"
                    rain_row = rain.locator(f'[data-neorain-inbound-row][data-neorain-mission-id="{main}"]:visible')
                    rd_row = raiden.locator(f':is([data-mission="{main}"],[data-paired-mission="{main}"]):visible').first
                    if mobile:
                        rain_row.locator("[data-neorain-mobile-row-open]").click()
                    fields = {"wave", "flight_number", "tail", "origin", "parking", "sta", "arrival_variance"}
                    variance = rain_row.locator('[data-neorain-display="arrival_variance"]:visible').first

                    def compare(amount, expected, clock_fields=(), *, details=()):
                        expect(variance).to_have_text(amount)
                        colors = rain_row.locator("[data-rain-arrival-populated]:visible").evaluate_all("""nodes =>
                            nodes.filter(e => !e.matches('.neorain-ground-time-warning')).map(e =>
                                [e.dataset.rainArrivalValue, getComputedStyle(e).color])""")
                        self.assertTrue(fields.union(clock_fields, details) <= {field for field, _ in colors}, colors)
                        self.assertEqual({color for _, color in colors}, {expected})
                        response = raiden.goto(rd_url)
                        self.assertEqual(response.status, 200)
                        cells = rd_row.locator(".rd-value[data-value-color]:visible")
                        self.assertGreaterEqual(cells.count(), 4)
                        self.assertEqual(set(cells.evaluate_all("(els) => els.map(el => getComputedStyle(el).color)")), {expected})

                    compare("+9", "rgb(242, 163, 170)", ("eta",), details=("connecting_outbound",))
                    expect(rain_row.locator("[data-rain-arrival-status]:visible").first).to_have_css(
                        "color", "rgb(159, 202, 255)")
                    expect(rain_row.locator(".neorain-ground-time-warning:visible").first).to_have_css(
                        "color", "rgb(243, 187, 95)")
                    missing = rain.locator(f'[data-neorain-mission-id="{unknown_id}"]:visible')
                    expect(missing.locator('[data-neorain-display="arrival_variance"]:visible')).to_have_text("-")
                    self.assertEqual(missing.locator("[data-rain-arrival-populated]:visible").evaluate_all(
                        "(els) => els.some(el => getComputedStyle(el).color === 'rgb(242, 163, 170)')"), False)
                    cancelled_row = rain.locator(f'[data-neorain-mission-id="{cancelled_id}"]:visible')
                    expect(cancelled_row.locator('[data-neorain-display="arrival_variance"]:visible')).to_have_text("-")
                    expect(cancelled_row.locator("[data-rain-arrival-status]:visible")).to_have_css(
                        "color", "rgb(255, 171, 165)")
                    official = rain.locator('[data-neorain-flight-value="inbound.combined.with_removed"]')
                    expect(official).to_be_empty()
                    rain.screenshot(path=fixture.evidence / f"rain-arrivals-projected-{engine}.png", full_page=True)
                    raiden.screenshot(path=fixture.evidence / f"raiden-arrivals-projected-{engine}.png")
                    for offset, amount in ((14, "-6"), (20, "0")):
                        with fixture.app.app_context():
                            db.session.get(SortDateMission, main).eta_datetime_utc = utc + timedelta(minutes=offset)
                            db.session.commit()
                        rain.bring_to_front()
                        with rain.expect_response(lambda reply: "/inbound/revision" in reply.url):
                            rain.clock.fast_forward(16000)
                        compare(amount, "rgb(137, 230, 180)", ("eta",))
                        expect(official).to_be_empty()

                    rain.bring_to_front()
                    for entered, amount, color in (("2133", "+13", "rgb(242, 163, 170)"),
                                                    ("2119", "-1", "rgb(137, 230, 180)")):
                        with rain.expect_response(lambda r: "/neorain/override" in r.url and r.request.method == "POST") as saved:
                            rain_row.locator('[data-rain-arrival-value="block_in"][data-rain-override-time]:visible').fill(entered)
                        self.assertEqual(saved.value.status, 200)
                        self.assertEqual(saved.value.json()["row"]["arrival_variance"], amount)
                        expect(variance).to_have_text(amount)
                        compare(amount, color, ("block_in",))
                        rain.bring_to_front()
                    expect(official).to_have_text("0")
                    rain.screenshot(path=fixture.evidence / f"rain-arrivals-actual-{engine}.png", full_page=True)
                    state_requests = []
                    rain.on("request", lambda request: state_requests.append(request.url) if "/inbound/revision?" in request.url else None)
                    rain.clock.set_system_time(start + timedelta(hours=8))
                    rain.clock.fast_forward(60000)
                    self.assertEqual(state_requests, [])
                    context.close()
