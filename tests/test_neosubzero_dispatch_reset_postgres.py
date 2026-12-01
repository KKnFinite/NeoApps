"""Coordinator corrections keep evidence but remove superseded work from live projections."""
import unittest
from unittest.mock import patch

from app.extensions import db
from app.models import Gateway, NeoRainMissionOverride, SortDateOperation, SortDateMission, SortDateParkingAssignment, NeoSubZeroAuditEntry as Audit, NeoSubZeroDepartureDeiceEvent as Event, NeoSubZeroSprayRecord as Spray
from app.services.neosubzero_evidence import evidence_values
from app.services.neosubzero_operations import operations_context
from app.services.neosubzero_reporting import actual_passes
from tests import test_neosubzero_radio_postgres as radio


@unittest.skipUnless(radio.pg.URI, 'Requires disposable loopback PostgreSQL')
class DispatchResetTest(unittest.TestCase):
    def setUp(self):
        self.case = radio.RadioPostgresTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.flight = self.case.f.alpha
        self.operation = self.case.f.operation

    def row(self):
        rows = operations_context(self.case.f.gateway, self.operation, 'outbound')['rows']
        return next(row for row in rows if row['mission_id'] == self.flight.id)

    def test_google_block_out_preserves_two_pass_dispatch_through_readback(self):
        case = self.case
        event = self.row()['event']
        baseline = self.row()['quick_actions']
        self.flight.departure_status = 'departed'
        self.flight.actual_block_out_source = 'google_motherbrain'
        self.flight.departure_status_source = 'neorain'  # An earlier load milestone can leave this source behind.
        block_out = self.flight.actual_block_out_datetime_utc
        db.session.commit()
        self.assertIn(('toggle_configured', 'CONFIGURED'), baseline)
        self.assertEqual(self.row()['quick_actions'], baseline)
        self.assertEqual(case.ramp()['pad']['mission_id'], self.flight.id)

        def save(action, **values):
            response = case.post(event, action, **values)
            self.assertEqual(response.status_code, 200, response.json)
            db.session.expire_all()

        save('frost_present')
        save('toggle_configured')
        plan = dict(treatment_plan='type_i_type_iv', pass1_surface_area='wings_only',
                    pass2_surface_area='wings_tail')
        save('save_treatment', **plan)
        for field, label, value in (
            ('pass1_start', 'START PASS 1', '22:10'), ('pass1_end', 'END PASS 1', '22:15'),
            ('pass2_start', 'START PASS 2', '22:16'), ('pass2_end', 'END PASS 2', '22:20'),
        ):
            self.assertEqual(self.row()['quick_clock'], (field, label))
            plan[field] = value
            save('save_treatment', **plan)
        self.assertEqual(self.row()['visual_state'], 'fin')
        self.assertEqual(self.row()['quick_actions'], (('clear', 'CLEAR'),))
        save('clear')
        self.assertEqual(self.row()['visual_state'], 'radio-pending')
        self.assertEqual(case.ramp()['pad']['mission_id'], self.flight.id)
        save('radio_complete')
        self.assertEqual(self.row()['visual_state'], 'gone')
        self.assertEqual(self.row()['quick_actions'], ())
        self.assertEqual(case.ramp()['pad']['mission_id'], case.second.id)
        self.assertEqual((self.flight.actual_block_out_datetime_utc, self.flight.departure_status), (block_out, 'departed'))
        self.assertEqual({r.pass_number for r in Spray.query.filter_by(departure_deice_event_id=event.id)}, {1, 2})
        from app.neonodes.neoraiden.deice import treatment_by_tail, treatment_label
        (projected, review) = treatment_by_tail(self.operation.id)[0][self.flight.assigned_tail_number]
        self.assertEqual(treatment_label(self.flight, self.flight.assigned_tail_number, projected,
                                         review, None, (), shared_tail=False), ('fin', 'Completed 22:20'))

    def test_blocked_out_negative_and_completed_aircraft_cannot_restart(self):
        self.flight.departure_status = 'departed'
        db.session.commit()
        event = self.row()['event']
        self.assertEqual(self.case.post(event, 'set_negative').status_code, 200)
        db.session.expire_all()
        self.assertEqual(self.row()['visual_state'], 'negative')
        self.assertEqual(self.case.post(event, 'clear').status_code, 200)
        db.session.expire_all()
        self.assertEqual(self.row()['visual_state'], 'gone')
        self.assertEqual(event.clear_outcome, 'negative')
        for action in ('initial_contact', 'move_to_planned', 'toggle_configured', 'frost_present'):
            self.assertEqual(self.case.post(event, action).status_code, 409, action)
        self.assertEqual(Event.query.filter_by(sort_date_mission_id=self.flight.id).count(), 1)
        self.assertEqual(Spray.query.count(), 0)

    def test_no_return_closes_pending_plan_and_repeated_tail_cannot_use_its_event(self):
        case = self.case
        event = self.row()['event']
        tail = self.flight.assigned_tail_number
        repeated = case.f._departure('UPS-REPEAT', tail, 'PDX', 3)
        self.flight.departure_status = 'departed'
        self.flight.actual_block_out_source = 'google_motherbrain'
        db.session.commit()
        response = case.post(event, 'toggle_configured', mission_id=repeated.id, physical_tail=tail)
        self.assertEqual(response.status_code, 409)
        self.assertIn('multiple departures', response.json['error'])
        db.session.add(NeoRainMissionOverride(gateway_id=case.f.gateway.id, sort_date_operation_id=self.operation.id,
            sort_date_mission_id=self.flight.id, field='no_return', active=True,
            value={'departure_status': 'departed'}, modified_by_user_id=case.actor.id))
        db.session.commit()
        self.assertFalse(self.row()['mobile_open'])
        self.assertEqual(case.post(event, 'toggle_configured').status_code, 409)
        self.assertFalse(event.configured_at_utc)

    def test_block_out_does_not_bypass_authorization_or_pad_locks(self):
        case = self.case
        for mission in (self.flight, case.second):
            mission.departure_status = 'departed'
        db.session.commit()
        event, other = (Event.query.filter_by(sort_date_mission_id=m.id).one() for m in (self.flight, case.second))
        plan = dict(treatment_plan='one_type_i', pass1_surface_area='wings_only', pass1_start='22:10')
        rejected = case.client.post('/neosubzero/operations/mutate', data=case.data(other, case.second, 'save_treatment', **plan))
        self.assertEqual(rejected.status_code, 409)
        self.assertIn('deice pad', rejected.json['error'].lower())
        watcher = case.f._user('issue140-watcher', 'watcher')
        client = case.f.app.test_client()
        request = case.data(event, self.flight, 'save_treatment', **plan)
        with case.f.app.app_context():
            case.f._login(client, watcher)
        with case.f.app.app_context():
            response = client.post('/neosubzero/operations/mutate', data=request)
            self.assertEqual(response.status_code, 403, response.location or response.json)
        peer = case.data(other, case.second, 'save_treatment', **plan)
        self.assertEqual(case.race(request, peer), [200, 409])
        db.session.expire_all()
        self.assertEqual(Event.query.filter(Event.pass1_started_at_utc.is_not(None)).count(), 1)

    def check_stage(self, stage):
        self.flight.actual_block_out_datetime_utc = None
        self.case.second.actual_block_out_datetime_utc = None
        db.session.commit()
        event = self.case.mutate(self.flight, 'initial_contact')
        if stage == 'configured':
            event = self.case.mutate(self.flight, 'toggle_configured')
        if stage in ('partial', 'start'):
            start = '22:10' if stage == 'start' else ''
            event = self.case.mutate(self.flight, 'save_treatment', treatment_plan='one_type_i', pass1_surface_area='wings_only', pass1_start=start)
        if stage in ('fin', 'clear', 'radio'):
            event = self.case.finish()
        if stage in ('negative', 'not_sprayed'):
            self.case.mutate(self.flight, 'set_negative' if stage == 'negative' else 'manual_not_sprayed')
        if stage in ('clear', 'radio', 'negative', 'not_sprayed'):
            self.case.mutate(self.flight, 'clear')
        if stage == 'radio':
            self.case.mutate(self.flight, 'radio_complete')
        before = evidence_values(event)
        children = [evidence_values(r) for r in Spray.query.filter_by(departure_deice_event_id=event.id).order_by(Spray.id)]
        response = self.case.post(event, 'reset', confirm_reset='1')
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:400])
        db.session.expire_all()
        self.assertIsNotNone(event.reset_at_utc)
        for key, value in before.items():
            if key not in ('updated_at', 'reset_at_utc'):
                self.assertEqual(evidence_values(event)[key], value, key)
        self.assertEqual(children, [evidence_values(r) for r in Spray.query.filter_by(departure_deice_event_id=event.id).order_by(Spray.id)])
        audit = Audit.query.filter_by(event_id=event.id, action='departure_reset').one()
        self.assertEqual((audit.reason, audit.actor_user_id), (None, self.case.actor.id))
        self.assertFalse(any(row['parent'].id == event.id for row in actual_passes(self.operation, activity='departure')))
        self.assertIsNone(self.row()['event'])
        self.assertFalse(self.row()['terminal'])
        self.assertIsNone(self.case.ramp()['pad'])
        self.assertFalse(self.case.ramp()['active_conflicts'])

    def test_planned(self):
        self.check_stage('planned')

    def test_two_ramps_pending_then_radio_confirmed(self):
        case = self.case
        other = case.f._departure('UPS-R3', 'N-R3', 'SDF', 1)
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,
            tail_number=other.assigned_tail_number, ramp_code='B', position_code='B02'))
        case.mutate(other, 'initial_contact')
        values = dict(treatment_plan='one_type_i', pass1_surface_area='wings_only', pass1_start='22:10', pass1_end='22:15')
        case.mutate(other, 'save_treatment', **values)
        case.mutate(other, 'clear')
        event = case.finish()
        case.mutate(self.flight, 'clear')

        def order():
            return [(r['mission_id'], r['visual_state']) for r in operations_context(case.f.gateway, self.operation, 'outbound')['rows']]

        pending = order()[:2]
        self.assertCountEqual(pending, [(other.id, 'radio-pending'), (self.flight.id, 'radio-pending')])
        case.mutate(self.flight, 'save_treatment', **{**values, 'pass1_end': '22:16'})
        self.assertEqual(order()[:2], pending)
        audit = Audit.query.filter_by(event_id=event.id, action='departure_save_treatment').order_by(Audit.id.desc()).first()
        self.assertIsNone(audit.reason)
        self.assertNotEqual(audit.before_values['pass1_ended_at_utc'], audit.after_values['pass1_ended_at_utc'])
        self.assertEqual((audit.actor_user_id, audit.mission_id, audit.tail_number), (case.actor.id, self.flight.id, self.flight.assigned_tail_number))
        self.assertIsNotNone(audit.recorded_at_utc)
        case.mutate(self.flight, 'radio_complete')
        self.assertEqual(order()[0], (other.id, 'radio-pending'))
        states = [state for _, state in order()]
        self.assertTrue(all(state == 'gone' for state in states[states.index('gone'):]))

    def test_configured(self):
        self.check_stage('configured')

    def test_partial(self):
        self.check_stage('partial')

    def test_start(self):
        self.check_stage('start')

    def test_fin(self):
        self.check_stage('fin')

    def test_clear(self):
        self.check_stage('clear')

    def test_radio(self):
        self.check_stage('radio')

    def test_negative(self):
        self.check_stage('negative')

    def test_not_sprayed(self):
        self.check_stage('not_sprayed')

    def test_new_mistake_does_not_reopen_prior_legitimate_clear(self):
        # Explicitly starting a fresh treatment before Block-Out remains supported.
        self.flight.actual_block_out_datetime_utc = None
        db.session.commit()
        prior = self.case.mutate(self.flight, 'clear')
        replacement = self.case.mutate(self.flight, 'initial_contact')
        self.assertNotEqual(prior.id, replacement.id)
        response = self.case.post(replacement, 'reset', confirm_reset='1', correction_reason='Duplicate initiation')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.row()['event'].id, prior.id)
        self.assertEqual(self.row()['visual_state'], 'gone')
        self.assertIsNone(prior.reset_at_utc)

    def test_second_coordinators_note_rejects_stale_reset(self):
        event = self.case.finish()
        before = self.case.data(event, self.flight, 'reset', confirm_reset='1', correction_reason='Training entry')
        peer = self.case.f._user('reset-peer','grandmaster')
        note = self.case.data(event,self.flight,'save_notes',notes='Hold for review')
        client = self.case.f.app.test_client()
        with self.case.f.app.app_context():
            self.case.f._login(client,peer)
        with self.case.f.app.app_context():
            response = client.post('/neosubzero/operations/mutate',data=note)
            self.assertEqual(response.status_code,200,response.location or response.json)
        self.assertEqual(self.case.client.post('/neosubzero/operations/mutate',data=before).status_code,409)
        self.assertIsNone(event.reset_at_utc)
        self.assertEqual(Audit.query.filter_by(action='departure_save_notes',actor_user_id=peer.id).count(),1)

    def test_gallons_change_invalidates_reset_and_archive_keeps_both_revisions(self):
        from app.services.live_collaboration import entity_version
        from app.services.neosubzero_archive import drain
        from app.services.neosubzero_spray import set_neosubzero_spray_gallons, neosubzero_deice_log
        event = self.case.finish()
        record = Spray.query.filter_by(departure_deice_event_id=event.id).one()
        stale = entity_version(event)
        set_neosubzero_spray_gallons(self.operation, self.flight, event, 1, record.position_number,
            '12.5', record=record, user_id=self.case.actor.id)
        db.session.commit()
        reason = dict(confirm_reset='1', correction_reason='Incorrect training pass')
        self.assertEqual(self.case.post(event, 'reset', expected_version=stale, **reason).status_code, 409)
        from app.services import neoscorpion_learning_vault as vault
        payloads = []
        def write(config, key, payload, checksum, metadata):
            payloads.append(payload)
            return dict(key=key, checksum=checksum, verified=True)
        with patch.object(vault, '_require_r2_config', return_value={}), patch.object(vault, '_verified_write', side_effect=write):
            self.assertEqual(drain(self.case.f.gateway.id),1)
            self.assertEqual(self.case.post(event, 'reset', **reason).status_code,200)
            self.assertEqual(drain(self.case.f.gateway.id),1)
            self.assertEqual(drain(self.case.f.gateway.id),0)
        self.assertEqual(payloads[0]['record_type'],'actual_fluid_application')
        self.assertEqual(payloads[2]['state'],'event_superseded')
        self.assertFalse(payloads[3]['training_eligible'])
        self.assertEqual(float(record.gallons),12.5)
        self.assertFalse(neosubzero_deice_log(self.operation))
        with self.assertRaisesRegex(ValueError,'superseded'):
            set_neosubzero_spray_gallons(self.operation,self.flight,event,1,record.position_number,
                '14',record=record,user_id=self.case.actor.id)

    def test_confirmation_reason_identity_and_competing_corrections(self):
        event = Event.query.filter_by(sort_date_mission_id=self.flight.id).one()
        for values in ({}, {'correction_reason':'test'}, {'confirm_reset':'1','correction_reason':'test','event_id':''}):
            self.assertEqual(self.case.post(event, 'reset', **values).status_code, 409)
        request = self.case.data(event, self.flight, 'reset', confirm_reset='1', correction_reason='Test correction')
        block = self.flight.actual_block_out_datetime_utc
        gateway_id, operation_id, mission_id = self.case.f.gateway.id, self.operation.id, self.flight.id
        self.assertCountEqual(self.case.race(request, request), [200,409])
        self.case.f.gateway = db.session.get(Gateway, gateway_id)
        self.operation = db.session.get(SortDateOperation, operation_id)
        self.flight = db.session.get(SortDateMission, mission_id)
        self.assertEqual(Audit.query.filter_by(action='departure_reset').count(),1)
        self.assertEqual(self.flight.actual_block_out_datetime_utc, block)
        self.assertEqual(self.row()['visual_state'], 'gone')
