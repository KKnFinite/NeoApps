from datetime import date, datetime, timedelta
import unittest
from unittest.mock import patch

from app.extensions import db
from app.models import (
    SortDateOperation,
    SortDateMission,
    StaffingLeadershipAssignment,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
    SortDateParkingAssignment,
    NeoErmacDoorPull,
)
from app.models.staffing_account_identity import StaffingAccountIdentity
from tests import test_gateway_shell as fixtures


def seed(g, user, count=8, flights=6):
    day = date(2026, 4, 12)
    op = SortDateOperation(
        gateway_id=g.id,
        gateway_code=g.code,
        sort_name="night",
        sort_date=day,
        second_wave_window_minutes=15,
    )
    night = StaffingUnit(name="Night", unit_type="sort")
    ramp = StaffingUnit(name="Ramp", unit_type="operation", parent=night)
    dept = StaffingUnit(name="Unload/Load", unit_type="department", parent=ramp)
    area = StaffingUnit(name="Team A", unit_type="work_area", parent=dept)
    db.session.add_all([op, area])
    db.session.flush()
    for i in range(count):
        p = StaffingPerson(
            first_name=["Alex", "Casey", "Dana", "Jamie", "Kai", "Morgan", "Riley", "Taylor"][i % 8],
            last_name=["Bennett", "Jones", "Torres", "Shaw", "Kim", "Reed", "James", "Wright"][i % 8],
            classification="part_time_supervisor",
            employee_id=str(10000 + i),
            seniority_date=day,
        )
        db.session.add(p)
        db.session.flush()
        db.session.add(StaffingWorkAssignment(person_id=p.id, work_area_unit_id=area.id))
        if not i:
            ident = db.session.get(StaffingAccountIdentity, user.id)
            if not ident:
                ident = StaffingAccountIdentity(user_id=user.id)
                db.session.add(ident)
            ident.state, ident.person_id, ident.evidence = "linked", p.id, "test"
    for i in range(flights):
        tail = f"N{[410, 310, 510, 110][i % 4] + i}UP"
        dest = "MCI PHX EWR SDF MDT MSP PHL DFW".split()[i % 8]
        db.session.add(
            SortDateParkingAssignment(
                sort_date_operation_id=op.id,
                tail_number=tail,
                ramp_code="A",
                position_code="A%02d" % (i + 1),
            )
        )
        for outbound in (False, True):
            planned = datetime(2026, 4, 12, 21, 30) + timedelta(minutes=i * 8 + outbound * 125)
            m = SortDateMission(
                sort_date_operation_id=op.id,
                gateway_code=g.code,
                sort_date=day,
                sort_name="night",
                mission_type="departure" if outbound else "arrival",
                flight_number="UPS%04d" % (601 + outbound * 400 + i),
                origin=g.code if outbound else dest,
                destination=dest if outbound else g.code,
                assigned_tail_number=tail,
                planned_datetime_local=planned,
                planned_datetime_utc=planned + timedelta(hours=5),
                wave="2" if i >= 3 else "1",
            )
            db.session.add(m)
            db.session.flush()
            if outbound:
                db.session.add(
                    NeoErmacDoorPull(
                        gateway_id=g.id,
                        sort_date_operation_id=op.id,
                        sort_date_mission_id=m.id,
                        door=str(i + 11),
                        destination=dest,
                    )
                )
    db.session.commit()
    return op


