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
                    page=context.new_page();R().login_for_sort(page);F().ready(page,'/neorain/outbound')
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
                finally:browser.close()
        finally:R.tearDownClass()
