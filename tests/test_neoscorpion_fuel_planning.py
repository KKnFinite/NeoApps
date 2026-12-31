import unittest
from unittest.mock import patch
from datetime import date, datetime
from decimal import Decimal

from app import create_app
from app.extensions import db
from app.models import (
    GatewayMembership,
    GatewayNodeRole,
    NeoNode,
    NeoScorpionFuelAssignment,
    NeoScorpionFuelerNickname,
    NeoScorpionFuelTruck,
    NeoScorpionFuelTankState,
    NeoScorpionFuelWorkState,
    NeoScorpionSortAssetState,
    PortalAppAccess,
    SortDateMission,
    SortDateOperation,
    SortDateTailState,
    User,
)
from tests import neoscorpion_off_workflow as off_workflow
from app.services import neoscorpion as fuel
from app.models import NeoScorpionFuelingEvent
from app.services.access_control import ensure_default_gateway_and_nodes
from app.services.neoscorpion import (
    _hanzo_fuel_short,
    complete_fueled_assignment,
    fueler_context,
    hanzo_context,
    mark_fueler_off,
    save_fueler_entry,
)
from app.services.neoscorpion_fuel_planning import plan_fuel_by_tank
from app.services.neoscorpion_schema import NEOSCORPION_ADDITIVE_COLUMNS
from app.services.password_policy import set_user_password
from app.services.permission_rules import ensure_default_permission_rules
from app.services.schema_sync import (
    LOCAL_SQLITE_OPTIONAL_COLUMNS,
    POSTGRES_OPTIONAL_COLUMNS,
)


