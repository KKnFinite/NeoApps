import unittest
from datetime import date, datetime, timedelta

from app import create_app
from app.extensions import db
from app.models import Gateway, NeoSubZeroPretreatState, SortDateMission, SortDateOperation, SortDateParkingAssignment, SortDateTailState
from app.neonodes.neosubzero.services import DEFAULT_PRETREAT_REASON, NeoSubZeroPretreatError, _parse_hhmm, mutate_pretreat, pretreat_context, pretreat_revision
from app.services.permission_rules import DEFAULT_PERMISSION_RULES
from flask import render_template
from app.neonodes.neosubzero.services import SURFACE_LABELS


class NeoSubZeroPretreatTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(type("TestConfig", (), {"SECRET_KEY":"test","TESTING":True,"SQLALCHEMY_DATABASE_URI":"sqlite:///:memory:","SQLALCHEMY_TRACK_MODIFICATIONS":False}))
        self.context = self.app.app_context(); self.context.push(); db.create_all()
        self.gateway = Gateway(code="RFD", name="RFD"); db.session.add(self.gateway); db.session.flush()
        self.operation = SortDateOperation(sort_date=date(2026, 8, 31), gateway_id=self.gateway.id, gateway_code="RFD", sort_name="night")
        db.session.add(self.operation); db.session.flush()
        self.arrival = self._mission("arrival", "A1", "T1", datetime(2026,8,31,23,0), eta=datetime(2026,8,31,22,45))
        self.departure = self._mission("departure", "D1", "T1", datetime(2026,9,1,1,0))
        self.future_departure = self._mission("departure", "D2", "T2", datetime(2026,9,1,2,0))
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id, tail_number="T1", position_code="A1")); db.session.commit()

    def tearDown(self):
        db.session.remove(); db.drop_all(); self.context.pop()

    def _mission(self, kind, flight, tail, planned, eta=None):
        row = SortDateMission(sort_date=self.operation.sort_date, gateway_code="RFD", sort_name="night", sort_date_operation_id=self.operation.id, mission_type=kind, flight_number=flight, origin="RFD" if kind=="departure" else "ONT", destination="ONT" if kind=="departure" else "RFD", assigned_tail_number=tail, planned_datetime_utc=planned, eta_datetime_utc=eta)
        db.session.add(row); db.session.flush(); return row

    def test_context_uses_canonical_current_operation_data_and_includes_future_tail(self):
        rows = pretreat_context(self.gateway, self.operation)["rows"]
        self.assertEqual(NeoSubZeroPretreatState.query.count(), 0)
        self.assertEqual([row["tail"] for row in rows], ["T1", "T2"])
        self.assertEqual(rows[0]["inbound_eta"], "17:45")
        self.assertEqual(rows[0]["parking"], "A1")
        self.assertEqual(rows[1]["parking"], "TBD")
        self.assertNotIn("fuel", rows[0])

    def test_missing_inbound_eta_does_not_use_the_arrival_schedule_as_ground_time(self):
        self.arrival.eta_datetime_utc = None
        db.session.commit()
        row = next(row for row in pretreat_context(self.gateway, self.operation)["rows"] if row["tail"] == "T1")
        self.assertFalse(row["inbound_eta"])
        self.assertEqual(row["ground_time"], "-")

    def test_priority_preserves_group_order_across_overnight_presence_changes(self):
        # T1 has an earlier ETA and a reserved stand. T2 is already parked.
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,
                                                tail_number="T2", position_code="A2"))
        self._mission("arrival", "A3", "T3", datetime(2026, 8, 31, 22))
        self._mission("departure", "D4", "T4", datetime(2026, 9, 1, 3))
        self._mission("departure", "D5", "T5", datetime(2026, 9, 1, 3)).departure_status = "cancelled"
        db.session.commit()

        def tails():
            return [row["tail"] for row in pretreat_context(self.gateway, self.operation)["rows"]]

        self.assertEqual(tails(), ["T2", "T1", "T4"])
        revision = pretreat_revision(self.gateway, self.operation)
        self.arrival.actual_block_in_datetime_utc = datetime(2026, 8, 31, 23, 5)
        db.session.commit()
        self.assertNotEqual(pretreat_revision(self.gateway, self.operation), revision)
        self.assertEqual(tails(), ["T1", "T2", "T4"])
        self.departure.actual_block_out_datetime_utc = datetime(2026, 9, 1, 1)
        db.session.commit()
        self.assertEqual(tails(), ["T2", "T1", "T4"])
        self._mission("departure", "D6", "T1", datetime(2026, 9, 1, 4))
        db.session.commit()
        self.assertEqual(tails(), ["T2", "T1", "T1", "T4"])  # Existing missions remain separately addressable.
        self.future_departure.assigned_tail_number = "T7"
        db.session.commit()
        self.assertEqual(tails(), ["T1", "T1", "T4", "T7"])

    def test_cancelled_and_retired_exits_require_a_subsequent_return(self):
        from datetime import time
        from app.models import MasterFlightSchedule
        from app.services.master_schedule_sync import master_template, _reconcile_operation

        master = MasterFlightSchedule(gateway_id=self.gateway.id, gateway_code="RFD", sort_name="night",
            mission_type="departure", wave="1", flight_number="D1", origin="RFD", destination="ONT",
            active_days="monday", planned_time_local=time(20), aircraft_type="A300")
        db.session.add(master)
        db.session.flush()
        old = self.departure
        old.master_flight_schedule_id = master.id
        old.master_template = master_template(master)
        self.arrival.actual_block_in_datetime_utc = datetime(2026, 8, 31, 23, 5)
        self.arrival.arrival_status = "arrived"
        later = self._mission("departure", "D3", "T1", datetime(2026, 9, 1, 4))

        def priority():
            db.session.commit()
            rows = pretreat_context(self.gateway, self.operation)["rows"]
            return next(row["pretreat_priority"] for row in rows if row["mission_id"] == later.id)

        old.departure_status = "cancelled"
        self.assertTrue(priority())  # A cancellation alone is not a physical departure.
        old.departure_status = "departed"
        exit_at = datetime(2026, 9, 1, 1)
        old.actual_block_out_datetime_utc = exit_at
        old.actual_block_out_source = "manual"
        self.assertFalse(priority())
        old.departure_status = "cancelled"
        with self.subTest("cancelled"):
            self.assertFalse(priority())
        old.departure_status = "departed"
        previous = master_template(master)
        master.active = False
        db.session.flush()
        self.assertTrue(_reconcile_operation(master, previous, self.operation))
        with self.subTest("retired"):
            self.assertFalse(priority())
        self.assertTrue(old.master_retirement)
        self.assertEqual(old.actual_block_out_datetime_utc, exit_at)
        inbound = self._mission("arrival", "A2", "T1", datetime(2026, 9, 1, 2),
                                eta=datetime(2026, 9, 1, 3))
        self.assertFalse(priority())
        inbound.actual_block_in_datetime_utc = exit_at
        self.assertFalse(priority())
        inbound.actual_block_in_datetime_utc = datetime(2026, 9, 1, 3, 10)
        self.assertTrue(priority())
        inbound.assigned_tail_number = "T2"
        self.assertFalse(priority())

    def test_arrival_confirmation_is_independent_of_eta_and_treatment(self):
        original_eta = self.arrival.eta_datetime_utc
        actual = datetime(2026, 8, 31, 22, 50)
        for status, block_in, confirmed in (
            ("scheduled", None, False),
            ("en_route", None, False),
            ("on_ground", None, False),
            ("arrived", None, True),
            ("unloaded", None, True),
            ("cancelled", actual, False),
            ("scheduled", actual, True),
            ("on_ground", actual, True),
            ("scheduled", datetime(9998, 1, 1), False),
        ):
            with self.subTest(status=status, block_in=block_in):
                self.arrival.arrival_status = status
                self.arrival.actual_block_in_datetime_utc = block_in
                db.session.commit()
                row = next(row for row in pretreat_context(self.gateway, self.operation)["rows"]
                           if row["tail"] == "T1")
                self.assertEqual(row["inbound_arrived"], confirmed)
                if status != "cancelled":
                    self.assertEqual(row["inbound_eta"], "17:45")
                    self.assertEqual(row["ground_time"], "2:15")
                    self.assertEqual(row["sort_eta"], original_eta)
                self.assertEqual(self.arrival.eta_datetime_utc, original_eta)
                self.assertFalse(row["completed"])

    def test_missing_eta_and_same_tail_return_keep_existing_eta_selection(self):
        self.arrival.eta_datetime_utc = None
        self.arrival.arrival_status = "arrived"
        db.session.commit()
        row = next(row for row in pretreat_context(self.gateway, self.operation)["rows"] if row["tail"] == "T1")
        self.assertTrue(row["inbound_arrived"])
        self.assertFalse(row["inbound_eta"])
        self.assertEqual(row["ground_time"], "-")

        self.arrival.eta_datetime_utc = datetime(2026, 8, 31, 22, 45)
        self.arrival.arrival_status = "en_route"
        later = self._mission("arrival", "A2", "T1", datetime(2026, 9, 1, 1, 30),
                              eta=datetime(2026, 9, 1, 1, 30))
        later.arrival_status = "arrived"
        db.session.commit()
        row = next(row for row in pretreat_context(self.gateway, self.operation)["rows"] if row["tail"] == "T1")
        self.assertFalse(row["inbound_arrived"])
        self.assertEqual(row["inbound_eta"], "17:45")

    def test_reversible_plan_config_chronology_and_completion(self):
        state = mutate_pretreat(self.operation, self.departure, "toggle_planned", {}, None)
        self.assertTrue(state.pretreat_planned)
        mutate_pretreat(self.operation, self.departure, "toggle_configured", {}, state)
        first_configured = state.configured_at_utc; self.assertIsNotNone(first_configured)
        mutate_pretreat(self.operation, self.departure, "toggle_configured", {}, state); self.assertIsNone(state.configured_at_utc)
        db.session.commit()
        with self.assertRaises(NeoSubZeroPretreatError):
            mutate_pretreat(self.operation, self.departure, "save_treatment", {"pass1_start":"2300","pass1_end":"2259"}, state)
        db.session.rollback()  # Match the route's rejected-mutation transaction boundary.
        values = {"pass1_start":"23:59","pass1_end":"00:00","pass2_start":"00:00","pass2_end":"00:00","notes":"  done  "}
        mutate_pretreat(self.operation, self.departure, "save_treatment", values, state); db.session.flush()
        tail_state = SortDateTailState.query.filter_by(tail_number="T1").one(); self.assertTrue(tail_state.pretreat_status); self.assertEqual(state.notes,"done")
        values["pass2_end"] = ""; values["correction_reason"]="Do not erase real treatment"
        with self.assertRaises(NeoSubZeroPretreatError):
            mutate_pretreat(self.operation, self.departure, "save_treatment", values, state)
        self.assertTrue(tail_state.pretreat_status)

    def test_compact_and_colon_pretreat_times_share_operational_date(self):
        expected = _parse_hhmm("0930", self.operation, self.departure)
        self.assertEqual(_parse_hhmm("930", self.operation, self.departure), expected)
        self.assertEqual(_parse_hhmm("09:30", self.operation, self.departure), expected)
        with self.assertRaises(NeoSubZeroPretreatError):
            _parse_hhmm("2360", self.operation, self.departure)

    def test_existing_configuration_and_nonstandard_treatment_survive_correction(self):
        start = _parse_hhmm("23:59", self.operation, self.departure)
        end = _parse_hhmm("00:00", self.operation, self.departure)
        config = start - timedelta(minutes=5)
        state = NeoSubZeroPretreatState(
            sort_date_operation_id=self.operation.id, tail_number="T1", configured_at_utc=config,
            pass1_started_at_utc=start, pass1_ended_at_utc=end, pass1_surface_area="wings_only",
            pass2_plan="unused", pass_evidence={"1": {"pass_type": "type_i", "surface": "wings_only"}},
        )
        db.session.add(state)
        db.session.commit()
        row = pretreat_context(self.gateway, self.operation)["rows"][0]
        self.assertEqual(row["recorded_passes"][1]["surface"], "Wings Only")
        self.assertEqual(row["recorded_passes"][2]["plan"], "Unused")
        self.assertFalse(row["completed"])

        values = dict(pass1_start="23:59", pass1_end="00:00", pass2_start="00:00", pass2_end="00:00")
        mutate_pretreat(self.operation, self.departure, "save_treatment", values, state)
        db.session.commit()
        self.assertEqual(state.configured_at_utc, config)
        self.assertEqual(state.pass1_surface_area, "wings_only")
        self.assertEqual(state.pass_evidence["1"]["surface"], "wings_only")
        self.assertEqual(state.pass2_surface_area, "wings_tail")
        self.assertEqual(state.pass2_plan, "type_iv")
        self.assertTrue(pretreat_context(self.gateway, self.operation)["rows"][0]["completed"])
        mutate_pretreat(self.operation, self.departure, "save_treatment", {**values, "pass2_end": "00:01"}, state)
        self.assertEqual(state.pass2_ended_at_utc, _parse_hhmm("00:01", self.operation, self.departure))
        self.assertEqual(state.configured_at_utc, config)
        self.assertEqual(state.pass_evidence["1"]["surface"], "wings_only")

    def test_first_start_keeps_existing_explicit_configuration(self):
        state = mutate_pretreat(self.operation, self.departure, "toggle_configured", {})
        original = state.configured_at_utc
        self.assertIsNone(state.pass1_started_at_utc)
        mutate_pretreat(self.operation, self.departure, "save_treatment", {"pass1_start": "23:10"}, state)
        self.assertEqual(state.configured_at_utc, original)

    def test_revision_changes_with_shared_pretreat_state(self):
        before = pretreat_revision(self.gateway, self.operation)
        mutate_pretreat(self.operation, self.departure, "toggle_planned", {}, None); db.session.commit()
        self.assertNotEqual(before, pretreat_revision(self.gateway, self.operation))

    def test_multiple_pretreat_aircraft_may_remain_configured(self):
        first = mutate_pretreat(
            self.operation,
            self.departure,
            "toggle_configured",
            {},
            None,
        )
        second = mutate_pretreat(
            self.operation,
            self.future_departure,
            "toggle_configured",
            {},
            None,
        )
        self.assertIsNotNone(first.configured_at_utc)
        self.assertIsNotNone(second.configured_at_utc)

    def test_pretreat_reason_is_fixed_and_legacy_evidence_is_preserved(self):
        self.assertIn(
            "reason_for_application", NeoSubZeroPretreatState.__table__.columns
        )
        values = {
            "pass1_start": "",
            "pass1_end": "",
            "pass2_start": "",
            "pass2_end": "",
            "notes": "",
        }
        state = mutate_pretreat(
            self.operation, self.departure, "save_treatment", values, None
        )
        self.assertEqual(state.reason_for_application, DEFAULT_PRETREAT_REASON)

        values["reason_for_application"] = "  Freezing Fog  "
        mutate_pretreat(
            self.operation, self.departure, "save_treatment", values, state
        )
        self.assertEqual(state.reason_for_application, DEFAULT_PRETREAT_REASON)

        state.reason_for_application = 'Legacy reason'
        mutate_pretreat(
            self.operation,
            self.departure,
            "toggle_configured",
            {"reason_for_application": "Snow", "active_precipitation": "Ice"},
            state,
        )
        self.assertEqual(state.reason_for_application, "Legacy reason")
        self.assertEqual(
            pretreat_context(self.gateway, self.operation)["rows"][0][
                "reason_for_application"
            ],
            DEFAULT_PRETREAT_REASON,
        )

    def test_routes_and_permission_defaults(self):
        endpoints = {rule.endpoint for rule in self.app.url_map.iter_rules()}
        self.assertTrue({
            "neosubzero.index", "neosubzero.pretreat", "neosubzero.settings",
            "neosubzero.pretreat_revision_endpoint", "neosubzero.outbound",
            "neosubzero.legacy_coordinator_redirect", "neosubzero.operations", "neosubzero.departure_deice_mutate",
            "neosubzero.outbound_revision_endpoint",
            "neosubzero.coordinator_revision_endpoint",
        } <= endpoints)
        defaults = {key: role for key, role, _ in DEFAULT_PERMISSION_RULES}
        self.assertEqual(defaults["neosubzero.pretreat.view"], "watcher")
        self.assertEqual(defaults["neosubzero.pretreat.edit"], "simulator")
        self.assertEqual(defaults["neosubzero.settings.edit"], "master")

    def test_responsive_template_exposes_locked_pretreat_contract(self):
        with self.app.test_request_context("/neosubzero/pretreat"):
            html = render_template(
                "neonodes/neosubzero/pretreat.html", gateway=self.gateway,
                can_edit=True, revision="r1", surface_labels=SURFACE_LABELS,
                gateway_timezone="America/Chicago",
                refresh_status={"live_screen_refresh_interval_ms": 5000},
                **pretreat_context(self.gateway, self.operation),
            )
        self.assertIn("neosubzero-desktop", html)
        self.assertIn("neosubzero-mobile", html)
        self.assertIn("PASS 1 · TYPE I", html)
        self.assertIn("PASS 2 · TYPE IV", html)
        self.assertIn("Reason for Application", html)
        self.assertIn('value="Pretreat"', html)
        self.assertNotIn("Fuel Status", html)
