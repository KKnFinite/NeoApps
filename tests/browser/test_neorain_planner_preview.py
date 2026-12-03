"""Authenticated Grandmaster Load Planner previews with disposable PostgreSQL."""
from datetime import timedelta, timezone
from unittest import TestCase, skipUnless
from zoneinfo import ZoneInfo

from playwright.sync_api import expect

from app.extensions import db
from app.models import (Gateway, GatewayMembership, NeoScorpionFuelAssignment, NeoScorpionFuelTruck,
                        NeoScorpionFuelWorkState, NeoScorpionFuelingEvent, SortDateMission,
                        StaffingPerson, StaffingWorkAssignment, User)
from app.services.neorain_fuel_authority import set_rain_fuel_data_source
from app.services.password_policy import set_user_password
from tests.browser.test_neorain_operational_refinements import URI, rain_browser
from tests.browser.test_security_headers import enforced_csp
from tests.test_account_security_phase1 import fixture_user


INDEX = "/accounts/view-as"
PREVIEW = INDEX + "/load-planner"


@skipUnless(URI, "Requires disposable PostgreSQL.")
class NeoRainPlannerPreviewTest(TestCase):
    def test_read_only_preview_switches_subjects_and_refreshes_only_during_sort(self):
        with rain_browser() as host, enforced_csp():
            fixture = host.fixture
            fixture.app.config["SECURITY_HEADERS_CSP_ALLOW_NON_PRODUCTION"] = True
            local = host.sort_time.replace(tzinfo=ZoneInfo("America/Chicago"))
            utc = local.astimezone(timezone.utc).replace(tzinfo=None)
            with fixture.app.app_context():
                mission = db.session.get(SortDateMission, host.ids["departure"])
                operation = mission.sort_date_operation
                gateway = operation.gateway
                set_rain_fuel_data_source(gateway, operation.sort_name, "neo")
                first_person = StaffingPerson.query.filter_by(employee_id="1700001").one()
                work_area = StaffingWorkAssignment.query.filter_by(person_id=first_person.id).one().work_area

                def account(username, person):
                    user = fixture_user(username, nodes={"rain": "simulator"})
                    user.first_name, user.last_name = person.first_name, person.last_name
                    user.employee_id = person.employee_id
                    set_user_password(user, "BrowserFixture123!")
                    return user

                first = account("rain-preview-first", first_person)
                people = {}
                for code, first_name in (("1700178", "Second"), ("1700179", "Foreign")):
                    person = StaffingPerson(employee_id=code, first_name=first_name, last_name="Preview",
                                            classification="seasonal")
                    db.session.add(StaffingWorkAssignment(person=person, work_area=work_area))
                    people[first_name] = person
                second = account("rain-preview-second", people["Second"])
                foreign = account("rain-preview-foreign", people["Foreign"])
                foreign_gateway = Gateway(code="ALT", name="Foreign preview fixture", is_active=True)
                db.session.add(foreign_gateway)
                db.session.flush()
                GatewayMembership.query.filter_by(user_id=foreign.id, gateway_id=gateway.id).one().is_active = False
                db.session.add(GatewayMembership(user_id=foreign.id, gateway_id=foreign_gateway.id,
                                                 status="approved", is_active=True))
                mission.load_planner_person = first_person
                other = SortDateMission(sort_date_operation=operation, sort_date=operation.sort_date,
                    gateway_code=gateway.code, sort_name=operation.sort_name, mission_type="departure",
                    mission_source="manual", flight_number="UPS1782", origin=gateway.code, destination="SDF",
                    assigned_tail_number="N1782UP", load_planner_person=people["Second"])
                db.session.add(other)
                truck = NeoScorpionFuelTruck(gateway_id=gateway.id, truck_number="178", capacity_gallons=20000)
                assignment = NeoScorpionFuelAssignment(sort_date_operation_id=operation.id,
                    sort_date_mission_id=mission.id, completed_at_utc=utc)
                db.session.add_all([truck, assignment])
                db.session.flush()
                visit = NeoScorpionFuelWorkState(fuel_assignment_id=assignment.id, tail_number=mission.assigned_tail_number)
                db.session.add(visit)
                db.session.flush()
                db.session.add(NeoScorpionFuelingEvent(sort_date_operation_id=operation.id,
                    fuel_assignment_id=assignment.id, fuel_work_state_id=visit.id, tail_number=visit.tail_number,
                    fuel_truck_id=truck.id, sequence_number=1, neo_fuel_lbs=45000, center_fuel_lbs=1000,
                    created_at=utc, updated_at=utc))
                db.session.commit()
                first_id, second_id, foreign_id = first.id, second.id, foreign.id
                other_id, second_person_id = other.id, people["Second"].id
                number = mission.flight_number

            for engine, width in (("chromium", 1600), ("webkit", 390)):
                with self.subTest(engine=engine), getattr(fixture.pw, engine).launch() as browser:
                    with fixture.app.app_context():
                        db.session.get(SortDateMission, other_id).load_planner_person_id = second_person_id
                        db.session.commit()
                    context = browser.new_context(viewport={"width": width, "height": 900},
                                                  is_mobile=width < 900, has_touch=width < 900)
                    page = context.new_page()
                    page.clock.install(time=local)
                    fixture().login(page)
                    page.goto(fixture.origin + INDEX)
                    actor_csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
                    opener = page.locator(f'form[action="{PREVIEW}"]')
                    picker = opener.get_by_role("combobox")
                    self.assertEqual(picker.locator("option").evaluate_all("options => options.map(o => o.value)"),
                                     ["", str(first_id), str(second_id)])
                    picker.select_option(str(first_id))
                    with page.expect_response(lambda response: f"{PREVIEW}?user={first_id}" in response.url) as opened:
                        opener.get_by_role("button").click()
                    self.assertIn("form-action 'none'", opened.value.header_value("content-security-policy"))
                    expect(page.get_by_text("PREVIEW MODE", exact=True)).to_be_visible()
                    expect(page.get_by_text("Read only", exact=False).first).to_be_visible()
                    expect(page.locator("form")).to_have_count(0)
                    row = page.locator(".rain-planner tbody tr")
                    expect(row).to_have_count(1)
                    expect(row).to_contain_text(number)
                    expect(row).not_to_contain_text("UPS1782")
                    expect(row.locator('[data-label="Neo Fuel"] [data-neorain-scorpion-fuel]')).to_have_text("45.0")
                    expect(row.locator('[data-label="Neo Fuel"] [data-neorain-scorpion-fuel]')).to_have_attribute(
                        "data-scorpion-final", "true")
                    expect(page.get_by_text("Fueling Status", exact=True)).to_have_count(0)
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    page.screenshot(path=fixture.evidence / f"load-planner-view-as-178-{engine}.png")

                    # A real assignment owner can still ACK while the preview has no write controls.
                    with browser.new_context() as personal_context:
                        personal = personal_context.new_page()
                        personal.clock.install(time=local)
                        fixture().login(personal, "rain-preview-first")
                        fixture().ready(personal, "/neorain/load-planner")
                        button = personal.get_by_role("button", name=f"Fuel ACK for {number}")
                        acknowledged = button.get_attribute("aria-pressed") == "true"
                        if not acknowledged:
                            with personal.expect_response(lambda response: "/fuel-reviewed" in response.url) as saved:
                                button.click()
                            self.assertEqual(saved.value.status, 200)
                    revision = f"{PREVIEW}/live/revision"
                    with page.expect_response(lambda response: revision in response.url):
                        page.clock.fast_forward(16000)
                    expect(row.locator('[data-label="Fuel ACK"]')).to_contain_text("Acknowledged")
                    form = {"csrf_token": actor_csrf, "operation_id": host.operation_id,
                            "mission_id": host.ids["departure"], "acknowledged": "false", "fuel_revision": "preview"}
                    for path in (PREVIEW, "/neorain/outbound/fuel-reviewed"):
                        rejected = page.request.post(fixture.origin + path, form=form, headers={"Referer": page.url})
                        self.assertEqual(rejected.status, 403)
                        self.assertIn("read only", rejected.text())
                    self.assertEqual(page.request.post(
                        fixture.origin + "/neorain/outbound/fuel-reviewed", form=form).status, 403)
                    self.assertEqual(page.request.get(f"{fixture.origin}{PREVIEW}?user={foreign_id}").status, 403)
                    self.assertEqual(page.request.get(f"{fixture.origin}{revision}?user={foreign_id}&operation_id={host.operation_id}").status, 403)
                    stale = page.request.get(f"{fixture.origin}{revision}?user={first_id}&operation_id=99998")
                    self.assertEqual(stale.status, 409)
                    self.assertNotIn(number, stale.text())

                    page.get_by_role("link", name="Exit preview").click()
                    picker.select_option(str(second_id))
                    opener.get_by_role("button").click()
                    expect(row).to_contain_text("UPS1782")
                    expect(row).not_to_contain_text(number)
                    with fixture.app.app_context():
                        db.session.get(SortDateMission, other_id).load_planner_person_id = None
                        db.session.commit()
                    with page.expect_response(lambda response: revision in response.url):
                        page.clock.fast_forward(16000)
                    expect(page.get_by_text("No departures assigned to you for this Sort.")).to_be_visible()
                    requests = []
                    page.on("request", lambda request: requests.append(request.url) if revision in request.url else None)
                    page.clock.set_system_time(local + timedelta(hours=12))
                    page.clock.fast_forward(60000)
                    self.assertEqual(requests, [])
                    fixture.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = host.sort_time + timedelta(hours=12)
                    try:
                        stopped = page.request.get(
                            f"{fixture.origin}{revision}?user={second_id}&operation_id={host.operation_id}")
                        self.assertIn(stopped.status, (200, 409))
                        self.assertNotIn("html", stopped.json())
                        if stopped.status == 200:
                            self.assertFalse(stopped.json()["refresh"]["auto_refresh_enabled"])
                    finally:
                        fixture.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = host.sort_time
                    with fixture.app.app_context():
                        db.session.get(User, second_id).is_active = False
                        db.session.commit()
                    revoked = page.request.get(
                        f"{fixture.origin}{revision}?user={second_id}&operation_id={host.operation_id}")
                    self.assertEqual(revoked.status, 403)
                    self.assertNotIn("UPS1782", revoked.text())
                    with fixture.app.app_context():
                        db.session.get(User, second_id).is_active = True
                        db.session.commit()
                    with browser.new_context() as watcher_context:
                        watcher = watcher_context.new_page()
                        fixture().login(watcher, "drawer-watcher")
                        denied = watcher.request.get(f"{fixture.origin}{PREVIEW}?user={first_id}")
                        self.assertEqual(denied.status, 403)
                        self.assertNotIn(number, denied.text())
                    context.close()
