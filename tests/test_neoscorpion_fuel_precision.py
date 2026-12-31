from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row
import unittest

from app.services import neoscorpion_handoff as h
from app.services.neoscorpion import _fuel_work_calculation, calculate_apu_allowance_lbs, format_display_thousands, lbs_to_gallons
from app.services.neoscorpion_fuel_math import allowance_lbs, consumed_lbs, final_neo_lbs, uplift_allowance_lbs
from app.services.neoscorpion_simulator import _uplift_quantities


class FuelPrecisionTest(unittest.TestCase):
    def test_measure_then_subtract_then_floor(self):
        for values, apu, gross, final in (
            ([12340, 12340], 600, 24680, 24000),
            ([12150, 10000, 12150], 300, 34300, 34000),
            ([34350], 400, 34350, 33900),
            ([25250], 400, 25250, 24800),
            ([25150], 150, 25150, 25000),
        ):
            tanks = {i: Row(remaining_lbs=0, actual_lbs=v) for i, v in enumerate(values)}
            result = _fuel_work_calculation(list(enumerate(values)), tanks, True, apu)
            self.assertEqual(result[3:], (gross, final))
            self.assertEqual(D(format_display_thousands(gross))*1000, gross)
        self.assertIsNone(final_neo_lbs(None, 300))
        self.assertEqual(final_neo_lbs(399, 400), -100)  # never turn invalid evidence into zero

    def test_manual_forward_and_legacy_publication(self):
        from app.services.neoscorpion_direct_entry import _published_neo
        legacy = dict(tanks={'a':{'actual_lbs':46640}},apu_running=True,apu_allowance_lbs=300)
        self.assertEqual(_published_neo(legacy),46340)
        self.assertEqual(_published_neo(dict(legacy,neo_fuel_lbs=46300)),46300)
        self.assertEqual(h.budget(D("24.9908117"),D(300),300),400)
        self.assertEqual(lbs_to_gallons(46100+400-46240,D("6.9")),38)

    def test_decimal_boundaries(self):
        for raw, standard, uplift in [(0,0,0),(10,50,100),(50,50,100),(100,100,100),
                                     (110,150,200),(150,150,200),(210,250,300),
                                     (300,300,300),(350,350,400),(1140,1150,1200)]:
            self.assertEqual(allowance_lbs(raw), standard)
            self.assertEqual(uplift_allowance_lbs(raw), uplift)
        for offset, ceiling, floor in ((-1,100,9900),(0,100,10000),(1,150,10000)):
            end = datetime(2026, 12, 18)
            elapsed = consumed_lbs(end-timedelta(minutes=20, microseconds=offset), end, D(".3"))
            self.assertEqual(allowance_lbs(elapsed), ceiling)
            self.assertEqual(final_neo_lbs(10100+offset, 100), floor)
        automatic = calculate_apu_allowance_lbs(end, 0, end-timedelta(minutes=28), D(".3"))
        forward = calculate_apu_allowance_lbs(end, 0, end-timedelta(minutes=28), D(".3"), uplift=True)
        self.assertEqual((automatic, forward), (150, 200))
        self.assertEqual(h.budget(D(1140), D(140), forward), 1400)

    def setUp(self):
        self.off = datetime(2026,12,18,5,56,11,528650)
        self.start = datetime(2026,12,18,8,28,32,600470)
        self.confirm = datetime(2026,12,18,8,35,31,207444)
        self.parent = Row(id=2, physical_cycle_number=1, tail_number="TEST",
                          apu_running=True, apu_source_tank_code="ctr",
                          off_at_utc=self.off, applied_apu_rate_thousand_lbs_per_hour=D(".3000"),
                          departure=datetime(2026,12,18,9,2))
        self.mission = Row(id=7, assigned_tail_number="TEST", planned_datetime_utc=self.parent.departure)
        self.sort = Row(window_minutes=0)
        self.tanks = dict(left=14800, ctr=6600, right=14700)

    def inherit(self):
        return h.inherited(self.parent, self.tanks, self.mission, self.sort, self.start)

    def test_overnight_gap_and_fresh_readings(self):
        plan = self.inherit()
        self.assertEqual(D(plan["elapsed"]), D("761.755985"))
        self.assertEqual(h.remaining(plan), dict(left=14800,ctr=5840,right=14700))
        plan = h.revise(plan, {"remaining_left"}, self.confirm, True, "ctr")
        self.assertEqual(D(plan["elapsed"]), D("796.6398995"))
        baseline, extra = h.demand_baseline(plan, sum(h.remaining(plan).values()), 200)
        self.assertEqual((baseline,extra), (36100,1000))
        self.assertEqual(lbs_to_gallons(36000+extra-baseline,D("6.9")),130)
        self.assertEqual(h.revise(plan, {}, self.confirm+timedelta(minutes=7), True,"ctr"), plan)
        measured = h.revise(plan, {"remaining_ctr"}, self.confirm, True, "ctr")
        self.assertEqual(h.demand_baseline(measured, 35300, 200), (35300,200))
        self.assertEqual(self.tanks["ctr"],6600)
        self.assertEqual(final_neo_lbs(37100,200),36900)
        self.assertEqual(final_neo_lbs(46640,300),46300)

    def test_missing_clock_source_or_rate(self):
        for field, value in (("apu_source_tank_code",None),("off_at_utc",None),
                             ("applied_apu_rate_thousand_lbs_per_hour",None)):
            with self.subTest(field=field):
                before = getattr(self.parent,field)
                setattr(self.parent,field,value)
                plan = self.inherit()
                self.assertIn("uncertain",plan)
                self.assertEqual(h.remaining(plan), self.tanks)
                setattr(self.parent,field,before)
        self.parent.apu_running=False
        self.assertEqual(h.remaining(self.inherit()), self.tanks)

    def test_depleted_source_never_borrows_from_another_tank(self):
        self.tanks["ctr"] = 350
        plan = self.inherit()
        self.assertTrue(plan["depleted"])
        self.assertEqual(h.remaining(plan), dict(self.tanks, ctr=0))
        confirmed = h.revise(plan, {}, self.confirm, True, "ctr")
        self.assertEqual(D(confirmed["elapsed"]), 350)
        self.assertEqual(h.remaining(confirmed), dict(self.tanks, ctr=0))
        self.assertEqual(h.demand_baseline(confirmed,29500,200), (29850,600))

    def test_off_confirmation_keeps_only_activation_estimate_until_fresh(self):
        plan = self.inherit()
        stopped = h.revise(plan, {}, self.confirm, False, None)
        self.assertEqual(stopped["through"], self.start.isoformat())
        self.assertEqual(stopped["elapsed"], plan["elapsed"])
        self.assertIn("unknown", stopped["uncertain"])
        self.assertEqual(h.demand_baseline(stopped,35340,0), (36100,800))
        measured = h.revise(stopped, {"remaining_ctr"}, self.confirm, False, None)
        self.assertNotIn("uncertain", measured)
        self.assertEqual(h.demand_baseline(measured,35340,0), (35340,0))

    def test_simulator_only_reveals_dated_evidence(self):
        prior = [Row(fuel_work_state_id=2,ended_at_utc=self.off)]
        current = Row(fuel_work_state_id=3,transfer_fuel_gallons=300)
        def replay(edits):
            return _uplift_quantities(self.mission,self.sort,self.start,36000,
                (self.start,self.parent,self.tanks),prior,[current],{3:edits},[(None,D("6.9"),0,D(0))],lambda t:t)
        later = [(self.confirm,{"ctr":5000,"_running":True,"_source":"ctr","_manual":300})]
        self.assertEqual(replay([]),replay(later)[:1])
        self.assertEqual(replay(later)[1][:2],(self.confirm,261))
        before = replay(later)
        current.transfer_fuel_gallons=4000
        self.assertEqual(replay(later),before)
        current.ended_at_utc = self.confirm
        self.assertEqual(replay(later+[(self.confirm+timedelta(minutes=5),{"ctr":1})]),before)
        # Only the first receipt is known at the second truck's start.
        second = self.confirm + timedelta(minutes=5)
        steps = [(None, D("6.9"), 0, D(0)), (second, D("6.5"), 50, D("345"))]
        mixed = _uplift_quantities(self.mission,self.sort,self.start,36000,
            (self.start,self.parent,self.tanks),prior,[current],{3:later},steps,lambda t:t)
        self.assertEqual(mixed[:-1], before)
        self.assertEqual(mixed[-1][:2], (second, 274))
        self.parent.tail_number="OTHER"
        self.assertEqual(replay(later),[])
