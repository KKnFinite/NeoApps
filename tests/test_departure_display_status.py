"""Board status follows recorded milestones without changing operational state."""
from datetime import datetime
import unittest

from app.models import SortDateMission


class DepartureDisplayStatusTest(unittest.TestCase):
    def test_arrival_detail_does_not_derive_departure_progress(self):
        arrival = SortDateMission(mission_type="arrival", arrival_status="arrived",
                                  ramp_load_completed_at_utc=datetime(2026, 12, 1))
        self.assertIsNone(arrival.display_departure_status)
        self.assertEqual(arrival.arrival_status, "arrived")

    def test_only_a_recorded_ramp_time_displays_load_complete(self):
        for status in ("scheduled", "loading", "last_uld_enroute", "ramp_load_complete"):
            with self.subTest(status=status):
                mission = SortDateMission(departure_status=status, departure_status_source="manual")
                self.assertEqual(mission.display_departure_status, status)
                mission.ramp_load_completed_at_utc = datetime(2026, 12, 1)
                self.assertEqual(mission.display_departure_status, "load_complete")
                self.assertEqual(mission.departure_status, status)

    def test_movement_and_cancellation_take_precedence_over_both_load_times(self):
        mission = SortDateMission(ramp_load_completed_at_utc=datetime(2026, 12, 1),
                                 crew_load_completed_at_utc=datetime(2026, 12, 1, 0, 10))
        for status in ("cancelled", "departed", "gate_return", "blocked_out"):
            with self.subTest(status=status):
                mission.departure_status = status
                self.assertEqual(mission.display_departure_status, status)
                self.assertEqual(mission.departure_status, status)
        mission.departure_status = "crew_load_complete"
        mission.actual_block_out_datetime_utc = datetime(2026, 12, 1, 1)
        self.assertEqual(mission.display_departure_status, "blocked_out")
        mission.actual_block_out_datetime_utc = None
        self.assertEqual(mission.display_departure_status, "load_complete")

    def test_clearing_times_falls_back_to_remaining_evidence(self):
        mission = SortDateMission(departure_status="crew_load_complete", departure_status_source="neorain",
                                 last_uld_enroute_at_utc=datetime(2026, 11, 30, 23, 55),
                                 ramp_load_completed_at_utc=datetime(2026, 12, 1),
                                 crew_load_completed_at_utc=datetime(2026, 12, 1, 0, 10))
        self.assertEqual(mission.display_departure_status, "load_complete")
        mission.ramp_load_completed_at_utc = None
        self.assertEqual(mission.display_departure_status, "crew_load_complete")
        mission.crew_load_completed_at_utc = None
        self.assertEqual(mission.display_departure_status, "last_uld_enroute")
        mission.last_uld_enroute_at_utc = None
        self.assertEqual(mission.display_departure_status, "scheduled")
        self.assertEqual(mission.departure_status, "crew_load_complete")
        mission.departure_status_source = "manual"
        self.assertEqual(mission.display_departure_status, "crew_load_complete")
