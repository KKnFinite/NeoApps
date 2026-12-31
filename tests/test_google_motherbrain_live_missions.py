from datetime import date, datetime, time
import unittest
from unittest.mock import patch
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    MasterFlightSchedule,
    MotherBrainAlert,
    SortDateGoogleMissionLink,
    SortDateMission,
    SortDateOperation,
    SortDateParkingAssignment,
    SortDateTailState,
)
from app.services.google_motherbrain_live_missions import (
    GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
    apply_google_motherbrain_live_mission_batch,
    apply_google_motherbrain_live_rows,
)
from app.services.google_motherbrain_live_polling import (
    google_motherbrain_live_polling_enabled,
)


class GoogleMotherBrainLiveMissionTest(unittest.TestCase):
    def setUp(self):
        TestConfig = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "google-live-mission-test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
                "DEFAULT_GATEWAY_TIMEZONE": "America/Chicago",
            },
        )
        self.app = create_app(TestConfig)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.gateway = Gateway(code="RFD", name="NeoGateway", is_active=True)
        db.session.add(self.gateway)
        db.session.flush()
        self.operation = self._operation(date(2026, 8, 7), "night")
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_normal_departures_do_not_reload_the_sort_to_clear_each_hot_flag(self):
        rows = [self._outbound(4, "901", "N101UP"), self._outbound(5, "902", "N102UP")]
        self.assertEqual(self._apply_departures(*rows)["applied_count"], 2)
        def parking(tail):
            return SortDateParkingAssignment(sort_date_operation_id=self.operation.id,
                                             tail_number=tail, is_hot=True)
        target, other = parking("N101UP"), parking("N101UPX")
        db.session.add_all([target, other])
        db.session.commit()
        sql = []
        def record(conn, cursor, statement, *args):
            sql.append(' '.join(statement.lower().split()))
        event.listen(db.engine, 'before_cursor_execute', record)
        try:
            self.assertEqual(self._apply_departures(*rows)["applied_count"], 2)
        finally:
            event.remove(db.engine, 'before_cursor_execute', record)
        self.assertFalse(target.is_hot)
        self.assertTrue(other.is_hot)
        self.assertFalse(any('from sort_date_missions ' in s and
                             'assigned_tail_number is not null' in s for s in sql))

    def test_existing_current_sort_mission_is_reused_and_source_preserved(self):
        master = self._master("arrival", "UPS0947", "SDF", "RFD", time(23, 0))
        mission = self._mission(
            "arrival",
            "UPS0947",
            tail="N457UP",
            origin="SDF",
            source="master",
            master_id=master.id,
        )
        db.session.commit()

        result = self._apply_arrivals(self._inbound(4, "5X947", "N457UP", status="DEP"))
        db.session.commit()

        self.assertEqual(result["results"][0]["mission_id"], mission.id)
        self.assertFalse(result["results"][0]["created"])
        self.assertEqual(db.session.get(SortDateMission, mission.id).mission_source, "master")
        self.assertEqual(SortDateMission.query.count(), 1)

    def test_missing_mission_is_current_sort_only_with_google_provenance(self):
        result = self._apply_arrivals(self._inbound(4, "947", "N457UP"))
        db.session.commit()

        mission = db.session.get(SortDateMission, result["results"][0]["mission_id"])
        self.assertEqual(mission.sort_date_operation_id, self.operation.id)
        self.assertEqual(mission.flight_number, "UPS0947")
        self.assertEqual(mission.mission_source, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)
        self.assertIsNone(mission.master_flight_schedule_id)

    def test_correlated_row_updates_same_mission_when_flight_changes(self):
        first = self._apply_arrivals(self._inbound(22, "947", "N457UP"))
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]

        second = self._apply_arrivals(self._inbound(22, "955", "N457UP"))
        db.session.commit()

        self.assertEqual(second["results"][0]["mission_id"], mission_id)
        self.assertEqual(db.session.get(SortDateMission, mission_id).flight_number, "UPS0955")
        self.assertEqual(SortDateMission.query.count(), 1)

    def test_reused_outbound_row_preserves_both_ewr_flights(self):
        first = self._apply_departures(self._outbound(4, "901", "N101UP", destination="EWR"))["results"][0]
        original = db.session.get(SortDateMission, first["mission_id"])
        original.fuel_status = "complete"
        db.session.commit()
        changed = self._apply_departures(self._outbound(4, "902", "N202UP", destination="EWR"),
                                         self._outbound(5, "901", "N101UP", destination="EWR"))
        self.assertEqual(changed["applied_count"], 2)
        new_id, original_id = (row["mission_id"] for row in changed["results"])
        self.assertNotEqual(new_id, original_id)
        self.assertEqual(original_id, original.id)
        self.assertEqual((original.flight_number, original.assigned_tail_number, original.fuel_status),
                         ("UPS0901", "N101UP", "complete"))
        self.assertEqual(db.session.get(SortDateMission, new_id).assigned_tail_number, "N202UP")

    def test_existing_hot_flight_wins_over_stale_google_row_link(self):
        original=self._apply_departures(self._outbound(4,'950','N950UP',destination='SDF'))['results'][0]
        hot=self._mission('departure','UPS9329',tail='N329UP',destination='HOT')
        hot.fuel_status='complete';hot_id=hot.id
        from app.services.parking_plan import set_tail_hot
        set_tail_hot(self.operation,'N329UP',True)
        db.session.commit()
        for _ in range(3):
            result=self._apply_departures(self._outbound(4,'5X09329','N329UP',destination='HOT'))
            db.session.commit()
            self.assertEqual(result['applied_count'],1,result)
            self.assertEqual(result['results'][0]['mission_id'],hot_id)
            self.assertFalse(result['results'][0]['created'])
        self.assertEqual(SortDateMission.query.count(),2)
        self.assertEqual(db.session.get(SortDateMission,original['mission_id']).flight_number,'UPS0950')
        self.assertEqual((hot.flight_number,hot.assigned_tail_number,hot.destination,hot.fuel_status),('UPS9329','N329UP','HOT','complete'))
        self.assertEqual(self._tail_state('N329UP').operational_status,'hot')
        self.assertEqual(SortDateGoogleMissionLink.query.filter_by(source_row=4).one().sort_date_mission_id,hot_id)

    def test_production_hot_inbound_and_outbound_echo_preserve_both_canonical_identities(self):
        self._apply_arrivals(self._inbound(4,'9329','N460UP',origin='HOT',status='HOT',planned='-',operational='-'))
        db.session.commit()
        arrival=SortDateMission.query.filter_by(mission_type='arrival').one()
        hot=SortDateMission.query.filter_by(mission_type='departure').one()
        db.session.add(SortDateParkingAssignment(sort_date_operation_id=self.operation.id,tail_number='N460UP',
            ramp_code='D',position_code='D02',lane_number=1,note='Original parking evidence'))
        db.session.commit()
        def snapshot():
            return [(m.id,m.flight_number,m.assigned_tail_number,m.mission_source,m.origin,m.destination,m.fuel_status,m.departure_status,m.updated_at)
                for m in SortDateMission.query.order_by(SortDateMission.id)]
        before=snapshot();parking=SortDateParkingAssignment.query.one();parking_stamp=parking.updated_at
        for row,missing in ((4,'-'),(4,''),(19,None),(19,'-')):
            result=self._apply_departures(self._outbound(row,'5X09329','N460UP',destination='HOT',parking='D02',planned=missing,operational=missing))
            db.session.commit()
            self.assertEqual(result['applied_count'],1,result)
            self.assertEqual(result['results'][0]['mission_id'],hot.id)
            self.assertFalse(result['results'][0]['created'])
            self.assertIsNotNone(result['results'][0]['correlation_id'])
            self.assertEqual(snapshot(),before)
        self.assertEqual(arrival.flight_number,'UPS9329');self.assertEqual(hot.flight_number,'HOT-N460UP')
        self.assertEqual(self._tail_state('N460UP').operational_status,'hot')
        self.assertEqual((parking.position_code,parking.note,parking.updated_at),('D02','Original parking evidence',parking_stamp))
        self.assertEqual(SortDateGoogleMissionLink.query.filter_by(source_sheet='Outbound',source_row=19).one().sort_date_mission_id,hot.id)

    def test_hot_echo_rejects_unproven_identity_without_duplicate_or_rename(self):
        self._apply_arrivals(self._inbound(4,'9329','N460UP',origin='HOT',status='HOT'))
        db.session.commit();before=[(m.id,m.flight_number,m.assigned_tail_number) for m in SortDateMission.query.order_by(SortDateMission.id)]
        for row in (self._outbound(4,'9329','N461UP',destination='HOT'),
                    self._outbound(4,'9329','N460UP',destination='SDF'),
                    self._outbound(4,'9329','N460UP',destination='HOT',planned='01:10'),
                    self._outbound(4,'9329','N460UP',destination='HOT',planned='00:00')):
            result=self._apply_departures(row);db.session.commit()
            self.assertEqual(result['skipped_count'],1,result)
            self.assertIn('another current-sort mission direction',result['results'][0]['reason'])
            self.assertEqual([(m.id,m.flight_number,m.assigned_tail_number) for m in SortDateMission.query.order_by(SortDateMission.id)],before)
        self.assertEqual(SortDateGoogleMissionLink.query.filter_by(source_sheet='Outbound').count(),0)

    def test_hot_echo_preserves_physical_work_transfer_snapshots_and_inventory(self):
        from app.models import (NeoScorpionFuelAssignment,NeoScorpionFuelWorkState,NeoScorpionFuelTruck,
            NeoScorpionFuelingEvent,NeoScorpionFuelingEventTankSnapshot)
        self._apply_arrivals(self._inbound(4,'9329','N460UP',origin='HOT',status='HOT'))
        hot=SortDateMission.query.filter_by(mission_type='departure').one()
        truck=NeoScorpionFuelTruck(gateway_id=self.gateway.id,truck_number='HOT-HISTORY',remaining_fuel_gallons=6800)
        db.session.add(truck);db.session.flush()
        assignment=NeoScorpionFuelAssignment(sort_date_operation_id=self.operation.id,sort_date_mission_id=hot.id,
            assigned_truck_id=truck.id,confirmed_tail_number='N460UP')
        db.session.add(assignment);db.session.flush()
        work=NeoScorpionFuelWorkState(fuel_assignment_id=assignment.id,tail_number='N460UP',visit_number=1,
            physical_truck_id=truck.id,on_at_utc=datetime(2026,8,8,5),off_at_utc=datetime(2026,8,8,6),
            fueler_submitted_at_utc=datetime(2026,8,8,6,1),fueler_submission_evidence='verified-history',notes='Original physical visit')
        db.session.add(work);db.session.flush();assignment.active_work_state_id=work.id
        event=NeoScorpionFuelingEvent(sort_date_operation_id=self.operation.id,fuel_assignment_id=assignment.id,
            fuel_work_state_id=work.id,fuel_truck_id=truck.id,tail_number='N460UP',sequence_number=1,
            transfer_fuel_gallons=1200,started_at_utc=work.on_at_utc,ended_at_utc=work.off_at_utc)
        db.session.add(event);db.session.flush()
        tank=NeoScorpionFuelingEventTankSnapshot(fueling_event_id=event.id,tank_code='left',remaining_lbs=8000,actual_lbs=12000)
        db.session.add(tank);db.session.commit()
        records=(assignment,work,event,tank,truck)
        before=[{c.name:getattr(record,c.name) for c in record.__table__.columns} for record in records]
        for _ in range(3):
            result=self._apply_departures(self._outbound(4,'9329','N460UP',destination='HOT'))
            db.session.commit();self.assertEqual(result['applied_count'],1,result)
        for record,expected in zip(records,before):
            db.session.refresh(record)
            self.assertEqual({c.name:getattr(record,c.name) for c in record.__table__.columns},expected)
        self.assertEqual(NeoScorpionFuelingEvent.query.count(),1)

    def test_hot_echo_can_later_become_real_departure_without_changing_mission_id(self):
        self._apply_arrivals(self._inbound(4,'9329','N460UP',origin='HOT',status='HOT'))
        db.session.commit()
        alias=self._apply_departures(self._outbound(4,'9329','N460UP',destination='HOT'))['results'][0]
        db.session.commit()
        result=self._apply_departures(self._outbound(4,'7831','N460UP',destination='LAX',planned='01:10'))
        db.session.commit();self.assertEqual(result['applied_count'],1,result)
        self.assertEqual(result['results'][0]['mission_id'],alias['mission_id'])
        self.assertEqual(SortDateMission.query.filter_by(mission_type='arrival').one().flight_number,'UPS9329')
        self.assertEqual(SortDateMission.query.filter_by(mission_type='departure').one().flight_number,'UPS7831')
        self.assertEqual(SortDateMission.query.count(),2)

    def test_reordered_hot_and_regular_rows_preserve_both_mission_ids(self):
        first=self._apply_departures(self._outbound(4,'950','N950UP'),self._outbound(5,'9329','N329UP',destination='HOT'))
        db.session.commit();ids={r['flight_number']:r['mission_id'] for r in first['results']}
        for _ in range(2):
            result=self._apply_departures(self._outbound(4,'9329','N329UP',destination='HOT'),self._outbound(5,'950','N950UP'))
            db.session.commit()
            self.assertEqual(result['applied_count'],2,result)
            self.assertEqual({r['flight_number']:r['mission_id'] for r in result['results']},ids)
        self.assertEqual(SortDateMission.query.count(),2)

    def test_hot_placeholder_tail_digits_are_not_a_flight_identity(self):
        placeholder=self._mission('departure','HOT-N9329UP',tail='N9329UP',destination='HOT')
        placeholder.planned_datetime_local=placeholder.planned_datetime_utc=None
        target=self._mission('departure','UPS9329',tail='N329UP',destination='HOT')
        db.session.commit()
        result=self._apply_departures(self._outbound(4,'9329','N329UP',destination='HOT'))
        db.session.commit()
        self.assertEqual(result['applied_count'],1,result)
        self.assertEqual(result['results'][0]['mission_id'],target.id)
        self.assertEqual(placeholder.flight_number,'HOT-N9329UP')

    def test_duplicate_google_flight_rows_first_row_wins(self):
        result = self._apply_arrivals(
            self._inbound(4, "947", "N457UP", origin="SDF"),
            self._inbound(5, "5X0947", "N458UP", origin="ONT"),
        )
        db.session.commit()

        self.assertEqual([row["status"] for row in result["results"]], ["applied", "skipped"])
        mission = SortDateMission.query.one()
        self.assertEqual((mission.assigned_tail_number, mission.origin), ("N457UP", "SDF"))

    def test_ambiguous_current_flight_is_rejected_but_source_link_wins(self):
        first = self._apply_arrivals(self._inbound(4, "947", "N457UP"))
        self._mission("arrival", "UPS0947", tail="N458UP")
        db.session.commit()
        ambiguous = self._apply_arrivals(self._inbound(5, "947", "N459UP"))
        self.assertIn("Multiple current-sort missions", ambiguous["results"][0]["reason"])
        linked = self._apply_arrivals(self._inbound(4, "947", "N457UP"))
        self.assertEqual(linked["results"][0]["mission_id"], first["results"][0]["mission_id"])
        self.assertEqual(linked["results"][0]["correlation_id"], first["results"][0]["correlation_id"])

    def test_same_batch_created_link_and_renamed_flight_index_are_visible(self):
        result = self._apply_arrivals(
            self._inbound(4, "947", "N457UP"),
            self._inbound(4, "955", "N457UP"),
        )
        first, renamed = result["results"]
        self.assertEqual(result["applied_count"], 2)
        self.assertEqual(first["mission_id"], renamed["mission_id"])
        self.assertEqual(first["correlation_id"], renamed["correlation_id"])
        self.assertFalse(renamed["created"])
        self.assertEqual(SortDateMission.query.one().flight_number, "UPS0955")

    def test_renamed_existing_mission_releases_old_flight_key_in_batch(self):
        original = self._apply_arrivals(self._inbound(4, "947", "N457UP"))["results"][0]
        db.session.commit()
        result = self._apply_arrivals(
            self._inbound(4, "955", "N457UP"),
            self._inbound(5, "947", "N458UP"),
        )
        self.assertEqual(result["results"][0]["mission_id"], original["mission_id"])
        self.assertTrue(result["results"][1]["created"])
        self.assertEqual(SortDateMission.query.count(), 2)

    def test_failed_row_does_not_publish_link_or_flight_index_changes(self):
        from app.services.parking_plan import ParkingPlanError
        from app.services import google_motherbrain_live_missions as service
        original = self._apply_arrivals(self._inbound(4, "947", "N457UP"))["results"][0]
        db.session.commit()
        parking = service._apply_row_parking
        def fail_first(operation, row, **kwargs):
            if row["sheet_row"] == 4:
                raise ParkingPlanError("Injected row failure")
            return parking(operation, row, **kwargs)
        with patch.object(service, "_apply_row_parking", side_effect=fail_first):
            result = self._apply_arrivals(
                self._inbound(4, "955", "N457UP"),
                self._inbound(5, "947", "N457UP"),
            )
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertEqual(result["results"][1]["mission_id"], original["mission_id"])
        self.assertFalse(result["results"][1]["created"])

    def test_matched_repeat_does_not_fetch_unchanged_crews(self):
        inbound = self._inbound(4, "947", "N457UP")
        outbound = self._outbound(5, "948", "N457UP")
        self._apply_arrivals(inbound)
        self._apply_departures(outbound)
        db.session.commit()
        db.session.expunge_all()
        self.operation = SortDateOperation.query.one()
        reads = []

        def capture(conn, cursor, statement, *args):
            if "sort_date_crew_assignments" in statement.lower() or (
                "master_template" in statement.lower() and "where sort_date_missions.id =" in statement.lower()
            ):
                reads.append(statement)

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            self.assertEqual(self._apply_arrivals(inbound)["applied_count"], 1)
            self.assertEqual(self._apply_departures(outbound)["applied_count"], 1)
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
        self.assertEqual(len(reads), 0)

    def test_matched_repeat_import_does_not_hydrate_opposite_missions(self):
        inbound = self._inbound(4, "947", "N457UP")
        self.assertEqual(self._apply_arrivals(inbound)["applied_count"], 1)
        self.assertEqual(self._apply_departures(self._outbound(5, "948", "N457UP"))["applied_count"], 1)
        db.session.commit()
        db.session.expunge_all()
        self.operation = SortDateOperation.query.one()
        loaded = []

        def capture(mission, context):
            loaded.append(mission.mission_type)

        event.listen(SortDateMission, "load", capture)
        try:
            self.assertEqual(self._apply_arrivals(inbound)["applied_count"], 1)
        finally:
            event.remove(SortDateMission, "load", capture)
        self.assertIn("arrival", loaded)
        self.assertNotIn("departure", loaded)

    def test_identity_lookup_queries_are_constant_per_batch(self):
        counts = []
        for size in (1, 10):
            statements = []
            def record(connection, cursor, statement, parameters, context, executemany):
                sql = statement.lower()
                if sql.lstrip().startswith("select") and any(
                    f"from {table} " in sql.replace("\n", " ")
                    for table in ("sort_date_google_mission_links", "sort_date_missions")
                ):
                    statements.append(statement)
            event.listen(db.engine, "before_cursor_execute", record)
            try:
                # Invalid time stops after identity resolution, isolating these
                # lookups from intentionally unchanged tail/parking queries.
                result = self._apply_arrivals(*[
                    self._inbound(4+i, str(900+i), "N457UP", planned="invalid")
                    for i in range(size)
                ])
                self.assertEqual(result["skipped_count"], size)
            finally:
                event.remove(db.engine, "before_cursor_execute", record)
            counts.append(len(statements))
        self.assertEqual(counts, [2, 2], f"Identity SELECTs for 1/10 rows: {counts}")

    def test_failed_creation_does_not_leave_a_phantom_batch_link(self):
        from app.services.parking_plan import ParkingPlanError
        with patch(
            "app.services.google_motherbrain_live_missions._apply_row_parking",
            side_effect=[ParkingPlanError("Injected row failure"), None],
        ):
            result = self._apply_arrivals(
                self._inbound(4, "947", "N457UP"),
                self._inbound(4, "955", "N457UP"),
            )
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertTrue(result["results"][1]["created"])
        self.assertEqual(SortDateMission.query.one().flight_number, "UPS0955")
        self.assertEqual(SortDateGoogleMissionLink.query.count(), 1)

    def test_correlation_is_operation_and_direction_scoped(self):
        arrival = self._apply_arrivals(self._inbound(4, "947", "N457UP"))
        departure = self._apply_departures(self._outbound(4, "755", "N458UP"))
        other_operation = self._operation(date(2026, 8, 8), "night")
        other = apply_google_motherbrain_live_mission_batch(
            other_operation,
            "arrival",
            [self._inbound(4, "947", "N459UP")],
        )
        db.session.commit()

        mission_ids = {
            arrival["results"][0]["mission_id"],
            departure["results"][0]["mission_id"],
            other["results"][0]["mission_id"],
        }
        self.assertEqual(len(mission_ids), 3)
        self.assertEqual(SortDateGoogleMissionLink.query.count(), 3)

    def test_new_inbound_blank_t_is_pending_then_later_populates(self):
        first = self._apply_arrivals(self._inbound(4, "947", "N457UP", planned=""))
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]
        mission = db.session.get(SortDateMission, mission_id)
        self.assertIsNone(mission.planned_datetime_local)
        self.assertIsNone(mission.planned_datetime_utc)

        self._apply_arrivals(self._inbound(4, "947", "N457UP", planned="23:15"))
        db.session.commit()
        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 8, 7, 23, 15))
        self.assertEqual(mission.planned_source, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)

    def test_blank_effective_tail_is_safely_skipped_without_warning_noise(self):
        with patch.object(self.app.logger, "warning") as warning:
            result = self._apply_arrivals(self._inbound(4, "947", ""))

        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertEqual(result["results"][0]["reason"], "Effective tail is required.")
        warning.assert_not_called()

    def test_invalid_effective_tail_remains_a_warning(self):
        with patch.object(self.app.logger, "warning") as warning:
            result = self._apply_arrivals(self._inbound(4, "947", "not a tail"))

        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertEqual(result["results"][0]["reason"], "Effective tail is invalid.")
        warning.assert_called_once()

    def test_new_outbound_blank_t_is_pending_then_later_populates(self):
        first = self._apply_departures(self._outbound(4, "755", "N457UP", planned=""))
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]
        self.assertIsNone(db.session.get(SortDateMission, mission_id).planned_datetime_utc)

        self._apply_departures(self._outbound(4, "755", "N457UP", planned="01:20"))
        db.session.commit()
        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 8, 8, 1, 20))

    def test_formatted_google_dates_apply_inbound_planned_eta_and_actual(self):
        self.operation.sort_date = date(2026, 8, 10)
        db.session.commit()

        result = self._apply_arrivals(
            self._inbound(
                4,
                "947",
                "N457UP",
                planned="8/10 22:20",
                operational="8/11 0:04",
                status="DEP",
            ),
            self._inbound(
                5,
                "955",
                "N458UP",
                planned="8/10 23:30",
                operational="8/11 3:38",
                status="ARR",
            ),
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 2)
        self.assertEqual(result["skipped_count"], 0)
        en_route = self._mission_by_flight("UPS0947")
        arrived = self._mission_by_flight("UPS0955")
        self.assertEqual(
            en_route.planned_datetime_local,
            datetime(2026, 8, 10, 22, 20),
        )
        self.assertEqual(en_route.eta_datetime_utc, datetime(2026, 8, 11, 5, 4))
        self.assertEqual(
            arrived.actual_block_in_datetime_utc,
            datetime(2026, 8, 11, 8, 38),
        )

    def test_formatted_google_dates_apply_outbound_planned_and_block_out(self):
        self.operation.sort_date = date(2026, 8, 10)
        db.session.commit()

        result = self._apply_departures(
            self._outbound(
                4,
                "755",
                "N457UP",
                planned="08/10 22:20",
                operational="08/11 00:04",
            ),
            now=datetime(2026, 8, 11, 5, 4),
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(result["skipped_count"], 0)
        mission = self._mission_by_flight("UPS0755")
        self.assertEqual(
            mission.planned_datetime_local,
            datetime(2026, 8, 10, 22, 20),
        )
        self.assertEqual(
            mission.actual_block_out_datetime_utc,
            datetime(2026, 8, 11, 5, 4),
        )

    def test_midnight_import_uses_physical_hours_once_for_both_clocks(self):
        self.operation.sort_date = date(2026, 12, 15)
        db.session.commit()
        rows = [
            self._inbound(4, "673", "N410UP", planned="12/15 23:15",
                          operational="12/15 0:00", status="ARRIVED"),
            self._inbound(5, "755", "N169UP", planned="12/16 0:06",
                          operational="12/15 0:12", status="ARRIVED"),
            self._inbound(6, "853", "N381UP", planned="12/15 0:41",
                          operational="12/15 0:19", status="DEP"),
        ]
        rows[0]["V"] = "-1395"
        with patch("app.services.google_motherbrain_live_missions.operation_clock_bounds",
                   return_value=(time(20), time(5))) as bounds:
            result = self._apply_arrivals(*rows, now=datetime(2026, 12, 16, 6, 45))
            bounds.assert_called_once_with(self.operation)
        self.assertEqual(result["applied_count"], 3)
        for flight, minutes in [("UPS0673", 45), ("UPS0755", 6), ("UPS0853", -22)]:
            mission = self._mission_by_flight(flight)
            observed = mission.actual_block_in_datetime_utc or mission.eta_datetime_utc
            self.assertEqual(observed.date(), date(2026, 12, 16))
            self.assertEqual((observed - mission.planned_datetime_utc).total_seconds(), minutes * 60)

    def test_repeat_import_repairs_bad_date_without_manual_entry_and_respects_override(self):
        from types import SimpleNamespace
        from app.services.neorain_overrides import edit_override

        row = self._inbound(4, "673", "N410UP", planned="8/7 23:15",
                            operational="8/7 0:00", status="ARRIVED")
        from app.models.sort_timeline_settings import SortTimelineSettings, SortTimelineSortSetting
        settings = SortTimelineSettings(gateway=self.gateway, gateway_code="RFD")
        settings.sort_settings.append(SortTimelineSortSetting(
            gateway=self.gateway, gateway_code="RFD", sort_name="night",
            sort_window_start_local=time(20), sort_window_end_local=time(5),
        ))
        db.session.add(settings)
        db.session.commit()
        self.assertEqual(self._apply_arrivals(row)["applied_count"], 1)
        mission = self._mission_by_flight("UPS0673")
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 8, 5))
        mission.actual_block_in_datetime_utc = datetime(2026, 8, 7, 5)
        db.session.commit()
        self.assertEqual(self._apply_arrivals(row)["applied_count"], 1)
        db.session.commit()
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 8, 5))
        override, _ = edit_override(mission, self.operation, "block_in", "0003",
                                    SimpleNamespace(id=1))
        db.session.commit()
        self.assertEqual(self._apply_arrivals(dict(row, U="8/7 0:12"))["applied_count"], 1)
        db.session.commit()
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 8, 5, 3))
        self.assertEqual(override.upstream["actual_block_in_datetime_utc"], "2026-08-08T05:12:00")

    def test_local_clock_window_and_dated_input(self):
        from app.services.google_motherbrain_live_missions import _parse_optional_live_datetime
        self.operation.sort_date = date(2026, 12, 31)
        self.operation.sort_name = "custom"
        def local(value, start=20, end=5):
            return _parse_optional_live_datetime(
                value, self.operation, "Block-In", bounds=(time(start), time(end))
            )[0]
        self.assertEqual(local(time(0)), datetime(2027, 1, 1))
        self.assertEqual(local("04:59"), datetime(2027, 1, 1, 4, 59))
        self.assertEqual(local("12/31 0:12"), datetime(2027, 1, 1, 0, 12))
        self.assertEqual(local("1/1 0:12"), datetime(2027, 1, 1, 0, 12))
        self.assertEqual(local("12/31 5:00"), datetime(2026, 12, 31, 5))
        self.assertEqual(local("12/31 20:00"), datetime(2026, 12, 31, 20))
        self.assertEqual(local("08:00", 7, 15), datetime(2026, 12, 31, 8))
        self.assertEqual(local("2026-12-31T06:12:00Z"), datetime(2026, 12, 31, 0, 12))
        self.assertIsNone(local(""))

    def test_dash_live_datetime_is_treated_as_blank(self):
        result = self._apply_departures(
            self._outbound(
                4,
                "755",
                "N457UP",
                destination="HOT",
                planned="-",
                operational="-",
            )
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(result["skipped_count"], 0)
        mission = self._mission_by_flight("UPS0755")
        self.assertEqual(mission.destination, "HOT")
        self.assertIsNone(mission.planned_datetime_local)
        self.assertIsNone(mission.actual_block_out_datetime_utc)

    def test_formatted_google_date_resolves_december_to_january_year(self):
        self.operation.sort_date = date(2026, 12, 31)
        db.session.commit()

        result = self._apply_departures(
            self._outbound(
                4,
                "755",
                "N457UP",
                planned="12/31 22:20",
                operational="1/1 0:04",
            ),
            now=datetime(2027, 1, 1, 6, 4),
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 1)
        mission = self._mission_by_flight("UPS0755")
        self.assertEqual(
            mission.planned_datetime_local,
            datetime(2026, 12, 31, 22, 20),
        )
        self.assertEqual(
            mission.actual_block_out_datetime_utc,
            datetime(2027, 1, 1, 6, 4),
        )

    def test_hhmm_live_datetime_behavior_is_unchanged(self):
        result = self._apply_arrivals(
            self._inbound(
                4,
                "947",
                "N457UP",
                planned="23:15",
                operational="00:04",
                status="DEP",
            )
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 1)
        mission = self._mission_by_flight("UPS0947")
        self.assertEqual(
            mission.planned_datetime_local,
            datetime(2026, 8, 7, 23, 15),
        )
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 8, 5, 4))

    def test_formatted_google_live_batch_creates_missions_instead_of_skipping(self):
        self.operation.sort_date = date(2026, 8, 10)
        db.session.commit()

        result = apply_google_motherbrain_live_rows(
            self.operation,
            inbound_rows=[
                self._inbound(
                    4,
                    "947",
                    "N457UP",
                    planned="8/10 22:20",
                    operational="8/11 0:04",
                    status="DEP",
                )
            ],
            outbound_rows=[
                self._outbound(
                    4,
                    "755",
                    "N458UP",
                    planned="8/10 23:20",
                    operational="8/11 3:38",
                )
            ],
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 2)
        self.assertEqual(result["skipped_count"], 0)
        self.assertEqual(SortDateMission.query.count(), 2)

    def test_inbound_status_and_timing_mappings(self):
        cases = (
            (4, "901", "", "", "scheduled"),
            (5, "902", "DEP", "23:20", "en_route"),
            (6, "903", "ON", "23:30", "on_ground"),
            (7, "904", "ARR", "23:40", "arrived"),
            (8, "905", "ARRIVED", "23:50", "arrived"),
        )
        rows = [
            self._inbound(row, flight, f"N45{row}UP", status=status, operational=value)
            for row, flight, status, value, _expected in cases
        ]
        self._apply_arrivals(*rows)
        db.session.commit()

        for _row, flight, status, _value, expected in cases:
            mission = self._mission_by_flight(f"UPS0{flight}")
            self.assertEqual(mission.arrival_status, expected)
            if status in {"DEP", "ON"}:
                self.assertEqual(mission.eta_source, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)
            if status in {"ARR", "ARRIVED"}:
                self.assertEqual(
                    mission.actual_block_in_source,
                    GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
                )

    def test_explicit_cancellation_before_first_tail_import_preserves_canonical_flight(self):
        mission = self._mission("arrival", "UPS0555", tail=None, origin="MSP", arrival_status="scheduled")
        db.session.commit()
        unrelated = self._apply_arrivals(self._inbound(4, "753", "N457UP"))
        db.session.commit()
        other_id = unrelated["results"][0]["mission_id"]

        result = self._apply_arrivals(self._inbound(4, "555", "", origin="", status="CNL", operational="invalid"))
        db.session.commit()
        self.assertEqual(result["results"][0]["mission_id"], mission.id)
        self.assertEqual(mission.flight_number, "UPS0555")
        self.assertEqual(mission.origin, "MSP")
        self.assertIsNone(mission.assigned_tail_number)
        self.assertEqual(mission.arrival_status, "cancelled")
        self.assertEqual(db.session.get(SortDateMission, other_id).flight_number, "UPS0753")
        link = SortDateGoogleMissionLink.query.filter_by(source_row=4).one()
        self.assertEqual((link.sort_date_mission_id, link.last_status_raw), (mission.id, "CNL"))

    def test_unmatched_cancellation_without_tail_cannot_rename_or_create_a_mission(self):
        first = self._apply_arrivals(self._inbound(4, "753", "N457UP"))
        db.session.commit()
        rejected = self._apply_arrivals(self._inbound(4, "555", "", status="CANCELED"))
        db.session.commit()
        self.assertEqual(rejected["applied_count"], 0)
        self.assertEqual(SortDateMission.query.count(), 1)
        mission = db.session.get(SortDateMission, first["results"][0]["mission_id"])
        self.assertEqual(mission.flight_number, "UPS0753")
        self.assertNotEqual(mission.arrival_status, "cancelled")

    def test_cancellation_after_import_keeps_actual_and_stale_completion_does_not_reopen(self):
        first = self._apply_arrivals(self._inbound(4, "555", "N457UP", status="ARR", operational="23:40"))
        db.session.commit()
        mission = db.session.get(SortDateMission, first["results"][0]["mission_id"])
        block_in = mission.actual_block_in_datetime_utc
        self._apply_arrivals(self._inbound(4, "555", "CANX", status="CNL", operational="23:59"))
        db.session.commit()
        self.assertEqual(mission.arrival_status, "cancelled")
        self.assertEqual(mission.assigned_tail_number, "N457UP")
        self.assertEqual(mission.actual_block_in_datetime_utc, block_in)
        for status, expected in (("ARR", "cancelled"), ("DEP", "en_route"), ("ARR", "en_route")):
            self._apply_arrivals(self._inbound(4, "555", "N457UP", status=status))
            db.session.commit()
            self.assertEqual(mission.arrival_status, expected)
            self.assertEqual(mission.actual_block_in_datetime_utc, block_in)
        self._apply_arrivals(self._inbound(4, "555", "N457UP", status="ARR", operational="23:45"))
        db.session.commit()
        self.assertEqual(mission.arrival_status, "arrived")
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 8, 4, 45))

    def test_cancelled_ignores_u_and_reverses_to_live_states(self):
        result = self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="CNL", operational="23:40")
        )
        db.session.commit()
        mission_id = result["results"][0]["mission_id"]
        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual(mission.arrival_status, "cancelled")
        self.assertIsNone(mission.eta_datetime_utc)
        self.assertIsNone(mission.actual_block_in_datetime_utc)

        for status, expected in (("DEP", "en_route"), ("CNL", "cancelled"), ("ON", "on_ground"), ("CNL", "cancelled"), ("ARR", "arrived")):
            self._apply_arrivals(
                self._inbound(4, "947", "N457UP", status=status, operational="23:45")
            )
            db.session.commit()
            self.assertEqual(db.session.get(SortDateMission, mission_id).arrival_status, expected)

    def test_inbound_progress_never_downgrades(self):
        for index, (current, stale_status) in enumerate(
            (("en_route", ""), ("on_ground", "DEP"), ("arrived", "ON")),
            start=1,
        ):
            mission = self._mission(
                "arrival",
                f"UPS08{index}",
                tail=f"N48{index}UP",
                origin="SDF",
                arrival_status=current,
            )
            db.session.commit()
            self._apply_arrivals(
                self._inbound(20 + index, f"8{index}", f"N48{index}UP", status=stale_status)
            )
            db.session.commit()
            self.assertEqual(db.session.get(SortDateMission, mission.id).arrival_status, current)

    def test_unloaded_never_downgrades_but_arrival_corrects_actual(self):
        mission = self._mission(
            "arrival",
            "UPS0947",
            tail="N457UP",
            origin="SDF",
            arrival_status="unloaded",
        )
        mission.actual_block_in_datetime_utc = datetime(2026, 8, 8, 4, 30)
        mission.actual_block_in_source = "manual"
        db.session.commit()

        self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="ARR", operational="23:45")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertEqual(mission.arrival_status, "unloaded")
        self.assertEqual(mission.actual_block_in_datetime_utc, datetime(2026, 8, 8, 4, 45))
        self.assertEqual(mission.actual_block_in_source, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)

    def test_google_eta_populates_until_api_owns_eta(self):
        first = self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="DEP", operational="23:30")
        )
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]
        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 8, 4, 30))

        mission.eta_datetime_utc = datetime(2026, 8, 8, 4, 42)
        mission.eta_source = "api"
        db.session.commit()
        self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="ON", operational="23:47")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission_id)
        link = SortDateGoogleMissionLink.query.one()
        self.assertEqual(mission.eta_datetime_utc, datetime(2026, 8, 8, 4, 42))
        self.assertEqual(link.google_eta_datetime_utc, datetime(2026, 8, 8, 4, 47))

        self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="ARR", operational="23:45")
        )
        db.session.commit()
        self.assertEqual(
            db.session.get(SortDateMission, mission_id).actual_block_in_datetime_utc,
            datetime(2026, 8, 8, 4, 45),
        )

    def test_normal_outbound_creates_and_updates_current_mission(self):
        result = self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="SDF", planned="01:10")
        )
        db.session.commit()
        mission_id = result["results"][0]["mission_id"]
        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual((mission.origin, mission.destination), ("RFD", "SDF"))

        self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="ONT", planned="01:20")
        )
        db.session.commit()
        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual((mission.destination, SortDateMission.query.count()), ("ONT", 1))

    def test_inbound_hot_creates_pending_hot_departure_for_fueling(self):
        result = self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="HOT")
        )
        db.session.commit()

        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(self._tail_state("N457UP").operational_status, "hot")
        hot = SortDateMission.query.filter_by(
            sort_date_operation_id=self.operation.id,
            mission_type="departure",
            assigned_tail_number="N457UP",
        ).one()
        self.assertTrue(hot.flight_number.startswith("HOT-"))
        self.assertEqual(hot.destination, "HOT")
        self.assertEqual(hot.mission_source, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)
        self.assertIsNone(hot.planned_datetime_local)
        self.assertIsNone(hot.planned_datetime_utc)
        self.assertEqual(hot.fuel_status, "waiting")
        self.assertEqual(hot.departure_status, "scheduled")

    def test_real_outbound_claims_inbound_hot_departure_without_duplication(self):
        self._apply_arrivals(
            self._inbound(4, "947", "N457UP", status="HOT")
        )
        db.session.commit()
        hot = SortDateMission.query.filter_by(
            sort_date_operation_id=self.operation.id,
            mission_type="departure",
            assigned_tail_number="N457UP",
        ).one()
        hot_id = hot.id

        result = self._apply_departures(
            self._outbound(
                5,
                "755",
                "N457UP",
                destination="SDF",
                planned="01:10",
            )
        )
        db.session.commit()

        self.assertEqual(result["results"][0]["mission_id"], hot_id)
        departure = db.session.get(SortDateMission, hot_id)
        self.assertEqual(departure.flight_number, "UPS0755")
        self.assertEqual(departure.destination, "SDF")
        self.assertEqual(
            SortDateMission.query.filter_by(
                sort_date_operation_id=self.operation.id,
                mission_type="departure",
                assigned_tail_number="N457UP",
            ).count(),
            1,
        )
        self.assertEqual(self._tail_state("N457UP").operational_status, "normal")

    def test_hot_to_destination_and_back_uses_same_pending_mission(self):
        first = self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="HOT", planned="")
        )
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]
        self.assertEqual(self._tail_state("N457UP").operational_status, "hot")
        self.assertIsNone(db.session.get(SortDateMission, mission_id).planned_datetime_local)

        second = self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="SDF", planned="")
        )
        db.session.commit()
        self.assertEqual(second["results"][0]["mission_id"], mission_id)
        self.assertEqual(self._tail_state("N457UP").operational_status, "normal")
        self.assertEqual(db.session.get(SortDateMission, mission_id).destination, "SDF")

        self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="HOT", planned="")
        )
        db.session.commit()
        self.assertEqual(SortDateMission.query.count(), 1)
        self.assertEqual(self._tail_state("N457UP").operational_status, "hot")

    def test_repeated_unchanged_google_tail_does_not_churn_mission_version(self):
        self._apply_departures(self._outbound(4, "755", "N457UP", destination="HOT"))
        db.session.commit()
        mission = SortDateMission.query.one()
        first_tail_stamp = mission.tail_updated_at
        first_version = mission.updated_at
        self._apply_departures(self._outbound(4, "755", "N457UP", destination="HOT"))
        db.session.commit()
        db.session.refresh(mission)
        self.assertEqual(mission.tail_updated_at, first_tail_stamp)
        self.assertEqual(mission.updated_at, first_version)

    def test_cancellation_marker_in_google_tail_never_creates_aircraft(self):
        result = self._apply_departures(
            self._outbound(4, "9329", "CANX", destination="HOT")
        )
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertIn("not an aircraft tail", result["results"][0]["reason"])
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_effective_tail_change_updates_same_mission_and_moves_hot(self):
        first = self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="HOT")
        )
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]

        self._apply_departures(
            self._outbound(4, "755", "N967UP", destination="HOT")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission_id)
        self.assertEqual(mission.assigned_tail_number, "N967UP")
        self.assertEqual(self._tail_state("N457UP").operational_status, "normal")
        self.assertEqual(self._tail_state("N967UP").operational_status, "hot")
        self.assertEqual(SortDateMission.query.count(), 1)

    def test_accepted_757_a300_swaps_reuse_known_aircraft_types_and_update_crew(self):
        from app.services import flight_rules
        from app.services.neoscorpion import mission_aircraft_model, mission_tank_layout

        initial = self._apply_departures(self._outbound(4, "755", "N457UP", destination="SDF"))
        self._apply_arrivals(self._inbound(5, "856", "N123UP", planned="23:00"))
        db.session.commit()
        mission_id = initial["results"][0]["mission_id"]
        narrow = self._tail_state("N457UP")
        wide = self._tail_state("N123UP")
        narrow_id, wide_id = narrow.id, wide.id
        original_types = {narrow_id: (narrow.aircraft_type, narrow.aircraft_type_source, narrow.updated_at),
                          wide_id: (wide.aircraft_type, wide.aircraft_type_source, wide.updated_at)}
        with patch.object(flight_rules, "resolve_ups_aircraft_type", wraps=flight_rules.resolve_ups_aircraft_type) as classify:
            for tail, expected, sections, tanks in (
                ("N123UP", "A300", {"topside", "front_p", "rear_p", "ab"}, 6),
                ("N457UP", "B757", {"topside", "belly_31", "belly_34"}, 3),
            ):
                result = self._apply_departures(self._outbound(4, "755", tail, destination="SDF"))
                self.assertEqual(result["results"][0]["status"], "applied", result)
                self.assertEqual(result["results"][0]["mission_id"], mission_id)
                db.session.commit()
                mission = db.session.get(SortDateMission, mission_id)
                state = self._tail_state(tail)
                self.assertEqual({c.aircraft_section for c in mission.crew_assignments}, sections)
                self.assertEqual(mission_aircraft_model(mission, tail_state=state), expected)
                self.assertEqual(len(mission_tank_layout(mission, tail_state=state)), tanks)
            classify.assert_not_called()
        for state_id, aircraft in original_types.items():
            state = db.session.get(SortDateTailState, state_id)
            self.assertEqual((state.aircraft_type, state.aircraft_type_source, state.updated_at), aircraft)

    def test_spare_row_creates_no_departure_and_uses_existing_spare_state(self):
        result = self._apply_departures(
            self._outbound(4, "", "N457UP", destination="SPARE", parking="E4")
        )
        db.session.commit()

        self.assertEqual(result["results"][0]["status"], "applied")
        self.assertEqual(SortDateMission.query.count(), 0)
        self.assertEqual(self._tail_state("N457UP").operational_status, "spare")
        assignment = SortDateParkingAssignment.query.one()
        self.assertEqual(assignment.position_code, "E04")

    def test_correlated_normal_mission_to_spare_is_preserved(self):
        first = self._apply_departures(self._outbound(4, "755", "N457UP"))
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]

        result = self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="SPARE")
        )
        db.session.commit()

        self.assertEqual(result["results"][0]["status"], "preserved")
        self.assertEqual(db.session.get(SortDateMission, mission_id).destination, "SDF")
        self.assertEqual(SortDateMission.query.count(), 1)

    def test_outbound_planned_update_never_changes_master_schedule(self):
        master = self._master("departure", "UPS0755", "RFD", "SDF", time(1, 0))
        mission = self._mission(
            "departure",
            "UPS0755",
            tail="N457UP",
            destination="SDF",
            source="master",
            master_id=master.id,
        )
        db.session.commit()

        self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="ONT", planned="01:30")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        master = db.session.get(MasterFlightSchedule, master.id)
        self.assertEqual((mission.destination, mission.planned_datetime_local.time()), ("ONT", time(1, 30)))
        self.assertEqual((master.destination, master.planned_time_local), ("SDF", time(1, 0)))

    def test_inbound_corrections_never_change_master_schedule(self):
        master = self._master("arrival", "UPS0947", "SDF", "RFD", time(23, 0))
        mission = self._mission(
            "arrival",
            "UPS0947",
            tail="N457UP",
            origin="SDF",
            source="master",
            master_id=master.id,
        )
        db.session.commit()

        self._apply_arrivals(
            self._inbound(4, "947", "N457UP", origin="SDF", planned="23:00")
        )
        db.session.commit()

        self._apply_arrivals(
            self._inbound(4, "955", "N457UP", origin="ONT", planned="23:20")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        master = db.session.get(MasterFlightSchedule, master.id)
        self.assertEqual((mission.flight_number, mission.origin), ("UPS0955", "ONT"))
        self.assertEqual((master.flight_number, master.origin), ("UPS0947", "SDF"))

    def test_google_block_out_sets_departed(self):
        result = self._apply_departures(
            self._outbound(4, "755", "N457UP", operational="01:40"),
            now=datetime(2026, 8, 8, 6, 40),
        )
        db.session.commit()
        mission = db.session.get(SortDateMission, result["results"][0]["mission_id"])
        self.assertEqual(mission.departure_status, "departed")
        self.assertEqual(mission.actual_block_out_source, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)
        self.assertEqual(mission.actual_block_out_datetime_utc, datetime(2026, 8, 8, 6, 40))

    def test_new_google_departure_with_blank_u_remains_scheduled(self):
        self.operation.sort_date = date(2026, 8, 10)
        db.session.commit()

        with patch(
            "app.services.google_motherbrain_live_missions.apply_google_motherbrain_parking",
            return_value={"status": "applied"},
        ) as parking:
            result = self._apply_departures(
                self._outbound(
                    4,
                    "755",
                    "N755UP",
                    parking="E4",
                    planned="8/11 2:25",
                    operational="",
                ),
                now=datetime(2026, 8, 11, 3, 10),
            )
            db.session.commit()

        mission = self._mission_by_flight("UPS0755")
        self.assertEqual(mission.departure_status, "scheduled")
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 8, 11, 2, 25))
        self.assertEqual(mission.assigned_tail_number, "N755UP")
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        self.assertEqual(result["results"][0]["parking"]["status"], "applied")
        parking.assert_called_once()

    def test_future_google_block_out_is_ignored_without_losing_other_updates(self):
        self.operation.sort_date = date(2026, 8, 10)
        db.session.commit()

        with patch(
            "app.services.google_motherbrain_live_missions.apply_google_motherbrain_parking",
            return_value={"status": "applied"},
        ) as parking:
            result = self._apply_departures(
                self._outbound(
                    4,
                    "755",
                    "N755UP",
                    destination="SDF",
                    parking="E4",
                    planned="8/11 2:25",
                    operational="8/11 2:39",
                ),
                now=datetime(2026, 8, 11, 3, 10),
            )
            db.session.commit()

        mission = self._mission_by_flight("UPS0755")
        self.assertEqual(mission.departure_status, "scheduled")
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        self.assertEqual(mission.actual_block_out_source, "unknown")
        self.assertEqual(mission.planned_datetime_local, datetime(2026, 8, 11, 2, 25))
        self.assertEqual(mission.assigned_tail_number, "N755UP")
        self.assertEqual(result["results"][0]["parking"]["status"], "applied")
        self.assertIn("Future Google block-out ignored.", result["results"][0]["warnings"])
        parking.assert_called_once()

    def test_blank_google_u_clears_existing_future_google_block_out(self):
        self.operation.sort_date = date(2026, 8, 10)
        mission = self._mission("departure", "UPS0755", tail="N755UP", destination="SDF")
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 11, 7, 39)
        mission.actual_block_out_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        mission.departure_status = "departed"
        db.session.commit()

        result = self._apply_departures(
            self._outbound(4, "755", "N755UP", operational=""),
            now=datetime(2026, 8, 11, 3, 10),
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        self.assertEqual(mission.actual_block_out_source, "unknown")
        self.assertEqual(mission.departure_status, "scheduled")
        self.assertIn(
            "Future Google block-out state cleared.",
            result["results"][0]["warnings"],
        )

    def test_future_native_block_out_is_not_cleared(self):
        self.operation.sort_date = date(2026, 8, 10)
        mission = self._mission("departure", "UPS0755", tail="N755UP", destination="SDF")
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 11, 7, 39)
        mission.actual_block_out_source = "manual"
        mission.departure_status = "departed"
        db.session.commit()

        self._apply_departures(
            self._outbound(4, "755", "N755UP", operational=""),
            now=datetime(2026, 8, 11, 3, 10),
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertEqual(mission.actual_block_out_datetime_utc, datetime(2026, 8, 11, 7, 39))
        self.assertEqual(mission.actual_block_out_source, "manual")
        self.assertEqual(mission.departure_status, "departed")

    def test_blank_google_u_clears_past_google_block_out_and_departed_status(self):
        self.operation.sort_date = date(2026, 8, 10)
        mission = self._mission("departure", "UPS0755", tail="N755UP", destination="SDF")
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 11, 2, 39)
        mission.actual_block_out_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        mission.departure_status = "departed"
        db.session.commit()

        self._apply_departures(
            self._outbound(4, "755", "N755UP", operational=""),
            now=datetime(2026, 8, 11, 3, 10),
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        self.assertEqual(mission.actual_block_out_source, "unknown")
        self.assertEqual(mission.departure_status, "scheduled")

    def test_blank_google_u_restores_strongest_remaining_progress(self):
        self.operation.sort_date = date(2026, 8, 10)
        mission = self._mission("departure", "UPS0755", tail="N755UP", destination="SDF")
        mission.crew_load_completed_at_utc = datetime(2026, 8, 11, 2, 20)
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 11, 2, 39)
        mission.actual_block_out_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        mission.departure_status = "departed"
        db.session.commit()

        self._apply_departures(
            self._outbound(4, "755", "N755UP", operational=""),
            now=datetime(2026, 8, 11, 3, 10),
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertIsNone(mission.actual_block_out_datetime_utc)
        self.assertEqual(mission.departure_status, "crew_load_complete")

    def test_google_updates_do_not_regress_loading_without_timestamps(self):
        mission = self._mission(
            "departure",
            "UPS0755",
            tail="N755UP",
            destination="SDF",
            source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
        )
        mission.departure_status = "loading"
        db.session.commit()

        self._apply_departures(
            self._outbound(4, "755", "N755UP", operational=""),
            now=datetime(2026, 8, 8, 3, 10),
        )
        db.session.commit()

        self.assertEqual(
            db.session.get(SortDateMission, mission.id).departure_status,
            "loading",
        )

    def test_google_u_cannot_reopen_or_erase_cancelled_departure(self):
        mission = self._mission("departure", "UPS0755", tail="N755UP", destination="SDF")
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 8, 6, 35)
        mission.actual_block_out_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        mission.departure_status = "cancelled"
        db.session.commit()

        for value in ("", "01:45"):
            self._apply_departures(
                self._outbound(4, "755", "N755UP", operational=value),
                now=datetime(2026, 8, 8, 7, 0),
            )
            db.session.commit()
            self.assertEqual(mission.actual_block_out_datetime_utc, datetime(2026, 8, 8, 6, 35))
            self.assertEqual(mission.departure_status, "cancelled")

    def test_real_downstream_departure_statuses_are_not_downgraded(self):
        statuses = (
            "last_uld_enroute",
            "ramp_load_complete",
            "crew_load_complete",
            "blocked_out",
            "departed",
            "cancelled",
        )
        missions = []
        rows = []
        for index, status in enumerate(statuses, start=1):
            flight = f"UPS08{index}"
            tail = f"N80{index}UP"
            mission = self._mission(
                "departure",
                flight,
                tail=tail,
                destination="SDF",
                source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
            )
            mission.departure_status = status
            if status == "departed":
                mission.actual_block_out_datetime_utc = datetime(2026, 8, 8, 2, 45)
                mission.actual_block_out_source = "manual"
            missions.append((mission, status))
            rows.append(self._outbound(index + 3, f"8{index}", tail, operational=""))
        db.session.commit()

        self._apply_departures(*rows, now=datetime(2026, 8, 8, 3, 10))
        db.session.commit()

        for mission, expected_status in missions:
            with self.subTest(expected_status=expected_status):
                self.assertEqual(
                    db.session.get(SortDateMission, mission.id).departure_status,
                    expected_status,
                )

    def test_loading_with_downstream_timestamp_is_not_normalized(self):
        mission = self._mission(
            "departure",
            "UPS0755",
            tail="N755UP",
            destination="SDF",
            source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
        )
        mission.departure_status = "loading"
        mission.last_uld_enroute_at_utc = datetime(2026, 8, 8, 2, 55)
        db.session.commit()

        self._apply_departures(
            self._outbound(4, "755", "N755UP", operational=""),
            now=datetime(2026, 8, 8, 3, 10),
        )
        db.session.commit()

        self.assertEqual(
            db.session.get(SortDateMission, mission.id).departure_status,
            "loading",
        )

    def test_native_block_out_authority_is_preserved(self):
        mission = self._mission("departure", "UPS0755", tail="N457UP", destination="SDF")
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 8, 6, 35)
        mission.actual_block_out_source = "manual"
        mission.departure_status = "departed"
        db.session.commit()

        result = self._apply_departures(
            self._outbound(4, "755", "N457UP", operational="01:45")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertEqual(mission.actual_block_out_datetime_utc, datetime(2026, 8, 8, 6, 35))
        self.assertEqual(mission.actual_block_out_source, "manual")
        self.assertIn("Native Neo block-out preserved", result["results"][0]["warnings"][0])

    def test_google_rain_block_out_authority_is_preserved(self):
        mission = self._mission("departure", "UPS0755", tail="N457UP", destination="SDF")
        mission.actual_block_out_datetime_utc = datetime(2026, 8, 8, 6, 35)
        mission.actual_block_out_source = "google_rain"
        mission.departure_status = "departed"
        db.session.commit()

        result = self._apply_departures(
            self._outbound(4, "755", "N457UP", operational="01:45")
        )
        db.session.commit()

        mission = db.session.get(SortDateMission, mission.id)
        self.assertEqual(mission.actual_block_out_datetime_utc, datetime(2026, 8, 8, 6, 35))
        self.assertEqual(mission.actual_block_out_source, "google_rain")
        self.assertIn("Native Neo block-out preserved", result["results"][0]["warnings"][0])

    def test_pending_tail_swap_is_recorded_but_not_effective_then_clears(self):
        first = self._apply_departures(
            self._outbound(
                4,
                "755",
                "N457UP",
                proposed_tail="N967UP",
                swap_flight="755",
                swap_destination="SDF",
                acknowledgment="ACK",
            )
        )
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]
        link = SortDateGoogleMissionLink.query.one()
        self.assertEqual(db.session.get(SortDateMission, mission_id).assigned_tail_number, "N457UP")
        self.assertEqual(link.pending_tail_number, "N967UP")

        self._apply_departures(
            self._outbound(4, "755", "N967UP", proposed_tail="N967UP")
        )
        db.session.commit()
        link = db.session.get(SortDateGoogleMissionLink, link.id)
        self.assertEqual(db.session.get(SortDateMission, mission_id).assigned_tail_number, "N967UP")
        self.assertIsNone(link.pending_tail_number)

    def test_cancellation_marker_in_swap_column_is_not_an_aircraft(self):
        self._apply_departures(self._outbound(4, "755", "N457UP", proposed_tail="N967UP"))
        db.session.commit()
        link = SortDateGoogleMissionLink.query.one()
        mission_id = link.sort_date_mission_id
        for marker in ("CANX", "CNL", "CANCELLED", "CANCELED"):
            with self.subTest(marker=marker):
                result = self._apply_departures(self._outbound(
                    4, "755", "N457UP", proposed_tail=marker, acknowledgment="ACK"))
                db.session.commit()
                self.assertEqual(result["applied_count"], 1)
                self.assertIsNone(link.pending_tail_number)
                self.assertIsNone(link.pending_swap_acknowledgment)
                mission = db.session.get(SortDateMission, mission_id)
                self.assertEqual((mission.assigned_tail_number, mission.departure_status), ("N457UP", "scheduled"))
                invalid = self._apply_departures(self._outbound(4, "755", marker, proposed_tail=marker))
                self.assertEqual(invalid["skipped_count"], 1)
                self.assertEqual(mission.assigned_tail_number, "N457UP")

    def test_outbound_canx_is_explicitly_unsupported(self):
        result = self._apply_departures(
            self._outbound(4, "755", "N457UP", destination="CANX")
        )
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertIn("unsupported", result["results"][0]["reason"].lower())
        self.assertEqual(SortDateMission.query.count(), 0)

    def test_inbound_and_outbound_delegate_parking_to_shared_service(self):
        with patch(
            "app.services.google_motherbrain_live_missions.apply_google_motherbrain_parking"
        ) as parking:
            parking.return_value = {"status": "applied"}
            apply_google_motherbrain_live_rows(
                self.operation,
                inbound_rows=[self._inbound(4, "947", "N457UP", parking="A1")],
                outbound_rows=[self._outbound(4, "755", "N458UP", parking="E4-b")],
            )
            db.session.flush()

        self.assertEqual(parking.call_count, 2)
        self.assertEqual(parking.call_args_list[0].args[2], "A1")
        self.assertEqual(parking.call_args_list[1].args[2], "E4-b")

    def test_parking_conflict_applies_without_failing_mission(self):
        self._mission("departure", "UPS0700", tail="N457UP", destination="SDF")
        db.session.flush()
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=self.operation.id,
                tail_number="N457UP",
                ramp_code="A",
                position_code="A02",
                lane_number=1,
            )
        )
        db.session.commit()

        result = self._apply_departures(
            self._outbound(4, "755", "N967UP", parking="A1")
        )
        db.session.commit()

        self.assertEqual(result["results"][0]["status"], "applied")
        self.assertEqual(result["results"][0]["parking"]["status"], "applied")
        self.assertEqual(SortDateMission.query.filter_by(flight_number="UPS0755").count(), 1)
        self.assertEqual(MotherBrainAlert.query.filter_by(
            sort_date_operation_id=self.operation.id, active=True,
            message="A02 is blocked by 767 parked at A01.",
        ).count(), 1)

    def test_secondary_parking_reuses_native_b_slot_behavior(self):
        self._mission("departure", "UPS0700", tail="N457UP", destination="SDF")
        db.session.flush()
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=self.operation.id,
                tail_number="N457UP",
                ramp_code="E",
                position_code="E04",
                lane_number=1,
            )
        )
        db.session.commit()

        result = self._apply_departures(
            self._outbound(4, "755", "N458UP", parking="E4-b")
        )
        db.session.commit()
        parking = result["results"][0]["parking"]
        self.assertEqual((parking["position_code"], parking["lane_number"]), ("E04", 2))

    def test_bad_row_does_not_stop_valid_row(self):
        result = self._apply_arrivals(
            self._inbound(4, "947", "", origin="BAD"),
            self._inbound(5, "955", "N457UP", origin="SDF"),
        )
        db.session.commit()

        self.assertEqual([row["status"] for row in result["results"]], ["skipped", "applied"])
        self.assertEqual(SortDateMission.query.filter_by(flight_number="UPS0955").count(), 1)

    def test_missing_row_in_later_batch_does_not_delete_or_cancel(self):
        first = self._apply_arrivals(self._inbound(4, "947", "N457UP"))
        db.session.commit()
        mission_id = first["results"][0]["mission_id"]

        self._apply_arrivals(self._inbound(5, "955", "N458UP"))
        db.session.commit()

        mission = db.session.get(SortDateMission, mission_id)
        self.assertIsNotNone(mission)
        self.assertNotEqual(mission.arrival_status, "cancelled")

    def test_service_makes_no_google_calls_and_live_polling_stays_off(self):
        self.assertFalse(google_motherbrain_live_polling_enabled(self.gateway, "night"))
        with patch(
            "app.services.google_motherbrain_sheets.read_google_motherbrain_envelope"
        ) as reader, patch(
            "app.services.neosektor_sheets_compat.mirror_neosektor_sheet_update"
        ) as writer:
            self._apply_arrivals(self._inbound(4, "947", "N457UP"))
            db.session.commit()
        reader.assert_not_called()
        writer.assert_not_called()
        self.assertFalse(google_motherbrain_live_polling_enabled(self.gateway, "night"))

    def test_schema_supports_google_source_on_ground_departed_and_null_planned(self):
        self.assertTrue(SortDateMission.__table__.c.planned_datetime_local.nullable)
        self.assertTrue(SortDateMission.__table__.c.planned_datetime_utc.nullable)
        constraint_sql = " ".join(
            str(constraint.sqltext)
            for constraint in SortDateMission.__table__.constraints
            if hasattr(constraint, "sqltext")
        )
        self.assertIn("google_motherbrain", constraint_sql)
        self.assertIn("on_ground", constraint_sql)
        self.assertIn("departed", constraint_sql)
        self.assertIn("scheduled", constraint_sql)
        self.assertIn("sort_date_google_mission_links", db.inspect(db.engine).get_table_names())

    def test_row_database_error_is_not_exposed_in_results(self):
        error = IntegrityError("SECRET_SQL", {"private": "PRIVATE_PARAMETER"}, Exception("PRIVATE_CONSTRAINT"))
        with patch("app.services.google_motherbrain_live_missions._apply_live_row", side_effect=error), \
             self.assertLogs(self.app.logger, level="ERROR") as logs:
            result = self._apply_arrivals(self._inbound(15, "947", "N457UP"))
        for marker in ("flight=", "sheet=", "row=", "SECRET_SQL", "PRIVATE_PARAMETER", "PRIVATE_CONSTRAINT"):
            self.assertNotIn(marker, str(logs.output))
        self.assertIn("Unable to apply live mission", str(result))
        for marker in ("SECRET_SQL", "PRIVATE_PARAMETER", "PRIVATE_CONSTRAINT"):
            self.assertNotIn(marker, str(result))
        db.session.commit()
        self.assertEqual(SortDateMission.query.count(), 0)

    def _apply_arrivals(self, *rows, now=None):
        return apply_google_motherbrain_live_mission_batch(
            self.operation,
            "arrival",
            rows,
            now=now,
        )

    def _apply_departures(self, *rows, now=None):
        return apply_google_motherbrain_live_mission_batch(
            self.operation,
            "departure",
            rows,
            now=now,
        )

    def _inbound(
        self,
        sheet_row,
        flight,
        tail,
        *,
        origin="SDF",
        parking="",
        planned="",
        operational="",
        status="",
    ):
        return {
            "sheet_row": sheet_row,
            "P": flight,
            "Q": tail,
            "R": origin,
            "S": parking,
            "T": planned,
            "U": operational,
            "W": status,
        }

    def _outbound(
        self,
        sheet_row,
        flight,
        tail,
        *,
        destination="SDF",
        parking="",
        planned="",
        operational="",
        proposed_tail="",
        swap_flight="",
        swap_destination="",
        acknowledgment="",
    ):
        return {
            "sheet_row": sheet_row,
            "P": flight,
            "Q": tail,
            "R": destination,
            "S": parking,
            "T": planned,
            "U": operational,
            "W": swap_flight,
            "X": swap_destination,
            "Y": proposed_tail,
            "Z": acknowledgment,
        }

    def _operation(self, sort_date, sort_name):
        operation = SortDateOperation(
            gateway=self.gateway,
            gateway_code=self.gateway.code,
            sort_date=sort_date,
            sort_name=sort_name,
        )
        db.session.add(operation)
        db.session.flush()
        return operation

    def _mission(
        self,
        mission_type,
        flight_number,
        *,
        tail,
        origin="RFD",
        destination="RFD",
        source="manual",
        master_id=None,
        arrival_status=None,
    ):
        mission = SortDateMission(
            sort_date_operation=self.operation,
            sort_date=self.operation.sort_date,
            gateway_code=self.operation.gateway_code,
            sort_name=self.operation.sort_name,
            mission_type=mission_type,
            mission_source=source,
            master_flight_schedule_id=master_id,
            flight_number=flight_number,
            origin=origin,
            destination=destination,
            timezone="America/Chicago",
            planned_datetime_local=datetime(2026, 8, 7, 23, 0),
            planned_datetime_utc=datetime(2026, 8, 8, 4, 0),
            assigned_tail_number=tail,
            tail_source=source,
            fuel_status="waiting",
            arrival_status=(arrival_status or "scheduled") if mission_type == "arrival" else None,
            departure_status="scheduled" if mission_type == "departure" else None,
        )
        db.session.add(mission)
        db.session.flush()
        return mission

    def _master(self, mission_type, flight, origin, destination, planned):
        master = MasterFlightSchedule(
            gateway=self.gateway,
            gateway_code="RFD",
            sort_name="night",
            mission_type=mission_type,
            flight_number=flight,
            origin=origin,
            destination=destination,
            active=True,
            active_days="monday,tuesday,wednesday,thursday,friday,saturday,sunday",
            planned_time_local=planned,
            timezone="America/Chicago",
        )
        db.session.add(master)
        db.session.flush()
        return master

    def _tail_state(self, tail_number):
        return SortDateTailState.query.filter_by(
            sort_date=self.operation.sort_date,
            gateway_code=self.operation.gateway_code,
            sort_name=self.operation.sort_name,
            tail_number=tail_number,
        ).one()

    def _mission_by_flight(self, flight_number):
        return SortDateMission.query.filter_by(flight_number=flight_number).one()


if __name__ == "__main__":
    unittest.main()
