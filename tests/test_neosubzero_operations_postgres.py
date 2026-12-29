"""Additive preference migration and transaction checks, loopback UUID schemas only."""
import os
import unittest
from datetime import datetime
from sqlalchemy import inspect, text
from unittest.mock import patch
from app.extensions import db
from app.models import User, NeoSubZeroUserPreference, SortDateOperation
from app.services.neosubzero_preferences import set_neosubzero_operations_preferences, neosubzero_operations_preferences
from app.services.neosubzero_schema import ensure_neosubzero_pretreat_table, verify_neosubzero_schema_contract
from app.services.schema_sync import sync_database_schema
from tests import test_neosubzero_ucc_postgres as fixtures
from app.models import NeoSubZeroAuditEntry, NeoSubZeroPretreatState, NeoSubZeroSprayRecord
from app.neonodes.neosubzero.services import mutate_pretreat, pretreat_complete
from app.services.live_collaboration import entity_version


@unittest.skipUnless(os.environ.get('NEOSTAFFING_TEST_POSTGRES_URL'), 'Requires disposable loopback PostgreSQL')
class OperationsPostgresTest(unittest.TestCase):
    setUp=fixtures.UccPostgresTest.setUp
    drop_schema=fixtures.UccPostgresTest.drop_schema
    race=fixtures.UccPostgresTest.race

    def test_completed_pretreat_correction_preserves_evidence_and_rejects_stale_writes(self):
        f = self.fixture
        actor = f._user('pg-pretreat-editor', 'grandmaster')
        watcher = f._user('pg-pretreat-reader', 'watcher')
        times = dict(pass1_start='2350', pass1_end='2358', pass2_start='0003', pass2_end='0010')
        state = mutate_pretreat(f.operation, f.alpha, 'save_treatment', times, actor_id=actor.id)
        state.notes = 'Original notes'
        first = state.pass_evidence['1'].copy()
        db.session.add(NeoSubZeroSprayRecord(sort_date_operation_id=f.operation.id,
            sort_date_mission_id=f.alpha.id, pretreat_state_id=state.id, pass_number=2,
            position_number=1, pass_type='type_iv', truck_number_snapshot='T1',
            fluid_name_snapshot='Recorded IV', gallons=25, started_at_utc=state.pass2_started_at_utc,
            ended_at_utc=state.pass2_ended_at_utc))
        db.session.commit()
        data = dict(times, mode='pretreat', action='save_treatment', operation_id=f.operation.id,
                    mission_id=f.alpha.id, physical_tail=f.alpha.assigned_tail_number,
                    target='/neosubzero/pretreat/mutate', expected_version=entity_version(state),
                    pass2_start='0005', notes='unrelated change')
        client = f.app.test_client()
        f._login(client, watcher)
        def submit(**changes):
            return client.post('/neosubzero/operations/mutate', data={**data, **changes})

        with patch('app.neonodes.neosubzero.routes.current_neosubzero_operation', return_value=f.operation):
            self.assertEqual(submit().status_code, 403)
            f._login(client, actor)
            for invalid in ('', '2360', '2355', '0011'):
                self.assertEqual(submit(pass2_start=invalid).status_code, 409)
            self.assertEqual(submit().status_code, 200)
            self.assertEqual(submit(pass2_start='0007').status_code, 409)
            db.session.expire_all()
            self.assertTrue(pretreat_complete(state))
            self.assertEqual(state.pass_evidence['1'], first)
            self.assertEqual(state.notes, 'Original notes')
            self.assertEqual(state.pass2_started_at_utc.minute, 5)
            self.assertEqual(state.pass_evidence['2']['start'], state.pass2_started_at_utc.isoformat())
            record = NeoSubZeroSprayRecord.query.one()
            self.assertEqual(record.started_at_utc, state.pass2_started_at_utc)
            self.assertEqual((record.gallons, record.truck_number_snapshot), (25, 'T1'))
            audit = NeoSubZeroAuditEntry.query.filter_by(action='pass_evidence_correction').one()
            self.assertEqual(audit.actor_user_id, actor.id)
            self.assertNotEqual(audit.before_values['started_at_utc'], audit.after_values['started_at_utc'])
            for field in ('locked_at_utc', 'archived_at_utc'):
                setattr(f.operation, field, datetime.utcnow())
                db.session.commit()
                self.assertEqual(submit(expected_version=entity_version(state), pass2_start='0007').status_code, 409)
                setattr(f.operation, field, None)
            self.assertEqual(NeoSubZeroPretreatState.query.one().pass2_started_at_utc.minute, 5)

    def test_upgrade_preserves_existing_weather_preferences_and_repairs_canonical_contract(self):
        f=self.fixture;user=f._user('pg-ops-admin','grandmaster')
        preference=NeoSubZeroUserPreference(user_id=user.id,weather_animations_enabled=False,frost_risk_explanations_enabled=False)
        db.session.add(preference);db.session.commit();pid=preference.id
        db.session.remove()
        with db.engine.begin() as connection:
            for column in ('operations_mode','operations_layout','operations_ramp','operations_sort_id'):
                connection.execute(text('ALTER TABLE neosubzero_user_preferences DROP COLUMN '+column))
            with self.assertRaisesRegex(RuntimeError,'operations_'):
                verify_neosubzero_schema_contract(connection)
        with patch.dict(f.app.config,{'TESTING':False}):
            sync_database_schema(f.app)
        verify_neosubzero_schema_contract(db.session.connection())
        db.session.commit()
        with db.engine.begin() as connection:
            connection.execute(text('ALTER TABLE neosubzero_user_preferences DROP COLUMN operations_sort_id'))
        with patch.dict(f.app.config,{'TESTING':False}):
            self.assertTrue(ensure_neosubzero_pretreat_table(f.app));self.assertTrue(ensure_neosubzero_pretreat_table(f.app))
        verify_neosubzero_schema_contract(db.session.connection())
        preference=db.session.get(NeoSubZeroUserPreference,pid)
        self.assertFalse(preference.weather_animations_enabled);self.assertFalse(preference.frost_risk_explanations_enabled)
        self.assertIsNone(preference.operations_mode)
        self.assertTrue({'operations_mode','operations_layout','operations_ramp','operations_sort_id'} <= {c['name'] for c in inspect(db.engine).get_columns('neosubzero_user_preferences')})

    def test_concurrent_independent_preference_changes_do_not_overwrite_each_other(self):
        f=self.fixture;user=f._user('pg-ops-race','grandmaster');uid=user.id
        result=self.race(lambda index,op: set_neosubzero_operations_preferences(db.session.get(User,uid),op,({'mode':'pretreat'},{'layout':'visual','ramp':'Echo'})[index]))
        self.assertEqual(result,['saved','saved']);db.session.expire_all()
        self.assertEqual(neosubzero_operations_preferences(db.session.get(User,uid),db.session.get(SortDateOperation,self.ids[1])),dict(mode='pretreat',layout='visual',ramp='Echo'))
        self.assertEqual(NeoSubZeroUserPreference.query.filter_by(user_id=uid).count(),1)
