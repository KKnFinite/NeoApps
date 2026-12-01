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
                        NeoSubZeroSprayRecord as Spray, SortDateOperation)
from app.services.neosubzero_evidence import evidence_values
from tests import test_neosubzero_radio_postgres as radio


URL = '/neosubzero/operations/plan-all'


@unittest.skipUnless(radio.pg.URI, 'Requires disposable loopback PostgreSQL')
class PlanAllTest(unittest.TestCase):
    def setUp(self):
        self.case = radio.RadioPostgresTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.f = self.case.f
        self.scope = dict(operation_id=self.f.operation.id)
        self.client = self.case.client

    def preview(self):
        result = self.client.get(URL, query_string=self.scope)
        self.assertEqual(result.status_code, 200, result.json)
        return result.json

    def apply(self, preview):
        return self.client.post(URL, data=dict(**self.scope, revision=preview['revision']))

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
