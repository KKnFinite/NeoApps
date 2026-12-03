"""Exercise the actual preview/confirm routes against independent PostgreSQL sessions."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from unittest.mock import patch

from sqlalchemy import event as sql_events
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (NeoSubZeroAuditEntry as Audit, NeoSubZeroDepartureDeiceEvent as Event,
                        NeoSubZeroSprayRecord as Spray, SortDateOperation, SortDateTailState)
from app.services.neosubzero_evidence import evidence_values
from tests import test_neosubzero_radio_postgres as radio


URL = '/neosubzero/operations/plan-all'
UNPLAN = '/neosubzero/operations/unplan-all'


@unittest.skipUnless(radio.pg.URI, 'Requires disposable loopback PostgreSQL')
class PlanAllTest(unittest.TestCase):
    def setUp(self):
        self.case = radio.RadioPostgresTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.f = self.case.f
        self.scope = dict(operation_id=self.f.operation.id)
        self.client = self.case.client

    def preview(self, url=URL):
        result = self.client.get(url, query_string=self.scope)
        self.assertEqual(result.status_code, 200, result.json)
        return result.json

    def apply(self, preview, url=URL):
        return self.client.post(url, data=dict(**self.scope, revision=preview['revision']))

    def test_scope_defaults_evidence_skips_and_repeat(self):
        from app.neonodes.neoraiden.services import postgres_board_versions
        from app.services.neosubzero_ucc import neosubzero_ucc_revision

        def revisions():
            return (neosubzero_ucc_revision(self.f.gateway, self.f.operation),
                    postgres_board_versions(self.f.gateway, self.f.operation, {'subzero'}))

        # Alpha is blocked out with a legitimate existing plan stub. Remote has no inbound.
        self.f.alpha.departure_status = 'departed'
        self.f.alpha.actual_block_out_source = 'google_motherbrain'
        chosen = self.case.mutate(self.case.second, 'save_treatment', treatment_plan='one_type_i',
                                  pass1_surface_area='entire_aircraft')
        before = evidence_values(chosen)
        for name, status in [('NEG', 'negative'), ('RADIO', 'cleared'), ('FIN', 'finished')]:
            m = self.f._departure(name, 'N'+name, 'SDF', 3)
            self.f._deice_event(m, status)
        self.f._departure('UNASSIGNED', None, 'SDF', 3)
        self.f._departure('CANCEL', 'NC', 'SDF', 3).departure_status = 'cancelled'
        self.f._departure('RETIRED', 'NR', 'SDF', 3).master_retirement = {'reason':'removed'}
        self.f._departure('GONE', 'NG', 'SDF', 3).api_status = 'In Air'
        self.f._departure('SHARED-A', 'NS', 'SDF', 3)
        self.f._departure('SHARED-B', 'NS', 'ONT', 3)
        self.f._departure('MOVED', 'NM', 'SDF', 3)
        moved = self.f._departure('OLD', 'NM', 'ONT', 3)
        self.f._deice_event(moved, 'deice_planned')
        moved.assigned_tail_number = 'NNEW'
        db.session.commit()
        audits = Audit.query.count()
        preview = self.preview()
        self.assertEqual(preview['count'], 2)
        reasons = {item['flight']:item['reason'] for item in preview['skipped']}
        self.assertEqual(reasons[self.case.second.flight_number], 'Existing treatment selection')
        for flight in ('SHARED-A', 'SHARED-B', 'MOVED', 'OLD'):
            self.assertIn('identity', reasons[flight])
        for flight in ('CANCEL', 'RETIRED', 'GONE', 'UNASSIGNED', 'NEG', 'RADIO', 'FIN'):
            self.assertIn(flight, reasons)
        initial_revisions = revisions()
        response = self.apply(preview)
        self.assertEqual(response.status_code, 200, response.json)
        db.session.expire_all()
        committed_revisions = revisions()
        for old, new in zip(initial_revisions, committed_revisions):
            self.assertNotEqual(old, new)
        entries = Audit.query.filter_by(action='departure_plan_all').all()
        self.assertEqual({entry.mission_id for entry in entries}, {self.f.alpha.id, self.f.remote.id})
        for entry in entries:
            event = db.session.get(Event, entry.event_id)
            self.assertEqual((event.status,event.treatment_plan,event.pass1_surface_area,event.pass2_surface_area),
                             ('deice_planned','type_i_type_iv','wings_tail','wings_tail'))
            self.assertEqual((entry.tail_number,entry.actor_user_id), (event.tail_number,self.case.actor.id))
            self.assertFalse(any((event.pass_evidence,event.configured_at_utc,event.radio_state,event.pass1_started_at_utc)))
        self.assertEqual(evidence_values(chosen), before)
        self.assertEqual(Spray.query.count(), 0)
        self.assertEqual(self.apply(preview).status_code, 409)
        empty = self.preview()
        self.assertEqual(empty['count'], 0)
        self.assertEqual(self.apply(empty).status_code, 200)
        self.assertEqual(Audit.query.count(), audits + 2)
        self.assertEqual(revisions(), committed_revisions)

    def test_atomicity_and_stale_review(self):
        preview = self.preview()
        with patch('app.services.neosubzero_plan_all.audit_change',
                   side_effect=IntegrityError('injected', (), Exception())):
            self.assertEqual(self.apply(preview).status_code, 409)
        db.session.expire_all()
        self.assertEqual(self.preview(), preview)
        self.case.mutate(self.f.alpha, 'set_negative')
        self.assertEqual(self.apply(preview).status_code, 409)
        self.assertEqual(Audit.query.filter_by(action='departure_plan_all').count(), 0)
        self.assertIsNone(Event.query.filter_by(sort_date_mission_id=self.f.remote.id).first())

    def test_read_count_is_bounded_and_physical_evidence_is_preserved(self):
        from app.services.neosubzero_plan_all import persist_plans, review_plans

        sprayed = self.case.finish(two=True)
        before_event = evidence_values(sprayed)
        before_spray = [evidence_values(row) for row in Spray.query.order_by(Spray.id)]
        self.assertTrue(before_spray)
        for number in range(36):
            self.f._departure(f'UPS8{number:03}', f'N8{number:03}UP', 'SDF', 3)
        db.session.commit()
        operation, actor_id = self.f.operation, self.case.actor.id
        SortDateOperation.query.filter_by(id=operation.id).with_for_update().one()
        reads = []
        def measure(connection, cursor, statement, *args):
            if statement.lstrip().lower().startswith('select'):
                reads.append(statement)
        sql_events.listen(db.engine, 'before_cursor_execute', measure)
        try:
            eligible, result = review_plans(operation, actor_id=actor_id, lock=True)
            persist_plans(operation, eligible, actor_id)
            db.session.commit()
        finally:
            sql_events.remove(db.engine, 'before_cursor_execute', measure)
        self.assertEqual(result['count'], 38)
        self.assertEqual(len(reads), 3)
        self.assertEqual(evidence_values(sprayed), before_event)
        self.assertEqual([evidence_values(row) for row in Spray.query.order_by(Spray.id)], before_spray)

    def test_two_confirmations_commit_one_batch(self):
        preview = self.preview()
        data = dict(**self.scope, revision=preview['revision'])
        username = self.case.actor.username
        barrier = Barrier(2)
        db.session.remove()
        def confirm(_):
            client = self.f.app.test_client()
            self.assertEqual(client.post('/login', data=dict(username=username,password='TestPassword123!')).status_code,302)
            barrier.wait(timeout=10)
            return client.post(URL, data=data).status_code
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(confirm, range(2)), [200,409])
        self.assertEqual(Audit.query.filter_by(action='departure_plan_all').count(), preview['count'])

    def test_read_only_locked_sort_and_wrong_scope(self):
        preview = self.preview()
        watcher = self.f._user('watch-plan-all', 'watcher')
        client = self.f.app.test_client()
        with self.f.app.app_context():
            self.f._login(client, watcher)
        with self.f.app.app_context():
            self.assertEqual(client.get(URL, query_string=self.scope).status_code,403)
            self.assertEqual(client.post(URL, data=dict(**self.scope,revision=preview['revision'])).status_code,403)
        self.assertEqual(self.client.post(URL,data={'operation_id':99999,'revision':preview['revision']}).status_code,409)
        db.session.get(SortDateOperation,self.scope['operation_id']).locked_at_utc = datetime.utcnow()
        db.session.commit()
        self.assertEqual(self.apply(preview).status_code,409)
        self.assertEqual(Audit.query.filter_by(action='departure_plan_all').count(),0)

    def test_unplan_clears_only_pending_choices_and_preserves_physical_history(self):
        actor = self.case.actor
        self.case.second.actual_block_out_datetime_utc = None
        manual = self.case.mutate(self.case.second, 'save_treatment', treatment_plan='one_type_i',
                                  pass1_surface_area='entire_aircraft')
        manual.reason_for_application = 'Frost'
        state = SortDateTailState.query.filter_by(tail_number=manual.tail_number).one()
        state.pretreat_status = True
        self.assertEqual(self.apply(self.preview()).status_code, 200)
        remote = Event.query.filter_by(sort_date_mission_id=self.f.remote.id).one()
        previous = self.f._deice_event(self.f.remote, 'cleared')
        previous.cleared_at_utc = datetime(2026, 9, 1, 1)
        previous.clear_outcome = 'sprayed'
        previous.pass1_ended_at_utc = datetime(2026, 9, 1, 0, 55)

        protected = [Event.query.filter_by(sort_date_mission_id=self.f.alpha.id).one()]
        for label, status in [('CFG', 'configured'), ('NEG', 'negative'), ('FIN', 'finished'),
                              ('CLOSED', 'cleared'), ('RADIO', 'cleared'), ('OBS', 'deice_planned'),
                              ('SPRAY', 'deice_planned'), ('DEICING', 'deice_planned'), ('DEPARTED', 'deice_planned')]:
            mission = self.f._departure(label, 'N' + label, 'SDF', 3)
            event = self.f._deice_event(mission, status)
            if label == 'RADIO':
                event.radio_state = 'pending'
                event.clear_outcome = 'sprayed'
            if label == 'OBS':
                db.session.add(Audit(sort_date_operation_id=self.f.operation.id, mission_id=mission.id,
                                     event_id=event.id, actor_user_id=actor.id, action='departure_frost_present'))
            if label == 'SPRAY':
                db.session.add(Spray(sort_date_operation_id=self.f.operation.id, sort_date_mission_id=mission.id,
                                     departure_deice_event_id=event.id, pass_number=1, position_number=1,
                                     pass_type='type_i', fluid_name_snapshot='Test Type I',
                                     truck_number_snapshot='TEST-1', gallons=20))
            if label == 'DEICING':
                event.pass1_started_at_utc = datetime(2026, 9, 1)
            if label == 'DEPARTED':
                mission.departure_status = 'departed'
            protected.append(event)
        db.session.commit()
        old = {e.id: evidence_values(e) for e in [*protected, previous]}
        spray_before = evidence_values(Spray.query.filter_by(gallons=20).one())
        preview = self.preview(UNPLAN)
        self.assertEqual(preview['count'], 2)
        self.assertEqual(self.apply(preview).status_code, 409, 'Tokens are bound to the bulk action')
        self.assertEqual(self.apply(preview, UNPLAN).status_code, 200)
        db.session.expire_all()
        self.assertEqual({eid: evidence_values(db.session.get(Event, eid)) for eid in old}, old)
        self.assertEqual(evidence_values(Spray.query.filter_by(gallons=20).one()), spray_before)
        for event in (manual, remote):
            self.assertIsNotNone(event.reset_at_utc)
            self.assertIsNone(event.treatment_plan)
            self.assertIsNone(event.pass1_surface_area)
            self.assertIsNone(event.reason_for_application)
        self.assertTrue(state.pretreat_status)
        self.assertEqual(state.deice_status, 'unknown')
        remote_state = SortDateTailState.query.filter_by(tail_number=remote.tail_number).one()
        self.assertEqual((remote_state.deice_status, remote_state.deice_completed_at_utc),
                         ('cleared', previous.pass1_ended_at_utc))
        entries = Audit.query.filter_by(action='departure_unplan_all').all()
        self.assertEqual({entry.event_id for entry in entries}, {manual.id, remote.id})
        self.assertTrue(all(entry.actor_user_id == actor.id and entry.before_values['treatment_plan'] for entry in entries))
        self.assertEqual(self.apply(preview, UNPLAN).status_code, 409)

    def test_unplan_rollback_permission_and_concurrent_configuration(self):
        self.case.second.actual_block_out_datetime_utc = None
        db.session.commit()
        planned = Event.query.filter_by(sort_date_mission_id=self.case.second.id).one()
        preview = self.preview(UNPLAN)
        with patch('app.services.neosubzero_plan_all.audit_change',
                   side_effect=IntegrityError('injected', (), Exception())):
            self.assertEqual(self.apply(preview, UNPLAN).status_code, 409)
        self.assertEqual(self.preview(UNPLAN), preview)
        watcher = self.f._user('watch-unplan-all', 'watcher')
        client = self.f.app.test_client()
        with self.f.app.app_context():
            self.f._login(client, watcher)
        with self.f.app.app_context():
            self.assertEqual(client.get(UNPLAN, query_string=self.scope).status_code, 403)
            self.assertEqual(client.post(UNPLAN, data=dict(**self.scope, revision=preview['revision'])).status_code, 403)
        self.assertEqual(self.client.post(UNPLAN, data={'operation_id': 99999, 'revision': preview['revision']}).status_code, 409)

        username = self.case.actor.username
        configuration = self.case.data(planned, self.case.second, 'toggle_configured')
        planned_id = planned.id
        actions = ((UNPLAN, dict(**self.scope, revision=preview['revision'])),
                   ('/neosubzero/operations/mutate', configuration))
        barrier = Barrier(2)
        db.session.remove()

        def confirm(action):
            client = self.f.app.test_client()
            self.assertEqual(client.post('/login', data=dict(username=username, password='TestPassword123!')).status_code, 302)
            barrier.wait(timeout=10)
            return client.post(action[0], data=action[1]).status_code

        with ThreadPoolExecutor(2) as pool:
            unplan, configure = pool.map(confirm, actions)
        self.assertCountEqual((unplan, configure), (200, 409))
        persisted = db.session.get(Event, planned_id)
        self.assertEqual(persisted.reset_at_utc is not None, unplan == 200)
        self.assertEqual(persisted.configured_at_utc is not None, configure == 200)
