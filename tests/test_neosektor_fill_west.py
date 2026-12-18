"""Sort-local Auto preference through the existing conductor command and signal."""
import os
from datetime import datetime, time, timedelta
from unittest import TestCase
from unittest.mock import patch

from app.extensions import db
from app.models import NeoSektorOperationalSetting, NeoSektorSortState
from tests import test_neosektor_stop_sign as stop
from tests.html_contracts import document


def fill_command(routing, enabled):
    return dict(action="fill_west_first", enabled=enabled,
                expected_version=routing["fill_west_version"],
                expected_scope=routing["stop_sign_scope"])


class FillWestTest(TestCase):
    setUp = stop.StopSignTest.setUp
    tearDown = stop.StopSignTest.tearDown
    post = stop.StopSignTest.post
    state = stop.StopSignTest.state
    arrival = stop.StopSignTest.arrival
    as_role = stop.StopSignTest.as_role
    back = stop.StopSignTest.back
    cut = stop.StopSignTest.cut

    def toggle(self, enabled):
        return self.post("discharge-controls", fill_command(self.state()["state"]["routing"], enabled))["state"]

    def prepare(self):
        self.post("wave", {"wave": "second", "value": 20})
        self.arrival("1")
        self.arrival("2")
        self.post("offset", {"west_offset": 5})
        self.post("ballmat", {"side": "west", "open_bays": 3})

    def check(self, state, direction, openings):
        self.assertEqual(state["sides"]["west"]["open_bays"], openings)
        self.assertEqual(state["routing"]["west_offset"], 5)
        for wave in ("first", "second"):
            route = state["routing"]["routes"][wave]
            self.assertEqual(route["display_state"], "route")
            self.assertEqual(route["direction"], direction)
            self.assertEqual(route["override"], "auto")
            self.assertEqual(route["calculated_target"], route["target"])
            if direction == "west":
                self.assertEqual(route["target"], "West Ballmat Stay Left")

    def test_capacity_transitions_revision_and_zero_fallback_in_both_directions(self):
        self.prepare()
        self.check(self.state()["state"], "west", 3)
        self.toggle(False)
        start = self.state()
        self.assertFalse(start["state"]["routing"]["fill_west_first"])
        self.check(start["state"], "east", 3)
        self.check(self.toggle(True), "west", 3)
        changed = self.state("/neosektor/driver-routing/state?revision=" + start["revision"])
        self.assertTrue(changed["changed"])
        self.assertNotEqual(changed["state"]["routing_watch"], start["state"]["routing_watch"])
        self.check(changed["state"], "west", 3)
        for n in (2, 1, 0, 1):
            self.post("ballmat", {"side": "west", "open_bays": n})
            self.check(self.state()["state"], "west" if n else "east", n)
        self.check(self.toggle(False), "east", 1)
        self.post("ballmat", {"side": "west", "open_bays": 0})
        self.check(self.toggle(True), "east", 0)
        self.post("ballmat", {"side": "east", "waves": {key: {"count": 6} for key in ("first", "second")}})
        self.check(self.state()["state"], "west", 0)

    def test_google_primary_reads_canonical_openings_without_writing_capacity(self):
        from app.services.neosektor_sheets_compat import clear_neosektor_google_cache
        from tests.test_neosektor_integration_modes import FAKE_SHEETS_ENV, _FakeWorksheet, _complete_sheet_values
        NeoSektorOperationalSetting.query.one().integration_mode = "google_primary"
        db.session.commit()
        self.addCleanup(clear_neosektor_google_cache)
        sheet = _FakeWorksheet(_complete_sheet_values(B2=0, B3=0, C4=3))
        with patch.dict(os.environ, FAKE_SHEETS_ENV), patch(
                "app.services.neosektor_sheets_compat._get_worksheet", return_value=sheet):
            self.toggle(True)
            state = self.state()["state"]
            self.assertTrue(state["routing"]["fill_west_first"])
            self.assertEqual(state["sides"]["west"]["open_bays"], 3)
            self.assertEqual(state["routing"]["routes"]["first"]["direction"], "west")
            self.assertEqual(sheet.updates, [])

    def test_overrides_stop_pickup_and_cut_are_independent(self):
        self.prepare()
        self.back("east", True)
        self.toggle(True)
        self.back("west", True)
        self.post("discharge-controls", stop.StopSignTest.command(self, True))
        for first, second in (("east", "west"), ("west", "east")):
            self.post("settings", dict(first_override=first, second_override=second))
            routing = self.state()["state"]["routing"]
            self.assertEqual([routing["routes"][w]["direction"] for w in ("first", "second")], [first, second])
            self.assertTrue(routing["stop_sign"] and routing["fill_west_first"])
            self.assertEqual([b["side"] for b in routing["bay_priority"]], ["east", "west"])
        self.cut(True, False)
        routing = self.toggle(False)["routing"]
        self.assertTrue(routing["cut_discharge"])
        self.assertEqual(routing["bay_priority"], [])
        self.assertEqual(routing["back_pickups"], {"east": True, "west": True})

    def test_sort_scope_access_concurrency_and_ineligible_states(self):
        self.toggle(False)
        initial = self.state()["state"]["routing"]
        old = fill_command(initial, True)
        self.post("discharge-controls", {**old, "enabled": 1}, 400)
        self.post("discharge-controls", {**old, "expected_scope": "another:gateway"}, 409)
        self.post("discharge-controls", {**old, "expected_version": False}, 409)
        self.as_role("watcher")
        self.post("discharge-controls", old, 403)
        dom = document(self.client.get("/neosektor/tunnel-conductor"))
        self.assertIn("disabled", dom.one("input", **{"data-discharge-fill-west": None}).attrs)
        self.as_role("simulator")
        with patch.dict(self.fixture.app.config, CSRF_PROTECT_TESTING=True):
            self.post("discharge-controls", old, 400)
        self.post("ballmat", {"side": "west", "open_bays": 1})
        self.post("discharge-controls", old)
        self.as_role("master")
        self.post("discharge-controls", old, 409)
        routing = self.state("/neosektor/tunnel-conductor/state")["state"]["routing"]
        self.assertTrue(routing["fill_west_first"])
        self.assertEqual(routing["routes"]["first"]["display_state"], "not_arrived")
        self.arrival("1")
        self.post("wave", {"wave": "first", "value": 0})
        self.assertEqual(self.state()["state"]["routing"]["routes"]["first"]["display_state"], "all_in")
        self.toggle(False)
        self.post("discharge-controls", old, 409)
        tomorrow = self.day + timedelta(days=1)
        self.fixture._add_sort_operation(tomorrow, "night")
        self.fixture.app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = datetime.combine(tomorrow, time(23))
        self.post("wave", {"wave": "first", "value": 8})
        self.post("discharge-controls", old, 409)
        routing = self.state("/neosektor/tunnel-conductor/state")["state"]["routing"]
        self.assertTrue(routing["fill_west_first"])
        self.assertEqual([routing["routes"][w]["override"] for w in ("first", "second")], ["auto", "auto"])
        self.assertEqual(routing["bay_priority_enabled_bays"], {f"Bay {n}": True for n in range(1, 6)})
        self.assertEqual(routing["back_pickups"], {"east": False, "west": False})
        self.assertFalse(routing["stop_sign"])
        self.assertFalse(routing["cut_discharge"])
        db.session.expire_all()
        self.assertEqual(NeoSektorSortState.query.filter_by(sort_date=self.day).one().back_pickup_mask >> 7, 4)
