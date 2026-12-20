"""Real slot receipts, restart, concurrency, authorities and report ownership."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from app.extensions import db
from app.models import Gateway, MotherBrainGoogleIntegrationSetting as Setting, NeoRainReportEntry, SortDateOperation
from app.services import google_ramp_staffing as ramp
from app.services.neorain_daily_briefing import briefing_context
from app.services.neorain_reports import resolved_report_fields
from tests import test_neorain_overrides_postgres as fixture
from tests.test_neorain_sort_refresh import configure_sort_window


class SourceTest(TestCase):
    def test_exact_range_and_http_call_count(self):
        client = Mock()
        client.http_client.values_get.return_value = {"values": [[0]]}
        from flask import Flask
        with Flask(__name__).app_context(), patch.object(ramp, "_configured_reader_inputs", return_value=({}, "")), \
                patch.object(ramp, "_create_gspread_client", return_value=client):
            self.assertEqual(ramp.read_cell(lambda: True), 0)
            self.assertEqual(ramp.read_cell(lambda: True, payroll=True), 0)
            with self.assertRaises(ValueError):
                ramp.read_cell(lambda: False)
        self.assertEqual([call.args for call in client.http_client.values_get.call_args_list], [
            ("1geZ6x1fJUPu7cDF9LDlFmX6FhwE25NqrXkqe5Ire-qM", "'Display'!P23"),
            ("1ZSJbPrfv_EwkpmFmNuSgvK_RE6gp8yzR2iqn-xgnjeo", "'STATS'!J3"),
        ])
        for call in client.http_client.values_get.call_args_list:
            self.assertEqual(call.kwargs["params"], {"valueRenderOption": "UNFORMATTED_VALUE"})

    def test_dst(self):
        for day, count in ((date(2026, 3, 8), 2), (date(2026, 11, 1), 3)):
            slots = list(ramp.slots(day))
            self.assertEqual(len(set(slots)), count)
            if day.month == 11:
                first = slots[1]
                self.assertEqual(first.astimezone(ramp.CENTRAL).fold, 0)
                self.assertNotIn(first + timedelta(hours=1), slots)
            self.assertEqual(len({slot.astimezone(ramp.CENTRAL).strftime('%H:%M') for slot in slots}), count)


@skipUnless(fixture.URI, "Requires disposable loopback PostgreSQL")
class RampStaffingTest(TestCase):
    def setUp(self):
        f = fixture.RainOverridePostgresTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.app, self.gateway, self.op = f.app, f.gateway, f.operation
        self.actor_id, self.gid = f.actor.id, f.gateway.id
        self.night, _ = configure_sort_window(self.gateway, self.op.sort_date)
        self.app.config["GOOGLE_MOTHERBRAIN_READER_ENABLED"] = True
        self.slots = list(ramp.slots(self.op.sort_date + timedelta(days=1)))
        ramp.set_reads(self.gateway, "1", self.actor_id)
        self.setting = Setting.query.filter_by(gateway_id=self.gid, sort_name="night").one()
        self.setting.live_polling_enabled = True
        self.setting.updated_at = self.slots[0].replace(tzinfo=None) - timedelta(hours=1)
        db.session.commit()

    def legacy_combined(self, operation, value):
        db.session.add(NeoRainReportEntry(gateway_id=self.gid, sort_date_operation_id=operation.id,
            sort_name=operation.sort_name, sort_date=operation.sort_date,
            field_name="ramp_actual_working", data_source="manual", value=value))
        db.session.commit()

    def acquire(self, at, reader):
        ramp.acquire(self.gid, clock=lambda: at, reader=reader)

    def test_interrupted_claim_expires_without_another_read_or_a_fabricated_result(self):
        slot = self.slots[0]
        reader = Mock(side_effect=SystemExit)
        with self.assertRaises(SystemExit):
            self.acquire(slot, reader)
        db.session.remove()
        self.acquire(slot + timedelta(seconds=20), reader)
        reader.assert_called_once()
        operation = SortDateOperation.query.filter_by(gateway_id=self.gid).one()
        self.assertIn("awaiting", ramp.projection(operation, authorized=True, now=slot)["source"])
        missed = ramp.projection(operation, authorized=True, now=slot + timedelta(minutes=1))
        self.assertIn("missed", missed["source"])
        self.assertIsNone(missed["value"])
        self.assertEqual(operation.ramp_staffing_observation["status"], "pending")

    def test_slots_failures_zero_restart_shared_projections_and_history(self):
        self.assertEqual([s.astimezone(ramp.CENTRAL).strftime("%H:%M") for s in self.slots],
                         ["00:30", "01:30", "02:30"])
        responses = [0, "", 338]
        reader = Mock(side_effect=responses)
        for i, slot in enumerate(self.slots):
            self.acquire(slot - timedelta(minutes=1), reader)
            naive = slot.replace(tzinfo=None)
            self.assertEqual(ramp.deadlines(self.gid, naive - timedelta(minutes=2), naive).get("ramp_staffing"), naive)
            self.acquire(slot, reader)
            db.session.remove()
            self.acquire(slot + timedelta(seconds=9), reader)
            self.assertIsNone(ramp.deadlines(self.gid, naive, naive).get("ramp_staffing"))
            row = SortDateOperation.query.filter_by(gateway_id=self.gid).one()
            receipt = row.ramp_staffing_observation
            self.assertEqual(receipt["attempts"], i+1)
            self.assertEqual(reader.call_count, i+1)
            if i < 2:
                self.assertEqual(receipt["value"], 0)
                self.assertEqual(receipt["status"], ["valid", "missing"][i])
                if i:
                    self.assertIn("stale", ramp.projection(row, authorized=True, now=slot)["source"])
        self.acquire(slot + timedelta(minutes=15), reader)
        self.assertEqual(reader.call_count, 3)
        self.assertIn("final", ramp.projection(row, authorized=True, now=slot+timedelta(hours=6))["source"])
        with patch("app.services.neorain_reports.snapshot_current_google", return_value="fixture"):
            self.assertIsNone(resolved_report_fields(row, current=True)[0]["ramp_actual_working"]["value"])
        fields = briefing_context(row)["fields"]
        self.assertIsNone(fields["briefing_ramp_staffing_actual"]["value"])
        self.assertEqual(fields["load_unload_actual_worked"]["value"], "338")
        self.assertIsNone(fields["briefing_ramp_staffing_planned"]["value"])
        self.legacy_combined(row, "18")
        self.assertEqual(briefing_context(row)["fields"]["briefing_ramp_staffing_actual"]["value"], "18")
        self.assertEqual(resolved_report_fields(row)[0]["ramp_actual_working"]["value"], "18")
        following = SortDateOperation(gateway_id=self.gid, gateway_code="RFD",sort_name="night",
                                      sort_date=row.sort_date+timedelta(days=1))
        self.assertIsNone(ramp.projection(following, authorized=True)["value"])

    def new_night(self, weeks, created_offset):
        from app.services.sort_date_operations import create_sort_date_operation
        day = self.op.sort_date + timedelta(weeks=weeks)
        opening = datetime.combine(day, time(21), ramp.CENTRAL).astimezone(ramp.UTC)
        operation = create_sort_date_operation(day, "RFD", "night")
        operation.generated_at_utc = (opening + created_offset).replace(tzinfo=None)
        db.session.add(operation)
        db.session.commit()
        return operation, opening

    def test_creation_deferral_four_acquisitions_and_no_old_slots(self):
        op, opening = self.new_night(1, -timedelta(hours=2))
        payroll, worked = Mock(return_value=473), Mock(return_value=338)
        before = opening - timedelta(seconds=30)
        self.assertEqual(ramp.deadlines(self.gid, before.replace(tzinfo=None), opening.replace(tzinfo=None)),
                         {"load_unload_payroll": opening.replace(tzinfo=None)})
        ramp.acquire(self.gid, payroll=True, clock=lambda: before, reader=payroll)
        payroll.assert_not_called()
        for _ in range(2):
            ramp.acquire(self.gid, payroll=True, clock=lambda: opening, reader=payroll)
            db.session.expire_all()
        midnight = opening + timedelta(hours=3)
        for minute in range(0, 196, 15):
            at = midnight + timedelta(minutes=minute)
            self.acquire(at, worked)
            ramp.acquire(self.gid, payroll=True, clock=lambda: at, reader=payroll)
        payroll.assert_called_once_with()
        self.assertEqual(worked.call_count, 3)
        self.assertEqual(op.ramp_staffing_observation["attempts"], 3)
        self.assertEqual(op.ramp_staffing_observation["payroll"]["attempts"], 1)
        self.assertEqual(op.ramp_staffing_observation["payroll"]["observed_at"], opening.isoformat())
        projected = briefing_context(op)["fields"]
        self.assertEqual(projected["load_unload_on_payroll"]["value"], "473")
        self.assertEqual(projected["load_unload_actual_worked"]["value"], "338")
        self.assertIsNone(projected["ramp_actual_payroll"]["value"])

    def test_concurrent_creation_time_payroll_and_worked_claims_merge(self):
        op, opening = self.new_night(1, timedelta(hours=3, minutes=30))
        at = opening + timedelta(hours=3, minutes=30)
        started, release = Event(), Event()
        def read_payroll():
            started.set()
            self.assertTrue(release.wait(8))
            return 0
        def worker():
            with self.app.app_context():
                ramp.acquire(self.gid, payroll=True, clock=lambda: at, reader=read_payroll)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(worker)
            try:
                self.assertTrue(started.wait(8))
                duplicate = Mock()
                ramp.acquire(self.gid, payroll=True, clock=lambda: at, reader=duplicate)
                duplicate.assert_not_called()
                self.acquire(at, lambda: 338)
            finally:
                release.set()
            future.result(timeout=8)
        db.session.refresh(op)
        self.assertEqual((op.ramp_staffing_observation["value"], op.ramp_staffing_observation["payroll"]["value"]),
                         (338, 0))

    def test_payroll_dispatch_and_result_obey_the_shared_switch(self):
        op, opening = self.new_night(1, timedelta())
        reader = Mock()
        self.app.config["GOOGLE_MOTHERBRAIN_READER_ENABLED"] = False
        ramp.acquire(self.gid, payroll=True, clock=lambda: opening, reader=reader)
        reader.assert_not_called()
        self.app.config["GOOGLE_MOTHERBRAIN_READER_ENABLED"] = True

        def disable_at_token_refresh(check, *, payroll):
            self.assertTrue(payroll)
            self.assertTrue(check())
            ramp.set_reads(self.gateway, "0", self.actor_id)
            db.session.commit()
            self.assertFalse(check())
            return 473

        with patch.object(ramp, "read_cell", side_effect=disable_at_token_refresh):
            ramp.acquire(self.gid, payroll=True, clock=lambda: opening)
        db.session.refresh(op)
        self.assertNotIn("value", op.ramp_staffing_observation["payroll"])
        self.assertEqual(op.ramp_staffing_observation["payroll"]["attempts"], 1)
        ramp.set_reads(self.gateway, "1", self.actor_id)
        db.session.commit()
        ramp.acquire(self.gid, payroll=True, clock=lambda: opening, reader=reader)
        reader.assert_not_called()

    def test_payroll_missed_disabled_legacy_and_failed_attempts(self):
        original = Mock()
        # Existing production Sorts have no creation marker.
        ramp.acquire(self.gid, payroll=True, clock=lambda: self.slots[0], reader=original)
        for i, (value, status) in enumerate([(None, "missing"), (-7, "invalid"), (RuntimeError(), "failed")], 1):
            op, opening = self.new_night(i, timedelta(minutes=30))
            at = opening + timedelta(minutes=30)
            ramp.acquire(self.gid, payroll=True, clock=lambda: opening, reader=original)
            reader = Mock(side_effect=[value])
            for _ in range(2):
                ramp.acquire(self.gid, payroll=True, clock=lambda: at, reader=reader)
            reader.assert_called_once_with()
            self.assertEqual(op.ramp_staffing_observation["payroll"]["status"], status)
            self.assertNotIn("value", op.ramp_staffing_observation["payroll"])
        _, opening = self.new_night(4, -timedelta(hours=1))
        self.setting.ramp_staffing_reads_enabled = False
        db.session.commit()
        ramp.acquire(self.gid, payroll=True, clock=lambda: opening, reader=original)
        self.setting.ramp_staffing_reads_enabled = True
        self.setting.updated_at = (opening + timedelta(seconds=20)).replace(tzinfo=None)
        db.session.commit()
        ramp.acquire(self.gid, payroll=True, clock=lambda: opening + timedelta(minutes=2), reader=original)
        ramp.acquire(self.gid, payroll=True, clock=lambda: opening + timedelta(hours=8), reader=original)
        missed, opening = self.new_night(5, -timedelta(hours=1))
        ramp.acquire(self.gid, payroll=True, clock=lambda: opening + timedelta(minutes=4), reader=original)
        self.assertEqual(missed.ramp_staffing_observation["payroll"]["status"], "missed")
        self.assertEqual(missed.ramp_staffing_observation["payroll"]["attempts"], 0)
        original.assert_not_called()

    def test_department_move_counts_here_once(self):
        from app.models import StaffingUnit, StaffingPerson, StaffingWorkAssignment, StaffingDailyAttendance
        from app.services.neorain_staffing import native_counts

        sort = StaffingUnit(unit_type="sort", name="Night")
        ramp = StaffingUnit(unit_type="operation", name="Ramp", parent=sort)
        shift = StaffingUnit(unit_type="department", name="Shift", parent=ramp)
        load = StaffingUnit(unit_type="department", name="Unload/Load", parent=ramp)
        former = StaffingUnit(unit_type="work_area", name="Former", parent=shift)
        current = StaffingUnit(unit_type="work_area", name="Current", parent=load)
        person = StaffingPerson(employee_id="7000123", first_name="Test", last_name="Move", classification="seasonal")
        db.session.add(StaffingWorkAssignment(work_area=current, person=person))
        db.session.add(StaffingDailyAttendance(person=person, sort=sort, operation=ramp,
            department=shift, work_area=former, attendance_date=self.op.sort_date,
            sort_date_operation=self.op, status="here"))
        db.session.commit()
        counts = native_counts(self.op, current=True)
        self.assertEqual(counts["load_unload_actual_worked"], 1)
        self.assertEqual(counts["shift_actual_worked"], 0)
        self.assertEqual(native_counts(self.op, current=False)["shift_actual_worked"], 1)

    def test_component_authority_scope_and_archive(self):
        from app.models import (StaffingUnit, StaffingPerson, StaffingWorkAssignment,
                                StaffingDailyAttendance, StaffingAttendanceSummary)
        from app.services.neorain_daily_briefing import save_inputs, BriefingConflict
        from app.services.neorain_rainrock import report_projections
        from app.services.neorain_staffing import native_counts
        from app.neonodes.neoraiden.services import snapshot

        sort = StaffingUnit(unit_type="sort", name="Night")
        area = StaffingUnit(unit_type="operation", name="Ramp", parent=sort)
        hub = StaffingUnit(unit_type="operation", name="Hub", parent=sort)
        shift = StaffingUnit(unit_type="department", name="Shift", parent=area)
        load = StaffingUnit(unit_type="department", name="Unload/Load", parent=area)
        other = StaffingUnit(unit_type="department", name="Shift", parent=hub)
        for department, statuses in ((shift, ("here", "call_in", None)), (other, ("here",))):
            work = StaffingUnit(unit_type="work_area", name="Work", parent=department)
            for index, status in enumerate(statuses):
                person = StaffingPerson(employee_id=f"{department.parent.name}-{index}", first_name="Test",
                                        last_name=str(index), classification="seasonal")
                db.session.add(StaffingWorkAssignment(work_area=work, person=person))
                if department is shift and index == 0:
                    second_area = StaffingUnit(unit_type="work_area", name="Second", parent=shift)
                    db.session.add(StaffingWorkAssignment(work_area=second_area, person=person))
                if status:
                    db.session.add(StaffingDailyAttendance(person=person, sort=sort, operation=department.parent,
                        department=department, work_area=work, attendance_date=self.op.sort_date,
                        sort_date_operation=self.op, status=status))
        db.session.add(load)
        db.session.commit()
        self.setting.rain_integration_mode = "neo_only"
        self.setting.updated_at = self.slots[0].replace(tzinfo=None) - timedelta(minutes=1)
        db.session.commit()
        self.acquire(self.slots[-1], lambda: 338)
        counts = native_counts(self.op, current=True)
        self.assertEqual(counts, {"shift_on_payroll": 3, "shift_actual_worked": 1,
                                 "hub_actual_payroll": 1, "briefing_hub_staffing_actual": 1})
        with self.app.test_request_context():
            from app.models import User
            board = snapshot(db.session.get(User, self.actor_id), self.gateway, self.op)
            self.assertEqual(board["marked_here"], 1)
            self.assertEqual(board["ramp_staffing"]["value"], 338)
        with self.assertRaises(BriefingConflict):
            save_inputs(self.op, {"shift_on_payroll": "90", "load_unload_on_payroll": "12"},
                        {"shift_on_payroll": 0, "load_unload_on_payroll": 0}, self.actor_id, current=True)
        self.assertFalse(NeoRainReportEntry.query.filter_by(field_name="load_unload_on_payroll").count())
        inputs = {"load_unload_on_payroll": "0", "shift_planned_to_work": "50", "load_unload_planned_to_work": "350"}
        save_inputs(self.op, inputs, dict.fromkeys(inputs, 0), self.actor_id, current=True)
        report, briefing = report_projections(self.op, current=True)
        self.assertEqual(report["fields"]["ramp_actual_payroll"]["value"], "3")
        self.assertEqual(report["fields"]["ramp_actual_working"]["value"], "339")
        self.assertEqual(briefing["fields"]["briefing_ramp_staffing_actual"]["value"], "339")
        self.assertFalse(briefing["fields"]["shift_actual_worked"]["editable"])
        self.assertTrue(briefing["fields"]["load_unload_actual_worked"]["editable"])
        save_inputs(self.op, {"load_unload_actual_worked": "0"}, {"load_unload_actual_worked": 0},
                    self.actor_id, current=True)
        self.assertEqual(briefing_context(self.op, current=True)["fields"]["briefing_ramp_staffing_actual"]["value"], "1")
        save_inputs(self.op, {"load_unload_actual_worked": ""}, {"load_unload_actual_worked": 1},
                    self.actor_id, current=True)
        self.setting.ramp_staffing_reads_enabled = False
        db.session.commit()
        self.assertEqual(briefing_context(self.op)["fields"]["briefing_ramp_staffing_actual"]["notice"], "Reads off")
        self.assertNotIn("shift_on_payroll", native_counts(self.op, current=False))
        for unit, payroll, worked in ((shift, 3, 0), (load, 0, 0), (other, 40, 38)):
            db.session.add(StaffingAttendanceSummary(scope_unit=unit, scope_type="department",
                sort_date_operation=self.op, attendance_date=self.op.sort_date,
                on_payroll_count=payroll, worked_count=worked))
        db.session.commit()
        archived = briefing_context(self.op)["fields"]
        self.assertEqual(archived["briefing_ramp_staffing_actual"]["value"], "338")
        self.assertEqual(archived["ramp_actual_payroll"]["value"], "3")
        load_summary = StaffingAttendanceSummary.query.filter_by(scope_unit_id=load.id).one()
        load_summary.on_payroll_count, load_summary.worked_count = 25, 22
        db.session.commit()
        native = briefing_context(self.op)["fields"]
        self.assertEqual(native["ramp_actual_payroll"]["value"], "28")
        self.assertEqual(native["briefing_ramp_staffing_actual"]["value"], "22")
        with self.assertRaisesRegex(ValueError, "calculated"):
            save_inputs(self.op, {"ramp_actual_payroll": "99"}, {"ramp_actual_payroll": 0}, self.actor_id)
        # A retained combined value is never an operand, even with Shift evidence.
        self.legacy_combined(self.op, "415")
        archived = briefing_context(self.op)["fields"]
        self.assertEqual(archived["briefing_ramp_staffing_actual"]["value"], "415")
        self.assertEqual(archived["briefing_ramp_staffing_planned"]["value"], "400")

    def test_archive_worker_schedules_only_inside_the_physical_window(self):
        from app.services.background_deadlines import plan
        slot = self.slots[0].replace(tzinfo=None)
        before = slot - timedelta(minutes=5)
        due, deadline = plan(before)
        self.assertNotIn("ramp_staffing", due.get(self.gid, set()))
        self.assertLessEqual(deadline, slot)
        self.assertIn("ramp_staffing", plan(slot)[0][self.gid])
        self.night.sort_window_end_local = time(0, 10)
        db.session.commit()
        self.assertNotIn("ramp_staffing", plan(slot)[0].get(self.gid, set()))

    def test_scope_global_switch_and_physical_window(self):
        slot = self.slots[0]
        reader = Mock(return_value=12)
        self.night.sort_window_end_local = time(0, 15)
        db.session.commit()
        self.acquire(slot, reader)
        self.night.sort_window_end_local = time(5)
        db.session.commit()
        ramp.set_reads(self.gateway, "0", self.actor_id)
        db.session.commit()
        self.acquire(slot, reader)
        self.assertTrue(self.setting.live_polling_enabled)
        self.assertIn("reads off", ramp.projection(self.op, authorized=self.setting.ramp_staffing_reads_enabled)["source"])
        other = Gateway(code="AAA", name="Other")
        db.session.add(other)
        db.session.commit()
        with self.assertRaises(ValueError):
            ramp.set_reads(other, "1", self.actor_id)
        ramp.acquire(other.id, clock=lambda: slot, reader=reader)
        ramp.set_reads(self.gateway, "1", self.actor_id)
        db.session.commit()
        self.acquire(slot, reader)  # Re-enabling after the boundary does not backfill it.
        self.setting.updated_at = slot.replace(tzinfo=None) - timedelta(hours=1)
        self.setting.live_polling_enabled = False
        db.session.commit()
        self.acquire(slot, reader)
        self.setting.live_polling_enabled = True
        self.setting.updated_at = slot.replace(tzinfo=None) - timedelta(hours=1)
        db.session.commit()
        self.app.config["GOOGLE_MOTHERBRAIN_READER_ENABLED"] = False
        self.acquire(slot, reader)
        reader.assert_not_called()

    def test_two_workers_claim_once_and_off_on_fences_publication(self):
        started, release = Event(), Event()
        slot = self.slots[1]
        def read():
            started.set()
            self.assertTrue(release.wait(10))
            return 137
        def worker():
            with self.app.app_context():
                self.acquire(slot, read)
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(worker)
            try:
                self.assertTrue(started.wait(8))
                duplicate = Mock()
                self.acquire(slot, duplicate)
                duplicate.assert_not_called()
                for enabled in ("0", "1"):
                    ramp.set_reads(self.gateway, enabled, self.actor_id)
                    db.session.commit()
            finally:
                release.set()
            job.result(timeout=10)
        db.session.expire_all()
        self.assertEqual(self.op.ramp_staffing_observation["attempts"], 1)
        self.assertNotIn("value", self.op.ramp_staffing_observation)
