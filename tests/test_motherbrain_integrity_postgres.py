"""MotherBrain editor and provider regressions on isolated PostgreSQL schemas."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Event
from unittest.mock import patch

from sqlalchemy import event, text

from app.extensions import db
from app.models import Crew, MasterFlightSchedule, SortDateMission, SortDateOperation
from app.neomotherbrain import routes
from app.services import flight_api, master_schedule_sync as master
from app.services.sort_date_operations import (
    create_default_crew_assignments_for_mission, ensure_tail_state_for_mission,
    generate_sort_date_operation_from_master,
)
from tests import test_flight_api_import as api
from tests.test_motherbrain_block_out_authority_postgres import URI, contracts, postgres_setup, primary


@unittest.skipUnless(URI, "Requires disposable loopback PostgreSQL")
class MissionIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.case = c = api.FlightApiTestPageTest()
        postgres_setup(self, api, c.setUp)
        self.addCleanup(c.tearDown)

    def protect(self, mission):
        crew = Crew(name="Test", gateway_id=self.case.gateway.id)
        db.session.add(crew)
        db.session.flush()
        slot = next(x for x in mission.crew_assignments if x.aircraft_section == "front_p")
        slot.crew_id = crew.id
        slot.assigned_at_utc = datetime(2026, 8, 11, 6)
        db.session.commit()
        return crew.id

    def edit(self, mission, **changes):
        form = routes._mission_form_from_model(mission)
        form.update(changes)
        return self.case.client.post(
            f"/motherbrain/operations/{mission.sort_date_operation_id}/missions/{mission.id}/edit",
            data={k: v if v is not None else "" for k, v in form.items()})

    def test_manual_edit_serializes_before_import_takes_the_mission(self):
        c = self.case
        c.operation = SortDateOperation(gateway_id=c.gateway.id, gateway_code="RFD",
                                        sort_name="night", sort_date=date(2026, 8, 10))
        db.session.add(c.operation)
        db.session.commit()
        mission = contracts.fixtures.GoogleRainLiveMilestonesTest._mission(c, "UPS0910", "LAX")
        contracts.manual_block_out(mission, c.operation, "")
        row = contracts.primary_row(mission)
        oid, mid = c.operation.id, mission.id
        waiting = Event()
        importer_pid = []
        original = routes._raise_for_duplicate_operation_flight_number

        def import_row():
            with c.app.app_context():
                importer_pid.append(db.session.execute(text("SELECT pg_backend_pid()")).scalar_one())
                op = db.session.get(SortDateOperation, oid)
                result = primary.apply_google_motherbrain_live_mission_batch(
                    op, "departure", [row], now=datetime(2026, 8, 11, 10))
                db.session.commit()
                return result["applied_count"]

        def requesting_lock(connection, cursor, sql, *args):
            if "sort_date_operations.mission_removals" in sql and "FOR UPDATE" in sql:
                waiting.set()

        jobs = []
        def overlap(*args, **kwargs):
            jobs.append(pool.submit(import_row))
            self.assertTrue(waiting.wait(5))
            # Wait until the import is blocked by this edit (parent or child).
            import time as timer
            limit = timer.monotonic() + 5
            while not db.session.execute(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:p))"),
                                         {"p": importer_pid[0]}).scalar():
                self.assertLess(timer.monotonic(), limit)
                timer.sleep(.01)
            return original(*args, **kwargs)

        with ThreadPoolExecutor(1) as pool, patch.object(
                routes, "_raise_for_duplicate_operation_flight_number", side_effect=overlap):
            event.listen(db.engine, "before_cursor_execute", requesting_lock)
            try:
                response = self.edit(mission, wave="1", actual_block_out_datetime_utc="2026-08-11 07:00")
                self.assertEqual(response.status_code, 302)
            finally:
                db.session.rollback()
                event.remove(db.engine, "before_cursor_execute", requesting_lock)
            self.assertEqual(jobs[0].result(timeout=10), 1)
        db.session.expire_all()
        saved = db.session.get(SortDateMission, mid)
        self.assertEqual(saved.actual_block_out_datetime_utc, datetime(2026, 8, 11, 7))
        self.assertEqual(saved.actual_block_out_source, "manual")

    def planned(self):
        schedule = MasterFlightSchedule(gateway_id=self.case.gateway.id, gateway_code="RFD",
            sort_name="night", mission_type="departure", wave="1", flight_number="UPS0901",
            origin="RFD", destination="ONT", aircraft_type="A300", active_days="monday",
            planned_time_local=time(2, 15))
        db.session.add(schedule)
        db.session.commit()
        op = generate_sort_date_operation_from_master(date(2026, 8, 10), "RFD", "night")
        mission = SortDateMission.query.one()
        self.assertEqual(len(mission.crew_assignments), 4)
        return op, mission, schedule

    def test_no_tail_wave_edit(self):
        op, mission, _ = self.planned()
        self.assertEqual(self.edit(mission, wave="2").status_code, 302)
        db.session.expire_all()
        self.assertEqual((mission.wave, len(mission.crew_assignments)), ("2", 4))

    def test_no_tail_with_crew(self):
        op, mission, _ = self.planned()
        crew = self.protect(mission)
        self.assertEqual(self.edit(mission, wave="2").status_code, 302)
        db.session.expire_all()
        self.assertIn(crew, [s.crew_id for s in mission.crew_assignments])

    def test_intentional_master_type_change(self):
        op, mission, schedule = self.planned()
        previous = master.master_template(schedule)
        schedule.aircraft_type = "757"
        master.update_linked_template(mission, schedule, previous, op)
        db.session.flush()
        self.assertEqual({s.aircraft_section for s in mission.crew_assignments},
                         {"topside", "belly_31", "belly_34"})

    def test_incompatible_type_change_is_rejected(self):
        op, mission, schedule = self.planned()
        crew = self.protect(mission)
        previous = master.master_template(schedule)
        schedule.aircraft_type = "757"
        with self.assertRaises(master.MasterScheduleConflict):
            master.update_linked_template(mission, schedule, previous, op)
        db.session.rollback()
        self.assertEqual(schedule.aircraft_type, "A300")
        self.assertIn(crew, [s.crew_id for s in mission.crew_assignments])

    def provider_batch(self):
        c = self.case
        c.operation, settings = c._setup_auto_poll_operation()
        c._login_motherbrain_role("test_dispatcher", "simulator")
        day = c.operation.sort_date
        clock = datetime.combine(day, time())
        rows, missions = [], []
        for n, old, new, model in [("123", "N123UP", "N123UP", "A300"),
                                   ("456", "N156UP", "N456UP", "B752")]:
            m = api.FlightApiImportTest._mission(c, "arrival", "5X"+n, assigned_tail_number=old,
                tail_source="api", planned_datetime_local=clock+timedelta(hours=2),
                planned_datetime_utc=clock+timedelta(hours=8))
            db.session.add(m)
            db.session.flush()
            ensure_tail_state_for_mission(m, operation=c.operation)
            create_default_crew_assignments_for_mission(m, "A300")
            db.session.flush()
            missions.append(m)
            rows.append(api.FlightApiImportTest._api_flight(c, number="5X"+n, call_sign="UPS"+n,
                tail=new, model=model, revised_time=day.isoformat()+"T02:25:00"))
        crew = self.protect(missions[1])
        return rows, missions, crew

    def test_one_crew_conflict_does_not_fail_provider_batch(self):
        c = self.case
        rows, missions, crew = self.provider_batch()
        original, calls = c._install_provider_payload({"arrivals": [rows[1], *rows], "departures": []})
        self.addCleanup(setattr, flight_api, "urlopen", original)
        result = c._auto_poll_check()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(calls), 1)
        db.session.expire_all()
        good, blocked = missions
        self.assertIsNotNone(good.api_last_seen_at_utc)
        self.assertEqual(blocked.assigned_tail_number, "N156UP")
        self.assertIsNone(blocked.api_last_seen_at_utc)
        self.assertIn(crew, [s.crew_id for s in blocked.crew_assignments])
        self.assertIn("CREW", c.operation.flight_api_last_poll_snapshot_json.upper())
        self.assertEqual(c.operation.flight_api_last_poll_snapshot_json.count("SKIPPED:"), 1)
        self.assertIn("5X456", c.operation.flight_api_last_poll_summary)

    def test_unexpected_provider_write_error_rolls_back_the_batch(self):
        rows, missions, _ = self.provider_batch()
        original, calls = self.case._install_provider_payload({"arrivals": rows, "departures": []})
        self.addCleanup(setattr, flight_api, "urlopen", original)
        apply = flight_api.apply_api_data_to_mission

        def fail_second(mission, *args, **kwargs):
            if mission.id == missions[1].id:
                db.session.execute(text("SELECT 1/0"))
            return apply(mission, *args, **kwargs)

        with patch.object(flight_api, "apply_api_data_to_mission", side_effect=fail_second):
            self.assertEqual(self.case._auto_poll_check().status_code, 500)
        self.assertEqual(len(calls), 1)
        db.session.expire_all()
        self.assertIsNone(missions[0].api_last_seen_at_utc)
