from datetime import date, datetime, time, timedelta
from contextlib import nullcontext
import re
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from sqlalchemy import event, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    GatewaySortMatrix,
    MotherBrainGoogleLivePollState,
    SortDateMission,
    SortDateOperation,
    SortTimelineSettings,
    SortTimelineSortSetting,
    User,
)
from app.services.access_control import (
    backfill_default_gateway_node_roles,
    user_can_access_node,
)
from app.services.google_motherbrain_live_poll_execution import (
    GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_HEADER,
    GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION,
    execute_google_motherbrain_live_poll,
)
from app.services.google_motherbrain_live_poll_lease import (
    acquire_google_motherbrain_live_poll_lease,
    complete_google_motherbrain_live_poll_success,
    stage_google_motherbrain_live_poll_success,
)
from app.services.google_motherbrain_live_polling import (
    set_google_motherbrain_live_polling_enabled,
)
from app.services.google_rain_integration_mode import (
    NEO_ONLY,
    NEO_PRIMARY_GOOGLE_MIRROR,
    set_rain_integration_mode,
)
from app.services.google_rain_rollover_gate import gate_google_rain_rollover_rows
from app.services.operation_lifecycle import ensure_operational_sort_operations
from app.services.password_policy import set_user_password
from app.services.permission_rules import ensure_default_permission_rules


