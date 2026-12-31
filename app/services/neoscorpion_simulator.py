"""On-demand, read-only evidence for the local truck simulator.

Times sent to the worker are elapsed minutes from physical opening (UTC).
Only display formatting uses wall time. Never infer a load from fleet history.
"""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import json
from statistics import mean, median
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy.orm import aliased

from app.extensions import db
from app.models import (
    NeoScorpionFuelAssignment as Assignment,
    NeoScorpionFuelAuditEntry as Audit, NeoScorpionFuelCycleHistory as History,
    NeoScorpionFuelingEvent as Event, NeoScorpionFuelTruck as Truck, NeoScorpionFuelTankState as Tank,
    NeoScorpionFuelWorkState as Work, NeoScorpionDirectEntry as Direct,
    NeoScorpionSortTruck as Selected, NeoScorpionTailFuelState as Fuel,
    NeoScorpionTopOffEvent as Trip, SortDateMission as Mission,
    SortDateOperation as Operation, SortDateParkingAssignment as Parking,
    SortDateTailState as Tail, SortTimelineSortSetting as Setting,
)
from app.services import neoscorpion_handoff as handoff
from app.services.departure_labels import effective_departure_utc
from app.services.gateway_matrix import configured_sort_window_utc, gateway_timezone
from app.services.neoermac_tail_presence import normalize_tail_number
from app.services.neoscorpion import (
    DEFAULT_FUEL_DENSITY_LBS_PER_GALLON,
    NEOSCORPION_TANK_LAYOUTS,
    mission_aircraft_model,
)
from app.services.neoscorpion_analytics import _block_in, _bounded, _label, _movement_index, _sorts, _stamp
from app.services.neoscorpion_density import recorded_density
from app.services.neoscorpion_dispatch_planning import estimate_fuel_demand_gallons


def _hours(gateway, row, zone):
    return configured_sort_window_utc(gateway, row.sort_date, row.sort_name, zone, sort_setting=row)


def choices(gateway):
    now = datetime.now(timezone.utc)
    zone = ZoneInfo(gateway_timezone(gateway))
    return [dict(id=r.id, label=_label(r))
            for r in _sorts(gateway).filter(Operation.sort_date <= now.astimezone(zone).date()).limit(1000)
            if (end := _hours(gateway, r, zone)[1]) and end <= now]


def _trips(gateway, selected, zone, now, minute):
    """Only permanent send/return pairs for the same truck and operation."""
    ret = aliased(Trip)
    query = db.session.query(
        Operation.id, Operation.sort_date, Operation.sort_name, Truck.truck_number,
        Setting.sort_window_start_local, Setting.sort_window_end_local,
        Trip.occurred_at_utc, ret.occurred_at_utc, Trip.gallons, ret.gallons, Trip.inventory_verified,
    ).select_from(Trip).join(ret, db.and_(
        ret.sent_event_id == Trip.id, ret.kind == "returned",
        Trip.fuel_truck_id == ret.fuel_truck_id, Trip.sort_date_operation_id == ret.sort_date_operation_id,
    )).join(Truck, Truck.id == Trip.fuel_truck_id).join(
        Operation, Operation.id == Trip.sort_date_operation_id
    ).join(Setting, db.and_(Setting.gateway_id == Operation.gateway_id,
                           Setting.sort_name == Operation.sort_name)).filter(
        Operation.gateway_id == gateway.id, Operation.gateway_code == gateway.code,
        Truck.gateway_id == gateway.id, Trip.kind == "sent",
        ret.occurred_at_utc > Trip.occurred_at_utc,
        ret.occurred_at_utc <= now.replace(tzinfo=None),
    ).order_by(Trip.occurred_at_utc, Trip.id)
    seen, samples, dates, actual = set(), [], [], []
    for row in _bounded(query):
        sent, returned, before, after, verified = row[6:]
        key = row.id, row.truck_number, sent
        end = _hours(gateway, row, zone)[1]
        if key in seen or not end or end > now:
            continue
        seen.add(key)
        duration = (returned - sent).total_seconds() / 60
        if duration >= 30:
            samples.append(duration)
            dates.append(row.sort_date.isoformat())
        if row.id == selected:
            actual.append(dict(truck=row.truck_number, state="roundtrip", start=minute(sent),
                               end=minute(returned), before=before if verified else None, after=after))
    return actual, dict(count=len(samples), average=mean(samples) if samples else None,
                        median=median(samples) if samples else None,
                        first=min(dates, default=None), last=max(dates, default=None))


