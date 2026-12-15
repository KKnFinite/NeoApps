"""Dispatch-only ordering; operational enrichment retains its original input."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Item
from unittest.mock import patch

from app.neonodes.neoscorpion.routes import _dispatch_presentation_context, _dispatch_presentation_key
from tests import test_neoscorpion_operational_timeline as timeline
from app.services import neoscorpion as service
from app.extensions import db


def row(identifier, arrival=None, *, status="assigned", present="Scheduled", etd=None, done=None):
    return dict(mission=Item(id=identifier, flight_number=f"UPS{identifier}", eta_datetime_utc=None,
        planned_datetime_utc=etd, fuel_completed_at_utc=None), arrival_mission=arrival,
        assignment=Item(completed_at_utc=done, fuel_on_board_at_utc=done if status=="fob" else None),
        dispatch_status_key=status, arrival_status=present)


class DispatchOrderTest(unittest.TestCase):
    def ordered(self, rows):
        return [r["mission"].id for r in sorted(rows, key=lambda row:_dispatch_presentation_key(row,'arrival'))]

    def test_completed_and_fob_last_by_etd_not_completion_time(self):
        at=datetime(2026,10,14,4)
        rows=[row(1,status="complete",done=at,etd=at+timedelta(hours=2)),row(2),
              row(3,status="fob",done=at+timedelta(minutes=1),etd=at),row(4,status="complete",done=at)]
        self.assertEqual(self.ordered(rows),[2,3,1,4])

    def test_etd_mode_midnight_missing_and_completed_last(self):
        at=datetime(2026,10,13,23,55)
        rows=[row(1,etd=at+timedelta(minutes=10)),row(2,etd=at),row(3),
              row(4,status="fob",etd=at-timedelta(hours=1)),row(5,status="complete")]
        self.assertEqual([r["mission"].id for r in sorted(rows,key=lambda r:_dispatch_presentation_key(r,"etd"))],
                         [2,1,3,4,5])

    def test_actual_then_eta_then_schedule_and_midnight_not_etd(self):
        at=datetime(2026,10,13,23,55)
        arrivals=[Item(actual_block_in_datetime_utc=at,eta_datetime_utc=at+timedelta(hours=3),planned_datetime_utc=at),
                  Item(actual_block_in_datetime_utc=None,eta_datetime_utc=at+timedelta(minutes=10),planned_datetime_utc=at-timedelta(hours=3)),
                  Item(actual_block_in_datetime_utc=None,eta_datetime_utc=None,planned_datetime_utc=at+timedelta(minutes=20))]
        rows=[row(i+1,a,etd=at+timedelta(hours=6-i)) for i,a in enumerate(arrivals)]
        self.assertEqual(self.ordered([rows[2],row(4),rows[1],rows[0]]),[1,2,3,4])
        rows[0]["arrival_mission"].actual_block_in_datetime_utc=at.replace(tzinfo=timezone.utc)
        self.assertEqual(self.ordered(rows),[1,2,3])

    def test_primary_present_group_unknown_after_known_within_group(self):
        at=datetime(2026,10,14,1)
        known=lambda t: Item(actual_block_in_datetime_utc=None,eta_datetime_utc=t,planned_datetime_utc=None)
        self.assertEqual(self.ordered([row(1,known(at)),row(2,known(at+timedelta(minutes=1)),present="Arrived"),
                                     row(3,present="On Ground")]),[2,3,1])

    def test_etd_flight_id_tiebreakers_and_reactivation(self):
        at=datetime(2026,10,14,1)
        arrival=Item(actual_block_in_datetime_utc=None,eta_datetime_utc=at,planned_datetime_utc=None)
        rows=[row(4,arrival,etd=at+timedelta(hours=2)),row(3,arrival,etd=at+timedelta(hours=1)),
              row(2,arrival,etd=at+timedelta(hours=1)),row(1,arrival,status="complete",done=at,etd=at)]
        rows[1]["mission"].flight_number=rows[2]["mission"].flight_number
        self.assertEqual(self.ordered(rows),[2,3,4,1])
        rows[3]["dispatch_status_key"]="assigned"
        rows[3]["assignment"].completed_at_utc=None
        self.assertEqual(self.ordered(rows),[1,2,3,4])

    def test_only_final_presentation_copies_rows_not_projection_or_plan(self):
        at=datetime(2026,10,14,1)
        rows=[row(1),row(2,Item(actual_block_in_datetime_utc=at),present='Arrived')]
        for item in rows:
            item.update(action_count=0, mission_data_action=False)
            item['mission'].planned_fuel_load = 25000
        context=dict(rows=rows,truck_visuals=[],spear_plan=None)
        with patch("app.neonodes.neoscorpion.routes.fuel_dispatch_context",return_value=context) as core:
            result=_dispatch_presentation_context(object(),include_asset_choices=True)
        self.assertEqual([r["mission"].id for r in result["rows"]],[2,1])
        self.assertEqual([r["mission"].id for r in context["rows"]],[1,2])
        self.assertNotIn("dispatch_arrival_rank",context["rows"][0])
        self.assertEqual([r["dispatch_arrival_rank"] for r in result["rows"]],[0,1])
        self.assertEqual([r["dispatch_etd_rank"] for r in result["rows"]],[1,0])
        self.assertIs(result["truck_visuals"],context["truck_visuals"])
        self.assertIs(result["spear_plan"],context["spear_plan"])
        core.assert_called_once()

    def test_primary_off_is_pure_time_and_completed_use_selected_secondary(self):
        at=datetime(2026,10,14,1)
        arrival=lambda n:Item(actual_block_in_datetime_utc=None,eta_datetime_utc=at+timedelta(minutes=n),planned_datetime_utc=None)
        rows=[row(1,arrival(3),etd=at,present='Scheduled'),
              row(2,arrival(2),etd=at+timedelta(minutes=3),present='Arrived'),
              row(3,arrival(1),etd=at+timedelta(minutes=2),present='On Ground'),
              row(4,arrival(8),etd=at-timedelta(hours=1),status='complete'),
              row(5,arrival(7),etd=at,status='fob')]
        order=lambda mode,primary:[r['mission'].id for r in sorted(rows,key=lambda r:_dispatch_presentation_key(r,mode,primary))]
        self.assertEqual(order('etd',True),[3,2,1,4,5])
        self.assertEqual(order('etd',False),[1,3,2,4,5])
        self.assertEqual(order('arrival',True),[3,2,1,5,4])
        self.assertEqual(order('arrival',False),[3,2,1,5,4])
        rows[0]['mission'].eta_datetime_utc=at+timedelta(minutes=10)
        self.assertEqual(order('etd',False),[3,2,1,4,5])


class DispatchReactivationTest(unittest.TestCase):
    setUp=timeline.OperationalTimelineTest.setUp
    from tests.neoscorpion_reactivation_workflow import prepare
    save=timeline.OperationalTimelineTest.save
    off=timeline.OperationalTimelineTest.off
    final_data=timeline.OperationalTimelineTest.final_data

    def test_valid_followup_returns_completed_mission_to_unfinished(self):
        self.prepare(); self.save(self.start+timedelta(minutes=10),**self.final_data()); self.off()
        from tests.neoscorpion_handoff_fixture import submit_fueler_only
        from tests.neoscorpion_reactivation_workflow import event_snapshot
        from app.models import NeoScorpionFuelingEvent,NeoScorpionFuelWorkState
        self.assertIsNone(self.assignment.completed_at_utc)
        self.assertEqual((NeoScorpionFuelingEvent.query.count(),self.selection.current_gallons),(0,10000))
        submit_fueler_only(self.gateway,self.assignment.id,now_utc=self.start+timedelta(minutes=13))
        db.session.commit()
        self.assertEqual(self.work.fueler_submitted_by_user_id,self.fueler.id)
        self.assertIsNone(self.assignment.completed_at_utc)
        service.complete_fueled_assignment(self.gateway,self.dispatcher,self.assignment.id,now_utc=self.start+timedelta(minutes=14))
        db.session.commit()
        event=NeoScorpionFuelingEvent.query.one();original=event_snapshot(event)
        identity=(self.mission.id,self.mission.assigned_tail_number,self.work.id,self.work.visit_number)
        finalized=self.work.physical_finalized_at_utc
        self.assertEqual(self.selection.current_gallons,7000)
        self.assertFalse(service.complete_fueled_assignment(self.gateway,self.dispatcher,self.assignment.id).changed)
        db.session.commit()
        self.assertEqual(event_snapshot(event),original)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(),1)
        # An aircraft without an inbound is assumed present. Give it a later
        # ETD so reactivation (rather than an earlier ETD) decides this order.
        other=self.fixture._mission("UPS902","N492UP",25000,2)
        other.planned_datetime_utc=self.mission.planned_datetime_utc+timedelta(hours=1)
        other.planned_datetime_local=self.mission.planned_datetime_local+timedelta(hours=1)
        db.session.commit()
        finished=_dispatch_presentation_context(self.gateway)["rows"]
        self.assertEqual([r["mission"].id for r in finished],[other.id,self.mission.id])
        service.start_follow_up_fuel_cycle(self.gateway,self.dispatcher,self.assignment.id,"uplift","35.0",None,None,
            now_utc=self.start+timedelta(minutes=20),expected_cycle=1,expected_tail="N491UP")
        db.session.commit()
        fresh=db.session.get(NeoScorpionFuelWorkState,self.assignment.active_work_state_id)
        self.assertNotEqual(fresh.id,self.work.id)
        self.assertEqual((self.assignment.current_cycle_number,fresh.physical_cycle_number),(2,2))
        self.assertIsNone(fresh.on_at_utc);self.assertIsNone(fresh.off_at_utc)
        self.assertIsNone(fresh.fueler_submitted_at_utc)
        self.assertTrue(all(tank.actual_lbs is None for tank in fresh.tank_states))
        self.assertEqual([tank.remaining_lbs for tank in sorted(fresh.tank_states,key=lambda t:t.id)],[15000,0,15000])
        self.assertIsNone(self.assignment.transfer_fuel_gallons)
        self.assertIsNone(self.assignment.completed_at_utc)
        self.assertEqual(self.work.physical_finalized_at_utc,finalized)
        self.assertEqual((self.mission.id,self.mission.assigned_tail_number,self.work.id,self.work.visit_number),identity)
        self.assertEqual(event_snapshot(event),original)
        self.assertEqual((NeoScorpionFuelingEvent.query.count(),self.selection.current_gallons),(1,7000))
        self.arrival.actual_block_in_datetime_utc=self.start-timedelta(hours=1)
        db.session.commit()
        active=_dispatch_presentation_context(self.gateway)["rows"]
        self.assertEqual(active[0]["mission"].id,self.mission.id)
        self.assertNotIn(active[0]["dispatch_status_key"],{"complete","fob"})
