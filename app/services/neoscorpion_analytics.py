"""Read-only, bounded projections for the on-demand Fueling Analytics report."""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.extensions import db
from app.models import (
    NeoScorpionFuelAssignment as Assignment, NeoScorpionFuelAuditEntry as Audit,
    NeoScorpionFuelCycleHistory as History, NeoScorpionFuelingEvent as Event,
    NeoScorpionFuelWorkState as Work, SortDateMission as Mission,
    SortDateOperation as Operation, SortDateTailState as Tail,
    SortTimelineSortSetting as Setting,
)
from app.services.gateway_matrix import gateway_timezone
from app.services.neoermac_tail_presence import matches_departure_visit, normalize_tail_number
from app.services.neoscorpion import _eligible_departure
from app.services.neoscorpion_rolldown import _sent_truck_receipt, _truck_id

MAX_SORTS = 30
MAX_MISSIONS = 5000


def _bounded(query, limit=20000):
    rows = query.limit(limit + 1).all()
    if len(rows) > limit:
        raise ValueError("Too many records. Select fewer Sorts.")
    return rows


def _sorts(gateway, ids=None):
    q = db.session.query(
        Operation.id, Operation.sort_date, Operation.sort_name, Operation.gateway_code,
        Operation.archived_at_utc, Setting.sort_window_start_local, Setting.sort_window_end_local,
    ).outerjoin(Setting, db.and_(
        Setting.gateway_id == Operation.gateway_id, Setting.sort_name == Operation.sort_name,
    )).filter(Operation.gateway_id == gateway.id, Operation.gateway_code == gateway.code)
    if ids is not None:
        q = q.filter(Operation.id.in_(ids))
    return q.order_by(Operation.sort_date.desc(), Operation.id.desc())


def _window(row):
    start, end = row.sort_window_start_local, row.sort_window_end_local
    if not start or not end or start == end:
        return None, None
    day = row.sort_date
    return datetime.combine(day, start), datetime.combine(day + timedelta(days=end < start), end)


def sort_choices(gateway):
    now = datetime.now(ZoneInfo(gateway_timezone(gateway))).replace(tzinfo=None)
    choices = []
    for row in _sorts(gateway).filter(Operation.sort_date <= now.date()).limit(1000):
        start, end = _window(row)
        active = bool(start and start <= now < end and not row.archived_at_utc)
        choices.append(dict(id=row.id, label=_label(row), active=active, day=row.sort_date.weekday()))
    return choices


def _label(row):
    return f"{row.sort_date:%a %b %d, %Y} · {row.sort_name.title()} · {row.gateway_code}"


def _departures(ids, code):
    return _bounded(db.session.query(
        Mission.id, Mission.sort_date_operation_id.label("op"), Mission.flight_number,
        Mission.destination, Mission.assigned_tail_number, Mission.tail_updated_at,
        Mission.actual_block_out_datetime_utc,
        Mission.planned_fuel_load, Mission.planned_fuel_updated_at, Mission.fuel_completed_at_utc,
        Mission.created_at, Tail.aircraft_type, Assignment.id.label("aid"),
        Assignment.confirmed_tail_number, Assignment.fuel_on_board_at_utc, Assignment.completed_at_utc,
        Assignment.truck_assigned_at_utc, Assignment.current_cycle_number,
        Assignment.fueler_update_at_utc,
        Assignment.fueler_update_message.like("Required Fuel: blank -> %").label("from_blank"),
        Assignment.fueler_update_message.like("Required Fuel: %").label("notice"),
    ).outerjoin(Assignment, db.and_(
        Assignment.sort_date_mission_id == Mission.id, Assignment.sort_date_operation_id == Mission.sort_date_operation_id,
    )).outerjoin(Tail, db.and_(
        Tail.gateway_code == Mission.gateway_code, Tail.sort_date == Mission.sort_date,
        Tail.sort_name == Mission.sort_name, Tail.tail_number == Mission.assigned_tail_number,
    )).filter(Mission.sort_date_operation_id.in_(ids), Mission.gateway_code == code,
              _eligible_departure()).order_by(Mission.id), MAX_MISSIONS)