def _departures(op):
    m, a = Mission, Assignment
    return _bounded(db.session.query(
        m.id, m.sort_date_operation_id.label("op"), m.flight_number, m.destination,
        m.assigned_tail_number, m.tail_updated_at, m.actual_block_out_datetime_utc,
        m.planned_datetime_local, m.planned_datetime_utc, m.timezone, m.eta_datetime_utc,
        m.created_at, m.updated_at, m.departure_status, m.wave,
        m.planned_fuel_load, m.planned_fuel_updated_at, m.fuel_completed_at_utc,
        a.id.label("aid"), a.active_work_state_id, a.current_cycle_number, a.current_cycle_type, a.confirmed_tail_number,
        a.fuel_on_board_at_utc, a.completed_at_utc,
        Tail.tail_number, Tail.aircraft_type, Tail.aircraft_type_source,
        Fuel.inbound_fuel_lbs, Fuel.updated_at.label("fuel_stamp"),
        Direct.snapshot["fuel_density_lbs_per_gallon"].as_string().label("direct_density"),
        Direct.snapshot["fuel_density_source"].as_string().label("direct_source"),
        Work.performance_context["fuel_density_lbs_per_gallon"].as_string().label("work_density"),
        Work.performance_context["fuel_density_source"].as_string().label("work_source"),
        Parking.ramp_code, Parking.position_code, Parking.assigned_at,
    ).select_from(m).outerjoin(a, db.and_(
        a.sort_date_mission_id == m.id, a.sort_date_operation_id == op.id
    )).outerjoin(Direct, db.and_(
        Direct.sort_date_mission_id == m.id, Direct.sort_date_operation_id == op.id,
        Direct.gateway_id == op.gateway_id, Direct.tail_number == m.assigned_tail_number,
    )).outerjoin(Work, db.and_(
        Work.id == a.active_work_state_id, Work.fuel_assignment_id == a.id,
        Work.tail_number == m.assigned_tail_number, Work.physical_finalized_at_utc.isnot(None),
        db.or_(Work.physical_cycle_number == a.current_cycle_number, Work.physical_cycle_number.is_(None)),
    )).outerjoin(Tail, db.and_(
        Tail.gateway_code == op.gateway_code, Tail.sort_date == op.sort_date,
        Tail.sort_name == op.sort_name, Tail.tail_number == m.assigned_tail_number,
    )).outerjoin(Fuel, db.and_(Fuel.sort_date_operation_id == op.id,
                                Fuel.tail_number == m.assigned_tail_number)
    ).outerjoin(Parking, db.and_(Parking.sort_date_operation_id == op.id,
                                 Parking.tail_number == m.assigned_tail_number)
    ).filter(m.sort_date_operation_id == op.id, m.gateway_code == op.gateway_code,
             m.mission_type == "departure", m.master_retirement.is_(None)).order_by(m.id), 500)