class GoogleMotherBrainLivePollExecutionTest(unittest.TestCase):
    NOW = datetime(2026, 6, 18, 22, 30)

    def setUp(self, file_database=False):
        self.temp = tempfile.TemporaryDirectory(prefix="neo-google-poll-") if file_database else None
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "google-live-poll-execution-test-secret",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": ("sqlite:///" + str(Path(self.temp.name, "poll.db"))) if self.temp else "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
                "DEFAULT_GATEWAY_TIMEZONE": "America/Chicago",
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        ensure_default_permission_rules()
        self.gateway = Gateway(code="RFD", name="NeoGateway", is_active=True)
        db.session.add(self.gateway)
        db.session.flush()
        self.settings = SortTimelineSettings(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
        )
        db.session.add(self.settings)
        db.session.add(
            GatewaySortMatrix(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                day_of_week="thursday",
                sort_name="night",
                is_active=True,
            )
        )
        self.sort_setting = SortTimelineSortSetting(
            timeline_settings=self.settings,
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_name="night",
            sort_window_start_local=time(14, 0),
            sort_window_end_local=time(5, 0),
            ops_window_start_local=time(20, 0),
            ops_window_end_local=time(3, 0),
            polling_start_local=time(18, 0),
            polling_end_local=time(4, 0),
            google_polling_start_local=time(18, 0),
            google_polling_end_local=time(4, 0),
        )
        db.session.add(self.sort_setting)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()
        if self.temp:
            self.temp.cleanup()

    def test_staged_mission_and_lease_completion_have_one_atomic_commit(self):
        self._enable()
        operation = self._ensure_operation()
        commits = []

        def staged(lease, now):
            self.assertEqual(SortDateMission.query.count(), 1)
            commits.clear()  # Acquisition/lifecycle precede the mutation transaction.
            return stage_google_motherbrain_live_poll_success(lease, now)

        def committed(_session):
            commits.append(True)

        event.listen(Session, 'after_commit', committed)
        try:
            with patch('app.services.google_motherbrain_live_poll_execution.stage_google_motherbrain_live_poll_success', side_effect=staged):
                result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
                    reader=lambda: {'inbound_rows': [self._inbound(4, '947', 'N947UP', origin='SDF')]})
        finally:
            event.remove(Session, 'after_commit', committed)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(len(commits), 1)
        self.assertEqual(SortDateMission.query.count(), 1)
        self.assertEqual(self._state(operation).lease_token, '')
        self.assertEqual(self._state(operation).last_success_at_utc, self.NOW)

    def test_lease_loss_rolls_back_real_parking_application(self):
        from app.models import SortDateParkingAssignment
        self._enable()
        operation = self._ensure_operation()
        row = self._inbound(4, '947', 'N947UP', origin='SDF')
        row['S'] = 'A1'
        rain = Mock()
        with patch('app.services.google_motherbrain_live_poll_execution.stage_google_motherbrain_live_poll_success',
                   return_value=False):
            result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
                reader=lambda: {'inbound_rows': [row]}, rain_reader=rain)
        self.assertEqual(result['status'], 'lease_lost')
        self.assertEqual(SortDateParkingAssignment.query.count(), 0)
        self.assertEqual(SortDateMission.query.count(), 0)
        rain.assert_not_called()

    def test_ten_identical_complete_polls_do_not_update_parking_including_hot_and_spare(self):
        from app.models import SortDateParkingAssignment
        from tests.test_google_parking_idempotency import sql_counts
        self._enable()
        inbound, outbound = [], []
        for index, position in enumerate(('A01', 'B01', 'C01', 'D01', 'E01', 'R01')):
            row = (self._inbound(index+4, str(1400+index), f'N{400+index}UP', origin='SDF',
                                status=('HOT', 'SPARE', '')[index]) if index < 3 else
                   self._outbound(index+4, str(1400+index), f'N{400+index}UP', destination='SDF'))
            row['S'] = position
            (inbound if index < 3 else outbound).append(row)
        def poll(index):
            result = execute_google_motherbrain_live_poll(self.gateway,
                now=self.NOW+timedelta(minutes=2*index),
                reader=lambda: {'inbound_rows': inbound, 'outbound_rows': outbound}, rain_reader=lambda: {})
            self.assertEqual(result['status'], 'success')
        def state():
            return {row.tail_number: (row.position_code, row.lane_number, row.assigned_at,
                    row.assigned_by_user_id, row.updated_at)
                    for row in SortDateParkingAssignment.query.all()}
        poll(0)
        before = state()
        with sql_counts() as counts:
            for index in range(1, 11):
                poll(index)
        self.assertEqual(counts['UPDATE', 'sort_date_parking_assignments'], 0)
        self.assertEqual(counts['INSERT', 'sort_date_parking_assignments'], 0)
        self.assertEqual(state(), before)
        inbound[0]['S'] = 'A02'
        with sql_counts() as counts:
            poll(11)
        self.assertEqual(counts['UPDATE', 'sort_date_parking_assignments'], 1)
        moved = state()
        self.assertEqual(moved['N400UP'][0], 'A02')
        self.assertEqual(moved['N401UP'], before['N401UP'])
        with sql_counts() as counts:
            poll(12)
        self.assertEqual(counts['UPDATE', 'sort_date_parking_assignments'], 0)
        self.assertEqual(state(), moved)

    def test_durable_new_owner_rejects_staged_old_poll_and_preserves_new_lease(self):
        # Only this interleaving needs truly independent physical connections.
        self.tearDown()
        self.setUp(file_database=True)
        self._enable()
        operation = self._ensure_operation()
        operation_id, sort_date = operation.id, operation.sort_date

        def interleaved_applier(_operation, **_kwargs):
            # A's ORM mutation is pending (unflushed); B commits via a separate
            # DB connection, not an in-process ownership flag or A's session.
            db.session.add(SortDateMission(sort_date_operation_id=operation_id,
                sort_date=sort_date, gateway_code='RFD', sort_name='night',
                mission_type='arrival', flight_number='STALE-A', mission_source='google_motherbrain',
                origin='SDF', destination='RFD', timezone='America/Chicago'))
            with db.engine.begin() as other:
                changed = other.execute(update(MotherBrainGoogleLivePollState).values(
                    lease_token='new-owner-B', last_attempt_at_utc=self.NOW + timedelta(minutes=1),
                    lease_expires_at_utc=self.NOW + timedelta(seconds=90)))
                self.assertEqual(changed.rowcount, 1)
            return {'applied_count': 1}

        rain = Mock()
        result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
            reader=lambda: {}, applier=interleaved_applier, rain_reader=rain)
        self.assertEqual(result, {'status': 'lease_lost', 'operation_id': operation_id})
        self.assertEqual(SortDateMission.query.count(), 0)
        state = self._state(operation)
        self.assertEqual(state.lease_token, 'new-owner-B')
        self.assertIsNone(state.last_success_at_utc)
        self.assertEqual(state.lease_expires_at_utc, self.NOW + timedelta(seconds=90))
        rain.assert_not_called()

    def test_commit_failure_rolls_back_real_applier_savepoints_and_lease_success(self):
        self._enable()
        operation = self._ensure_operation()
        operation_id = operation.id
        original_commit = db.session.commit

        def stage_then_fail(lease, now):
            staged = stage_google_motherbrain_live_poll_success(lease, now)
            # Fail only the atomic primary commit; failure bookkeeping may commit.
            commit_failure.start()
            return staged

        commit_calls = 0
        def fail_primary_commit():
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 1:
                raise OperationalError('COMMIT', {}, Exception('offline'))
            return original_commit()
        commit_failure = patch.object(db.session, 'commit', side_effect=fail_primary_commit)
        try:
            with patch('app.services.google_motherbrain_live_poll_execution.stage_google_motherbrain_live_poll_success', side_effect=stage_then_fail):
                result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
                    reader=lambda: {'inbound_rows': [self._inbound(4, '947', 'N947UP', origin='SDF')]})
        finally:
            commit_failure.stop()
        self.assertEqual(result, {'status': 'failed', 'operation_id': operation_id})
        self.assertEqual(SortDateMission.query.count(), 0)
        self.assertIsNone(self._state(operation).last_success_at_utc)

    def test_reader_error_survives_unavailable_failure_bookkeeping(self):
        self._assert_primary_failure('reader')

    def test_applier_error_survives_unavailable_failure_bookkeeping(self):
        self._assert_primary_failure('applier')

    def _assert_primary_failure(self, failure_at):
        self._enable()
        operation = self._ensure_operation()
        operation_id = operation.id
        down = False
        outage_sql = []

        def fail(*_args, **_kwargs):
            nonlocal down
            db.session.expire_all()
            down = True
            raise TimeoutError('original failure')

        def offline(_conn, _cursor, statement, *_args):
            if down:
                outage_sql.append(statement.lstrip().split()[0].upper())
                raise OperationalError('synthetic DB unavailable', {}, Exception('offline'))

        event.listen(db.engine, 'before_cursor_execute', offline)
        try:
            result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
                reader=fail if failure_at == 'reader' else lambda: {},
                applier=fail if failure_at == 'applier' else Mock())
        finally:
            event.remove(db.engine, 'before_cursor_execute', offline)
        self.assertEqual(result, {'status': 'failed', 'operation_id': operation_id})
        self.assertTrue(outage_sql)
        self.assertNotIn('SELECT', outage_sql)

    def test_rollback_failure_cannot_trigger_a_bookkeeping_commit(self):
        self._enable()
        operation_id = self._ensure_operation().id
        def reader():
            rollback_failure.start()
            raise TimeoutError('original failure')
        rollback_failure = patch.object(db.session, 'rollback', side_effect=RuntimeError('rollback unavailable'))
        try:
            with patch('app.services.google_motherbrain_live_poll_execution.complete_google_motherbrain_live_poll_failure') as bookkeeping:
                result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW, reader=reader)
            bookkeeping.assert_not_called()
        finally:
            rollback_failure.stop()
            db.session.rollback()
        self.assertEqual(result, {'status': 'failed', 'operation_id': operation_id})

    def test_all_rain_failures_leave_primary_success_durable(self):
        for failure_at in ('mode', 'reader', 'applier', 'commit'):
            with self.subTest(failure_at=failure_at):
                self._enable()
                operation = self._ensure_operation()
                operation_id = operation.id
                rain_reader = Mock(return_value=[])

                def fail(*_args, **_kwargs):
                    db.session.expire_all()
                    raise OperationalError('synthetic Rain failure', {}, Exception('offline'))

                target = ('app.services.google_motherbrain_live_poll_execution.operation_mode'
                          if failure_at == 'mode' else None)
                rain_apply = Mock(return_value={})
                if failure_at == 'reader':
                    rain_reader.side_effect = TimeoutError('Google timeout')
                if failure_at == 'applier':
                    def apply_fail(op, **_kwargs):
                        mission = SortDateMission.query.one()
                        mission.flight_number = 'RAIN-ROLLBACK'
                        db.session.flush()
                        fail()
                    rain_apply.side_effect = apply_fail
                if failure_at == 'commit':
                    def patch_commit(*_args, **_kwargs):
                        commit_failure.start()
                        return {}
                    rain_apply.side_effect = patch_commit
                commit_failure = patch.object(db.session, 'commit', side_effect=fail)
                try:
                    with patch(target, side_effect=fail) if target else nullcontext():
                        result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
                            reader=lambda: {'inbound_rows': [self._inbound(4, '947', 'N947UP', origin='SDF')]},
                            rain_reader=rain_reader, rain_applier=rain_apply)
                finally:
                    commit_failure.stop()
                self.assertEqual(result['status'], 'success')
                self.assertEqual(result['operation_id'], operation_id)
                self.assertEqual(result['rain_status'], 'failed')
                self.assertEqual(SortDateMission.query.one().flight_number, 'UPS0947')
                self.assertEqual(self._state(operation).last_success_at_utc, self.NOW)
                self.assertEqual(self._state(operation).lease_token, '')
                if target:
                    rain_reader.assert_not_called()
                MotherBrainGoogleLivePollState.query.delete()
                db.session.commit()

    def test_before_sort_window_does_not_read_or_lease(self):
        self._enable()
        reader = Mock()

        with patch(
            "app.services.google_motherbrain_live_poll_execution."
            "ensure_operational_sort_operations"
        ) as lifecycle:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=datetime(2026, 6, 18, 13, 59),
                reader=reader,
            )

        self.assertEqual(result["status"], "outside_window")
        lifecycle.assert_not_called()
        reader.assert_not_called()
        self.assertEqual(MotherBrainGoogleLivePollState.query.count(), 0)
        self.assertEqual(SortDateOperation.query.count(), 0)

    def test_sort_window_start_is_inclusive(self):
        self._enable()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=datetime(2026, 6, 18, 14, 0),
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        reader.assert_called_once_with()

    def test_sort_window_end_is_exclusive(self):
        self._enable()
        reader = Mock()

        with patch(
            "app.services.google_motherbrain_live_poll_execution."
            "ensure_operational_sort_operations"
        ) as lifecycle:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=datetime(2026, 6, 19, 5, 0),
                reader=reader,
            )

        self.assertEqual(result["status"], "outside_window")
        lifecycle.assert_not_called()
        reader.assert_not_called()
        self.assertEqual(MotherBrainGoogleLivePollState.query.count(), 0)

    def test_ambiguous_hours_or_unknown_zone_never_contact_google(self):
        self._enable()
        reader = Mock()
        for end_time, zone in ((time(14), "America/Chicago"), (time(5), "Unknown/Zone")):
            with self.subTest(end_time=end_time, zone=zone):
                self.sort_setting.sort_window_end_local = end_time
                db.session.commit()
                with patch.dict(self.app.config, DEFAULT_GATEWAY_TIMEZONE=zone):
                    result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW, reader=reader)
                self.assertEqual(result["status"], "outside_window")
        reader.assert_not_called()
        self.assertEqual(MotherBrainGoogleLivePollState.query.count(), 0)

    def test_missing_sort_window_bound_is_outside_window(self):
        self._enable()
        reader = Mock()

        for missing_field in (
            "sort_window_start_local",
            "sort_window_end_local",
        ):
            with self.subTest(missing_field=missing_field):
                self.sort_setting.sort_window_start_local = time(14, 0)
                self.sort_setting.sort_window_end_local = time(5, 0)
                setattr(self.sort_setting, missing_field, None)
                db.session.commit()

                result = execute_google_motherbrain_live_poll(
                    self.gateway,
                    now=self.NOW,
                    reader=reader,
                )

                self.assertEqual(result["status"], "outside_window")

        reader.assert_not_called()
        self.assertEqual(MotherBrainGoogleLivePollState.query.count(), 0)

    def test_api_and_google_windows_cannot_make_google_polling_eligible(self):
        self._enable()
        self.sort_setting.polling_start_local = time(14, 0)
        self.sort_setting.polling_end_local = time(5, 0)
        self.sort_setting.google_polling_start_local = time(14, 0)
        self.sort_setting.google_polling_end_local = time(5, 0)
        self.sort_setting.sort_window_start_local = time(23, 0)
        self.sort_setting.sort_window_end_local = time(1, 0)
        db.session.commit()
        reader = Mock()

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
        )

        self.assertEqual(result["status"], "outside_window")
        reader.assert_not_called()

    def test_existing_operation_uses_sort_window_despite_google_window(self):
        self._enable()
        self.sort_setting.sort_window_start_local = time(18, 0)
        self.sort_setting.sort_window_end_local = time(20, 0)
        self.sort_setting.google_polling_start_local = time(23, 0)
        self.sort_setting.google_polling_end_local = time(1, 0)
        operation = SortDateOperation(
            gateway_id=self.gateway.id,
            gateway_code=self.gateway.code,
            sort_name="night",
            sort_date=date(2026, 6, 18),
        )
        db.session.add(operation)
        db.session.commit()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=datetime(2026, 6, 18, 19, 0),
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["operation_id"], operation.id)
        reader.assert_called_once_with()

    def test_ops_window_does_not_restrict_google_polling(self):
        self._enable()
        self.sort_setting.ops_window_start_local = time(23, 0)
        self.sort_setting.ops_window_end_local = time(1, 0)
        db.session.commit()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        reader.assert_called_once_with()

    def test_disabled_polling_does_not_read_or_create_lease_state(self):
        reader = Mock()
        rain_reader = Mock()

        with patch(
            "app.services.google_motherbrain_live_poll_execution."
            "ensure_operational_sort_operations"
        ) as lifecycle:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=self.NOW,
                reader=reader,
                rain_reader=rain_reader,
            )

        self.assertEqual(result["status"], "disabled")
        lifecycle.assert_not_called()
        reader.assert_not_called()
        rain_reader.assert_not_called()
        self.assertEqual(MotherBrainGoogleLivePollState.query.count(), 0)
        self.assertEqual(SortDateOperation.query.count(), 0)

    def test_successful_poll_applies_live_rows_then_marks_lease_success(self):
        self._enable()
        reader = Mock(
            return_value={
                "inbound_rows": [
                    self._inbound(4, "947", "N947UP", origin="SDF", status="DEP")
                ],
                "outbound_rows": [],
            }
        )

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["applied_count"], 1)
        reader.assert_called_once_with()
        operation = db.session.get(SortDateOperation, result["operation_id"])
        self.assertEqual(operation.sort_date, date(2026, 6, 18))
        self.assertEqual(SortDateMission.query.count(), 1)
        state = self._state(operation)
        self.assertEqual(state.last_success_at_utc, self.NOW)
        self.assertEqual(state.lease_token, "")
        self.assertIsNone(state.last_error)

    def test_official_ranges_from_wrong_workbook_date_do_not_update_either_direction(self):
        from functools import partial
        from tests.test_google_motherbrain_sheets import (
            FakeClient, _LiveRangeSpreadsheet, reader_config, read_google_motherbrain_live_rows,
        )

        self._enable()
        operation = self._ensure_operation()
        existing = SortDateMission(
            sort_date_operation_id=operation.id, sort_date=operation.sort_date,
            gateway_code=operation.gateway_code, sort_name=operation.sort_name,
            mission_type="arrival", mission_source="master", flight_number="UPS0947",
            origin="SDF", destination="RFD", assigned_tail_number="N157UP", arrival_status="scheduled",
        )
        db.session.add(existing)
        db.session.commit()
        initial = SortDateMission.query.count()
        for index, header in enumerate(("06-17-2026", "", "invalid")):
            with self.subTest(header=header):
                sheet = _LiveRangeSpreadsheet({
                    "Inbound!H2": [[header]],
                    "Inbound!P4:W100": [["UPS0947", "N947UP", "SDF", "", "", "22:00", "", "DEP"]],
                    "Outbound!P4:Z100": [["UPS1000", "N100UP", "SDF", "", "01:00"]],
                })
                reader = partial(read_google_motherbrain_live_rows, reader_config(),
                                 client_factory=lambda creds: FakeClient(sheet))
                with patch("app.services.google_motherbrain_live_poll_execution.read_google_motherbrain_live_rows", reader):
                    result = execute_google_motherbrain_live_poll(
                        self.gateway, now=self.NOW + timedelta(minutes=3 * index), rain_reader=Mock(),
                    )
                self.assertEqual(result["status"], "failed")
                self.assertEqual(SortDateMission.query.count(), initial)
                self.assertEqual((existing.assigned_tail_number, existing.arrival_status), ("N157UP", "scheduled"))
                state = MotherBrainGoogleLivePollState.query.filter_by(
                    gateway_id=self.gateway.id, sort_date=operation.sort_date, sort_name="night",
                ).one()
                self.assertIsNone(state.last_success_at_utc)
                self.assertIn("invalid_date", state.last_error)
                self.assertEqual(len(sheet.batch_calls), 1)

        sheet = _LiveRangeSpreadsheet({
            "Inbound!H2": [[operation.sort_date.strftime("%m-%d-%Y")]],
            "Inbound!P4:W100": [["UPS0947", "N947UP", "SDF", "", "", "22:00", "", "DEP"]],
            "Outbound!P4:Z100": [["UPS1000", "N100UP", "SDF", "", "01:00"]],
        })
        reader = partial(read_google_motherbrain_live_rows, reader_config(),
                         client_factory=lambda creds: FakeClient(sheet))
        with patch("app.services.google_motherbrain_live_poll_execution.read_google_motherbrain_live_rows", reader):
            result = execute_google_motherbrain_live_poll(
                self.gateway, now=self.NOW + timedelta(minutes=9), rain_reader=lambda: [],
            )
        self.assertEqual((result["status"], result["applied_count"]), ("success", 2))
        self.assertEqual((existing.assigned_tail_number, existing.arrival_status), ("N947UP", "en_route"))
        self.assertIsNone(state.last_error)
        self.assertIsNotNone(state.last_success_at_utc)

    def test_poll_imports_only_source_cancellations_in_the_matching_physical_sort(self):
        self._enable()
        operation = self._ensure_operation()
        for flight in ("UPS0555", "UPS0753"):
            db.session.add(SortDateMission(
                sort_date_operation_id=operation.id, sort_date=operation.sort_date,
                gateway_code=operation.gateway_code, sort_name=operation.sort_name,
                mission_type="arrival", mission_source="master", flight_number=flight,
                origin="MSP", destination="RFD", arrival_status="scheduled",
            ))
        db.session.commit()
        rows = [
            {"source_sheet": "Inbound source", "sheet_row": 22, "P": "UPS0555", "W": "CNL",
             "source_scheduled_utc": datetime(2026, 6, 19, 3, 55)},
            {"source_sheet": "Inbound source", "sheet_row": 23, "P": "UPS0753", "W": "CNL",
             "source_scheduled_utc": datetime(2026, 6, 18, 3, 55)},
        ]
        result = execute_google_motherbrain_live_poll(
            self.gateway, now=self.NOW,
            reader=lambda: {"inbound_source_sort_date": operation.sort_date, "inbound_source_cancellations": rows},
            rain_reader=lambda: [],
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["applied_count"], 1)
        missions = {row.flight_number: row.arrival_status for row in SortDateMission.query.all()}
        self.assertEqual(missions, {"UPS0555": "cancelled", "UPS0753": "scheduled"})

    def test_successful_poll_applies_rain_in_separate_followup_transaction(self):
        self._enable()
        operation = self._ensure_operation()
        mission = SortDateMission(
            sort_date=operation.sort_date,
            gateway_code="RFD",
            sort_name="night",
            sort_date_operation_id=operation.id,
            mission_type="departure",
            mission_source="master",
            flight_number="UPS0910",
            origin="RFD",
            destination="LAX",
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 19, 2, 24),
            departure_status="scheduled",
        )
        db.session.add(mission)
        db.session.commit()
        stale_row = {
            "sheet_row": 4,
            "flight_number": "UPS0910",
            "destination": "LAX",
            "std": "2:24",
            "ramp_load_complete": "2:20",
            "crew_load_complete": "2:21",
            "block": "2:22",
            "no_return": "FALSE",
        }
        gate_google_rain_rollover_rows(
            operation,
            rows=(stale_row,),
            now=self.NOW,
        )
        db.session.commit()

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=Mock(return_value={"inbound_rows": [], "outbound_rows": []}),
            rain_reader=Mock(
                return_value=[
                    {
                        "sheet_row": 4,
                        "flight_number": "UPS0910",
                        "destination": "LAX",
                        "std": "2:24",
                        "ramp_load_complete": "2:22",
                        "crew_load_complete": "2:24",
                        "block": "2:29",
                        "no_return": "TRUE",
                    }
                ]
            ),
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["rain_status"], "success")
        self.assertEqual(result["rain_applied_count"], 1)
        self.assertEqual(mission.departure_status, "departed")
        self.assertEqual(mission.actual_block_out_source, "google_rain")

    def test_first_rain_observation_is_only_a_new_sort_baseline(self):
        self._enable()
        operation = self._ensure_operation()
        mission = SortDateMission(
            sort_date=operation.sort_date,
            gateway_code="RFD",
            sort_name="night",
            sort_date_operation_id=operation.id,
            mission_type="departure",
            mission_source="master",
            flight_number="UPS0910",
            origin="RFD",
            destination="LAX",
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 6, 19, 2, 24),
            departure_status="scheduled",
        )
        db.session.add(mission)
        db.session.commit()

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=Mock(return_value={"inbound_rows": [], "outbound_rows": []}),
            rain_reader=Mock(
                return_value=[
                    {
                        "sheet_row": 4,
                        "flight_number": "UPS0910",
                        "destination": "LAX",
                        "std": "2:24",
                        "ramp_load_complete": "2:22",
                        "crew_load_complete": "2:24",
                        "block": "2:29",
                        "no_return": "TRUE",
                    }
                ]
            ),
        )

        self.assertEqual(result["rain_status"], "success")
        self.assertEqual(result["rain_applied_count"], 0)
        self.assertEqual(mission.departure_status, "scheduled")
        self.assertIsNone(mission.ramp_load_completed_at_utc)
        self.assertIsNone(mission.crew_load_completed_at_utc)
        self.assertIsNone(mission.actual_block_out_datetime_utc)

    def test_rain_read_failure_does_not_break_successful_motherbrain_poll(self):
        self._enable()
        reader = Mock(
            return_value={
                "inbound_rows": [
                    self._inbound(4, "947", "N947UP", origin="SDF", status="DEP")
                ],
                "outbound_rows": [],
            }
        )

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
            rain_reader=Mock(side_effect=RuntimeError("Rain unavailable")),
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["rain_status"], "failed")
        self.assertEqual(SortDateMission.query.count(), 1)
        state = self._state(db.session.get(SortDateOperation, result["operation_id"]))
        self.assertEqual(state.last_success_at_utc, self.NOW)
        self.assertIsNone(state.last_error)

    def test_neo_primary_mirror_skips_rain_read_but_keeps_primary_poll(self):
        self._assert_neo_authoritative_mode_skips_rain(
            NEO_PRIMARY_GOOGLE_MIRROR
        )

    def test_neo_only_skips_rain_read_but_keeps_primary_poll(self):
        self._assert_neo_authoritative_mode_skips_rain(NEO_ONLY)

    def test_successful_poll_applies_formatted_google_datetime_rows(self):
        self._enable()
        reader = Mock(
            return_value={
                "inbound_rows": [
                    self._inbound(
                        4,
                        "947",
                        "N947UP",
                        origin="SDF",
                        status="DEP",
                        planned="6/18 22:20",
                        operational="6/19 0:04",
                    )
                ],
                "outbound_rows": [
                    self._outbound(
                        4,
                        "755",
                        "N755UP",
                        destination="SDF",
                        planned="6/18 23:20",
                        operational="6/19 3:38",
                    )
                ],
            }
        )

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["applied_count"], 2)
        self.assertEqual(result["skipped_count"], 0)
        self.assertEqual(SortDateMission.query.count(), 2)

    def test_future_formatted_block_out_remains_scheduled_at_poll_time(self):
        self._enable()
        db.session.add(
            GatewaySortMatrix(
                gateway_id=self.gateway.id,
                gateway_code=self.gateway.code,
                day_of_week="monday",
                sort_name="night",
                is_active=True,
            )
        )
        db.session.commit()
        poll_now = datetime(
            2026,
            8,
            10,
            22,
            10,
            tzinfo=ZoneInfo("America/Chicago"),
        )
        reader = Mock(
            return_value={
                "inbound_rows": [],
                "outbound_rows": [
                    self._outbound(
                        4,
                        "755",
                        "N755UP",
                        destination="SDF",
                        planned="8/11 02:25",
                        operational="8/11 02:39",
                    )
                ],
            }
        )

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=poll_now,
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["applied_count"], 1)
        mission = SortDateMission.query.filter_by(flight_number="UPS0755").one()
        self.assertEqual(mission.sort_date, date(2026, 8, 10))
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 8, 11, 2, 25))
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        self.assertEqual(mission.actual_block_out_source, "unknown")
        self.assertEqual(mission.departure_status, "scheduled")

    def test_cross_midnight_poll_uses_previous_operational_sort_date(self):
        self._enable()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=datetime(2026, 6, 19, 0, 30),
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            db.session.get(SortDateOperation, result["operation_id"]).sort_date,
            date(2026, 6, 18),
        )

    def test_lease_not_due_and_in_progress_are_propagated_without_google_read(self):
        self._enable()
        operation = self._ensure_operation()
        active = acquire_google_motherbrain_live_poll_lease(operation, now=self.NOW)
        reader = Mock()

        in_progress = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
        )
        self.assertEqual(in_progress["status"], "in_progress")
        reader.assert_not_called()

        self.assertTrue(complete_google_motherbrain_live_poll_success(active.lease, self.NOW))
        not_due = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW + timedelta(seconds=10),
            reader=reader,
        )
        self.assertEqual(not_due["status"], "not_due")
        reader.assert_not_called()

    def test_in_progress_peek_exits_before_lifecycle_or_commit(self):
        self._enable()
        operation = self._ensure_operation()
        acquire_google_motherbrain_live_poll_lease(operation, now=self.NOW)

        result, statements, commits = self._execute_with_sql_counts(
            now=self.NOW + timedelta(seconds=10),
        )

        self.assertEqual(result["status"], "in_progress")
        self.assertEqual(commits, 0)
        self.assertTrue(all(statement == "SELECT" for statement in statements))
        self.assertLessEqual(statements.count("SELECT"), 4)

    def test_not_due_peek_exits_before_lifecycle_or_commit(self):
        self._enable()
        operation = self._ensure_operation()
        acquired = acquire_google_motherbrain_live_poll_lease(
            operation,
            now=self.NOW,
        )
        complete_google_motherbrain_live_poll_success(acquired.lease, now=self.NOW)

        result, statements, commits = self._execute_with_sql_counts(
            now=self.NOW + timedelta(seconds=10),
        )

        self.assertEqual(result["status"], "not_due")
        self.assertEqual(commits, 0)
        self.assertTrue(all(statement == "SELECT" for statement in statements))
        self.assertLessEqual(statements.count("SELECT"), 4)

    def test_no_state_continues_through_lifecycle_and_authoritative_acquisition(self):
        self._enable()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        with patch(
            "app.services.google_motherbrain_live_poll_execution."
            "ensure_operational_sort_operations",
            wraps=ensure_operational_sort_operations,
        ) as lifecycle, patch(
            "app.services.google_motherbrain_live_poll_execution."
            "acquire_google_motherbrain_live_poll_lease",
            wraps=acquire_google_motherbrain_live_poll_lease,
        ) as acquire:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=self.NOW,
                reader=reader,
            )

        self.assertEqual(result["status"], "success")
        lifecycle.assert_called_once()
        acquire.assert_called_once()
        reader.assert_called_once_with()
        self.assertEqual(SortDateOperation.query.count(), 1)
        self.assertEqual(MotherBrainGoogleLivePollState.query.count(), 1)

    def test_due_peek_still_uses_authoritative_lease_acquisition(self):
        self._enable()
        operation = self._ensure_operation()
        db.session.add(
            MotherBrainGoogleLivePollState(
                gateway_id=self.gateway.id,
                sort_name="night",
                sort_date=operation.sort_date,
                last_attempt_at_utc=self.NOW - timedelta(minutes=2),
            )
        )
        db.session.commit()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        with patch(
            "app.services.google_motherbrain_live_poll_execution."
            "acquire_google_motherbrain_live_poll_lease",
            wraps=acquire_google_motherbrain_live_poll_lease,
        ) as acquire:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=self.NOW,
                reader=reader,
            )

        self.assertEqual(result["status"], "success")
        acquire.assert_called_once_with(operation, now=self.NOW)
        reader.assert_called_once_with()

    def test_due_path_reuses_preflight_timeline_and_matrix_facts(self):
        self._enable()
        reader = Mock(return_value={"inbound_rows": [], "outbound_rows": []})

        with patch(
            "app.services.operation_lifecycle._sort_settings_for_gateway"
        ) as load_sort_settings, patch(
            "app.services.operation_lifecycle.active_sorts_for_gateway_date",
            return_value=[],
        ) as load_active_sorts:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=self.NOW,
                reader=reader,
            )

        self.assertEqual(result["status"], "success")
        load_sort_settings.assert_not_called()
        load_active_sorts.assert_called_once_with(
            self.gateway,
            self.NOW.date() - timedelta(days=1),
        )

    def test_fetch_or_application_failure_rolls_back_and_marks_failure(self):
        self._enable()

        def failing_applier(*_args, **_kwargs):
            db.session.add(
                SortDateMission(
                    sort_date=date(2026, 6, 18),
                    gateway_code="RFD",
                    sort_name="night",
                    mission_type="arrival",
                    mission_source="google_motherbrain",
                    flight_number="ROLLBACK",
                )
            )
            raise RuntimeError("application failed")

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=lambda: {"inbound_rows": [], "outbound_rows": []},
            applier=failing_applier,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(SortDateMission.query.filter_by(flight_number="ROLLBACK").count(), 0)
        state = self._state(db.session.get(SortDateOperation, result["operation_id"]))
        self.assertEqual(state.last_error, "RuntimeError")
        self.assertIsNone(state.last_success_at_utc)
        self.assertEqual(state.lease_token, "")

    def test_reader_failure_records_safe_failure_without_creating_missions(self):
        self._enable()

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=Mock(side_effect=RuntimeError("reader failed")),
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(SortDateMission.query.count(), 0)
        state = self._state(db.session.get(SortDateOperation, result["operation_id"]))
        self.assertEqual(state.last_error, "RuntimeError")
        self.assertEqual(state.lease_token, "")

    def test_structured_reader_failure_preserves_diagnostics_and_releases_lease(self):
        import json
        from app.services.google_motherbrain_sheets import GoogleMotherBrainReaderError
        self._enable()
        result = execute_google_motherbrain_live_poll(self.gateway, now=self.NOW,
            reader=Mock(side_effect=GoogleMotherBrainReaderError('google_timeout', 'SECRET',
                stage='read_live_ranges')))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(SortDateMission.query.count(), 0)
        state = self._state(db.session.get(SortDateOperation, result['operation_id']))
        self.assertEqual(json.loads(state.last_error), dict(code='google_timeout',
            stage='read_live_ranges', provider_status=None))
        self.assertNotIn('SECRET', state.last_error)
        self.assertEqual(state.lease_token, '')

    def test_malformed_row_and_outbound_canx_do_not_block_valid_work(self):
        self._enable()
        reader = Mock(
            return_value={
                "inbound_rows": [
                    self._inbound(4, "", "NINVALID", origin="SDF"),
                    self._inbound(5, "948", "N948UP", origin="ONT"),
                ],
                "outbound_rows": [
                    self._outbound(4, "1000", "N100UP", destination="CANX")
                ],
            }
        )

        result = execute_google_motherbrain_live_poll(
            self.gateway,
            now=self.NOW,
            reader=reader,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(result["skipped_count"], 2)
        self.assertEqual(SortDateMission.query.count(), 1)
        self.assertEqual(SortDateMission.query.one().flight_number, "UPS0948")

    def test_endpoint_uses_server_resolved_current_operation_and_csrf(self):
        self._enable()
        self.app.config["CSRF_PROTECT_TESTING"] = True
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.NOW
        user = User(username="live-poll-executor", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="grandmaster")
        historical = SortDateOperation(
            gateway_id=self.gateway.id,
            sort_date=date(2026, 6, 1),
            gateway_code="RFD",
            sort_name="night",
        )
        db.session.add(historical)
        db.session.commit()
        client = self.app.test_client()
        login_page = client.get("/login")
        token = self._csrf_token(login_page)
        client.post(
            "/login",
            data={
                "username": user.username,
                "password": "TestPassword123!",
                "csrf_token": token,
            },
        )
        page = client.get("/rfd")
        csrf_token = self._csrf_token(page)

        missing = client.post("/motherbrain/google-live-poll/execute")
        with patch(
            "app.services.google_motherbrain_live_poll_execution.read_google_motherbrain_live_rows",
            return_value={"inbound_rows": [], "outbound_rows": []},
        ):
            accepted = client.post(
                "/motherbrain/google-live-poll/execute",
                headers={
                    "X-CSRF-Token": csrf_token,
                    GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_HEADER: (
                        GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION
                    ),
                },
            )

        self.assertEqual(missing.status_code, 400)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.get_json()["status"], "success")
        self.assertTrue(accepted.get_json()["continue_heartbeat"])
        self.assertNotEqual(accepted.get_json()["operation_id"], historical.id)

    def test_shared_heartbeat_renders_once_on_active_operational_pages_only(self):
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.NOW
        self._enable()
        user = User(username="operational-heartbeat-render", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="grandmaster")
        db.session.commit()

        client = self.app.test_client()
        self._login(client, user)
        operation = self._ensure_operation()
        db.session.commit()
        for path in (
            f"/motherbrain/parking-plan/{operation.id}",
            "/neoscorpion/fuel-dispatch",
            "/neoermac/view-outbound",
        ):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.data.count(b"data-google-live-poll-heartbeat"),
                    1,
                )
                self.assertIn(
                    f'data-client-version="{GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION}"'.encode(),
                    response.data,
                )
                close = datetime(2026, 6, 19, 5, tzinfo=ZoneInfo("America/Chicago"))
                self.assertIn(f'data-sort-end-ms="{int(close.timestamp() * 1000)}"', response.text)

        operation.sort_date = self.NOW.replace(day=11).date()
        db.session.commit()
        history = client.get(f"/motherbrain/parking-plan/{operation.id}")
        self.assertEqual(history.status_code, 200)
        self.assertNotIn(b"data-google-live-poll-heartbeat", history.data)
        self.assertNotIn(b'name="physical-sort-windows"', history.data)

        with patch("app.services.google_motherbrain_live_poll_execution.google_motherbrain_live_poll_preflight") as preflight:
            for path in ("/portal", "/rfd", "/motherbrain", "/neoermac", "/neosektor", "/neoscorpion"):
                with self.subTest(path=path):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn(b"data-google-live-poll-heartbeat", response.data)
                    self.assertNotIn(b'name="physical-sort-windows"', response.data)
            preflight.assert_not_called()

    def test_disabled_and_outside_window_pages_do_not_start_heartbeat(self):
        user = User(username="idle-heartbeat-render", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="grandmaster")
        db.session.commit()
        client = self.app.test_client()
        self._login(client, user)

        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.NOW
        disabled = client.get("/neoscorpion/fuel-dispatch")
        self.assertNotIn(b"data-google-live-poll-heartbeat", disabled.data)

        self._enable()
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime(
            2026,
            6,
            18,
            13,
            59,
        )
        outside = client.get("/neoscorpion/fuel-dispatch")
        self.assertNotIn(b"data-google-live-poll-heartbeat", outside.data)

    def test_terminal_status_stops_new_client_and_legacy_client_is_retired(self):
        user = User(username="stale-heartbeat-client", role="grandmaster")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="grandmaster")
        db.session.commit()
        client = self.app.test_client()
        self._login(client, user)

        with patch(
            "app.neomotherbrain.routes.execute_google_motherbrain_live_poll"
        ) as execute:
            legacy = client.post(
                "/motherbrain/google-live-poll/execute",
                headers={"X-CSRF-Token": "legacy-page-token"},
            )
        self.assertEqual(legacy.status_code, 410)
        self.assertEqual(legacy.get_json()["status"], "stale_client")
        self.assertFalse(legacy.get_json()["continue_heartbeat"])
        execute.assert_not_called()

        current = client.post(
            "/motherbrain/google-live-poll/execute",
            headers={
                GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_HEADER: (
                    GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION
                ),
            },
        )
        self.assertEqual(current.status_code, 200)
        self.assertEqual(current.get_json()["status"], "disabled")
        self.assertFalse(current.get_json()["continue_heartbeat"])

    def test_gateway_node_users_can_trigger_without_motherbrain_operator_role(self):
        self.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = self.NOW
        user = User(username="operational-live-poll-user", role="watcher")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        backfill_default_gateway_node_roles(user, role="watcher")
        db.session.commit()

        for node_code in ("ermac", "sektor", "scorpion"):
            with self.subTest(node_code=node_code):
                self.assertTrue(
                    user_can_access_node(user, self.gateway.code, node_code)
                )
                self.assertFalse(
                    user_can_access_node(
                        user,
                        self.gateway.code,
                        "motherbrain",
                        minimum_role="operator",
                    )
                )

        client = self.app.test_client()
        self._login(client, user)
        response = client.post("/motherbrain/google-live-poll/execute")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "disabled")

    def test_endpoint_rejects_unauthenticated_and_gateway_denied_requests(self):
        endpoint = "/motherbrain/google-live-poll/execute"
        self.assertEqual(self.app.test_client().post(endpoint).status_code, 401)

        user = User(username="no-gateway-live-poll-user", role="watcher")
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.commit()
        client = self.app.test_client()
        self._login(client, user)

        response = client.post(endpoint)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["status"], "access_denied")

    def _enable(self):
        set_google_motherbrain_live_polling_enabled(self.gateway, "night", True)
        db.session.commit()

    def _ensure_operation(self):
        return ensure_operational_sort_operations(self.gateway, now=self.NOW)["eligible"][0][
            "operation"
        ]

    def _assert_neo_authoritative_mode_skips_rain(self, mode):
        self._enable()
        set_rain_integration_mode(self.gateway, "night", mode)
        # Both native modes skip the Rain reader, applier and rollover state.
        from app.services.neorain_fuel_authority import set_rain_fuel_data_source
        set_rain_fuel_data_source(self.gateway, "night", "neo")
        db.session.commit()
        primary_reader = Mock(
            return_value={"inbound_rows": [], "outbound_rows": []}
        )
        rain_reader = Mock(return_value=[])
        rain_applier = Mock(return_value={'applied_count': 0, 'skipped_count': 0})

        with patch(
            "app.services.google_motherbrain_live_poll_execution."
            "gate_google_rain_rollover_rows",
            return_value={'rows': [], 'status': 'empty', 'baseline_count': 0, 'released_count': 0},
        ) as rollover_gate:
            result = execute_google_motherbrain_live_poll(
                self.gateway,
                now=self.NOW,
                reader=primary_reader,
                rain_reader=rain_reader,
                rain_applier=rain_applier,
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["rain_status"], "skipped_neo_authoritative")
        self.assertEqual(result["rain_mode"], mode)
        primary_reader.assert_called_once_with()
        rain_reader.assert_not_called()
        rain_applier.assert_not_called()
        rollover_gate.assert_not_called()

    def _state(self, operation):
        return MotherBrainGoogleLivePollState.query.filter_by(
            gateway_id=self.gateway.id,
            sort_name="night",
            sort_date=operation.sort_date,
        ).one()

    def _execute_with_sql_counts(self, *, now):
        statements = []
        commits = []
        db.session.refresh(self.gateway)

        def capture_statement(_conn, _cursor, statement, *_args):
            statements.append(statement.lstrip().split(None, 1)[0].upper())

        def capture_commit(_session):
            commits.append(True)

        reader = Mock()
        event.listen(db.engine, "before_cursor_execute", capture_statement)
        event.listen(Session, "after_commit", capture_commit)
        try:
            with patch(
                "app.services.google_motherbrain_live_poll_execution."
                "ensure_operational_sort_operations"
            ) as lifecycle, patch(
                "app.services.google_motherbrain_live_poll_execution."
                "acquire_google_motherbrain_live_poll_lease"
            ) as acquire:
                result = execute_google_motherbrain_live_poll(
                    self.gateway,
                    now=now,
                    reader=reader,
                )
        finally:
            event.remove(db.engine, "before_cursor_execute", capture_statement)
            event.remove(Session, "after_commit", capture_commit)

        lifecycle.assert_not_called()
        acquire.assert_not_called()
        reader.assert_not_called()
        return result, statements, len(commits)

    @staticmethod
    def _login(client, user):
        response = client.post(
            "/login",
            data={"username": user.username, "password": "TestPassword123!"},
        )
        if response.status_code != 302:
            raise AssertionError("Expected login to succeed.")

    @staticmethod
    def _inbound(
        row,
        flight,
        tail,
        *,
        origin,
        status="",
        planned="22:45",
        operational="",
    ):
        return {
            "source_sheet": "Inbound",
            "sheet_row": row,
            "P": flight,
            "Q": tail,
            "R": origin,
            "S": "",
            "T": planned,
            "U": operational,
            "W": status,
        }

    @staticmethod
    def _outbound(
        row,
        flight,
        tail,
        *,
        destination,
        planned="01:20",
        operational="",
    ):
        return {
            "source_sheet": "Outbound",
            "sheet_row": row,
            "P": flight,
            "Q": tail,
            "R": destination,
            "S": "",
            "T": planned,
            "U": operational,
            "W": "",
            "X": "",
            "Y": "",
            "Z": "",
        }

    @staticmethod
    def _csrf_token(response):
        match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
        if match is None:
            raise AssertionError("Expected CSRF token in response.")
        return match.group(1).decode()


if __name__ == "__main__":
    unittest.main()
