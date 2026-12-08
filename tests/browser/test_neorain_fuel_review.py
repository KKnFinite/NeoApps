"""Actual desktop/mobile warning, exact revision ACK and live refresh."""
from datetime import datetime, timedelta
import unittest
from playwright.sync_api import expect
from app.extensions import db
from app.models import SortDateMission, NeoScorpionFuelAssignment, NeoScorpionFuelWorkState, NeoScorpionFuelingEvent, NeoScorpionFuelTruck, Gateway
from app.services.neorain_fuel_authority import set_rain_fuel_data_source
from tests.browser import test_neorain_compact_overrides as fixtures


class FuelReviewBrowserTest(unittest.TestCase):
    def test_initial_unchanged_correction_ack_stale_ack_and_reopening_desktop_mobile(self):
        R=fixtures.CompactRainBrowserTest; R.setUpClass(); F=R.fixture
        try:
            with F.app.app_context():
                gateway=Gateway.query.filter_by(code='RFD').one()
                set_rain_fuel_data_source(gateway,'night','neo')
                mission=db.session.get(SortDateMission,R.ids['departure']);mission.wave='1'
                from app.models import User, StaffingUnit, StaffingPerson, StaffingWorkAssignment
                from app.neonodes.neorain.services import linked_load_planner
                user = User.query.filter_by(username='drawer-admin').one()
                user.employee_id = '0000166'
                unit = None
                for kind, name in [('sort','Night'), ('operation','Ramp'), ('department','Load Planning'), ('work_area','Load Planners')]:
                    unit = StaffingUnit(unit_type=kind, name=name, parent=unit)
                    db.session.add(unit)
                person = StaffingPerson(employee_id=user.employee_id, first_name=user.first_name,
                    last_name=user.last_name, classification='seasonal')
                db.session.add(StaffingWorkAssignment(person=person, work_area=unit))
                mission.load_planner_person = person
                db.session.commit()
                self.assertEqual(linked_load_planner(user).id, person.id)
                from datetime import time
                from app.models import MasterFlightSchedule
                master = MasterFlightSchedule(gateway_id=gateway.id,gateway_code="RFD",sort_name="night",
                    mission_type="departure",flight_number="UPS650",origin="RFD",destination="SDF",
                    planned_time_local=time(1,30),active_days="monday,tuesday",load_planner_person=person)
                db.session.add(master)
                colleague = StaffingPerson(employee_id="0000167", first_name="Other",last_name="Planner",classification="seasonal")
                db.session.add(StaffingWorkAssignment(person=colleague,work_area=unit))
                for number in ("UPS650", "PRIVATE999"):
                    flight=SortDateMission(sort_date_operation=mission.sort_date_operation,
                        sort_date=mission.sort_date,gateway_code="RFD",sort_name="night",mission_type="departure",
                        flight_number=number,origin="RFD",destination="SDF",wave="1",assigned_tail_number="N650UP",
                        planned_datetime_utc=mission.planned_datetime_utc,master_flight_schedule=master if number=="UPS650" else None)
                    if number == "PRIVATE999":
                        flight.load_planner_person=colleague
                    db.session.add(flight)
                db.session.commit()
                master_id = master.id
                colleague_id = colleague.id
                from app.services.access_control import backfill_default_gateway_node_roles
                from app.services.password_policy import set_user_password
                second = User(username='planner-two',email='planner-two@example.test',role='simulator',
                    first_name=colleague.first_name,last_name=colleague.last_name,employee_id=colleague.employee_id,
                    email_verified_at=datetime.now())
                set_user_password(second,"BrowserFixture123!")
                db.session.add(second)
                db.session.flush()
                backfill_default_gateway_node_roles(second,role='simulator')
                db.session.commit()
                self.assertEqual(linked_load_planner(second).id,colleague_id)
                truck=NeoScorpionFuelTruck(gateway_id=gateway.id,truck_number='92',capacity_gallons=20000)
                a=NeoScorpionFuelAssignment(sort_date_operation_id=R.operation_id,sort_date_mission_id=mission.id,
                    completed_at_utc=datetime(2026,10,16,6))
                db.session.add_all([truck,a]);db.session.flush()
                work=NeoScorpionFuelWorkState(fuel_assignment_id=a.id,tail_number='N123UP')
                db.session.add(work);db.session.flush()
                event=NeoScorpionFuelingEvent(sort_date_operation_id=R.operation_id,fuel_assignment_id=a.id,
                    fuel_work_state_id=work.id,tail_number='N123UP',fuel_truck_id=truck.id,sequence_number=1,
                    neo_fuel_lbs=45000,center_fuel_lbs=1000,created_at=datetime(2026,10,16,6,0,1),updated_at=datetime(2026,10,16,9))
                db.session.add(event);db.session.commit();eid=event.id
            for engine,width in (('chromium',1600),('webkit',390)):
                browser=getattr(F.pw,engine).launch()
                try:
                    context=browser.new_context(viewport={'width':width,'height':900},has_touch=width<900,is_mobile=width<900)
                    page=context.new_page()
                    R().login_for_sort(page)
                    if engine == 'chromium':
                        page.wait_for_url('**/neorain/load-planner')
                    F().ready(page,'/neorain/outbound')
                    def reveal():
                        if width<900:
                            button=page.locator(f'#mobile-flight-{R.ids["departure"]} [data-neorain-mobile-row-open]').first
                            if button.get_attribute('aria-expanded')!='true':button.click()
                    reveal()
                    warning=page.locator('.neorain-fuel-review-warning:visible')
                    expect(warning).to_have_count(1)
                    expect(page.get_by_role('button',name='REVIEWED')).to_have_count(0)
                    def token():
                        from app.neonodes.neorain.services import neorain_outbound_row
                        with F.app.app_context():
                            mission = db.session.get(SortDateMission, R.ids['departure'])
                            return neorain_outbound_row(mission,mission.sort_date_operation)['fuel_revision']
                    def submit(revision, enabled=True):
                        return page.request.post(F.origin+'/neorain/outbound/fuel-reviewed', form={
                            'mission_id':R.ids['departure'], 'operation_id':R.operation_id, 'fuel_revision':revision,
                            'acknowledged':str(enabled).lower(), 'csrf_token':page.locator('[name=csrf_token]').first.input_value()})
                    initial = token()
                    self.assertTrue(initial)
                    statuses = page.evaluate("""async data => {
                        const post = () => fetch('/neorain/outbound/fuel-reviewed', {
                            method:'POST', body:new URLSearchParams(data)}).then(r => r.status);
                        return await Promise.all([post(), post()]);
                    }""", dict(operation_id=R.operation_id, mission_id=R.ids['departure'],
                        fuel_revision=initial, acknowledged='true', csrf_token=page.locator('[name=csrf_token]').first.input_value()))
                    self.assertEqual(sorted(statuses), [200,409])
                    self.assertEqual(submit(initial).status, 409)
                    F().ready(page,'/neorain/outbound')
                    reveal()
                    expect(warning).to_have_count(0)
                    indicator = page.get_by_label("Fuel acknowledged", exact=True) if width>900 else page.get_by_text("Acknowledged",exact=True)
                    expect(indicator.filter(visible=True).first).to_be_visible()
                    page.screenshot(path=F.evidence / f'fuel-ack-{engine}.png')
                    with F.app.app_context():
                        event=db.session.get(NeoScorpionFuelingEvent,eid)
                        event.neo_fuel_lbs += 100
                        db.session.commit()
                    with page.expect_response(lambda r: '/outbound/revision' in r.url):
                        page.clock.fast_forward(16000)
                    expect(warning).to_have_count(1)
                    changed = token()
                    self.assertNotEqual(changed, initial)
                    self.assertEqual(submit(initial).status,409)
                    self.assertEqual(submit(changed).status,200)
                    self.assertEqual(submit(token(), False).status,200)
                    previous = token()
                    with F.app.app_context():
                        event = db.session.get(NeoScorpionFuelingEvent,eid)
                        event.neo_fuel_lbs -= 100
                        db.session.commit()
                        event.neo_fuel_lbs += 100
                        db.session.commit()
                    self.assertNotEqual(token(), previous)
                    with F.app.app_context():
                        mission = db.session.get(SortDateMission, R.ids['departure'])
                        original = mission.load_planner_person_id
                        mission.load_planner_person_id = None
                        db.session.commit()
                    self.assertEqual(submit(previous).status,403)
                    with F.app.app_context():
                        mission = db.session.get(SortDateMission, R.ids['departure'])
                        mission.load_planner_person_id = original
                        db.session.commit()
                    self.assertNotEqual(token(), previous)
                    self.assertEqual(submit(previous).status,409)
                    planner = context.new_page()
                    from zoneinfo import ZoneInfo
                    planner.clock.install(time=R.sort_time.replace(tzinfo=ZoneInfo("America/Chicago")))
                    F().ready(planner,'/neorain/load-planner')
                    scope = planner.locator('[data-neorain-live-content]')
                    expect(scope.locator('tbody tr')).to_have_count(2)
                    self.assertNotIn('PRIVATE999',planner.content())
                    for omitted in ('Planner','Meal','Jump','JS In','Include','No Return','Delay','eLMAC'):
                        self.assertNotIn(omitted, scope.locator('th').all_text_contents())
                    self.assertTrue(planner.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                    button=scope.get_by_role("button",name="Fuel ACK for UPS123")
                    expect(button).to_have_attribute("aria-pressed","false")
                    with planner.expect_response(lambda r:r.url.endswith('/fuel-reviewed')) as result:
                        button.click()
                    self.assertEqual(result.value.status,200)
                    expect(button).to_have_attribute("aria-pressed","true")
                    expect(button.locator("..").locator("[data-planner-ack-feedback]")).to_be_hidden()
                    native_context = browser.new_context(storage_state=context.storage_state(),
                        viewport={"width": width, "height": 900}, java_script_enabled=False)
                    native = native_context.new_page()
                    native.goto(F.origin + "/neorain/load-planner")
                    native_button = native.get_by_role("button", name="Fuel ACK for UPS123")
                    expect(native_button).to_have_attribute("aria-pressed", "true")
                    native_form = native_button.locator("..")
                    old_version = native_form.locator("[name=fuel_revision]").input_value()
                    self.assertEqual(submit(token(), False).status, 200)
                    with native.expect_navigation(wait_until="load") as stale:
                        native_button.click()
                    self.assertEqual(stale.value.status, 409)
                    expect(native_form.locator("[data-feedback-state=error]")).to_have_css(
                        "color", "rgb(255, 176, 184)")
                    expect(native_form.locator("[name=fuel_revision]")).to_have_value(old_version)
                    native.goto(F.origin + "/neorain/load-planner")
                    with native.expect_navigation(wait_until="load"):
                        native_button.click()
                    expect(native_button).to_have_attribute("aria-pressed", "true")
                    expect(native_form.locator("[data-feedback-state=success]")).to_have_count(0)
                    native_context.close()
                    planner.screenshot(path=F.evidence / f'planner-{engine}.png')
                    with page.expect_response(lambda r:'/outbound/revision' in r.url):
                        page.clock.fast_forward(16000)
                    expect(warning).to_have_count(0)
                    with F.app.app_context():
                        mission=db.session.get(SortDateMission,R.ids['departure'])
                        mission.load_planner_person_id=colleague_id
                        db.session.get(MasterFlightSchedule,master_id).load_planner_person_id=None
                        db.session.commit()
                    with planner.expect_response(lambda r:'/load-planner/revision' in r.url) as refresh:
                        planner.clock.fast_forward(16000)
                    self.assertNotIn('PRIVATE999',refresh.value.text())
                    expect(scope).to_contain_text('No departures assigned')
                    replacement_context=browser.new_context()
                    replacement=replacement_context.new_page()
                    R().login_for_sort(replacement,"planner-two")
                    F().ready(replacement,'/neorain/load-planner')
                    self.assertNotIn('UPS650', replacement.content())
                    personal=replacement.get_by_role("button",name="Fuel ACK for UPS123")
                    expect(personal).to_have_attribute("aria-pressed","false")
                    with replacement.expect_response(lambda r:r.url.endswith('/fuel-reviewed')) as res:
                        personal.click()
                    self.assertEqual(res.value.status,200)
                    replacement_context.close()
                    self.assertEqual(submit(previous).status,403)
                    with F.app.app_context():
                        mission=db.session.get(SortDateMission,R.ids['departure'])
                        mission.load_planner_person_id=original
                        db.session.get(MasterFlightSchedule,master_id).load_planner_person_id=original
                        db.session.commit()
                    # An unlinked Watcher can open the personal workspace with no assigned missions.
                    other=browser.new_context()
                    watch=other.new_page()
                    R().login_for_sort(watch,"drawer-watcher")
                    for suffix in ('', '/revision'):
                        response = watch.request.get(F.origin+'/neorain/load-planner'+suffix +
                                                     (f'?operation_id={R.operation_id}' if suffix else ''))
                        self.assertEqual(response.status, 200)
                        self.assertIn('No departures assigned', response.text())
                    other.close()
                    with planner.expect_response(lambda r:'/load-planner/revision' in r.url):
                        planner.clock.fast_forward(16000)
                    expect(scope.locator('tbody tr')).to_have_count(2)
                    with planner.expect_response(lambda r:'/load-planner/revision' in r.url) as steady:
                        planner.clock.fast_forward(16000)
                    self.assertFalse(steady.value.json()['changed'])
                    self.assertNotIn('html', steady.value.json())
                    with F.app.app_context():
                        user=User.query.filter_by(username='drawer-admin').one()
                        user.employee_id=None
                        db.session.commit()
                    with planner.expect_response(lambda r:'/load-planner/revision' in r.url) as unlinked:
                        planner.clock.fast_forward(16000)
                    self.assertEqual(unlinked.value.status, 200)
                    expect(scope).to_contain_text('No departures assigned')
                    expect(scope.locator('[data-planner-ack]')).to_have_count(0)
                    requests = []
                    planner.on('request', lambda req: requests.append(req.url) if '/revision' in req.url else None)
                    planner.clock.set_system_time(R.sort_time.replace(tzinfo=ZoneInfo("America/Chicago")) + timedelta(hours=12))
                    planner.clock.fast_forward(60000)
                    self.assertEqual(requests, [])
                    with F.app.app_context():
                        user=User.query.filter_by(username='drawer-admin').one()
                        user.employee_id='0000166'
                        db.session.commit()
                finally:browser.close()
        finally:R.tearDownClass()