def _receipts(op, aids):
    """Recover dated tank edits. Never serialize notes, identities or rollback blobs."""
    readings, loads, links, opened = (defaultdict(list), {}, {}, {})
    if not aids:
        return readings, loads, links, opened
    for aid, wid, field, value, at in _bounded(db.session.query(
        Audit.fuel_assignment_id, Audit.fuel_work_state_id, Audit.field_name,
        Audit.new_value, Audit.created_at,
    ).filter(Audit.sort_date_operation_id == op.id, Audit.fuel_assignment_id.in_(aids),
             db.or_(Audit.field_name == "confirmed_tail_number",
                    db.and_(Audit.action == "segment_transfer", Audit.field_name == "fuel_entry",
                            db.or_(Audit.new_value.contains("remaining_"), Audit.new_value.contains("apu_"))))).order_by(Audit.created_at, Audit.id)):
        if field == "confirmed_tail_number":
            links[aid, normalize_tail_number(value)] = at
            continue
        try:
            change = json.loads(value)
        except (ValueError, TypeError):
            continue
        if isinstance(change, dict):
            fields = {k[10:]: v for k, v in change.items() if k.startswith("remaining_")}
            for field, key in (("apu_running", "_running"), ("apu_source_tank_code", "_source"),
                               ("apu_override_allowance", "_manual"), ("applied_apu_lbs", "_applied")):
                if field in change:
                    fields[key] = change[field]
            if fields:
                readings[wid].append((at, fields))
    previous = History.snapshot["_uplift_rollbacks"][-1]
    # SQLite's JSON path syntax differs. The prior mission is frozen on the first reopen.
    if db.session.get_bind().dialect.name == "sqlite":
        previous = History.snapshot["_uplift_rollbacks"][0]
    work = previous["work"]
    for aid, cycle, tail, stamp, target, nxt, at, wid, off, running, source, rate, departure, tanks in _bounded(db.session.query(
        History.fuel_assignment_id, History.cycle_number, previous["tail"].as_string(),
        previous["mission"]["planned_fuel_updated_at"].as_string(),
        previous["mission"]["planned_fuel_load"].as_integer(),
        previous["cycle"].as_integer(), previous["started_at"].as_string(),
        work["id"].as_integer(), work["off_at_utc"].as_string(), work["apu_running"].as_boolean(),
        work["apu_source_tank_code"].as_string(), work["applied_apu_rate_thousand_lbs_per_hour"].as_string(),
        work["performance_context"]["planned_departure_at"].as_string(), previous["tanks"],
    ).filter(History.sort_date_operation_id == op.id, History.fuel_assignment_id.in_(aids))):
        loads[aid, cycle, normalize_tail_number(tail)] = (_stamp(stamp), target)
        parent = SimpleNamespace(id=wid, physical_cycle_number=cycle, tail_number=normalize_tail_number(tail),
            off_at_utc=_stamp(off), apu_running=running, apu_source_tank_code=source,
            applied_apu_rate_thousand_lbs_per_hour=rate, departure=_stamp(departure))
        opened[aid, nxt] = (_stamp(at), parent, {t["tank_code"]:t.get("actual_lbs") for t in tanks or []})
    return readings, loads, links, opened


def _tank_baselines(aids, readings):
    """Inherited remaining values have no new edit. Require a recorded complete
    preparation milestone or a later saved tank timestamp for each such value.
    """
    if not aids:
        return
    query = db.session.query(
        Work.id, Work.preparation_received_at_utc, Tank.tank_code, Tank.remaining_lbs, Tank.updated_at,
    ).join(Tank, Tank.fuel_work_state_id == Work.id).filter(
        Work.fuel_assignment_id.in_(aids), Tank.remaining_lbs.isnot(None))
    for wid, prepared, code, lbs, saved in _bounded(query):
        if not any(code in change for _, change in readings[wid]) and (prepared or saved):
            readings[wid].append((saved or prepared, {code: lbs, '_fallback': True}))


def _visits(op, aids, minute):
    grouped, blocks = defaultdict(list), []
    if not aids:
        return grouped, blocks
    e = Event
    for row in _bounded(db.session.query(
        e.fuel_assignment_id, e.fuel_work_state_id, e.tail_number, e.event_type, e.cycle_number,
        e.started_at_utc, e.ended_at_utc, e.transfer_fuel_gallons, e.required_fuel_lbs,
        Truck.truck_number, e.performance_snapshot["aircraft_type"].as_string().label("aircraft"),
        e.performance_snapshot["fuel_density_lbs_per_gallon"].as_string().label("density"),
        e.performance_snapshot["fuel_density_source"].as_string().label("density_source"),
        e.performance_snapshot["truck_assigned_at"].as_string().label("dispatch"),
        e.performance_snapshot["on_source"].as_string().label("provenance"),
    ).join(Truck, Truck.id == e.fuel_truck_id).filter(
        e.sort_date_operation_id == op.id, e.fuel_assignment_id.in_(aids),
        Truck.gateway_id == op.gateway_id,
    ).order_by(e.started_at_utc, e.id), 4000):
        key = row.fuel_assignment_id, normalize_tail_number(row.tail_number), row.cycle_number
        grouped[key].append(row)
        if row.started_at_utc and row.ended_at_utc and row.started_at_utc < row.ended_at_utc:
            blocks.append(dict(truck=row.truck_number, state="defuel" if row.event_type == "defuel" else "pump",
                               start=minute(row.started_at_utc), end=minute(row.ended_at_utc),
                               receipt=minute(_stamp(row.dispatch)), gal=row.transfer_fuel_gallons,
                               densityLabel=_density_label(recorded_density(row.density, row.density_source)),
                               provenance=row.provenance or "Legacy ON · unverified",
                               job=f"{key[0]}-{key[2]}", tail=key[1], type=row.aircraft))
    return grouped, blocks


def _density_label(evidence):
    value, source = evidence
    return f"{value} ({source})" if value else source.capitalize()