def _movement_index(gateway, operations, missions):
    # Previous visits need actual Block-Out evidence too. Restrict lookback even for
    # noncontiguous Sorts; never infer physical arrival from HERE, ETA or schedule.
    days = {op.sort_date + timedelta(days=n) for op in operations for n in range(-3, 2)}
    tails = {m.assigned_tail_number for m in missions if m.assigned_tail_number}
    rows = _bounded(db.session.query(
        Mission.id, Mission.sort_date_operation_id.label("op"), Mission.assigned_tail_number,
        Mission.mission_type, Mission.actual_block_in_datetime_utc.label("arrived"),
        Mission.actual_block_out_datetime_utc.label("left"), Mission.arrival_status,
        Mission.planned_datetime_utc.label("slot"), Mission.eta_datetime_utc.label("estimated"),
        Mission.departure_status,
    ).join(Operation, Operation.id == Mission.sort_date_operation_id).filter(
        Operation.gateway_id == gateway.id, Mission.gateway_code == gateway.code,
        Mission.sort_date.in_(days), Mission.assigned_tail_number.in_(tails),
        Mission.master_retirement.is_(None),
    ))
    result = defaultdict(list)
    for row in rows:
        result[normalize_tail_number(row.assigned_tail_number)].append(row)
    return result


def _block_in(m, movements, now):
    """Pair the physical visit, rejecting ambiguous or interrupted carry-over."""
    end = min(now, m.actual_block_out_datetime_utc or now)
    outbound = next((r for r in movements if r.id == m.id), None)
    if not outbound:
        return None, False
    last_slot = max((r.slot or r.estimated for r in movements if r.op == m.op
                     and r.mission_type == 'departure' and r.departure_status != 'cancelled'
                     and (r.slot or r.estimated)), default=None)
    separate_return = bool(outbound.slot and last_slot and any(
        r.op == m.op and r.mission_type == 'arrival' and r.arrival_status != 'cancelled'
        and r.slot and outbound.slot < r.slot <= last_slot for r in movements
    ))
    # Use the same visit boundaries as Dispatch. An ETA can disambiguate a
    # future return but can never supply the actual arrival time.
    movements = [r for r in movements if r.op != m.op or r.mission_type != 'arrival'
                 or matches_departure_visit(
                     scheduled_in=r.slot, inbound_at=r.arrived or r.estimated or r.slot,
                     scheduled_out=outbound.slot, departure_at=outbound.estimated or outbound.slot,
                     block_out=m.actual_block_out_datetime_utc, last_slot=last_slot,
                     separate_return=separate_return)]
    arrivals = [r for r in movements if r.mission_type == 'arrival' and r.arrived and r.arrived <= end]
    local = [r for r in arrivals if r.op == m.op]
    # Multiple rotations require a real departure boundary, never a guessed ETA.
    if len({r.arrived for r in local}) > 1 and not m.actual_block_out_datetime_utc:
        if any(r.op == m.op and r.id != m.id and r.mission_type == 'departure'
               and not r.left and r.departure_status != 'cancelled' for r in movements):
            return None, False
    latest = max((r.arrived for r in arrivals), default=None)
    if local and latest > max(r.arrived for r in local):
        return None, False
    if latest and end - latest <= timedelta(days=3):
        if any(r.left and latest <= r.left <= end and r.id != m.id for r in movements):
            return None, False
        if any(r.op == m.op and r.mission_type == 'arrival' and not r.arrived
               and r.arrival_status != 'cancelled'
               and not any(a.op == r.op and a.slot and a.slot == r.slot for a in local)
               for r in movements):
            return None, False
        if not local and any(r.mission_type == 'departure' and r.id != m.id and not r.left
                             and r.departure_status != 'cancelled' and r.slot and latest < r.slot <= end
                             for r in movements):
            return None, False
        return latest, False
    pending = [r for r in movements if r.op == m.op and r.mission_type == 'arrival'
               and r.arrival_status != 'cancelled']
    return None, bool(len(pending) == 1 and pending[0].arrival_status == 'en_route'
                      and not pending[0].arrived and not m.actual_block_out_datetime_utc)


