"""Parking synchronization races, using disposable loopback PostgreSQL only."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app import create_app
from app.extensions import db
from app.models import SortDateOperation, SortDateParkingAssignment
from app.services import parking_plan
from app.services import google_motherbrain_live_missions as missions
from app.services import google_motherbrain_parking as parking
from app.services.google_motherbrain_parking import apply_google_motherbrain_parking
from app.services.parking_plan_collaboration import (
    assignment_snapshot, validate_parking_move_snapshot, ParkingStateConflict,
)
from tests import test_google_motherbrain_parking as contracts
from tests import test_google_parking_idempotency as idempotency
from tests import test_google_motherbrain_live_poll_execution as polls

URI = os.environ.get('NEOSTAFFING_TEST_POSTGRES_URL')


def postgres_setup(test, module, setup):
    url = make_url(URI)
    if url.host not in ('localhost', '127.0.0.1') or not url.database.startswith('neostaffing_test_'):
        raise RuntimeError('Refusing non-disposable PostgreSQL')
    test.schema = 'google_parking_' + uuid4().hex
    admin = create_engine(URI, poolclass=NullPool)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{test.schema}"'))
    def cleanup():
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{test.schema}" CASCADE'))
        admin.dispose()
    test.addCleanup(cleanup)
    def local(config):
        return create_app(type('ParkingPostgresConfig', (config,), dict(
            SQLALCHEMY_DATABASE_URI=URI, SQLALCHEMY_ENGINE_OPTIONS={
                'poolclass': NullPool, 'connect_args': {'options':
                    f'-csearch_path={test.schema} -clock_timeout=5000 -cstatement_timeout=15000'}})))
    with patch.object(module, 'create_app', local):
        setup(test)


@unittest.skipUnless(URI, 'Requires disposable loopback PostgreSQL')
class GoogleParkingPostgresTest(idempotency.GoogleParkingIdempotencyTest):
    def setUp(self):
        postgres_setup(self, contracts, idempotency.GoogleParkingIdempotencyTest.setUp)

    def test_concurrent_manual_and_imported_echo_767s_keep_both_assignments(self):
        for tail in ("N316UP", "N367UP"):
            self._add_tail(tail)
        db.session.commit()
        operation_id = self.operation.id
        ready = Barrier(2)

        def assign(tail, position):
            with self.app.app_context():
                operation = db.session.get(SortDateOperation, operation_id)
                ready.wait(timeout=5)
                if tail == "N367UP":
                    parking_plan.assign_tail_to_lane(operation, tail, "E", position, 1)
                else:
                    result = apply_google_motherbrain_parking(operation, tail, position)
                    self.assertEqual(result["status"], "applied")
                db.session.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            manual = pool.submit(assign, "N367UP", "E08")
            imported = pool.submit(assign, "N316UP", "E07")
            manual.result(timeout=15)
            imported.result(timeout=15)
        db.session.expire_all()
        self.assertEqual(self._assignment("N367UP").position_code, "E08")
        self.assertEqual(self._assignment("N316UP").position_code, "E07")
        check = parking_plan.parking_plan_context(self.gateway, operation=self.operation)
        self.assertEqual(check["parking_status"]["physical_conflicts"], [])

    def test_two_unchanged_poll_workers_create_no_duplicates_or_updates(self):
        self._add_tail('N401UP')
        self._park('N401UP', 'A01')
        db.session.commit()
        before, operation_id = self.snapshot(), self.operation.id
        ready = Barrier(2)
        def worker(_):
            with self.app.app_context():
                try:
                    operation = db.session.get(SortDateOperation, operation_id)
                    ready.wait(5)
                    result = apply_google_motherbrain_parking(operation, 'N401UP', 'A1')
                    db.session.commit()
                    return result['status']
                finally:
                    db.session.remove()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(worker, range(2))), ['applied', 'applied'])
        db.session.expire_all()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(SortDateParkingAssignment.query.count(), 1)

    def test_local_edit_commits_after_google_read_without_being_overwritten(self):
        self._add_tail('N401UP')
        row = self._park('N401UP', 'A01')
        db.session.commit()
        assignment_id, engine = row.id, db.engine
        read, edited = Event(), Event()
        original = parking_plan.ParkingPlanOperationalStateBundle.load
        def loaded(*args, **kwargs):
            bundle = original(*args, **kwargs)
            read.set()
            self.assertTrue(edited.wait(5))
            return bundle
        def local_edit():
            self.assertTrue(read.wait(5))
            # Independent connection commits while the Google transaction holds
            # its original assignment object. A no-op must not flush stale data.
            with engine.begin() as connection:
                connection.execute(update(SortDateParkingAssignment).where(
                    SortDateParkingAssignment.id == assignment_id).values(
                        note='Concurrent authorized edit', assigned_at='2026-08-07 23:00:00'))
            edited.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(local_edit)
            with patch.object(parking_plan.ParkingPlanOperationalStateBundle, 'load', loaded):
                apply_google_motherbrain_parking(self.operation, 'N401UP', 'A1')
                db.session.commit()
            future.result(timeout=5)
        db.session.expire_all()
        self.assertEqual(self._assignment('N401UP').note, 'Concurrent authorized edit')
        self.assertEqual(str(self._assignment('N401UP').assigned_at), '2026-08-07 23:00:00')

    def test_concurrent_initial_placement_keeps_one_assignment_and_sessions_usable(self):
        self._add_tail('N401UP')
        db.session.commit()
        operation_id, ready, worker_state = self.operation.id, Barrier(2), local()
        original = parking_plan.ParkingPlanOperationalStateBundle.load
        def loaded(*args, **kwargs):
            bundle = original(*args, **kwargs)
            if not getattr(worker_state, 'loaded', False):
                worker_state.loaded = True
                ready.wait(5)  # Both observe the same initially missing assignment.
            return bundle
        def worker(_):
            with self.app.app_context():
                try:
                    operation = db.session.get(SortDateOperation, operation_id)
                    result = apply_google_motherbrain_parking(operation, 'N401UP', 'A1')
                    db.session.commit()
                    self.assertEqual(SortDateParkingAssignment.query.count(), 1)
                    return result['status']
                finally:
                    db.session.remove()
        with patch.object(parking_plan.ParkingPlanOperationalStateBundle, 'load', loaded):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(worker, range(2)))
        self.assertEqual(sorted(results), ['applied', 'skipped'])
        self.assertEqual(self._assignment('N401UP').position_code, 'A01')
        self.assertEqual(SortDateParkingAssignment.query.count(), 1)

    def test_real_google_move_invalidates_stale_manual_snapshot_safely(self):
        self._add_tail('N401UP')
        row = self._park('N401UP', 'A01')
        db.session.commit()
        before = assignment_snapshot(row)
        self._apply('N401UP', 'B1')
        db.session.commit()
        with self.assertRaises(ParkingStateConflict):
            validate_parking_move_snapshot(self.operation, tail_number='N401UP',
                ramp_code='C', position_code='C01', lane_number=1, expected={
                    'enabled': True, 'source_location': before['location'],
                    'source_version': before['version'], 'target_tail': '', 'target_version': 'empty'})
        db.session.rollback()
        self.assertEqual(self._assignment('N401UP').position_code, 'B01')

    def test_outer_poll_rollback_restores_changed_parking_and_occupant(self):
        for tail, position in (('N401UP', 'A01'), ('N402UP', 'B01')):
            self._add_tail(tail)
            self._park(tail, position)
        db.session.commit()
        before = self.snapshot()
        self._apply('N401UP', 'B1')
        db.session.rollback()  # Lease loss/failing poll owns the outer rollback.
        self.assertEqual(self.snapshot(), before)


@unittest.skipUnless(URI, 'Requires disposable loopback PostgreSQL')
class GoogleParkingPollPostgresTest(unittest.TestCase):
    test_official_ranges_from_wrong_workbook_date_do_not_update_either_direction = polls.GoogleMotherBrainLivePollExecutionTest.test_official_ranges_from_wrong_workbook_date_do_not_update_either_direction
    NOW = polls.GoogleMotherBrainLivePollExecutionTest.NOW
    _enable = polls.GoogleMotherBrainLivePollExecutionTest._enable
    _ensure_operation = polls.GoogleMotherBrainLivePollExecutionTest._ensure_operation
    _inbound = staticmethod(polls.GoogleMotherBrainLivePollExecutionTest._inbound)
    _outbound = staticmethod(polls.GoogleMotherBrainLivePollExecutionTest._outbound)
    tearDown = polls.GoogleMotherBrainLivePollExecutionTest.tearDown
    test_complete_polls_and_real_move = polls.GoogleMotherBrainLivePollExecutionTest.test_ten_identical_complete_polls_do_not_update_parking_including_hot_and_spare
    test_lease_loss_restores_parking = polls.GoogleMotherBrainLivePollExecutionTest.test_lease_loss_rolls_back_real_parking_application

    def setUp(self):
        postgres_setup(self, polls, polls.GoogleMotherBrainLivePollExecutionTest.setUp)

    def test_stable_poll_validates_once_across_both_sheets_and_preserves_intermediate_alerts(self):
        from app.models import MotherBrainAlert, MotherBrainParkingRule
        from app.services.parking_rules import BLOCKED_PARKING_POSITION

        operation = self._ensure_operation()
        arrivals = [dict(self._inbound(4+i, str(1400+i), f'N{400+i}UP', origin='SDF'), S=f'E0{i+1}')
                    for i in range(3)]
        departures = [dict(self._outbound(4+i, str(1700+i), f'N{400+i}UP', destination='EWR'), S=f'E0{i+1}')
                      for i in range(3)]
        arrivals[2]['S'] = departures[2]['S'] = 'E3-B'  # Native promotion keeps a lone secondary in Slot 1.
        db.session.add(MotherBrainParkingRule(
            gateway_id=self.gateway.id, gateway_code='RFD', rule_category=BLOCKED_PARKING_POSITION,
            subject_type='position', subject_value='E09', ramp_code='E', rule_behavior='hard',
        ))

        def apply():
            result = missions.apply_google_motherbrain_live_rows(
                operation, inbound_rows=arrivals, outbound_rows=departures, now=self.NOW,
            )
            self.assertEqual((result['applied_count'], result['skipped_count']), (6, 0))
            db.session.commit()
            return result

        apply()
        with patch.object(parking, 'parking_physical_validation_context',
                          wraps=parking.parking_physical_validation_context) as validate:
            stable = apply()
        self.assertEqual(validate.call_count, 1)
        self.assertEqual(stable['outbound']['results'][2]['parking']['lane_number'], 1)

        arrivals[0]['S'] = 'E09'
        result = apply()
        blocked = 'E09 is blocked by Parking Rules.'
        self.assertIn(blocked, [c['message'] for c in result['inbound']['results'][0]['parking']['physical_validation']['conflicts']])
        self.assertNotIn(blocked, [c['message'] for c in result['outbound']['results'][0]['parking']['physical_validation']['conflicts']])
        self.assertFalse(MotherBrainAlert.query.filter_by(message=blocked).one().active)
        self.assertEqual(SortDateParkingAssignment.query.filter_by(tail_number='N400UP').one().position_code, 'E01')

    def test_committed_manual_move_between_rows_invalidates_placement_and_revision(self):
        operation = self._ensure_operation()
        rows = [dict(self._inbound(4+i, str(1400+i), f'N{400+i}UP', origin='SDF'), S=f'E0{i+1}')
                for i in range(3)]
        missions.apply_google_motherbrain_live_rows(operation, inbound_rows=rows, now=self.NOW)
        db.session.commit()
        operation_id = operation.id
        original = missions._apply_row_parking

        def manual_move():
            with self.app.app_context():
                current = db.session.get(SortDateOperation, operation_id)
                source, target = validate_parking_move_snapshot(
                    current, tail_number='N402UP', ramp_code='E', position_code='E08',
                    lane_number=1, expected={'enabled': False},
                )
                parking_plan.assign_tail_to_lane(current, 'N402UP', 'E', 'E08', 1,
                    source_assignment=source, target_assignment=target, note='Keep authorized manual note')
                db.session.commit()

        def apply_row(op, row, **kwargs):
            if row['sheet_row'] == 6:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(manual_move).result(timeout=10)
            return original(op, row, **kwargs)

        with patch.object(missions, '_apply_row_parking', apply_row):
            result = missions.apply_google_motherbrain_live_rows(operation, inbound_rows=rows, now=self.NOW)
        db.session.commit()
        self.assertEqual(result['applied_count'], 3)
        assignment = SortDateParkingAssignment.query.filter_by(tail_number='N402UP').one()
        self.assertEqual((assignment.position_code, assignment.note), ('E03', 'Keep authorized manual note'))

    def test_rolled_back_row_does_not_publish_its_validation_for_later_rows(self):
        operation = self._ensure_operation()
        rows = [dict(self._inbound(4+i, str(1400+i), f'N{400+i}UP', origin='SDF'), S=f'E0{i+1}')
                for i in range(3)]
        missions.apply_google_motherbrain_live_rows(operation, inbound_rows=rows, now=self.NOW)
        db.session.commit()
        original = missions._apply_row_parking
        rows[1]['S'] = 'E08'  # Third tail's slot still matches even if a rollback goes undetected.

        def fail_after_parking(op, row, **kwargs):
            result = original(op, row, **kwargs)
            if row['sheet_row'] == 5:
                raise parking_plan.ParkingPlanError('Synthetic savepoint rejection')
            return result

        with patch.object(missions, '_apply_row_parking', fail_after_parking), patch.object(
            parking, 'parking_physical_validation_context', wraps=parking.parking_physical_validation_context,
        ) as validate:
            result = missions.apply_google_motherbrain_live_rows(operation, inbound_rows=rows, now=self.NOW)
        db.session.commit()
        self.assertEqual([r['status'] for r in result['inbound']['results']], ['applied', 'skipped', 'applied'])
        self.assertEqual(validate.call_count, 3)
        self.assertEqual([r.position_code for r in SortDateParkingAssignment.query.order_by(
            SortDateParkingAssignment.tail_number)], ['E01', 'E02', 'E03'])

    def test_changed_inbound_estimate_rechecks_unchanged_secondary_slot(self):
        operation = self._ensure_operation()
        arrivals = [
            dict(self._inbound(4, '1400', 'N400UP', origin='SDF', status='DEP', operational='22:00'), S='E01'),
            dict(self._inbound(5, '1401', 'N401UP', origin='SDF', status='DEP', operational='02:30'), S='E01-B'),
        ]
        departures = [
            dict(self._outbound(4, '1700', 'N400UP', destination='EWR', planned='01:00'), S='E01'),
            dict(self._outbound(5, '1701', 'N401UP', destination='EWR', planned='03:00'), S='E01-B'),
        ]
        def apply():
            result = missions.apply_google_motherbrain_live_rows(
                operation, inbound_rows=arrivals, outbound_rows=departures, now=self.NOW,
            )
            self.assertEqual(result['applied_count'], 4)
            db.session.commit()
            return result['inbound']['results'][1]['parking']['physical_validation']['conflicts']

        apply()
        before = apply()
        arrivals[1]['U'] = '00:10'
        after = apply()
        self.assertNotIn('slot_2_timing_overlap', [c['reason'] for c in before])
        self.assertIn('slot_2_timing_overlap', [c['reason'] for c in after])