def _density_steps(m, visits):
    """Only a completed preceding transfer can offset the next segment's demand."""
    records = [recorded_density(r.density, r.density_source) for r in visits]
    if not records:
        records = [recorded_density(m.direct_density, m.direct_source) if m.direct_source
                   else recorded_density(m.work_density, m.work_source)]
    rates = [Decimal(value or str(DEFAULT_FUEL_DENSITY_LBS_PER_GALLON)) for value, _ in records]
    steps = [(None, rates[0], 0, Decimal(0))]
    transferred = pounds = 0
    for i, previous in enumerate(visits[:-1], 1):
        at = visits[i].started_at_utc
        if (not at or not previous.ended_at_utc or previous.ended_at_utc > at
                or previous.transfer_fuel_gallons is None):
            break
        transferred += previous.transfer_fuel_gallons
        pounds += previous.transfer_fuel_gallons * rates[i-1]
        if rates[i] != rates[i-1]:
            steps.append((at, rates[i], transferred, pounds))
    labels = [_density_label(r) if r[0] else f"{r[1]} (modeled {rates[i]})"
              for i, r in enumerate(records)]
    return steps, " → ".join(labels)


def _quantities(m, kind, aircraft, load, lbs, visits, readings, steps, minute, *, current=True):
    """Target minus available onboard fuel. Only use first segment baselines in a split."""
    if not load or not lbs or lbs <= 0:
        return []
    values = []
    if kind == "fuel" and m.inbound_fuel_lbs is not None and m.fuel_stamp:
        # Last surviving timestamp is conservative. Never backdate to row creation.
        if m.inbound_fuel_lbs >= 0:
            values.append((max(load, m.fuel_stamp), lbs - m.inbound_fuel_lbs, "Inbound · last edit"))
    codes = {code for code, _ in NEOSCORPION_TANK_LAYOUTS.get(aircraft, ())}
    wid = visits[0].fuel_work_state_id if visits else m.active_work_state_id if current else None
    if wid and codes:
        tanks = {}
        measured = False
        for at, changes in sorted(readings[wid], key=lambda change: change[0]):
            if not any(code in codes for code in changes):
                continue
            tanks.update(changes)
            if not all(isinstance(tanks.get(k), int) and tanks[k] >= 0 for k in codes):
                if measured:
                    values.append((max(at, load), None, "Readings cleared"))
                    measured = False
                continue
            onboard = sum(tanks[k] for k in codes)
            target, baseline = (onboard, lbs) if kind == "defuel" else (lbs, onboard)
            when = max(at, load)
            values = [v for v in values if v[0] < when]
            measured = True
            values.append((when, target - baseline, "Tank readings"))

    return _convert_demand(values, steps, minute)


def _convert_demand(values, steps, minute):
    # Revisions are cycle totals. Never expose a later truck's T/F at initial dispatch.
    quantities = []
    step = 0
    for i, (when, needed, source) in enumerate(values):
        until = values[i+1][0] if i+1 < len(values) else None
        while step+1 < len(steps) and steps[step+1][0] <= when:
            step += 1
        if needed is None:
            quantities.append((minute(when), None, source))
            continue
        while True:
            _, density, transferred, pounds = steps[step]
            estimate = estimate_fuel_demand_gallons(needed, pounds, density, fallback_inbound_lbs=None)
            quantities.append((minute(when), transferred + estimate.gallons, source))
            if step+1 == len(steps) or (until and steps[step+1][0] >= until):
                break
            step += 1
            when, source = steps[step][0], "Truck density change"
    return quantities


