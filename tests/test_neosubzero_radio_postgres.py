"""Independent PostgreSQL transactions and nullable legacy schema upgrades."""
import unittest
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from sqlalchemy import text
from app.extensions import db
from app.models import Gateway,SortDateOperation,NeoSubZeroDepartureDeiceEvent as Event,NeoSubZeroAuditEntry as Audit,SortDateParkingAssignment
from app.services.neosubzero_ucc import neosubzero_ucc_context
from app.services.live_collaboration import entity_version
from app.services.neosubzero_schema import ensure_neosubzero_pretreat_table
from app.services.neosubzero_radio import radio_pending,radio_complete
from tests import test_neosubzero_ucc_postgres as pg
from tests import test_neosubzero_radio as fixtures


@unittest.skipUnless(pg.URI,'Requires disposable loopback PostgreSQL')
class RadioPostgresTest(unittest.TestCase):
    drop_schema=pg.UccPostgresTest.drop_schema
    prepare=fixtures.RadioCompletionTest.prepare
    mutate=fixtures.RadioCompletionTest.mutate
    finish=fixtures.RadioCompletionTest.finish
    ramp=fixtures.RadioCompletionTest.ramp
    post=fixtures.RadioCompletionTest.post
    test_detached_pending_tail_remains_in_throat_for_identity_review=fixtures.RadioCompletionTest.test_detached_pending_tail_remains_in_throat_for_identity_review

    test_local_midnight_readback_and_gateway_wording = fixtures.RadioCompletionTest.test_local_midnight_readback_and_gateway_wording
    test_frozen_type_i_readback_survives_later_fluid_setting_change = fixtures.RadioCompletionTest.test_frozen_type_i_readback_survives_later_fluid_setting_change

    def setUp(self):
        pg.UccPostgresTest.setUp(self);self.f=self.fixture;self.prepare()
        self.current.stop()
        oid=self.f.operation.id
        self.current=patch('app.neonodes.neosubzero.routes.current_neosubzero_operation',side_effect=lambda _g:db.session.get(SortDateOperation,oid))
        self.current.start();self.addCleanup(self.current.stop)

    def race(self,first,second):
        username=self.actor.username
        barrier=Barrier(2);db.session.remove()
        def worker(data):
            client=self.f.app.test_client()
            login=client.post('/login',data={'username':username,'password':'TestPassword123!'})
            self.assertEqual(login.status_code,302)
            barrier.wait(timeout=10)
            response=client.post('/neosubzero/operations/mutate',data=data)
            return response.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:return list(pool.map(worker,(first,second)))

    def data(self,event,mission,action,**values):
        return dict(mode='outbound',target='/neosubzero/departure-deice/mutate',board='coordinator',
            operation_id=self.f.operation.id,mission_id=mission.id,physical_tail=mission.assigned_tail_number,
            event_id=event.id,expected_version=entity_version(event),action=action,**values)

    def test_echo_confirmed_start_can_precede_projected_leader(self):
        f = self.f
        f.alpha.flight_number = 'UPS0970'
        self.second.flight_number = 'UPS0928'
        other = f._departure('UPS1216', 'N-ECHO', 'SDF', 4)
        for index, mission in enumerate((f.alpha, self.second, other), 1):
            parking = SortDateParkingAssignment.query.filter_by(
                sort_date_operation_id=f.operation.id, tail_number=mission.assigned_tail_number).first()
            if not parking:
                parking = SortDateParkingAssignment(sort_date_operation_id=f.operation.id,
                                                    tail_number=mission.assigned_tail_number)
                db.session.add(parking)
            parking.ramp_code, parking.position_code = 'E', f'E0{index}'
        self.mutate(other, 'initial_contact')
        prior = self.finish()
        self.mutate(f.alpha, 'clear')
        self.mutate(f.alpha, 'radio_complete')
        prior.radio_completed_at_utc = datetime(2026, 9, 1, 8, 27)
        self.second.actual_block_out_datetime_utc = datetime(2026, 9, 1, 8, 29)
        other.actual_block_out_datetime_utc = datetime(2026, 9, 1, 8, 32)
        event = self.mutate(other, 'toggle_configured')

        def echo():
            return next(r for r in neosubzero_ucc_context(f.gateway, f.operation)['ramps'] if r['name'] == 'Echo')

        ramp = echo()
        self.assertTrue(ramp['pad_is_planned'])
        self.assertEqual(ramp['pad']['mission_id'], self.second.id)
        data = self.data(event, other, 'save_treatment', treatment_plan='one_type_i',
                         pass1_surface_area='wings_only', pass1_start='03:33')
        send = lambda: self.client.post('/neosubzero/operations/mutate', data=data)
        refused = send()
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json.get('confirm_pad'), ramp['queue_version'], refused.json)
        data['confirm_pad'] = 'stale'
        self.assertEqual(send().status_code, 409)
        data['confirm_pad'] = ramp['queue_version']
        saved = send()
        self.assertEqual(saved.status_code, 200, saved.json)
        db.session.expire_all()
        self.assertEqual(echo()['pad']['mission_id'], other.id)
        self.assertFalse(echo()['pad_is_planned'])
        self.assertTrue(radio_complete(prior))

    def test_concurrent_starts_only_one_can_claim_pad(self):
        starts = [self.data(Event.query.filter_by(sort_date_mission_id=m.id).one(), m,
                            'save_treatment', treatment_plan='one_type_i',
                            pass1_surface_area='wings_only', pass1_start='22:10')
                  for m in (self.f.alpha, self.second)]
        starts[1]['confirm_pad'] = self.ramp()['queue_version']
        self.assertCountEqual(self.race(*starts), [200, 409])
        self.assertEqual(Event.query.filter(Event.pass1_started_at_utc.isnot(None)).count(), 1)

    def test_two_confirmations_with_one_version_record_exactly_one_actor_timestamp_and_audit(self):
        event=self.finish();self.mutate(self.f.alpha,'clear')
        eid,cleared=event.id,event.cleared_at_utc
        data=self.data(event,self.f.alpha,'radio_complete')
        self.assertCountEqual(self.race(data,data),[200,409])
        db.session.expire_all();event=db.session.get(Event,eid)
        self.assertTrue(radio_complete(event));self.assertEqual(event.cleared_at_utc,cleared)
        self.assertEqual(Audit.query.filter_by(action='departure_radio_complete').count(),1)
        self.assertEqual(Event.query.count(),2)

    def test_start_cannot_bypass_a_concurrent_radio_confirmation(self):
        event=self.finish();self.mutate(self.f.alpha,'clear')
        next_event=Event.query.filter_by(sort_date_mission_id=self.second.id).one()
        confirm=self.data(event,self.f.alpha,'radio_complete')
        start=self.data(next_event,self.second,'save_treatment',treatment_plan='one_type_i',pass1_surface_area='wings_only',pass1_start='22:21')
        results=self.race(confirm,start)
        self.assertEqual(results[0],200);self.assertIn(results[1],(200,409))
        db.session.expire_all()
        radio=Audit.query.filter_by(action='departure_radio_complete').one()
        if results[1]==200:
            started=Audit.query.filter_by(action='departure_save_treatment',event_id=next_event.id).one()
            self.assertGreater(started.id,radio.id)
        else:self.assertIsNone(db.session.get(Event,next_event.id).pass1_started_at_utc)

    def test_two_stale_clear_submissions_create_pending_once_without_confirmation(self):
        event=self.finish();eid=event.id;data=self.data(event,self.f.alpha,'clear')
        self.assertCountEqual(self.race(data,data),[200,409])
        db.session.expire_all();event=db.session.get(Event,eid)
        self.assertTrue(radio_pending(event));self.assertIsNone(event.radio_completed_at_utc)
        self.assertEqual(Audit.query.filter_by(action='departure_clear').count(),1)

    def test_pending_receipt_is_only_for_local_successful_transition(self):
        event = self.finish()
        receipt = self.post(event, 'clear')
        self.assertTrue(receipt.json['radio_pending'])
        self.assertEqual(receipt.json['event_id'], str(event.id))
        db.session.expire_all()
        repeated = self.post(event, 'clear')
        self.assertEqual(repeated.status_code, 200)
        self.assertNotIn('radio_pending', repeated.json)
        confirmed = self.post(event, 'radio_complete')
        self.assertEqual(confirmed.status_code, 200)
        self.assertNotIn('radio_pending', confirmed.json)

    def test_undo_clear_and_radio_complete_have_exactly_one_winner(self):
        event=self.finish();self.mutate(self.f.alpha,'clear');eid=event.id
        waiting_mission_id = self.second.id
        undo=self.data(event,self.f.alpha,'undo_clear',correction_reason='Mistaken CLEAR')
        confirm=self.data(event,self.f.alpha,'radio_complete')
        self.assertCountEqual(self.race(undo,confirm),[200,409])
        db.session.expire_all();event=db.session.get(Event,eid)
        self.assertEqual(Audit.query.filter(Audit.action.in_(['departure_undo_clear','departure_radio_complete'])).count(),1)
        self.f.gateway=db.session.get(Gateway,self.ids[0]);self.f.operation=db.session.get(SortDateOperation,self.ids[1])
        if event.status=='finished':
            self.assertIsNone(event.radio_completed_at_utc);self.assertEqual(self.ramp()['pad']['event'].id,eid)
        else:
            self.assertTrue(radio_complete(event))
            ramp = self.ramp()
            self.assertIsNone(ramp['throat'])
            self.assertTrue(ramp['pad_is_planned'])
            self.assertEqual(ramp['pad']['mission_id'], waiting_mission_id)

    def test_competing_starts_cannot_put_two_aircraft_on_pad(self):
        events=[Event.query.filter_by(sort_date_mission_id=m.id).one() for m in (self.f.alpha,self.second)]
        requests=[self.data(e,m,'save_treatment',treatment_plan='one_type_i',pass1_surface_area='wings_only',pass1_start='22:10') for e,m in zip(events,(self.f.alpha,self.second))]
        self.assertCountEqual(self.race(*requests),[200,409])
        db.session.expire_all()
        self.assertEqual(Event.query.filter(Event.pass1_started_at_utc.is_not(None)).count(),1)
        self.f.gateway=db.session.get(Gateway,self.ids[0]);self.f.operation=db.session.get(SortDateOperation,self.ids[1])
        self.assertEqual(len(self.ramp()['active_conflicts']),0)

    def test_parked_competing_starts_share_the_same_pad_lock(self):
        for mission in (self.f.alpha, self.second):
            mission.actual_block_out_datetime_utc = None
        db.session.commit()
        self.test_competing_starts_cannot_put_two_aircraft_on_pad()

    def test_nullable_bootstrap_preserves_legacy_clear_and_never_invents_a_confirmation(self):
        event=self.finish();event.status='cleared';db.session.commit()
        before=event.id,event.updated_at,event.pass1_started_at_utc
        db.session.remove()
        with db.engine.begin() as connection:
            connection.execute(text('ALTER TABLE neosubzero_departure_deice_events DROP COLUMN radio_state, DROP COLUMN radio_completed_at_utc, DROP COLUMN radio_completed_by_user_id'))
        with patch.dict(self.f.app.config,{'TESTING':False}):
            self.assertTrue(ensure_neosubzero_pretreat_table(self.f.app))
            self.assertTrue(ensure_neosubzero_pretreat_table(self.f.app))
        event=db.session.get(Event,before[0])
        self.assertEqual((event.id,event.updated_at,event.pass1_started_at_utc),before)
        self.assertIsNone(event.radio_state);self.assertIsNone(event.radio_completed_at_utc)
        self.assertIsNone(event.radio_completed_by_user_id)
        self.assertFalse(radio_pending(event));self.assertFalse(radio_complete(event))
