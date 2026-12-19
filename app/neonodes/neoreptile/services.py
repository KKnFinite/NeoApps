"""Current-operation projections. Never create an operation on a board read."""

from collections import defaultdict
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import joinedload, selectinload, load_only

from app.extensions import db
from app.models import (
    MasterFlightSchedule,
    NeoErmacDoorPull,
    RampState,
    SortDateMission as Mission,
    SortDateCrewAssignment as Slot,
    SortDateParkingAssignment,
    SortDateTailState,
    StaffingLeadershipAssignment,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
)
from app.services.neoermac_building_lineup import (
    get_building_lineup_assignments,
    get_building_lineup_doors_by_master,
)
from app.services.arrival_variance import (
    arrival_sort_window,
    arrival_variance_minutes,
    arrival_planned_utc,
    overnight_arrival_sta,
    utc_instant,
)
from app.services.flight_rules import (
    aircraft_family,
    resolve_aircraft_type_for_tail_state,
    resolve_ups_aircraft_type,
)
from app.services.neorain_load_planner_contacts import (
    effective_load_planner_assignment,
    planner_contacts_by_mission,
)
from app.services.neostaffing import _normalize_staffing_sort_name
from app.services.sort_date_operations import apply_window_minutes, mission_display_timing_data
from app.services.staffing_identity import linked_person

TOP = "topside"
ROLL = ("front_p", "rear_p", "belly_31", "belly_34", "ab")
BELLY = {"belly_31": "v31", "belly_34": "v34", "ab": "v34"}
LEADS = {"757": 7, "767": 8, "747": 12, "A300": 8}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sections(model, arrival):
    parts = ["topside"]
    if model == "757":
        parts += ["belly_31", "belly_34"]
    elif model in ("A300", "767", "747"):
        parts += ["front_p", "rear_p", "ab"]
    if not arrival:
        parts.append("other")
    return parts


def people(sort_name=None):
    """Use active Staffing paths, scoped to the current Sort when one is open."""
    units = db.session.execute(select(
        StaffingUnit.id, StaffingUnit.parent_id, StaffingUnit.unit_type, StaffingUnit.name
    ).where(StaffingUnit.active.is_(True))).all()
    target = _normalize_staffing_sort_name(sort_name)
    sorts = {u.id for u in units if u.unit_type == "sort"
             and (not target or _normalize_staffing_sort_name(u.name) == target)}
    ramps = {u.id for u in units if u.unit_type == "operation" and u.parent_id in sorts
             and u.name.strip().casefold() == "ramp"}
    departments = {u.id for u in units if u.unit_type == "department" and u.parent_id in ramps
                   and u.name.strip().casefold() == "unload/load"}
    areas = [u.id for u in units if u.unit_type == "work_area" and u.parent_id in departments]
    if not areas:
        return []
    # Management placements use leadership rows. Membership keeps supervisors
    # unique even when several work areas or both assignment sources match.
    assigned = select(StaffingWorkAssignment.person_id).where(
        StaffingWorkAssignment.active.is_(True),
        StaffingWorkAssignment.work_area_unit_id.in_(areas),
    )
    leads = select(StaffingLeadershipAssignment.person_id).where(
        StaffingLeadershipAssignment.active.is_(True),
        StaffingLeadershipAssignment.leadership_level == "work_area",
        StaffingLeadershipAssignment.unit_id.in_(areas),
    )
    return (
        StaffingPerson.query.filter(
            StaffingPerson.id.in_(assigned.union_all(leads)),
            StaffingPerson.classification == "part_time_supervisor",
            StaffingPerson.active.is_(True),
            StaffingPerson.employee_status == "active",
        )
        .options(load_only(StaffingPerson.id, StaffingPerson.first_name, StaffingPerson.last_name))
        .all()
    )


def clock(value):
    return value.strftime("%H:%M") if value else ""


