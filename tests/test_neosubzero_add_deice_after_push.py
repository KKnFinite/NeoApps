"""Eligibility for coordinator entry after a push with no departure deice event."""
from datetime import datetime
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from app.services import neosubzero_departure_deice as deice


class AddDeiceAfterPushTest(TestCase):
    def setUp(self):
        self.out = datetime(2026, 12, 24, 6, 34)
        self.sort = NS(gateway_id=1, locked_at_utc=None, archived_at_utc=None)
        self.mission = NS(id=66, departure_status='departed', departure_status_source='unknown',
                          actual_block_out_source='google_motherbrain', api_status=None,
                          actual_block_out_datetime_utc=self.out)
        self.row = dict(mission_id=66, gone_without_deice=True, block_out_at_utc=self.out,
                        flight_departure_confirmed=False, tail='N123XX', event=None, ownership_review=None)
        self.state = NS(deice_status='unknown', deice_completed_at_utc=None)

    def eligible(self, count=1, **changes):
        return deice._can_add_deice(self.sort, {**self.row, **changes}, count, self.state)

    def test_block_out_alone_allows_entry_and_a_new_event_opens_the_editor(self):
        self.assertFalse(deice.flight_departure_confirmed(self.mission))
        self.assertTrue(self.eligible())
        self.assertTrue(deice.outbound_work_open(self.mission, NS(status='deice_planned'),
                                                 flight_departed=False, required=True))

    def test_confirmed_departure_stays_closed(self):
        self.assertTrue(deice.flight_departure_confirmed(self.mission, no_return=True))
        self.mission.api_status = 'In Air'
        self.assertTrue(deice.flight_departure_confirmed(self.mission))
        self.assertFalse(self.eligible(flight_departure_confirmed=True))

    def test_identity_and_history_are_protected(self):
        for change in [dict(count=2), dict(event=object()), dict(ownership_review='conflict'),
                       dict(tail='-'), dict(block_out_at_utc=None), dict(gone_without_deice=False)]:
            with self.subTest(change=change):
                self.assertFalse(self.eligible(**change))
        self.state.deice_status = 'cleared'
        self.assertFalse(self.eligible())
        self.state.deice_status = 'unknown'
        self.state.deice_completed_at_utc = self.out
        self.assertFalse(self.eligible())

    def test_locked_or_archived_sort_stays_closed(self):
        self.sort.locked_at_utc = self.out
        self.assertFalse(self.eligible())
        self.sort.locked_at_utc = None
        self.sort.archived_at_utc = self.out
        self.assertFalse(self.eligible())

    def test_recheck_the_current_row_and_block_out_before_creation(self):
        def validate(event=None, stamp=self.out.isoformat(), actor=1):
            deice._validate_add_deice(self.sort, self.mission, event, {'expected_block_out': stamp}, actor)

        with patch.object(deice, 'db'), patch.object(deice, 'departure_deice_context') as current:
            current.return_value = {'rows': [dict(self.row, can_add_deice=True)]}
            validate()
            for change in [dict(event=object()), dict(stamp=''), dict(actor=None)]:
                with self.assertRaises(deice.NeoSubZeroDepartureDeiceError):
                    validate(**change)
            for rows in [[], [dict(self.row, can_add_deice=False)], [dict(mission_id=77, can_add_deice=True)]]:
                current.return_value = {'rows': rows}
                with self.assertRaises(deice.NeoSubZeroDepartureDeiceError):
                    validate()