def _evidence(ids, aids):
    grouped = defaultdict(lambda: defaultdict(list))
    if not aids:
        return grouped
    # Independently batched rather than multiplying events by visits and audits.
    for key, model, fields in (
        ("events", Event, (Event.fuel_work_state_id, Event.tail_number, Event.started_at_utc,
                           Event.ended_at_utc, Event.event_type, Event.required_fuel_lbs)),
        ("work", Work, (Work.id, Work.tail_number, Work.manual_on_at_utc, Work.confirmed_on_at_utc,
                        Work.truck_segment_started_at_utc, Work.off_at_utc, Work.physical_cycle_type)),
    ):
        query = db.session.query(model.fuel_assignment_id, *fields).filter(model.fuel_assignment_id.in_(aids))
        if model != Work:
            query = query.filter(model.sort_date_operation_id.in_(ids))
        for row in _bounded(query):
            grouped[row[0]][key].append(tuple(row[1:]))
    receipts = db.session.query(
        Audit.fuel_assignment_id, Audit.created_at, Audit.old_value, Audit.new_value,
        Audit.action, Audit.field_name, Audit.changed_by_user_id, Audit.reason,
    ).filter(Audit.sort_date_operation_id.in_(ids), Audit.fuel_assignment_id.in_(aids),
             Audit.field_name.in_(("assigned_truck_id", "confirmed_tail_number")),
             Audit.action.in_(("swap_truck", "unassign_truck", "segment_transfer", "confirm_tail"))
             ).order_by(Audit.created_at, Audit.id)
    for row in _bounded(receipts):
        facts = grouped[row.fuel_assignment_id]
        if row.field_name == "confirmed_tail_number":
            if row.old_value and row.old_value != row.new_value:
                facts["tails"].append((row.created_at, normalize_tail_number(row.new_value)))
        else:
            facts["trucks"].append((row.created_at, _truck_id(row.old_value) is None,
                                    _sent_truck_receipt(row) and bool(_truck_id(row.new_value))))
    # Only scalar pre-cycle facts. Never fetch rollback JSON, notes, actors or tank data.
    prior = History.snapshot["_uplift_rollbacks"][0]
    old = prior["mission"]
    for row in _bounded(db.session.query(
        History.fuel_assignment_id, prior["started_at"].as_string(),
        old["planned_fuel_updated_at"].as_string(), old["planned_fuel_load"].as_integer(),
        old["fuel_completed_at_utc"].as_string(), prior["tail"].as_string(),
        prior["assignment"]["truck_assigned_at_utc"].as_string(),
    ).filter(History.sort_date_operation_id.in_(ids), History.fuel_assignment_id.in_(aids))):
        grouped[row[0]]["cycles"].append(tuple(row[1:]))
    return grouped


def _stamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except (TypeError, ValueError):
        return None