class NeoScorpionFuelPlanningTest(unittest.TestCase):
    def setUp(self):
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "neoscorpion-planning-test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
                "CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE": datetime(2026, 8, 17, 22, 0),
                "AUTO_BOOTSTRAP_DATABASE": False,
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.gateway = ensure_default_gateway_and_nodes()
        ensure_default_permission_rules()
        self.user = self._add_user("planning_fueler", "grandmaster")
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_hanzo_base_plans_for_all_supported_aircraft(self):
        cases = (
            (
                "B757",
                50000,
                {"ctr": 5000},
                {},
                {"left": "14.600", "ctr": "20.800", "right": "14.600"},
            ),
            (
                "B767ER",
                100000,
                {"ctr": 10000},
                {},
                {"left": "40.200", "ctr": "19.600", "right": "40.200"},
            ),
            (
                "A300",
                70000,
                {"ctr": 10000},
                {},
                {
                    "l_out": "8.200",
                    "l_in": "21.800",
                    "ctr": "10.000",
                    "r_in": "21.800",
                    "r_out": "8.200",
                    "tt": "0.000",
                },
            ),
            (
                "B747-400",
                150000,
                {},
                {"main_l_in": 20000},
                {
                    "main_l_out": "29.300",
                    "main_l_in": "20.000",
                    "main_r_in": "20.000",
                    "main_r_out": "29.300",
                    "reserve_2_l": "25.700",
                    "reserve_3_r": "25.700",
                    "center_wing": "0.000",
                },
            ),
            (
                "B747-8",
                180000,
                {},
                {"main_l_out": 20000, "main_l_in": 50000},
                {
                    "main_l_out": "20.000",
                    "main_l_in": "50.000",
                    "main_r_in": "50.000",
                    "main_r_out": "20.000",
                    "reserve_1_l": "10.300",
                    "reserve_4_r": "10.300",
                    "center_wing": "19.400",
                },
            ),
        )
        for aircraft_type, required, remaining, actual, expected in cases:
            with self.subTest(aircraft_type=aircraft_type):
                planned = plan_fuel_by_tank(
                    aircraft_type,
                    required,
                    remaining_lbs_by_tank=remaining,
                    actual_lbs_by_tank=actual,
                    apu_running=False,
                    apu_allowance_lbs=0,
                )
                self.assertEqual(
                    {
                        code: f"{value / Decimal('1000'):.3f}"
                        for code, value in planned.items()
                    },
                    expected,
                )
                self.assertEqual(sum(planned.values()), Decimal(required))

    def test_apu_allowance_is_applied_once_and_moves_between_sources(self):
        center_source = plan_fuel_by_tank(
            "B757",
            50000,
            remaining_lbs_by_tank={"ctr": 5000},
            apu_running=True,
            apu_allowance_lbs=500,
            apu_source_tank_code="ctr",
        )
        left_source = plan_fuel_by_tank(
            "B757",
            50000,
            remaining_lbs_by_tank={"ctr": 5000},
            apu_running=True,
            apu_allowance_lbs=500,
            apu_source_tank_code="left",
        )

        self.assertEqual(center_source["ctr"], Decimal("21300"))
        self.assertEqual(center_source["left"], Decimal("14600"))
        self.assertEqual(left_source["left"], Decimal("15100"))
        self.assertEqual(left_source["ctr"], Decimal("20800"))
        self.assertEqual(sum(center_source.values()), Decimal("50500"))
        self.assertEqual(sum(left_source.values()), Decimal("50500"))

    def test_remaining_above_wing_plan_rebalances_opposite_wing(self):
        planned = plan_fuel_by_tank(
            "B757",
            25_500,
            remaining_lbs_by_tank={
                "left": 11_800,
                "ctr": 0,
                "right": 13_100,
            },
            apu_running=True,
            apu_allowance_lbs=500,
            apu_source_tank_code="left",
            max_lateral_imbalance_lbs=1_000,
        )
        self.assertEqual(planned["right"], Decimal("13100"))
        self.assertEqual(planned["left"], Decimal("12900"))
        self.assertEqual(planned["ctr"], Decimal("0"))
        self.assertEqual(sum(planned.values()), Decimal("26000"))

    def test_no_plan_when_base_would_exceed_limit(self):
        planned = plan_fuel_by_tank(
            "B757",
            25_500,
            remaining_lbs_by_tank={
                "left": 11_800,
                "ctr": 0,
                "right": 13_100,
            },
            apu_running=True,
            apu_allowance_lbs=500,
            apu_source_tank_code="left",
            max_lateral_imbalance_lbs=100,
        )
        self.assertIsNone(planned)

    def test_balance_the_base_before_adding_apu(self):
        kwargs = dict(
            remaining_lbs_by_tank={"left": 9800, "ctr": 500, "right": 10800},
            apu_running=True, apu_allowance_lbs=900, apu_source_tank_code="left",
        )
        # Base 10500 / 10800 is within 300. The APU must stay on the left.
        self.assertEqual(
            plan_fuel_by_tank("B757", 21800, max_lateral_imbalance_lbs=300, **kwargs),
            {"left": 11400, "ctr": 500, "right": 10800},
        )
        self.assertIsNone(plan_fuel_by_tank("B757", 21800, max_lateral_imbalance_lbs=299, **kwargs))

    def test_opposing_wing_adjustments_are_checked_together(self):
        plan = plan_fuel_by_tank(
            "A300", 70000, remaining_lbs_by_tank={"ctr": 10000, "l_in": 22200, "r_in": 22200},
            apu_running=True, apu_allowance_lbs=400, apu_source_tank_code="l_in",
            max_lateral_imbalance_lbs=0,
        )
        self.assertEqual(plan, {"l_out": 7800, "l_in": 22600, "ctr": 10000,
                                "r_in": 22200, "r_out": 7800, "tt": 0})

    def test_apu_cannot_cover_a_base_below_remaining(self):
        # A gross plan could hide a base shortfall on its APU side.
        self.assertIsNone(plan_fuel_by_tank(
            "B757", 20000, remaining_lbs_by_tank={"left": 10400, "ctr": 0, "right": 9500},
            apu_running=True, apu_allowance_lbs=400, apu_source_tank_code="left",
            max_lateral_imbalance_lbs=500,
        ))

    def test_blank_lateral_limit_only_accepts_balance_improvements(self):
        improved = plan_fuel_by_tank(
            "B757", 25500,
            remaining_lbs_by_tank={"left": 11800, "ctr": 0, "right": 12750},
            apu_running=True, apu_allowance_lbs=500, apu_source_tank_code="left",
        )
        self.assertEqual(improved, {"left": 13250, "ctr": 0, "right": 12750})

        blocked = plan_fuel_by_tank(
            "B757",
            26_000,
            remaining_lbs_by_tank={
                "left": 13_500,
                "ctr": 0,
                "right": 10_000,
            },
            apu_running=False,
            apu_allowance_lbs=0,
        )
        self.assertIsNone(blocked)

    def test_center_remaining_displaces_both_sides_equally(self):
        planned = plan_fuel_by_tank(
            "A300",
            80_000,
            remaining_lbs_by_tank={
                "l_out": 0,
                "l_in": 0,
                "ctr": 5_000,
                "r_in": 0,
                "r_out": 0,
                "tt": 0,
            },
            apu_running=False,
            apu_allowance_lbs=0,
            max_lateral_imbalance_lbs=0,
        )
        left_total = planned["l_out"] + planned["l_in"]
        right_total = planned["r_out"] + planned["r_in"]
        self.assertEqual(planned["ctr"], Decimal("5000"))
        self.assertEqual(left_total, Decimal("37500"))
        self.assertEqual(right_total, Decimal("37500"))
        self.assertEqual(sum(planned.values()), Decimal("80000"))

    def test_defuel_can_plan_below_remaining_without_floor_rebalance(self):
        planned = plan_fuel_by_tank(
            "B757",
            25_500,
            remaining_lbs_by_tank={
                "left": 11_800,
                "ctr": 0,
                "right": 13_100,
            },
            apu_running=True,
            apu_allowance_lbs=500,
            apu_source_tank_code="left",
            max_lateral_imbalance_lbs=1_000,
            rebalance_remaining_floors=False,
        )
        self.assertEqual(
            (planned["left"], planned["right"]),
            (Decimal("13300"), Decimal("12700")),
        )

    def test_mirrored_base_rounding_is_left_biased_to_tenths(self):
        planned = plan_fuel_by_tank(
            "B757",
            27_500,
            apu_running=False,
            apu_allowance_lbs=0,
        )
        self.assertEqual(planned["left"], Decimal("13800"))
        self.assertEqual(planned["right"], Decimal("13700"))
        self.assertEqual(sum(planned.values()), Decimal("27500"))

    def test_apu_source_validation_persistence_and_revision(self):
        operation, _mission, assignment = self._assignment()
        confirmation_time = datetime(2026, 8, 18, 3, 45)

        for source in ("", "foreign_tank"):
            with self.subTest(source=source), self.assertRaisesRegex(
                ValueError,
                "valid APU source tank",
            ):
                save_fueler_entry(
                    self.gateway,
                    self.user,
                    self._form(
                        assignment,
                        apu_running="yes",
                        apu_source_tank_code=source,
                    ),
                    now_utc=confirmation_time,
                )
            db.session.rollback()
        self.assertEqual(NeoScorpionFuelWorkState.query.count(), 0)
        self.assertEqual(NeoScorpionSortAssetState.query.count(), 0)

        first = save_fueler_entry(
            self.gateway,
            self.user,
            self._form(
                assignment,
                apu_running="yes",
                apu_source_tank_code="left",
                remaining_left="10.0",
                remaining_ctr="5.0",
                remaining_right="10.0",
            ),
            now_utc=confirmation_time,
        )
        self.assertEqual(first.revision, 1)
        db.session.commit()
        original_confirmation = first.fuel_work_state.apu_confirmed_at_utc
        original_allowance = first.fuel_work_state.apu_allowance_lbs

        loaded = fueler_context(self.gateway, self.user)["rows"][0]
        self.assertEqual(loaded["apu_source_tank_code"], "left")
        self.assertEqual(loaded["planned_total_display"], "50.4")

        moved = save_fueler_entry(
            self.gateway,
            self.user,
            self._form(
                assignment,
                apu_running="yes",
                apu_source_tank_code="ctr",
            ),
            now_utc=datetime(2026, 8, 18, 4, 15),
        )
        self.assertEqual(moved.revision, 2)
        self.assertEqual(moved.fuel_work_state.apu_source_tank_code, "ctr")
        self.assertEqual(
            moved.fuel_work_state.apu_confirmed_at_utc,
            original_confirmation,
        )
        self.assertEqual(moved.fuel_work_state.apu_allowance_lbs, original_allowance)
        db.session.commit()

        cleared = save_fueler_entry(
            self.gateway,
            self.user,
            self._form(
                assignment,
                apu_running="no",
                apu_source_tank_code="right",
            ),
            now_utc=datetime(2026, 8, 18, 4, 30),
        )
        self.assertEqual(cleared.revision, 3)
        self.assertIsNone(cleared.fuel_work_state.apu_source_tank_code)
        self.assertIsNotNone(operation.id)

    def test_apu_yes_without_source_blocks_off(self):
        operation,mission,assignment=self._assignment()
        truck,stock=off_workflow.assign_truck(self,assignment,self.user,self.user)
        before=off_workflow.revision(operation)
        # APU=yes without its source is rejected at entry, atomically. The
        # physical OFF clock is separate from final APU/data verification.
        with self.assertRaisesRegex(ValueError,'Select a valid APU source tank'):
            save_fueler_entry(self.gateway,self.user,self._form(assignment,apu_running='yes',
                apu_source_tank_code='',remaining_left='10',remaining_ctr='20',remaining_right='20',
                actual_left='11',actual_ctr='20',actual_right='20',transfer_fuel_gallons='150'))
        db.session.rollback()
        work=fuel.current_work(assignment,mission.assigned_tail_number)
        self.assertIsNone(work.apu_running);self.assertIsNone(work.apu_source_tank_code)
        self.assertEqual(off_workflow.revision(operation),before)
        saved=save_fueler_entry(self.gateway,self.user,self._form(assignment,apu_running='not_confirmed',
            remaining_left='10',remaining_ctr='20',remaining_right='20',actual_left='11',actual_ctr='20',
            actual_right='20',transfer_fuel_gallons='150'),now_utc=datetime(2026,8,18,3,45))
        db.session.commit()
        off=mark_fueler_off(self.gateway,self.user,assignment.id,now_utc=datetime(2026,8,18,4))
        db.session.commit()
        self.assertTrue(off.changed);self.assertIs(off.fuel_work_state,saved.fuel_work_state)
        with self.assertRaisesRegex(ValueError,'Confirm APU status and valid source/allowance'):
            off_workflow.submit(self,assignment,self.user)
        db.session.rollback()
        save_fueler_entry(self.gateway,self.user,dict(assignment_id=assignment.id,apu_running='yes',
            apu_source_tank_code='left'),now_utc=datetime(2026,8,18,4,5))
        db.session.commit()
        self.assertTrue(off_workflow.submit(self,assignment,self.user).changed)
        self.assertEqual(work.off_at_utc,datetime(2026,8,18,4))
        self.assertEqual(work.off_by_user_id,self.user.id)
        self.assertEqual(work.apu_source_tank_code,'left')
        self.assertEqual(stock.current_gallons,1000)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(),0)

    def test_blank_and_explicit_zero_render_distinctly_with_planned_column(self):
        _operation, _mission, assignment = self._assignment()
        self._login()

        blank = self.client.get("/neoscorpion/fueler")
        self.assertEqual(blank.status_code, 200)
        self.assertIn(b'<span role="columnheader">Planned</span>', blank.data)
        self.assertIn(b'name="remaining_left" value=""', blank.data)
        self.assertIn(b'name="actual_left" value=""', blank.data)
        self.assertNotIn(b'placeholder="0.0"', blank.data)
        self.assertIn(
            b"Enter all Remaining readings to calculate Planned fuel.",
            blank.data,
        )
        self.assertIn(b'data-planned-tank="left">-</span>', blank.data)

        save_fueler_entry(
            self.gateway,
            self.user,
            self._form(
                assignment,
                apu_running="no",
                remaining_left="0",
                remaining_ctr="0",
                remaining_right="0",
                actual_left="0",
                actual_ctr="0",
                actual_right="0",
            ),
        )
        db.session.commit()
        explicit_zero = self.client.get("/neoscorpion/fueler")
        self.assertIn(b'name="remaining_left" value="0.0"', explicit_zero.data)
        self.assertIn(b'name="actual_left" value="0.0"', explicit_zero.data)
        row = fueler_context(self.gateway, self.user)["rows"][0]
        self.assertEqual(row["remaining_total_display"], "0.0")
        self.assertEqual(row["actual_total_display"], "0.0")
        self.assertTrue(row["planned_ready"])

    def test_dispatch_cleanup_and_authenticated_local_route_smoke(self):
        self._assignment()
        self._login()

        dispatch = self.client.get("/neoscorpion/fuel-dispatch")
        self.assertEqual(dispatch.status_code, 200)
        self.assertNotIn(b"<th>Movement</th>", dispatch.data)
        self.assertIn(b"neoscorpion-table-wrap--sticky", dispatch.data)

        for path in (
            "/neoscorpion",
            "/neoscorpion/fuel-dispatch",
            "/neoscorpion/hanzo",
            "/neoscorpion/fueler",
            "/neoscorpion/truck-manager",
            "/neoscorpion/settings",
            "/neoscorpion/history",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)

    def test_hanzo_renders_existing_plan_read_only_without_status_area(self):
        operation, mission, assignment = self._assignment()
        self._login()

        incomplete = self.client.get("/neoscorpion/hanzo")
        self.assertEqual(incomplete.status_code, 200)
        self.assertIn(b"NEO HANZO PLAN", incomplete.data)
        self.assertIn(b"FUELING INFORMATION", incomplete.data)
        self.assertIn(b"<dt>Truck</dt><dd>\xe2\x80\x94</dd>", incomplete.data)
        self.assertNotIn(b"neoscorpion-hanzo-status", incomplete.data)
        self.assertNotIn(b"neoscorpion-fuel-status-chip", incomplete.data)
        # Account/CSRF and context controls belong to the shared shell. Hanzo's
        # actual content, rather than the whole document, is read-only.
        hanzo_content = incomplete.data.split(b'neoscorpion-hanzo"', 1)[1].split(b'</section>', 1)[0]
        self.assertNotIn(b"<input", hanzo_content)
        self.assertNotIn(b"<select", hanzo_content)

        save_fueler_entry(
            self.gateway,
            self.user,
            self._form(
                assignment,
                apu_running="no",
                remaining_left="10.0",
                remaining_ctr="5.0",
                remaining_right="10.0",
            ),
        )
        db.session.commit()
        rendered = self.client.get("/neoscorpion/hanzo")
        self.assertIn(b"<dt>Required</dt>", rendered.data)
        self.assertIn(b"<dt>Neo Fuel</dt>", rendered.data)
        self.assertIn(b"Planned Total", rendered.data)
        self.assertIn(b"<dt>Effective APU Allowance</dt><dd>0.0</dd>", rendered.data)
        self.assertIn(b"LEFT", rendered.data)
        self.assertIn(b"14.6", rendered.data)
        self.assertIn(b"50.0", rendered.data)
        self.assertEqual(hanzo_context(self.gateway)["rows"][0]["planned_total_display"], "50.0")
        mission.assigned_tail_number = None
        db.session.commit()
        self.assertEqual(
            hanzo_context(self.gateway)["rows"][0]["hanzo_status"],
            "Awaiting tail / aircraft type",
        )
        mission.assigned_tail_number = "N712UP"
        db.session.commit()
        self.assertEqual(
            hanzo_context(self.gateway)["rows"][0]["hanzo_status"],
            "Fuel calculation not configured for this aircraft type yet.",
        )
        self.assertEqual(operation.id, mission.sort_date_operation_id)

    def test_hanzo_estimated_and_actual_off_are_canonical_read_only_fields(self):
        _operation, mission, assignment = self._assignment()
        self._login()
        blank = self.client.get('/neoscorpion/hanzo').get_data(as_text=True)
        self.assertIn('<dt>EST OFF</dt><dd data-hanzo-est-off>-</dd>', blank)
        self.assertIn('<dt>ACTUAL OFF</dt><dd data-hanzo-actual-off>-</dd>', blank)
        def canonical_prediction(rows, *_args, **_kwargs):
            for row in rows:
                row['physical_off_forecast'] = {'likely': datetime(2026, 8, 18, 7, 45)}
        with patch('app.services.neoscorpion._attach_fueling_timing', side_effect=canonical_prediction):
            row = hanzo_context(self.gateway)['rows'][0]
            self.assertEqual(row['hanzo_est_off_time'], '02:45')
            self.assertEqual(row['hanzo_actual_off_time'], '-')
        work = NeoScorpionFuelWorkState(fuel_assignment_id=assignment.id, tail_number='N412UP',
                                       off_at_utc=datetime(2026, 8, 18, 7, 40))
        db.session.add(work)
        assignment.completed_at_utc = datetime(2026, 8, 18, 8, 30)
        db.session.commit()
        row = hanzo_context(self.gateway)['rows'][0]
        self.assertEqual(row['hanzo_actual_off_time'], '02:40')
        html = self.client.get('/neoscorpion/hanzo').get_data(as_text=True)
        self.assertIn('<dt>ACTUAL OFF</dt><dd data-hanzo-actual-off>02:40</dd>', html)
        self.assertNotIn('data-hanzo-actual-off>03:30', html)
        work.off_at_utc = None
        db.session.commit()
        self.assertEqual(hanzo_context(self.gateway)['rows'][0]['hanzo_actual_off_time'], '-')

    def test_hanzo_fueling_identity_timing_and_required_warning(self):
        _operation, mission, assignment = self._assignment()
        truck = NeoScorpionFuelTruck(
            gateway_id=self.gateway.id, truck_number="422808", capacity_gallons=20000,
        )
        db.session.add(truck)
        db.session.flush()
        assignment.assigned_truck_id = truck.id
        db.session.add(NeoScorpionFuelerNickname(
            gateway_id=self.gateway.id, user_id=self.user.id,
            nickname="JAKE", nickname_key="jake",
        ))
        db.session.commit()
        self._login()
        blank = self.client.get("/neoscorpion/hanzo").get_data(as_text=True)
        self.assertIn("JAKE", blank)
        self.assertIn("422808", blank)
        self.assertIn("<dt>On</dt><dd>—</dd>", blank)
        self.assertIn("<dt>Off</dt><dd>—</dd>", blank)
        self.assertNotIn('class="is-fuel-short"', blank)

        from tests.neoscorpion_evidence_fixture import FuelCycle
        import copy
        cycle = FuelCycle(self.gateway, _operation, mission, self.user, self.user, truck, assignment=assignment)
        cycle.assign(datetime(2026,8,18,7,10), current_gallons=10000)
        cycle.on(datetime(2026,8,18,7,15))
        cycle.save(datetime(2026,8,18,7,30), apu_running='no', remaining_left='6', remaining_ctr='0',
            remaining_right='6', actual_left='14.6', actual_ctr='20.8', actual_right='14.6', transfer_fuel_gallons='3000')
        cycle.off(datetime(2026,8,18,7,40))
        row = hanzo_context(self.gateway)['rows'][0]
        self.assertEqual((row['hanzo_on_time'], row['hanzo_off_time']), ('02:15','02:40'))
        cycle.submit(datetime(2026,8,18,7,41)); event = cycle.complete(datetime(2026,8,18,7,45)).fueling_event
        frozen = (event.id,event.fuel_work_state_id,event.started_at_utc,event.ended_at_utc,
            event.transfer_fuel_gallons,copy.deepcopy(event.performance_snapshot))
        completed = self.client.get('/neoscorpion/hanzo').get_data(as_text=True)
        self.assertIn('JAKE', completed)
        self.assertIn('<dt>Off</dt><dd>02:40</dd>', completed)
        # A separate unassigned mission does not reopen or relabel the completed visit.
        pending = FuelCycle.create(self.gateway, _operation, self.user, self.user, truck,
            flight='UPS1502', tail='N491UP')
        db.session.commit()
        unassigned_row = next(r for r in hanzo_context(self.gateway)['rows'] if r['mission'].id == pending.mission.id)
        self.assertEqual(unassigned_row['hanzo_fueler_name'], '—')
        self.assertIsNone(unassigned_row['assigned_truck'])
        self.assertEqual((event.id,event.fuel_work_state_id,event.started_at_utc,event.ended_at_utc,
            event.transfer_fuel_gallons,event.performance_snapshot), frozen)
        for neo, required, expected in ((49999, 50000, True), (50000, 50000, False),
                                        (50001, 50000, False), (None, 50000, False)):
            self.assertEqual(_hanzo_fuel_short(required, neo), expected)
        self.assertFalse(_hanzo_fuel_short(None, 50000))

    def test_source_aware_fueler_workflow_preserves_source_through_off(self):
        operation,mission,assignment=self._assignment()
        truck,stock=off_workflow.assign_truck(self,assignment,self.user,self.user)
        before=off_workflow.revision(operation)
        saved=save_fueler_entry(self.gateway,self.user,self._form(assignment,apu_running='yes',
            apu_source_tank_code='ctr',remaining_left='10.0',remaining_ctr='20.0',remaining_right='20.0',
            actual_left='9.6',actual_ctr='20.0',actual_right='20.0',transfer_fuel_gallons='1'),
            now_utc=datetime(2026,8,18,3,45))
        self.assertEqual(saved.revision,before+1);db.session.commit()
        work=saved.fuel_work_state
        identity=(work.id,work.visit_number,work.physical_sequence_number,work.physical_truck_id,work.tail_number)
        snapshot=(work.apu_source_tank_code,work.apu_confirmed_at_utc,work.apu_allowance_lbs)
        self.assertEqual(snapshot,('ctr',datetime(2026,8,18,3,45),400))
        off=mark_fueler_off(self.gateway,self.user,assignment.id,now_utc=datetime(2026,8,18,4))
        self.assertEqual(off.revision,before+2);db.session.commit();db.session.refresh(work)
        self.assertEqual((work.id,work.visit_number,work.physical_sequence_number,work.physical_truck_id,work.tail_number),identity)
        self.assertEqual((work.apu_source_tank_code,work.apu_confirmed_at_utc,work.apu_allowance_lbs),snapshot)
        self.assertEqual((work.off_at_utc,work.off_by_user_id),(datetime(2026,8,18,4),self.user.id))
        self.assertEqual(work.physical_truck_id,truck.id)
        self.assertFalse(mark_fueler_off(self.gateway,self.user,assignment.id,
            now_utc=datetime(2026,8,18,4,1)).changed)
        self.assertEqual(stock.current_gallons,1000)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(),0)

    def test_apu_source_schema_contract_is_additive(self):
        self.assertIn(
            "apu_source_tank_code",
            NeoScorpionFuelWorkState.__table__.columns,
        )
        self.assertEqual(
            LOCAL_SQLITE_OPTIONAL_COLUMNS["neoscorpion_fuel_work_states"][
                "apu_source_tank_code"
            ],
            "VARCHAR(32)",
        )
        self.assertEqual(
            POSTGRES_OPTIONAL_COLUMNS["neoscorpion_fuel_work_states"][
                "apu_source_tank_code"
            ],
            "VARCHAR(32)",
        )
        self.assertEqual(
            NEOSCORPION_ADDITIVE_COLUMNS["neoscorpion_fuel_work_states"][
                "apu_source_tank_code"
            ],
            "VARCHAR(32)",
        )

    def _assignment(self):
        operation = SortDateOperation(
            generated_by_user_id=self.user.id,
            gateway_id=self.gateway.id,
            sort_date=date(2026, 8, 17),
            gateway_code=self.gateway.code,
            sort_name="night",
            window_minutes=60,
        )
        db.session.add(operation)
        db.session.flush()
        mission = SortDateMission(
            sort_date=operation.sort_date,
            gateway_code=self.gateway.code,
            sort_name="night",
            sort_date_operation_id=operation.id,
            mission_type="departure",
            mission_source="manual",
            flight_number="UPS1501",
            origin=self.gateway.code,
            destination="SDF",
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 8, 17, 23, 0),
            planned_datetime_utc=datetime(2026, 8, 18, 4, 0),
            planned_source="manual",
            planned_fuel_load=50000,
            assigned_tail_number="N412UP",
            tail_source="manual",
            fuel_status="waiting",
            departure_status="loading",
        )
        db.session.add(mission)
        db.session.flush()
        assignment = NeoScorpionFuelAssignment(
            sort_date_operation_id=operation.id,
            sort_date_mission_id=mission.id,
            assigned_fueler_user_id=self.user.id,
        )
        db.session.add_all(
            [
                assignment,
                SortDateTailState(
                    sort_date=operation.sort_date,
                    gateway_code=self.gateway.code,
                    sort_name="night",
                    tail_number="N412UP",
                    aircraft_type="757",
                    aircraft_type_source="derived",
                ),
            ]
        )
        db.session.commit()
        return operation, mission, assignment

    @staticmethod
    def _form(assignment, **values):
        return {
            "assignment_id": str(assignment.id),
            "transfer_fuel_gallons": "",
            "notes": "",
            **values,
        }

    def _add_user(self, username, role):
        user = User(
            username=username,
            email=f"{username}@example.test",
            first_name="Planning",
            last_name="Fueler",
            role="watcher",
            is_active=True,
        )
        set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        membership = GatewayMembership(
            user_id=user.id,
            gateway_id=self.gateway.id,
            status="approved",
            is_active=True,
        )
        db.session.add(membership)
        db.session.flush()
        scorpion = NeoNode.query.filter_by(code="scorpion").one()
        db.session.add_all(
            [
                PortalAppAccess(
                    user_id=user.id,
                    app_code="neogateway",
                    status="approved",
                    role=role,
                    is_active=True,
                ),
                GatewayNodeRole(
                    gateway_membership_id=membership.id,
                    node_id=scorpion.id,
                    role=role,
                    is_active=True,
                ),
            ]
        )
        return user

    def _login(self):
        self.client.post(
            "/login",
            data={"email": self.user.email, "password": "TestPassword123!"},
        )


if __name__ == "__main__":
    unittest.main()