def _uplift_quantities(mission, operation, load, lbs, opened, prior, visits, readings, steps, minute):
    """Replay dated evidence only. The prior OFF starts the clock, activation exposes it."""
    if not opened or not load or not lbs or not visits or not prior:
        return []
    activation, parent, actual = opened
    last = max(prior, key=lambda r: r.ended_at_utc or datetime.min)
    if (not activation or not parent or parent.id != last.fuel_work_state_id
            or not parent.off_at_utc or parent.off_at_utc != last.ended_at_utc
            or parent.off_at_utc > activation or parent.tail_number != mission.assigned_tail_number
            or not actual or any(v is None for v in actual.values())):
        return []
    frozen = SimpleNamespace(id=mission.id, planned_datetime_utc=parent.departure)
    record = handoff.inherited(parent, actual, frozen, operation, activation)
    values = handoff.remaining(record)
    timeline = [(activation, {})]
    visit = visits[0]
    cutoff = getattr(visit, "ended_at_utc", None)
    if cutoff and load > cutoff:
        return []
    for at, edit in readings[visit.fuel_work_state_id]:
        if at >= activation and (not cutoff or at <= cutoff) and not edit.get("_fallback"):
            timeline.append((at, edit))
    running = source = applied = None
    plan = {}
    for at, edit in sorted(timeline, key=lambda point: point[0]):
        fields = {k:v for k,v in edit.items() if k in actual}
        running = edit.get("_running", running)
        source = edit.get("_source", source)
        record = handoff.revise(record, {"remaining_"+k for k in fields}, at, running, source)
        values.update(fields)
        if record["source"] in actual and record["source"] not in record["fresh"]:
            values[record["source"]] = handoff.remaining(record)[record["source"]]
        if "_applied" in edit:
            applied = edit["_applied"]
        elif running is False:
            applied = 0
        elif running and edit.get("_manual") is not None:
            applied = edit["_manual"]
        elif "_running" in edit or "_manual" in edit:
            applied = None
        needed = None
        if (all(v is not None for v in values.values())
                and (applied is not None or (running is None and
                     ("projected" in record or parent.apu_running is False)))):
            baseline, extra = handoff.demand_baseline(record, sum(values.values()), applied)
            needed = lbs + extra - baseline
        label = "Incomplete uplift evidence" if needed is None else record.get("uncertain", "Uplift estimate")
        plan[max(at, activation, load)] = (needed, label)
    return _convert_demand([(at, *entry) for at, entry in sorted(plan.items())], steps, minute)