class RampTests(unittest.TestCase):
    tearDown = fixtures.GatewayShellTest.tearDown

    def setUp(self):
        fixtures.GatewayShellTest.setUp(self)
        self.op = seed(self.gateway, self.user)
        stub = patch(
            "app.neonodes.neoreptile.routes.current_operational_sort_operation", return_value=self.op
        )
        stub.start()
        self.addCleanup(stub.stop)

    def get(self, page="sim"):
        return self.client.get("/neoreptile/state/" + page).get_json()

    def edit(self, field, value, mid=2, section="", page="sim", key="", status=200, version=None):
        response = self.client.post(
            "/neoreptile/state/" + page,
            json={
                "version": version or self.get(page)["version"],
                "change": dict(field=field, value=value, mission=mid, section=section, key=key),
            },
        )
        self.assertEqual(response.status_code, status, response.data[:180])
        return (response.get_json(silent=True) or {}).get("data", {})

    def test_batch_is_atomic_and_stale_edit_returns_current_fields(self):
        url = "/neoreptile/state/sim"
        original = self.get()
        changes = [dict(mission=1, field="voids", value="0"),
                   dict(mission=1, field="empties", value="invalid")]
        batch = dict(changes=changes, version=original["version"])
        self.assertEqual(self.client.post(url, json=batch).status_code, 400)
        self.assertEqual(self.get(), original)
        changes[1]["value"] = "7"
        self.assertEqual(self.client.post(url, json=batch).status_code, 200)
        stale = self.client.post(url, json=batch)
        self.assertEqual(stale.status_code, 409)
        row = next(r for r in stale.json["data"]["rows"] if r["id"] == 1)
        self.assertEqual((row["fields"]["voids"], row["fields"]["empties"]), (0, 7))

    def test_settings_skip_scheduled_reads_but_allow_manual_load(self):
        with patch("app.neonodes.neoreptile.routes.physical_poll_windows") as windows:
            self.assertEqual(self.client.get("/neoreptile/settings").status_code, 200)
            response = self.client.get("/neoreptile/state/settings", headers={"X-Reptile-Live": "1"})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self.client.get("/neoreptile/state/settings").status_code, 200)
            windows.assert_not_called()

    def test_settings_skip_operational_rows_and_do_not_conflict_with_live_edits(self):
        with patch("app.neonodes.neoreptile.services.Board.load_missions", side_effect=AssertionError):
            config = self.get("settings")
            self.assertFalse(config["data"]["rows"])
            self.assertFalse(config["data"]["crew"])
        self.edit("slot", "p1", section="topside")
        self.edit("travel", "8", page="settings", version=config["version"])

    def test_personal_report_requires_topside_and_exact_mission_id(self):
        self.edit("slot", "p1", 4, "front_p")
        self.edit("slot", "p2", 4, "topside")
        self.edit("report", "21:23", 4)
        row = self.get("mine")["data"]["rows"][0]
        self.assertNotIn("report", row)
        self.assertNotIn("report", row["fields"])
        self.assertNotIn("default", row)
        self.edit("slot", "p1", 4, "topside")
        self.assertEqual(self.get("mine")["data"]["rows"][0]["report"], "21:23")
        self.edit("slot", "p1", True, "topside", status=400)

    def test_supervisor_leadership_and_legacy_roster_share_scope(self):
        from app.services import neostaffing as staffing
        from app.neonodes.neoreptile.services import people

        area = StaffingUnit.query.filter_by(unit_type="work_area").one()
        dept, ramp = area.parent, area.parent.parent
        hub = StaffingUnit(name="Hub", unit_type="operation", parent=ramp.parent)
        unload = StaffingUnit(name="Unload", unit_type="department", parent=hub)
        other = StaffingUnit(name="Other", unit_type="work_area", parent=unload)
        db.session.add(other)
        db.session.flush()
        person = staffing.create_person(dict(employee_id="CREW-NEW", first_name="New",
            last_name="Supervisor", classification="part_time_supervisor"))
        assignment = staffing.create_leadership_assignment(person, area)
        staffing.create_leadership_assignment(db.session.get(StaffingPerson, 1), area)
        db.session.commit()
        key = "p" + str(person.id)
        self.assertEqual(len(people()), 9)
        self.assertIn(key, self.get("crews")["data"]["crew"])
        self.edit("slot", key, section="topside")
        self.assertEqual(self.row(2)["slots"]["topside"], key)
        for obj, field, value in ((assignment, "active", False), (assignment, "unit_id", other.id),
                                  (area, "active", False), (dept, "active", False),
                                  (ramp, "active", False), (ramp.parent, "active", False),
                                  (person, "active", False),
                                  (person, "employee_status", "disability"),
                                  (person, "classification", "full_time_supervisor")):
            with self.subTest(field=field):
                original = getattr(obj, field)
                setattr(obj, field, value)
                db.session.flush()
                self.assertNotIn(person, people())
                setattr(obj, field, original)
        db.session.rollback()

    def test_only_unload_load_supervisors_and_temps_can_be_selected(self):
        area = StaffingUnit.query.filter_by(unit_type="work_area").one()
        ramp = area.parent.parent
        self.edit("slot", "p2", section="topside")
        self.edit("add", ["Manual", "Temp"], page="crews")
        assignments = {a.person_id: a for a in StaffingWorkAssignment.query.all()}
        day = StaffingUnit(name="Day", unit_type="sort")
        day_ramp = StaffingUnit(name="Ramp", unit_type="operation", parent=day)
        hub = StaffingUnit(name="Hub", unit_type="operation", parent=ramp.parent)
        for pid, operation, name in (
            (2, ramp, "Shift"), (3, ramp, "Aviation Services"), (4, ramp, "Load Planning"),
            (5, hub, "Unload"), (6, day_ramp, "Unload/Load"), (7, hub, "Unload/Load"),
        ):
            department = StaffingUnit(name=name, unit_type="department", parent=operation)
            # A matching name on the work area itself must never qualify it.
            other = StaffingUnit(name="Load", unit_type="work_area", parent=department)
            assignments[pid].work_area = other
        # Dual assignment across departments. Only the active leadership row qualifies.
        db.session.add(StaffingLeadershipAssignment(
            person_id=3, unit=area, leadership_level="work_area"))
        db.session.add(StaffingLeadershipAssignment(
            person_id=2, unit=area, leadership_level="work_area", active=False))
        db.session.commit()

        crew = self.get("crews")["data"]["crew"]
        temp, = (k for k, v in crew.items() if v.get("temporary"))
        self.assertEqual(set(crew), {"p1", "p3", "p8", temp})
        choices = self.get()["data"]["crew"]
        self.assertEqual({k for k, v in choices.items() if v["active"]}, set(crew))
        self.assertEqual(self.row(2)["slots"]["topside"], "p2")
        self.assertFalse(choices["p2"]["active"])
        self.edit("active", True, page="crews", key="p2", status=400)
        for key in ("p2", "p4", "p5", "p6", "p7"):
            self.edit("slot", key, 1, "topside", status=400)
        self.edit("slot", "p3", 1, "topside")
        self.edit("slot", temp, 4, "front_p")
        self.assertEqual(self.row(1)["slots"]["topside"], "p3")
        self.assertEqual(self.row(4)["slots"]["front_p"], temp)
        self.assertEqual(self.row(2)["slots"]["topside"], "p2")

    def test_immediate_belly_pair_is_atomic_and_versioned(self):
        url = "/neoreptile/state/sim"
        original = self.get()
        volume = dict(mission=1, field="v31", value="12")
        crew = dict(mission=1, field="slot", section="belly_31", value="p1")
        def save(changes):
            return self.client.post(url, json=dict(changes=changes, version=original["version"]))
        for changes in ([crew], [volume, dict(crew, mission=2)], [volume, dict(crew, section="ab")],
                        [volume, dict(crew, value="p9999")], [dict(volume, value="0"), crew]):
            self.assertEqual(save(changes).status_code, 400)
            self.assertEqual(self.get(), original)
        self.assertEqual(save([volume, crew]).status_code, 200)
        self.assertEqual(save([volume, dict(crew, value="p2")]).status_code, 409)
        row = self.row(1)
        self.assertEqual((row["fields"]["v31"], row["slots"]["belly_31"]), (12, "p1"))

    def test_roster(self):
        self.edit("nick", "Ace", page="crews", key="p1")
        self.edit("nick", "ACE", page="crews", key="p2", status=400)
        self.edit("add", ["Temp", "One"], page="crews")
        self.assertEqual(len(self.get()["data"]["crew"]), 9)
        self.edit("active", False, page="crews", key="p1")
        self.edit("slot", "p1", section="topside", status=400)

    def test_sections(self):
        self.edit("slot", "p1", section="belly_31", status=400)
        self.edit("v31", "20")
        self.edit("slot", "p1", section="belly_31")
        self.edit("slot", "p2", section="topside")
        self.assertEqual(len(self.get("mine")["data"]["rows"]), 1)
        self.edit("done", True, section="belly_31", page="mine")
        self.edit("done", False, section="belly_31", page="mine")
        self.edit("v31", "0")
        r = next(x for x in self.get()["data"]["rows"] if x["id"] == 2)
        self.assertEqual(r["slots"], {"topside": "p2"})
        self.assertEqual(r["fields"]["v31"], 0)

    def test_raiden_uses_mission_scoped_walk_without_changing_arrival(self):
        from app.neonodes.neoraiden.services import snapshot

        mission = db.session.get(SortDateMission, 1)
        other = db.session.get(SortDateMission, 3)
        mission.flight_number = "UPS1079"
        mission.arrival_status = other.arrival_status = "arrived"
        other.assigned_tail_number = mission.assigned_tail_number
        db.session.commit()

        def status():
            with self.app.test_request_context():
                board = snapshot(self.user, self.gateway, self.op)
            return {row["id"]: row["status"] for row in board["arrivals"]}

        self.assertEqual(status()[1], "arrived")
        self.edit("walk", "21:22", mid=1)
        self.assertEqual(status()[1], "unloaded")
        self.assertEqual(status()[3], "arrived")
        self.assertEqual(mission.arrival_status, "arrived")
        mission.assigned_tail_number = "N555UP"
        db.session.commit()
        self.assertEqual(status()[1], "arrived")
        mission.arrival_status = "cancelled"
        db.session.commit()
        self.assertEqual(status()[1], "cancelled")

    def test_authority(self):
        rev = self.get()["version"]
        self.edit("slot", "p1", section="topside")
        self.edit("slot", "p2", section="topside", version=rev, status=409)
        self.edit("rlc", "00:01", page="mine")
        self.assertIsNotNone(db.session.get(SortDateMission, 2).ramp_load_completed_at_utc)
        self.edit("rlc", "", page="mine")
        self.edit("block_in", "21:33", 1)
        self.edit("walk", "22:20", 1)
        self.edit("walk", "", 1)
        self.assertIsNotNone(db.session.get(SortDateMission, 1).actual_block_in_datetime_utc)
        self.edit("walk", "21:00", 1, page="mine", status=403)

    def test_operator(self):
        with patch("app.neonodes.neoreptile.routes.editor", return_value=False):
            self.assertTrue(self.client.get("/neoreptile").location.endswith("/mine"))
            self.assertEqual(self.client.get("/neoreptile/crews").status_code, 403)
            self.edit("slot", "p2", section="topside", status=403)
            self.edit("rlc", "00:22", page="mine", status=403)

    def row(self, mid):
        return next(x for x in self.get()["data"]["rows"] if x["id"] == mid)

    def test_priority_and_completion_race(self):
        for mid in [4, 6, 8, 12]:
            self.edit("slot", "p1", mid, "front_p")
        order = ["4:front_p", "12:front_p", "6:front_p", "8:front_p"]
        self.edit("order", order, key="p1")
        self.assertEqual(self.get("mine")["data"]["orders"]["p1"], order)
        self.edit("done", True, 4, "front_p", page="mine")
        self.edit("done", False, 4, "front_p", status=400)
        stale = self.get("mine")["version"]
        self.edit("rlc", "00:12", 4)
        self.edit("done", False, 4, "front_p", page="mine", version=stale, status=409)
        self.edit("done", False, 4, "front_p", page="mine", status=400)
        self.edit("rlc", "", 4)
        self.assertIn("front_p", self.row(4)["fields"]["done"])
        self.edit("done", False, 4, "front_p", page="mine")
        self.edit("slot", "p2", 4, "front_p")
        self.edit("done", True, 4, "front_p", page="mine", status=403)

    def test_only_the_original_supervisor_can_undo_a_completion(self):
        from app.models import RampState

        self.edit("slot", "p1", 4, "front_p")
        self.edit("done", True, 4, "front_p", page="mine")
        self.assertEqual(self.row(4)["undoable"], ["front_p"])
        self.assertNotIn("completed_by", self.row(4)["fields"])
        self.edit("done", True, 4, "front_p", status=400)
        # Reproduce a completion recorded by a different account on the simulator.
        saved = db.session.get(RampState, (self.gateway.id, "sort:" + str(self.op.id)))
        from copy import deepcopy
        data = deepcopy(saved.data)
        data["missions"]["4"]["completed_by"]["front_p"] = self.user.id + 1
        saved.data = data
        db.session.commit()
        self.assertEqual(self.row(4)["undoable"], [])
        self.edit("done", False, 4, "front_p", page="mine", status=400)
        self.assertEqual(self.row(4)["fields"]["done"], ["front_p"])

    def test_personal_reads_follow_peer_edits_without_loading_the_eligible_pool(self):
        self.edit("slot", "p1", 4, "front_p")
        self.edit("slot", "p2", 4, "rear_p")
        self.edit("slot", "p3", 6, "topside")
        self.edit("nick", "Duke", key="p2", page="crews")
        with patch("app.neonodes.neoreptile.services.people", side_effect=AssertionError):
            first = self.get("mine")
            crew = first["data"]["crew"]
            self.assertEqual(set(crew), {"p1", "p2"})
            self.assertEqual(crew["p2"]["nick"], "Duke")
        self.edit("nick", "Ace", key="p2", page="crews")
        latest = self.get("mine")
        self.assertNotEqual(first["version"], latest["version"])
        self.assertEqual(latest["data"]["crew"]["p2"]["nick"], "Ace")
        self.edit("slot", "p2", 4, "front_p")
        self.assertFalse(self.get("mine")["data"]["rows"])
        self.edit("done", True, 4, "front_p", page="mine", version=latest["version"], status=409)

    def test_late_eta_keeps_tail_destination_but_cancellation_removes_it(self):
        arrival = db.session.get(SortDateMission, 1)
        departure = db.session.get(SortDateMission, 2)
        arrival.eta_datetime_utc = departure.planned_datetime_utc + timedelta(minutes=18)
        db.session.commit()
        self.assertEqual(self.row(1)["next"], "MCI")
        departure.departure_status = "cancelled"
        db.session.commit()
        self.assertEqual(self.row(1)["next"], "")

    def test_identical_assignment_keeps_timestamp_and_order(self):
        from app.models import SortDateCrewAssignment as Slot

        for mid in (4, 6):
            self.edit("slot", "p1", mid, "front_p")
        order = ["6:front_p", "4:front_p"]
        self.edit("order", order, key="p1")
        slot = Slot.query.filter_by(sort_date_mission_id=6, aircraft_section="front_p").one()
        original = slot.assigned_at_utc
        self.edit("slot", "p1", 6, "front_p")
        db.session.refresh(slot)
        self.assertEqual(slot.assigned_at_utc, original)
        self.assertEqual(self.get("mine")["data"]["orders"]["p1"], order)
        self.edit("slot", "p2", 6, "front_p")
        self.assertEqual(self.get("mine")["data"]["orders"]["p1"], order[1:])

    def test_apu_is_shared_by_tail_only_within_each_sort(self):
        from app.models import RampEdit, RampState

        tail = self.row(1)["tail"]
        node = db.session.get(RampState, (self.gateway.id, "node"))
        if not node:
            node = RampState(gateway_id=self.gateway.id, scope="node", data={})
            db.session.add(node)
        node.data = {**node.data, "apu": {tail: True}}
        db.session.commit()
        self.assertFalse(self.row(1)["equipment"]["apu"])
        self.edit("apu", True, 1)
        self.assertTrue(self.row(2)["equipment"]["apu"])
        other = SortDateOperation(
            gateway_id=self.gateway.id, gateway_code=self.gateway.code,
            sort_name="night", sort_date=self.op.sort_date + timedelta(days=1),
        )
        db.session.add(other)
        db.session.flush()
        mission = SortDateMission(
            sort_date_operation_id=other.id, gateway_code=self.gateway.code,
            sort_date=other.sort_date, sort_name="night", mission_type="arrival",
            flight_number="UPS0601", origin="MCI", destination=self.gateway.code,
            assigned_tail_number=tail,
        )
        db.session.add(mission)
        db.session.commit()
        with patch("app.neonodes.neoreptile.routes.current_operational_sort_operation", return_value=other):
            self.assertFalse(self.row(mission.id)["equipment"]["apu"])
            self.edit("apu", True, mission.id)
            self.edit("apu", False, mission.id)
            self.assertFalse(self.row(mission.id)["equipment"]["apu"])
        self.assertTrue(self.row(1)["equipment"]["apu"])
        self.edit("apu", False, 2)
        self.assertFalse(self.row(1)["equipment"]["apu"])
        self.assertTrue(node.data["apu"][tail])
        self.assertEqual(RampEdit.query.filter_by(operation_id=self.op.id).count(), 2)
        self.assertEqual(RampEdit.query.filter_by(operation_id=other.id).count(), 2)

    def test_unload_percent_is_manual_and_bounded(self):
        for value in ("0", "73", "100", ""):
            self.edit("percent", value, 1)
            self.assertEqual(self.row(1)["fields"]["percent"], int(value) if value else "")
        self.edit("percent", "101", 1, status=400)
        self.edit("percent", "-1", 1, status=400)
        self.edit("percent", "50", 2, status=400)
        self.edit("percent", "45", 1)
        self.edit("walk", "22:30", 1)
        self.edit("percent", "20", 1, status=400)
        self.assertEqual(self.row(1)["fields"]["percent"], 45)

    def test_unload_belly_percentages_save_independently(self):
        self.edit("percent", "73", 1)
        self.edit("percent31", "0", 1)
        fields = self.row(1)["fields"]
        self.assertEqual((fields["percent31"], fields["percent"]), (0, 73))
        changes = [dict(mission=1, field="percent31", value="100"),
                   dict(mission=1, field="percent", value="45")]
        response = self.client.post("/neoreptile/state/sim", json={
            "version": self.get()["version"], "changes": changes,
        })
        self.assertEqual(response.status_code, 200)
        fields = self.row(1)["fields"]
        self.assertEqual((fields["percent31"], fields["percent"]), (100, 45))
        self.edit("percent31", "", 1)
        for value in ("101", "-1", "2.5"):
            self.edit("percent31", value, 1, status=400)
        self.edit("percent31", "10", 2, status=400)  # Load
        self.edit("percent31", "10", 3, status=400)  # AB only
        self.edit("walk", "22:30", 1)
        self.edit("percent31", "10", 1, status=400)
        fields = self.row(1)["fields"]
        self.assertEqual((fields["percent31"], fields["percent"]), ("", 45))

    def test_belly_pairs_and_equipment(self):
        for mid in [1, 2, 3, 4, 5, 6, 7, 8]:
            section = "belly_34" if mid < 3 else "ab"
            self.edit("v34", "10", mid)
            self.edit("slot", "p1", mid, section)
            self.edit("v34", "0", mid)
            self.assertNotIn(section, self.row(mid)["slots"])
            self.edit("v34", "17", mid)
            self.edit("slot", "VOID", mid, section)
            self.edit("v34", "", mid)
            self.assertEqual(self.row(mid)["slots"][section], "VOID")
        self.edit("v31", "12", 4, status=400)
        self.edit("slot", "p1", 2, "other", status=400)
        self.edit("apu", True, 1)
        self.edit("hc", True, 1)
        self.edit("gpu", True, 1)
        self.assertTrue(all(self.row(2)["equipment"][k] for k in ["apu", "gpu", "hc"]))
        old = self.get()["version"]
        a, b = [db.session.get(SortDateMission, i) for i in (2, 4)]
        a.assigned_tail_number, b.assigned_tail_number = b.assigned_tail_number, a.assigned_tail_number
        db.session.commit()
        self.edit("v31", "24", 2, version=old, status=409)
        self.edit("v31", "24", 2, status=400)
        self.assertTrue(self.row(4)["equipment"]["apu"])
        self.assertFalse(self.row(2)["equipment"]["apu"])

    def test_walk_is_bound_to_this_mission_and_its_recorded_tail(self):
        from app.models import RampState
        from app.neonodes.neoraiden.services import snapshot

        self.edit("slot", "p1", 1, "topside")
        self.edit("block_in", "21:30", 1)
        self.edit("walk", "22:10", 1, page="mine")
        a, b = (db.session.get(SortDateMission, i) for i in (1, 3))
        a.arrival_status = "arrived"
        db.session.commit()
        block = a.actual_block_in_datetime_utc

        def swap():
            a.assigned_tail_number, b.assigned_tail_number = b.assigned_tail_number, a.assigned_tail_number
            db.session.commit()

        def check(walk):
            for page in ("mine", "sim"):
                row = next(r for r in self.get(page)["data"]["rows"] if r["id"] == 1)
                self.assertEqual(row["fields"].get("walk", ""), walk)
                self.assertEqual(row["complete"], bool(walk))
                self.assertEqual(row["status"], "Unloaded" if walk else "Arrived")
            with self.app.test_request_context():
                arrivals = snapshot(self.user, self.gateway, self.op)["arrivals"]
            self.assertEqual(next(r["status"] for r in arrivals if r["id"] == 1),
                             "unloaded" if walk else "arrived")
            self.assertFalse(self.row(3)["complete"])
            self.assertEqual(a.actual_block_in_datetime_utc, block)

        check("22:10")
        old = self.get("mine")["version"]
        swap()
        check("")
        self.edit("walk", "", 1, page="mine", status=409, version=old)
        evidence = db.session.get(RampState, (self.gateway.id, f"sort:{self.op.id}"))
        self.assertEqual(evidence.data["missions"]["1"]["walk_tail"], b.assigned_tail_number)
        self.edit("walk", "22:25", 1, page="mine")
        check("22:25")
        swap()
        check("22:10")
        self.edit("walk", "", 1, page="mine")
        check("")
        swap()
        check("22:25")

    def test_explicit_etd_is_not_windowed_again_in_shared_views(self):
        from app.neonodes.neorain.services import departure_display

        self.edit("slot", "p1", 8, "topside")
        self.edit("report", "23:20", 8)
        m = db.session.get(SortDateMission, 8)
        for estimate, expected, target in (
            (None, "00:14", "00:06"),
            (datetime(2026, 4, 13, 5, 30), "00:30", "00:22"),
            (None, "00:14", "00:06"),
        ):
            m.eta_datetime_utc = estimate
            db.session.commit()
            self.assertEqual(departure_display(m, self.op, {}, "SDF")["etd"], expected)
            for page in ("sim", "crews", "mine"):
                row = next(r for r in self.get(page)["data"]["rows"] if r["id"] == 8)
                self.assertEqual((row["adjusted"], row["wind"], row["report"]), (expected, target, "23:20"))
                self.assertEqual(row["at"], row["end"])
                self.assertEqual(row["rlc"], "")
                self.assertEqual(row["target"], target if estimate else "23:51")

    def test_overnight_and_lead_authority(self):
        from app.neonodes.neoreptile.services import LEADS, digest

        self.assertEqual(self.row(8)["adjusted"], "00:14")
        self.assertEqual(self.row(8)["wind"], "00:06")
        values = {
            "action": "ramp_leads",
            "version": digest(LEADS),
            **{"lead_" + k: str(v) for k, v in LEADS.items()},
        }
        values["lead_A300"] = "10"
        url = "/motherbrain/system-settings"
        self.assertEqual(self.client.post(url, data=values).status_code, 302)
        self.assertEqual(self.row(8)["wind"], "00:04")
        self.assertEqual(self.row(8)["target"], "23:49")
        self.assertEqual(self.row(8)["rlc"], "")
        self.assertEqual(self.client.post(url, data=values).status_code, 409)
        self.edit("travel", "7", page="settings")
        self.assertEqual(self.get()["data"]["travel"], 7)

    def test_carry_generation_manual_blank_and_void(self):
        from app.neonodes.neoreptile.edits import inherit_new_departures

        self.edit("slot", "p1", 2, "topside")
        self.edit("slot", "p2", 4, "topside")
        self.edit("slot", "p3", 6, "topside")
        self.edit("active", False, page="crews", key="p3")
        self.edit("carry", True)
        day = self.op.sort_date + timedelta(days=1)
        op = SortDateOperation(
            gateway_id=self.gateway.id, gateway_code=self.gateway.code, sort_name="night", sort_date=day
        )
        db.session.add(op)
        db.session.flush()
        for num in range(1001, 1004):
            db.session.add(
                SortDateMission(
                    sort_date_operation_id=op.id,
                    gateway_code=self.gateway.code,
                    sort_date=day,
                    sort_name="night",
                    mission_type="departure",
                    flight_number="UPS" + str(num),
                    origin="RFD",
                    destination="MCI",
                )
            )
        from sqlalchemy import event
        selects = []

        def count_slot_reads(conn, cursor, statement, *args):
            if statement.startswith("SELECT") and "sort_date_crew_assignments" in statement:
                selects.append(statement)

        event.listen(db.engine, "before_cursor_execute", count_slot_reads)
        try:
            inherit_new_departures(op)
        finally:
            event.remove(db.engine, "before_cursor_execute", count_slot_reads)
        self.assertEqual(len(selects), 2)  # current batch and previous Topside assignments
        db.session.commit()
        with patch("app.neonodes.neoreptile.routes.current_operational_sort_operation", return_value=op):
            rows = self.get()["data"]["rows"]
            self.assertEqual([r["slots"].get("topside") for r in rows], ["p1", "p2", None])
            from app.models import SortDateCrewAssignment
            mid = rows[0]["id"]
            slot = SortDateCrewAssignment.query.filter_by(sort_date_mission_id=mid, aircraft_section="topside").one()
            assigned = slot.assigned_at_utc
            self.assertTrue(rows[0]["inherited_topside"])
            previous = self.get()["version"]
            self.edit("slot", "p1", mid, "topside")
            self.assertFalse(self.row(mid).get("inherited_topside"))
            self.assertEqual(slot.assigned_at_utc, assigned)
            self.edit("carry", False, status=409, version=previous)
            self.edit("carry", False)
            self.assertEqual(self.row(mid)["slots"]["topside"], "p1")
            self.assertNotIn("topside", self.row(rows[1]["id"])["slots"])
            self.edit("carry", True)
            self.edit("slot", "", rows[0]["id"], "topside")
            self.edit("slot", "VOID", rows[1]["id"], "topside")
            self.edit("carry", False)
            self.edit("carry", True)
            self.assertEqual(
                [r["slots"].get("topside") for r in self.get()["data"]["rows"]], [None, "VOID", None]
            )

    def test_report_identity_and_master_renumber(self):
        from app.models import MasterFlightSchedule
        from datetime import time

        master = MasterFlightSchedule(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_name="night",
            mission_type="departure",
            flight_number="UPS1001",
            origin="RFD",
            destination="MCI",
            planned_time_local=time(23, 35),
            active_days="mon",
        )
        db.session.add(master)
        db.session.flush()
        db.session.get(SortDateMission, 2).master_flight_schedule_id = master.id
        db.session.commit()
        self.edit("default", "22:55", page="settings", key=str(master.id))
        self.assertEqual(self.row(2)["report"], "22:55")
        self.edit("report", "22:32", 2)
        master.flight_number = "UPS2111"
        db.session.commit()
        self.assertEqual(self.row(2)["report"], "22:32")
        self.assertEqual(self.get("settings")["data"]["reports"][0]["default"], "22:55")
        self.assertEqual(self.row(4)["report"], "")
        self.edit("default", "22:55", page="settings", key="1000", status=400)

    def test_cross_gateway_and_old_sort_rejected(self):
        foreign = SortDateOperation(gateway_code="NOTRFD", gateway_id=9999)
        with patch(
            "app.neonodes.neoreptile.routes.current_operational_sort_operation", return_value=foreign
        ):
            self.assertEqual(self.client.get("/neoreptile/state/sim").status_code, 403)
        old = self.get()["version"]
        with patch(
            "app.neonodes.neoreptile.routes.current_operational_sort_operation", return_value=None
        ):
            self.edit("slot", "p1", 2, "topside", status=409, version=old)
            self.assertEqual(self.get()["data"]["rows"], [])
        self.assertEqual(self.row(2)["slots"], {})

    def test_order_and_eligibility_survive_edits(self):
        keys = list(self.get()["data"]["crew"])[::-1]
        self.edit("order", keys, page="crews")
        self.edit("slot", "p1", 2, "topside")
        self.edit("active", False, page="crews", key="p1")
        self.assertEqual(self.get()["data"]["order"], keys)
        self.assertEqual(self.row(2)["slots"]["topside"], "p1")
        self.edit("slot", "p1", 4, "rear_p", status=400)
        self.edit("slot", "p2", 4, "rear_p")
        self.edit("slot", "p2", 4, "front_p")
        self.edit("preference", True, key="load")
        self.assertEqual(self.get()["data"]["prefs"], {"load": True})