def _mission(m, movements, evidence, now, seconds, active, visit_end):
    tail = normalize_tail_number(m.assigned_tail_number)
    def same(value):
        return bool(tail and normalize_tail_number(value) == tail)

    # A manual mission edit can restamp the same tail. Prefer a documented change.
    linked = max((at for at, new in evidence["tails"] if same(new)), default=m.tail_updated_at)
    arrived, pending = _block_in(m, movements, now if m.actual_block_out_datetime_utc else visit_end)
    if not active:
        pending = False
    visits, closed, observed, loads, completions, trucks = [], set(), {}, {}, [], []
    for wid, aircraft, start, end, kind, pounds in evidence["events"]:
        closed.add(wid)
        if same(aircraft):
            visits.append([seconds(start), seconds(end), kind])
            # A frozen target proves the quantity at OFF, never its original receipt.
            if end and pounds is not None and pounds > 0:
                observed[end] = pounds
    for wid, aircraft, manual, confirmed, segment, end, kind in evidence["work"]:
        if wid in closed or not same(aircraft):
            continue
        start = manual or (confirmed if confirmed and (not segment or confirmed >= segment) else None)
        if start or end:
            visits.append([seconds(start), seconds(end), kind or "fuel"])
    for opened, when, quantity, complete, aircraft, assigned in evidence["cycles"]:
        if not same(aircraft):
            continue
        start, done, stamp = _stamp(opened), _stamp(complete), _stamp(when)
        if stamp and quantity is not None and quantity > 0:
            loads[stamp] = quantity
        if done and start and done <= start and done <= now:
            completions.append([seconds(done), seconds(start)])
        if _stamp(assigned):
            trucks.append(_stamp(assigned))
    when = m.planned_fuel_updated_at
    if when:
        loads[when] = m.planned_fuel_load if (m.planned_fuel_load or 0) > 0 else None
    # Do not let an older frozen physical target overwrite a known request.
    earliest = min(loads, default=now)
    for at, pounds in observed.items():
        if at < earliest:
            loads[at] = pounds
    revised = bool(when and m.notice and not m.from_blank and m.fueler_update_at_utc == when)
    requests = []
    for at, quantity in sorted(loads.items()):
        if at > now or (when and at > when) or (requests and requests[-1][1] == quantity):
            continue
        requests.append([seconds(at), quantity])
    audits = evidence["trucks"]
    verified_truck = bool(audits and audits[0][1] and audits[0][2])
    if verified_truck:
        trucks.append(audits[0][0])
    if m.truck_assigned_at_utc and not audits and (m.current_cycle_number or 1) == 1:
        trucks.append(m.truck_assigned_at_utc)
    compatible = not m.confirmed_tail_number or same(m.confirmed_tail_number)
    done = m.fuel_completed_at_utc or m.completed_at_utc or m.fuel_on_board_at_utc
    if compatible and done and done <= now:
        completions.append([seconds(done), None])
    return dict(
        id=m.id, flight=m.flight_number, dest=m.destination, tail=tail, type=m.aircraft_type,
        created=seconds(m.created_at), linked=seconds(linked),
        arrival=seconds(arrived), pending=pending, loads=requests,
        undated=bool(m.planned_fuel_load is not None and not when),
        revised=revised, initial=bool(when and m.from_blank and when == m.fueler_update_at_utc
                     and (m.current_cycle_number or 1) == 1 and min(loads) == when),
        truck=seconds(min(trucks, default=None)),
        truckVerified=verified_truck and min(trucks) == audits[0][0],
        visits=visits, completions=completions,
    )


def generate(gateway, ids, *, now=None):
    if not ids or len(ids) > MAX_SORTS or any(i < 1 or i > 2147483647 for i in ids):
        raise ValueError("Choose 1 to 30 Sorts.")
    operations = _sorts(gateway, ids).all()
    if len(operations) != len(ids):
        raise ValueError("One or more Sorts are unavailable.")
    now = now or datetime.utcnow()
    zone = ZoneInfo(gateway_timezone(gateway))
    missions = _departures(ids, gateway.code)
    movements = _movement_index(gateway, operations, missions) if missions else {}
    evidence = _evidence(ids, [m.aid for m in missions if m.aid])
    data = []
    by_op = defaultdict(list)
    for m in missions:
        by_op[m.op].append(m)
    for op in operations:
        midnight = datetime.combine(op.sort_date, time.min)
        anchor = midnight.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)

        def seconds(dt, anchor=anchor):
            return int((dt - anchor).total_seconds()) if dt is not None and dt <= now else None

        start, end = _window(op)
        local = now.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
        active = bool(not op.archived_at_utc and start and start <= local < end)
        cutoff = min(now, op.archived_at_utc or now)
        # Do not pair a later Sort's return with an open-ended historical departure.
        horizon = end or midnight + timedelta(hours=36 if op.sort_name.lower() == 'night' else 24)
        visit_end = min(cutoff, horizon.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None))
        data.append(dict(
            id=op.id, label=_label(op), anchor=anchor.isoformat() + 'Z', now=seconds(cutoff),
            night=bool((start and start.date() != end.date()) or op.sort_name.lower() == 'night'),
            start=start and int((start - midnight).total_seconds()),
            end=end and int((end - midnight).total_seconds()),
            missions=[_mission(m, movements.get(normalize_tail_number(m.assigned_tail_number), ()),
                               evidence[m.aid], now, seconds, active, visit_end) for m in by_op[op.id]],
        ))
    return dict(zone=str(zone), sorts=data)