def stamp(value):
    return int(value.timestamp() // 60) if value else None


class Board:
    def __init__(self, gateway, op, user, editor, *, lock=False, page="sim"):
        self.gateway, self.op, self.user, self.editor = gateway, op, user, editor
        self.page = page
        self.masters = {}
        self.scope = "sort:" + str(op.id if op else 0)
        self.pref = "user:" + str(user.id)
        settings = page == "settings"
        scopes = ["node"] if settings else ["node", self.scope, self.pref]
        self.records = {
            r.scope: r
            for r in RampState.query.filter(
                RampState.gateway_id == gateway.id, RampState.scope.in_(scopes)
            )
        }
        self.node, self.local, self.prefs = [
            deepcopy(self.records[k].data) if k in self.records else {}
            for k in ("node", self.scope, self.pref)
        ]
        personal = page == "mine"
        person = None if settings else linked_person(user)
        self.me = "p" + str(person.id) if person else ""
        self.links = {**self.node.get("links", {}), **self.local.get("links", {})}
        self.reverse = {v: k for k, v in self.links.items()}
        self.crew, self.missions, self.rows = {}, {}, []
        if settings or (personal and self.me not in self.links):
            return
        if not personal:
            self.add_people(people(op.sort_name if op else None))
            self.crew.update(self.local.get("temps", {}))
        if not op:
            return
        self.load_missions(person, personal, lock)

    def add_people(self, members):
        for p in members:
            key = "p" + str(p.id)
            self.crew[key] = dict(
                first=p.first_name,
                last=p.last_name,
                active=True,
                **self.node.get("names", {}).get(key, {}),
            )
            self.crew[key]["active"] = key not in self.node.get("inactive", [])

    def personal_roster(self, person):
        # Personal cards need names of assigned peers, never an eligibility picker.
        keys = {
            self.reverse.get(slot.crew_id)
            for m in self.missions.values()
            for slot in m.crew_assignments
            if slot.crew and slot.crew.gateway_id == self.gateway.id
        }
        self.add_people([person])
        ids = [int(k[1:]) for k in keys if k and k.startswith("p") and k != self.me]
        if ids:
            self.add_people(StaffingPerson.query.filter(StaffingPerson.id.in_(ids)).options(
                load_only(StaffingPerson.first_name, StaffingPerson.last_name)
            ))
        self.crew.update({k: c for k, c in self.local.get("temps", {}).items() if k in keys})

    def load_missions(self, person, personal, lock):
        op, gateway = self.op, self.gateway
        query = Mission.query.filter_by(
            sort_date_operation_id=op.id,
            gateway_code=gateway.code,
            sort_name=op.sort_name,
            sort_date=op.sort_date,
            master_retirement=None,
        ).options(
            joinedload(Mission.aircraft_tail_state).load_only(
                SortDateTailState.tail_number, SortDateTailState.aircraft_type,
                SortDateTailState.aircraft_type_source,
            ),
            joinedload(Mission.master_flight_schedule).load_only(
                MasterFlightSchedule.gateway_id, MasterFlightSchedule.gateway_code,
                MasterFlightSchedule.sort_name, MasterFlightSchedule.mission_type,
                MasterFlightSchedule.active, MasterFlightSchedule.aircraft_type,
                MasterFlightSchedule.load_planner_person_id,
            ),
            selectinload(Mission.crew_assignments).joinedload(Slot.crew),
        )
        if not lock:
            # Keep operational payloads and unrelated import metadata off the read path.
            query = query.options(load_only(
                Mission.sort_date_operation_id, Mission.gateway_code, Mission.sort_name,
                Mission.sort_date, Mission.master_retirement, Mission.mission_type, Mission.wave,
                Mission.master_flight_schedule_id, Mission.load_planner_person_id, Mission.timezone,
                Mission.flight_number, Mission.origin, Mission.destination, Mission.assigned_tail_number,
                Mission.planned_datetime_utc, Mission.planned_datetime_local, Mission.eta_datetime_utc,
                Mission.actual_block_in_datetime_utc, Mission.actual_block_out_datetime_utc,
                Mission.pure_pull_time_local, Mission.mix_pull_time_local, Mission.arrival_status,
                Mission.departure_status, Mission.departure_status_source, Mission.last_uld_enroute_at_utc,
                Mission.ramp_load_completed_at_utc, Mission.crew_load_completed_at_utc,
            ))
        if personal:
            # Fetch only owned missions and downstream destinations for their inbound tails.
            mine = select(Slot.sort_date_mission_id).where(Slot.crew_id == self.links[self.me])
            inbound = select(Mission.assigned_tail_number).where(
                Mission.sort_date_operation_id == op.id,
                Mission.id.in_(mine),
                Mission.mission_type == "arrival",
                Mission.master_retirement.is_(None),
            )
            query = query.filter(
                or_(
                    Mission.id.in_(mine),
                    (Mission.mission_type == "departure") & Mission.assigned_tail_number.in_(inbound),
                )
            )
        if lock:
            query = query.with_for_update(of=Mission).populate_existing()
        self.missions = {m.id: m for m in query.order_by(Mission.id)}
        if not self.missions:
            return
        if personal:
            self.personal_roster(person)
        parking = dict(
            db.session.query(
                SortDateParkingAssignment.tail_number, SortDateParkingAssignment.position_code
            )
            .filter(
                SortDateParkingAssignment.sort_date_operation_id == op.id,
                SortDateParkingAssignment.tail_number.in_(
                    {m.assigned_tail_number for m in self.missions.values()}
                ),
            )
            .all()
        )
        lineup = {}
        if any(
            m.master_flight_schedule_id and m.mission_type == "departure" for m in self.missions.values()
        ):
            lineup = get_building_lineup_doors_by_master(
                gateway, assignments=get_building_lineup_assignments(gateway, initialize=False)
            )
        doors = defaultdict(set)
        for door in db.session.query(
            NeoErmacDoorPull.sort_date_mission_id, NeoErmacDoorPull.door, NeoErmacDoorPull.destination
        ).filter(
            NeoErmacDoorPull.gateway_id == gateway.id,
            NeoErmacDoorPull.sort_date_operation_id == op.id,
            NeoErmacDoorPull.sort_date_mission_id.in_(self.missions),
        ):
            m = self.missions.get(door.sort_date_mission_id)
            if m and door.destination == m.destination:
                doors[m.id].add(door.door)
        planned = [
            m for m in self.missions.values()
            if (source := effective_load_planner_assignment(m, m.master_flight_schedule))
            and source.load_planner_person_id
        ]
        contacts = planner_contacts_by_mission(gateway, op, planned) if planned else {}
        window = arrival_sort_window(gateway, op)
        for m in self.missions.values():
            r = self.row(m, window)
            r.update(
                pos=parking.get(r["tail"], ""),
                doors=list(lineup.get(r.get("master"), sorted(doors[m.id]))),
            )
            if not r["inbound"]:
                contact = contacts.get(m.id, {})
                r.update(
                    planner=contact.get("planner_name") or "UNASSIGNED",
                    channel=contact.get("radio_channel", ""),
                )
            self.rows.append(r)
        # Forecast changes can put a late arrival after its departure's ETD.
        # Pair by scheduled visit, without making WALK or a moving ETA a prerequisite.
        departures = defaultdict(list)
        for row in self.rows:
            if not row["inbound"] and row["tail"] and not row["cancel"]:
                departures[row["tail"]].append(row)
        for r in self.rows:
            if r["inbound"]:
                options = departures.get(r["tail"], ())
                planned = r["fixed"] or r["at"]
                candidates = [
                    (d["fixed"] or d["at"], d["station"]) for d in options
                    if (d["fixed"] or d["at"]) and (d["fixed"] or d["at"]) >= (planned or 0)
                ]
                r["next"] = ""
                if candidates:
                    earliest = min(t for t, _ in candidates)
                    stations = {station for t, station in candidates if t == earliest}
                    if len(stations) == 1:
                        r["next"] = stations.pop()
                elif len(options) == 1 and not (options[0]["fixed"] or options[0]["at"]):
                    r["next"] = options[0]["station"]
        self.rows.sort(key=lambda r: (r["fixed"] is None, r["fixed"] or 0, r["id"]))

    def row(self, m, window):
        zone = ZoneInfo(m.timezone or "America/Chicago")

        def local(value):
            return utc_instant(value).astimezone(zone) if value else None

        inbound = m.mission_type == "arrival"
        timing = mission_display_timing_data(m, self.op)
        tail = m.assigned_tail_number or ""
        master = m.master_flight_schedule
        if master and (
            master.gateway_id not in (None, self.gateway.id)
            or master.gateway_code != self.gateway.code
            or master.sort_name != self.op.sort_name
            or master.mission_type != m.mission_type
        ):
            master = None
        model = aircraft_family(
            resolve_aircraft_type_for_tail_state(m.aircraft_tail_state)
            if m.aircraft_tail_state
            else resolve_ups_aircraft_type(tail)
        )
        if model not in LEADS and master:
            model = aircraft_family(master.aircraft_type)
        facts = dict(self.local.get("missions", {}).get(str(m.id), {}))
        completed_by = facts.pop("completed_by", {})
        applicable = sections(model, inbound)
        slots = {}
        for slot in m.crew_assignments:
            if slot.aircraft_section not in applicable:
                continue
            if slot.crew and slot.crew.gateway_id == self.gateway.id:
                key = self.reverse.get(slot.crew_id, "c" + str(slot.crew_id))
                # Keep existing slot labels without adding former supervisors back to Crew Builder.
                if self.page != "crews":
                    self.crew.setdefault(key, dict(first=slot.crew.name, last="", active=False))
                slots[slot.aircraft_section] = key
            elif not slot.required:
                slots[slot.aircraft_section] = "VOID"
        planned = arrival_planned_utc(m)
        fixed = overnight_arrival_sta(utc_instant(planned), window) if planned else None
        base = local(fixed)
        estimate = local(m.eta_datetime_utc)
        status = (m.arrival_status if inbound else m.display_departure_status) or "scheduled"
        result = dict(
            id=m.id,
            flight=m.flight_number,
            tail=tail,
            inbound=inbound,
            model=model,
            station=m.origin if inbound else m.destination,
            wave=timing.get("wave") or "",
            fixed=stamp(base),
            scheduled=clock(base),
            cancel=status == "cancelled",
            fields=facts,
            slots=slots,
            sections=applicable,
            equipment={
                **self.local.get("tails", {}).get(tail, {}),
                "apu": self.node.get("apu", {}).get(tail, False),
            }
            if tail
            else {},
        )
        if inbound:
            # Filter only the projected copy, never the stored evidence.
            walk = RampState.walk_for_tail(facts, tail)
            for name in ("walk_tail", "prior_walks", "walk"):
                facts.pop(name, None)
            if walk:
                facts["walk"] = walk
            at = estimate or base
            block = local(m.actual_block_in_datetime_utc)
            result.update(
                block_in=clock(block),
                start=stamp(block or at),
                eta=clock(estimate),
                variance=arrival_variance_minutes(m, planned, window),
                complete=bool(facts.get("walk")),
            )
            if facts.get("walk"):
                status = "unloaded"
        else:
            win = timing.get("effective_window_minutes") or 0
            etd = estimate or base
            # As in Rain, only the scheduled fallback needs the window.
            at = estimate or apply_window_minutes(base, win)
            lead = self.node.get("leads", {}).get(model, LEADS.get(model))
            target = etd - timedelta(minutes=lead) if etd and lead is not None else None
            out = local(m.actual_block_out_datetime_utc)
            actual = local(m.ramp_load_completed_at_utc)
            default = self.node.get("reports", {}).get(str(master.id), "") if master else ""
            if self.local.get("source", {}).get(str(m.id)) == "carry" and slots.get(TOP):
                result["inherited_topside"] = True
            result.update(
                eta=clock(etd),
                win=win,
                adjusted=clock(at) if win else "",
                target=clock(target),
                wind=clock(at - timedelta(minutes=lead)) if target and win else "",
                report=facts.get("report", default),
                default=default,
                master=master.id if master else None,
                rlc=clock(actual),
                undoable=[
                    k for k in facts.get("done", [])
                    if completed_by.get(k) == self.user.id and slots.get(k) == self.me
                    and not actual and not out
                ],
                complete=bool(actual),
                out=clock(out),
                end=stamp(out or at),
                pure=clock(timing.get("adjusted_pure_pull_time")),
                mix=clock(timing.get("adjusted_mix_pull_time")),
            )
            if out or actual:
                status = "departed" if out else "load complete"
        result.update(
            status="Cancelled" if result["cancel"] else status.replace("_", " ").title(), at=stamp(at)
        )
        return result

    def payload(self, page):
        roster = self.crew
        rows = self.rows
        orders = self.local.get("orders", {})
        if page == "mine":
            rows = []
            for row in self.rows:
                if not self.me or self.me not in row["slots"].values():
                    continue
                # A peer's report time is not part of a rolling assignment.
                personal = dict(row)
                personal.pop("default", None)
                if row["slots"].get(TOP) != self.me:
                    personal.pop("report", None)
                    personal["fields"] = {k: v for k, v in row["fields"].items() if k != "report"}
                rows.append(personal)
            ids = {key for r in rows for key in r["slots"].values()}
            roster = {k: v for k, v in roster.items() if k in ids}
            owned = {f"{r['id']}:{s}" for r in rows for s, k in r["slots"].items() if k == self.me}
            orders = {self.me: [k for k in orders.get(self.me, []) if k in owned]}
        reports = []
        if page == "settings":
            self.masters = {
                m.id: m
                for m in MasterFlightSchedule.query.filter(
                    MasterFlightSchedule.gateway_code == self.gateway.code,
                    or_(
                        MasterFlightSchedule.gateway_id == self.gateway.id,
                        MasterFlightSchedule.gateway_id.is_(None),
                    ),
                    MasterFlightSchedule.mission_type == "departure",
                    MasterFlightSchedule.active.is_(True),
                    MasterFlightSchedule.deleted_at.is_(None),
                ).order_by(
                    MasterFlightSchedule.sort_name,
                    MasterFlightSchedule.planned_time_local,
                    MasterFlightSchedule.id,
                )
            }
            reports = [
                dict(
                    master=m.id,
                    flight=m.flight_number,
                    station=m.destination,
                    sort=m.sort_name,
                    default=self.node.get("reports", {}).get(str(m.id), ""),
                )
                for m in self.masters.values()
            ]
        op = self.op
        return dict(
            reports=reports,
            gateway=self.gateway.id,
            operation=op.id if op else None,
            page=page,
            label=f"{self.gateway.code} · {op.sort_date} · {op.sort_name.title()}"
            if op
            else "No current Sort",
            me=self.me,
            editor=self.editor,
            prefs=self.prefs,
            crew=roster,
            rows=rows,
            orders=orders,
            order=[k for k in self.local.get("order", self.node.get("order", [])) if k in roster],
            carry=self.node.get("carry", False),
            travel=self.node.get("travel", 5),
            duration=self.node.get("duration", 45),
        )
