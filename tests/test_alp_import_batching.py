"""ALP batch reads retain canonical authority, scoped identities and row locks."""
from datetime import date, datetime
import unittest

from app.extensions import db
from app.models import Gateway, SortDateMission, SortDateOperation, SortDateTailState
from app.services import alp_import
from tests.test_db_query_batching import sql_work
from tests import test_motherbrain_block_out_authority as authority


def departure_paste(flight="910", tail="N123UP", hour="08:00"):
    return f"11-AUG-2026\t{flight}\tLAX\t{tail}\tA1\tScheduled\t{hour} (S)"


class AlpAuthorityTest(unittest.TestCase):
    setUp = authority.MotherBrainBlockOutAuthorityTest.setUp
    tearDown = authority.MotherBrainBlockOutAuthorityTest.tearDown
    _mission = authority.MotherBrainBlockOutAuthorityTest._mission

    def test_actual_manual_writer_survives_alp_then_all_google_imports(self):
        mission = self._mission("UPS0910", "LAX")
        authority.manual_block_out(mission, self.operation, "2026-08-11 07:00")
        for _ in range(2):
            result = alp_import.apply_alp_paste(self.operation, "departure", departure_paste())
            self.assertEqual(result["applied_count"], 1)
            authority.apply_google_rain_departure_milestones(self.operation,
                rows=[dict(sheet_row=4, flight_number="UPS0910", block="2:45")])
            authority.apply_google_motherbrain_live_mission_batch(self.operation, "departure",
                [authority.primary_row(mission)], now=datetime(2026, 8, 11, 10))
            db.session.commit()
            self.assertEqual(mission.actual_block_out_datetime_utc, datetime(2026, 8, 11, 7))
            self.assertEqual(mission.actual_block_out_source, "manual")

    def test_alp_can_populate_and_revise_its_own_time_but_not_other_authorities(self):
        mission = self._mission("UPS0910", "LAX")
        for hour in ("08:00", "08:10"):
            alp_import.apply_alp_paste(self.operation, "departure", departure_paste(hour=hour))
            self.assertEqual(mission.actual_block_out_source, "alp")
        self.assertEqual(mission.actual_block_out_datetime_utc.minute, 10)
        for source in ("neo", "api", "neorain", "google_rain", "google_motherbrain"):
            mission.actual_block_out_source = source
            db.session.commit()
            alp_import.apply_alp_paste(self.operation, "departure", departure_paste())
            self.assertEqual(mission.actual_block_out_source, source)
            self.assertEqual(mission.actual_block_out_datetime_utc.minute, 10)

    def test_duplicate_rows_and_foreign_sort_cannot_modify_mission(self):
        mission = self._mission("UPS0910", "LAX")
        result = alp_import.apply_alp_paste(self.operation, "departure",
            departure_paste() + "\n" + departure_paste(tail="N456UP"))
        self.assertEqual(result["applied_count"], 0)
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        other = SortDateOperation(gateway_id=self.operation.gateway_id, gateway_code="RFD",
            sort_date=date(2026, 8, 12), sort_name="night")
        db.session.add(other)
        db.session.commit()
        result = alp_import.apply_alp_paste(other, "departure", departure_paste())
        self.assertEqual(result["applied_count"], 0)
        self.assertEqual(mission.assigned_tail_number, "N123UP")

    def test_arrival_estimate_priority_and_release(self):
        from app.neomotherbrain.routes import _apply_mission_form, _mission_form_from_model
        from app.services.google_motherbrain_live_missions import apply_google_motherbrain_live_mission_batch
        from app.services.flight_api import apply_api_data_to_mission

        def google(clock, status="DEP"):
            row = dict(sheet_row=4, P="1387", Q="N468UP", R="MEM", T="23:30", U=clock, W=status)
            result = apply_google_motherbrain_live_mission_batch(self.operation, "arrival", [row])
            self.assertEqual(result["applied_count"], 1)
            db.session.commit()

        def paste(clock):
            line = f"12-AUG-2026\t1387\tMEM\tN468UP\tA1\tScheduled\t{clock}"
            return alp_import.apply_alp_paste(self.operation, "arrival", line)["matched_rows"][0]

        google("23:52")
        mission = SortDateMission.query.filter_by(flight_number="UPS1387").one()
        self.assertEqual(mission.eta_source, "google_motherbrain")
        paste("05:43")
        google("23:54")
        apply_api_data_to_mission(mission, dict(revised_time_utc=datetime(2026, 8, 12, 5, 1),
            runway_time_utc=None, aircraft_model=None, tail_number=None, api_status_raw="Expected"),
            None, operation=self.operation)
        db.session.commit()
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 12, 5, 43))
        self.assertEqual(mission.eta_source, "alp")

        def edit(**changes):
            form = _mission_form_from_model(mission)
            form.update(wave="1", **changes)
            _apply_mission_form(mission, self.operation, form)
            db.session.commit()

        edit()
        self.assertEqual(mission.eta_source, "alp")
        paste("05:49")
        self.assertEqual(mission.eta_datetime_utc.minute, 49)
        edit(eta_datetime_utc="2026-08-12 05:55")
        self.assertFalse(paste("05:57")["time_changed"])
        google("23:56")
        self.assertEqual(mission.eta_source, "manual")
        self.assertEqual(mission.eta_datetime_utc.minute, 55)
        edit(eta_datetime_utc="")
        paste("05:58")
        self.assertEqual(mission.eta_source, "alp")
        google("00:59", "ARRIVED")
        actual = mission.actual_block_in_datetime_utc
        self.assertIsNotNone(actual)
        self.assertFalse(paste("06:15")["time_changed"])
        self.assertEqual(mission.actual_block_in_datetime_utc, actual)
        self.assertEqual(mission.eta_datetime_utc.minute, 58)

    def test_midnight_google_correction_preserves_alp_until_actual_block_in(self):
        from datetime import time
        from unittest.mock import patch
        from app.services.google_motherbrain_live_missions import apply_google_motherbrain_live_mission_batch

        def imported(clock, status="DEP"):
            row = dict(sheet_row=4, P="1387", Q="N468UP", R="MEM", T="8/10 23:30",
                       U=f"8/10 0:{clock}", W=status)
            with patch("app.services.google_motherbrain_live_missions.operation_clock_bounds",
                       return_value=(time(21), time(5))):
                result = apply_google_motherbrain_live_mission_batch(self.operation, "arrival", [row])
            self.assertEqual(result["applied_count"], 1)
            db.session.commit()
            return SortDateMission.query.filter_by(flight_number="UPS1387").one()

        def paste(minute):
            line = f"11-AUG-2026\t1387\tMEM\tN468UP\tA1\tScheduled\t05:{minute}"
            return alp_import.apply_alp_paste(self.operation, "arrival", line)["matched_rows"][0]

        mission = imported("10")
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 11, 5, 10))
        for minute in (15, 22):
            paste(minute)
            self.assertEqual(imported("12").id, mission.id)
            self.assertEqual(mission.eta_source, "alp")
            self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 11, 5, minute))
        imported("25", "ARRIVED")
        self.assertFalse(paste(30)["time_changed"])
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 11, 5, 25))
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 11, 5, 22))

    def test_stale_google_writer_cannot_erase_a_committed_alp_estimate(self):
        from sqlalchemy.orm.attributes import set_committed_value

        mission = SortDateMission(sort_date_operation_id=self.operation.id, gateway_code="RFD",
            sort_date=self.operation.sort_date, sort_name="night", mission_type="arrival",
            flight_number="UPS1387", origin="MEM", destination="RFD",
            eta_source="alp", eta_datetime_utc=datetime(2026, 8, 12, 5, 43))
        db.session.add(mission)
        db.session.commit()
        db.session.refresh(mission)
        # Reproduce a Google worker's identity map from before the ALP paste.
        set_committed_value(mission, "eta_source", "google_motherbrain")
        set_committed_value(mission, "eta_datetime_utc", datetime(2026, 8, 12, 4, 52))
        mission.eta_datetime_utc = datetime(2026, 8, 12, 4, 57)
        db.session.commit()
        db.session.refresh(mission)
        self.assertEqual(mission.eta_source, "alp")
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 12, 5, 43))

    def test_arrival_batch_query_floor_is_constant_and_tail_states_are_scoped(self):
        metrics = {}
        for count in (1, 6, 18, 50):
            operation = SortDateOperation(gateway_id=self.operation.gateway_id, gateway_code="RFD",
                sort_date=date(2026, 8, 11), sort_name=f"batch{count}")
            db.session.add(operation)
            db.session.flush()
            for i in range(count):
                db.session.add(SortDateMission(sort_date_operation_id=operation.id, gateway_code="RFD",
                    sort_date=operation.sort_date, sort_name=operation.sort_name, mission_type="arrival",
                    flight_number=f"UPS{i+1000}", origin="SDF", destination="RFD",
                    planned_datetime_utc=datetime(2026, 8, 11, 20)))
            db.session.commit()
            operation.id
            paste = "\n".join(f"11-AUG-2026\t{i+1000}\tSDF\tN{i+100}UP\tA1\tScheduled\t20:00" for i in range(count))
            with sql_work() as metric:
                result = alp_import.apply_alp_paste(operation, "arrival", paste)
            self.assertEqual(result["applied_count"], count)
            self.assertEqual(SortDateTailState.query.filter_by(sort_name=operation.sort_name).count(), count)
            metrics[count] = metric["SELECT"]
            # Initial match, refreshed locked match and existing authority-lock pass.
            self.assertEqual(sum("from sort_date_missions" in sql for sql in metric.select_sql), 3)
            # The PostgreSQL commit guard reads transaction marks once per batch.
            guards = sum("current_setting('neoapps.ermac_writes'" in sql for sql in metric.select_sql)
            self.assertEqual(guards, int(db.engine.dialect.name == "postgresql"))
            self.assertEqual(metric["SELECT"] - guards, 6)
        self.assertEqual(len(set(metrics.values())), 1)