def evidence(gateway, sort_id):
    if not 0 < sort_id <= 2147483647:
        raise ValueError("Choose a historical Sort.")
    now = datetime.now(timezone.utc)
    zone = ZoneInfo(gateway_timezone(gateway))
    op = _sorts(gateway, [sort_id]).add_columns(
        Operation.gateway_id, Operation.window_minutes, Operation.first_wave_window_minutes,
        Operation.second_wave_window_minutes,
    ).one_or_none()
    start, end = _hours(gateway, op, zone) if op else (None, None)
    if not end or end > now:
        raise ValueError("Choose a completed Sort with configured physical hours.")
    origin = start.replace(tzinfo=None)

    def minute(dt):
        return (dt - origin).total_seconds() / 60 if dt is not None else None

    duration = (end-start).total_seconds()/60
    departures = _departures(op)
    aids = [m.aid for m in departures if m.aid]
    moves = _movement_index(gateway, [op], departures) if departures else {}
    readings, loads, links, opened = _receipts(op, aids)
    _tank_baselines(aids, readings)
    visits, blocks = _visits(op, aids, minute)
    trips, stats = _trips(gateway, op.id, zone, now, minute)
    fleet = [dict(id=t.truck_number, gas=t.starting_gallons, cap=t.capacity_gallons) for t in
             _bounded(db.session.query(Truck.truck_number, Selected.starting_gallons, Truck.capacity_gallons)
                      .join(Selected, Selected.fuel_truck_id == Truck.id)
                      .filter(Truck.gateway_id == gateway.id, Selected.sort_date_operation_id == op.id,
                              Selected.starting_gallons.isnot(None)).order_by(Truck.truck_number), 300)]
    jobs = []
    for m in departures:
        tail = normalize_tail_number(m.assigned_tail_number)
        movement = moves.get(tail, ())
        arrived, _ = _block_in(m, movement, now.replace(tzinfo=None) if m.actual_block_out_datetime_utc
                               else end.replace(tzinfo=None))
        inbound = [r for r in movement if r.op == op.id and r.mission_type == "arrival"
                   and r.arrival_status != "cancelled"]
        # A surviving final ETA is not a time-stamped forecast. Use the published
        # schedule only for a single unambiguous inbound, never its future Block-In.
        eta = inbound[0].slot if len(inbound) == 1 else None
        linked = links.get((m.aid, tail), m.tail_updated_at or m.created_at)
        scheduled = effective_departure_utc(SimpleNamespace(**{**m._asdict(), "eta_datetime_utc": None}), op)
        final = effective_departure_utc(m, op)
        ramp = (m.ramp_code or "").upper()
        current = m.current_cycle_number or 1
        cycles = {k[2] for k in visits if k[:2] == (m.aid, tail)} | {current}
        for cycle in sorted(cycles):
            rows = visits.get((m.aid, tail, cycle), [])
            kind = rows[0].event_type if rows else m.current_cycle_type or "fuel"
            model = (rows[0].aircraft if rows else None) or mission_aircraft_model(m, tail_state=m)
            load, lbs = loads.get((m.aid, cycle, tail), (None, None))
            if cycle == current:
                load, lbs = m.planned_fuel_updated_at, m.planned_fuel_load
            if m.confirmed_tail_number and normalize_tail_number(m.confirmed_tail_number) != tail:
                load, lbs = None, None
            if not lbs or lbs <= 0:
                load = None
            steps, density_label = _density_steps(m, rows)
            opening = opened.get((m.aid, cycle))
            if kind == "uplift":
                previous = visits.get((m.aid, tail, opening[1].physical_cycle_number)) if opening else None
                quantities = _uplift_quantities(m, op, load, lbs, opening, previous, rows, readings, steps, minute)
            else:
                quantities = _quantities(m, kind, model, load, lbs, rows, readings, steps, minute,
                                         current=cycle == current)
            # A frozen prior target proves the old load by OFF, never at an
            # earlier speculative receipt time. Revisions replace cycle totals.
            frozen = next((r for r in rows if r.ended_at_utc and r.required_fuel_lbs
                           and (not load or r.ended_at_utc < load) and r.required_fuel_lbs != lbs), None)
            if frozen and kind != "uplift":
                prior = _quantities(m, kind, model, frozen.ended_at_utc, frozen.required_fuel_lbs,
                                    rows, readings, steps, minute)
                prior = [q for q in prior if not load or q[0] < minute(load)]
                if prior:
                    quantities = prior + quantities
                    load = frozen.ended_at_utc
            conflict = bool(kind != "uplift" and quantities and quantities[-1][1] == 0
                            and any((r.transfer_fuel_gallons or 0) > 0 for r in rows))
            # A reopened transfer with no positive calculated delta needs review.
            # Never feed a future actual transfer back into the dispatch decision.
            if kind in ("uplift", "defuel"):
                quantities = [(at, g if g else None, why) for at, g, why in quantities]
            qty, gal, source = quantities[0] if quantities else (None, None, "No dated quantity")
            edits = [dict(at=at, gal=value, source=label) for at, value, label in quantities[1:]]
            if m.eta_datetime_utc and scheduled != final:
                edits.append(dict(at=minute(m.updated_at), etd=minute(final), source="ETD · last edit"))
            on = min((r.started_at_utc for r in rows if r.started_at_utc), default=None)
            off = max((r.ended_at_utc for r in rows if r.ended_at_utc), default=None)
            if cycle == current and (m.confirmed_tail_number and normalize_tail_number(m.confirmed_tail_number) != tail):
                off = None
            elif not rows and cycle == current and m.fuel_on_board_at_utc:
                off = m.fuel_on_board_at_utc
            measured = [minute(r.ended_at_utc)-minute(r.started_at_utc) for r in rows
                        if r.started_at_utc and r.ended_at_utc and r.ended_at_utc > r.started_at_utc
                        and r.provenance in {"manual", "trusted automatic"}]
            jobs.append(dict(
                key=f"{m.aid or 'm'+str(m.id)}-{cycle}", mid=m.id, cycle=cycle, kind=kind,
                flight=m.flight_number, dest=m.destination, tail=tail, type=model, park=m.position_code,
                ramp="Remote" if ramp == "R" else ramp if ramp in ("A","B","C","D","E") else "",
                parkAt=minute(m.assigned_at), created=minute(m.created_at), linked=minute(linked),
                open=minute(opening[0] if opening else load if cycle > 1 else m.created_at),
                arrival=minute(arrived), eta=minute(eta), etaAt=minute(linked),
                load=minute(load), lbs=lbs, gal=gal, qty=qty, source=source, edits=edits,
                densityLabel=density_label, conflict=conflict,
                cancel=minute(m.updated_at) if m.departure_status == "cancelled" else None,
                etd=minute(scheduled), finalEtd=minute(final),
                duration=sum(measured) if kind == "defuel" and measured and len(measured)==len(rows) else None,
                actualOn=minute(on), actualOff=minute(off),
                actualGal=sum(r.transfer_fuel_gallons for r in rows)
                if rows and all(r.transfer_fuel_gallons is not None for r in rows) else None,
            ))
    if len(jobs) > 500:
        raise ValueError("Too many requests in this Sort.")
    return dict(id=op.id, label=_label(op), zone=str(zone), anchor=start.isoformat(), end=duration,
                jobs=jobs, actual=blocks+trips, fleet=fleet, stats=stats)
