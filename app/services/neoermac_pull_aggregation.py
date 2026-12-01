from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.models import NeoErmacDoorPull, SortDateMission
from app.services.gateway_matrix import gateway_timezone
from app.services.neoermac_building_lineup import (
    get_building_lineup_doors_by_master,
    normalize_destination,
)
from app.services.night_sorting import sort_datetime_for_local_time
from app.services.operation_scope import current_operational_sort_operation


PULL_AGGREGATION_FIELDS = (
    (
        "pure_pull_time_local",
        "actual_pure_pull_time_local",
        "no_pure_pull",
    ),
    (
        "mix_pull_time_local",
        "actual_mix_pull_time_local",
        "no_mix_pull",
    ),
)

STRONGER_DEPARTURE_STATUSES = {
    "ramp_load_complete",
    "crew_load_complete",
    "blocked_out",
    "departed",
    "cancelled",
}


def recompute_current_sort_door_pull_aggregates(
    gateway,
    operation=None,
    destinations=None,
    *,
    doors_by_destination=None,
    doors_by_master=None,
    missions_by_destination=None,
    pulls_by_destination_and_door=None,
    all_operation_missions=None,
    door_pull_records=None,
):
    operation = operation or _current_operation(gateway)
    if not operation:
        return {}

    requested_destinations = {
        normalize_destination(destination)
        for destination in (destinations or ())
        if normalize_destination(destination)
    }
    if doors_by_master is None:
        doors_by_master = get_building_lineup_doors_by_master(gateway)
    # ``missions_by_destination`` is retained as a compatibility argument for
    # callers that preloaded the Door View bundle.  Work is deliberately
    # performed per mission, not per destination: two OAK departures may have
    # the same destination and must never share a pull aggregate.
    # Legacy ambiguity is an operation-wide property, never a property of the
    # active/edited subset (which contains only one of repeated destinations).
    complete_missions = (
        tuple(mission for mission in all_operation_missions if mission.mission_type == "departure")
        if all_operation_missions is not None
        else _departure_missions(operation)
    )
    if missions_by_destination is None:
        missions = complete_missions
    else:
        missions = tuple(missions_by_destination.values())
    if requested_destinations:
        missions = tuple(
            mission
            for mission in missions
            if normalize_destination(mission.destination) in requested_destinations
        )

    if pulls_by_destination_and_door is None:
        pulls_by_mission_and_door = _door_pulls_by_mission_and_door(
            gateway,
            operation,
            complete_missions,
            rows=door_pull_records,
        )
    else:
        pulls_by_mission_and_door = _mission_pull_lookup_from_legacy_bundle(
            pulls_by_destination_and_door,
            complete_missions,
        )
    results = {}
    for mission in missions:
        if mission.master_retirement:
            continue
        assigned_doors = doors_by_master.get(mission.master_flight_schedule_id, ())
        if not assigned_doors:
            continue  # Preserve canonical historical pulls for unassigned flights.
        results[mission.id] = _recompute_mission(
            gateway,
            operation,
            mission,
            assigned_doors,
            pulls_by_mission_and_door,
        )
    return results


def _recompute_mission(
    gateway,
    operation,
    mission,
    assigned_doors,
    pulls_by_mission_and_door,
):
    requirement_results = []
    completed_actual_datetimes = []
    aggregate_values = {}

    for planned_attr, actual_attr, no_attr in PULL_AGGREGATION_FIELDS:
        door_pulls = [
            pulls_by_mission_and_door.get((mission.id, door))
            for door in assigned_doors
        ]
        actual_values = [
            getattr(door_pull, actual_attr, None)
            for door_pull in door_pulls
            if door_pull is not None
            and not bool(getattr(door_pull, no_attr, False))
            and getattr(door_pull, actual_attr, None) is not None
        ]
        latest_actual = _latest_actual_time(operation, actual_values)
        setattr(mission, actual_attr, latest_actual)
        aggregate_values[actual_attr] = latest_actual

        if getattr(mission, planned_attr, None) is None:
            continue

        for door_pull in door_pulls:
            requirement_results.append(
                bool(
                    door_pull is not None
                    and (
                        getattr(door_pull, actual_attr, None) is not None
                        or bool(getattr(door_pull, no_attr, False))
                    )
                )
            )

        completed_actual_datetimes.extend(
            _actual_local_datetime(operation, value)
            for value in actual_values
        )

    pulls_complete = bool(requirement_results) and all(requirement_results)
    stronger_progress = _has_stronger_departure_progress(mission)
    status = _normalized_status(mission.departure_status)

    if pulls_complete and not stronger_progress:
        mission.departure_status = "last_uld_enroute"
        latest_actual_local = (
            max(completed_actual_datetimes) if completed_actual_datetimes else None
        )
        mission.last_uld_enroute_at_utc = _local_datetime_to_utc(
            latest_actual_local,
            gateway_timezone(gateway),
        )
    elif (
        not pulls_complete
        and not stronger_progress
        and status == "last_uld_enroute"
    ):
        mission.departure_status = "scheduled"
        mission.last_uld_enroute_at_utc = None

    return {
        "assigned_doors": tuple(assigned_doors),
        "pulls_complete": pulls_complete,
        "actual_pure_pull_time_local": aggregate_values.get(
            "actual_pure_pull_time_local"
        ),
        "actual_mix_pull_time_local": aggregate_values.get(
            "actual_mix_pull_time_local"
        ),
        "last_uld_enroute_at_utc": mission.last_uld_enroute_at_utc,
    }


def _departure_missions(operation):
    return tuple(
        SortDateMission.query.filter_by(
            sort_date_operation_id=operation.id,
            mission_type="departure",
        )
        .order_by(SortDateMission.planned_datetime_utc.asc(), SortDateMission.id.asc())
        .all()
    )


def complete_pull_roster(gateway, missions, slots):
    """Resolve current assigned doors only when the mission and lineup agree on identity."""
    assignments = []
    unresolved_destinations = set()
    unresolved_masters = set()
    for slot in slots:
        master = slot["master_flight_schedule_id"]
        destination = slot["destination"]
        if master and destination:
            assignments.append(slot)
        elif destination:
            unresolved_destinations.add(destination)
        elif master:
            unresolved_masters.add(master)

    doors_by_master = get_building_lineup_doors_by_master(gateway, assignments=assignments)
    master_counts = Counter(mission.master_flight_schedule_id for mission in missions)
    roster = {}
    for mission in missions:
        master = mission.master_flight_schedule_id
        doors = doors_by_master.get(master)
        if (
            doors and master_counts[master] == 1 and master not in unresolved_masters
            and normalize_destination(mission.destination) not in unresolved_destinations
        ):
            roster[mission.id] = doors
    return roster


def completed_door_pull(operation, records, actual_attr, no_attr):
    """Return the final actual or an all-No-Pull flag after every door reports."""
    if not records:
        return None, False
    actuals = []
    for record in records:
        if record is None:
            return None, False
        if not getattr(record, no_attr):
            actual = getattr(record, actual_attr)
            if actual is None:
                return None, False
            actuals.append(actual)
    return _latest_actual_time(operation, actuals), not actuals


def pull_timing_state(planned, actual, pull_key):
    """Grade the displayed HH:MM values using the nearest signed day offset."""
    if planned is None or actual is None:
        return ""
    planned_minutes = planned.hour * 60 + planned.minute
    actual_minutes = actual.hour * 60 + actual.minute
    lateness = (actual_minutes - planned_minutes + 720) % 1440 - 720
    allowance = 5 if pull_key == "pure" else 1
    return "late" if lateness > allowance else "on-time"


def _door_pulls_by_mission_and_door(gateway, operation, missions, *, rows=None):
    if rows is None:
        rows = (
            NeoErmacDoorPull.query.filter_by(
                gateway_id=gateway.id,
                sort_date_operation_id=operation.id,
            )
            .order_by(NeoErmacDoorPull.updated_at.desc(), NeoErmacDoorPull.id.desc())
            .all()
        )
    else:
        # A locked, flushed Door bundle includes newly saved canonical rows.
        # Match the DB ordering before the canonical-over-legacy stable sort.
        rows = sorted(
            (row for row in rows if row.gateway_id == gateway.id
             and row.sort_date_operation_id == operation.id),
            key=lambda row: (row.updated_at or datetime.min, row.id or 0),
            reverse=True,
        )
    result = {}
    missions_by_destination = {}
    for mission in missions:
        destination = normalize_destination(mission.destination)
        if destination:
            missions_by_destination.setdefault(destination, []).append(mission)
    # Process canonical rows first even when an unbound legacy row is newer.
    for row in sorted(rows, key=lambda row: getattr(row, "sort_date_mission_id", None) is None):
        door = str(row.door or "").strip().upper()
        if not door:
            continue
        mission_id = getattr(row, "sort_date_mission_id", None)
        if mission_id:
            result.setdefault((mission_id, door), row)
            continue
        # Legacy destination-only records can be used only when that
        # destination maps uniquely in this operation.  Ambiguous legacy
        # records are intentionally not guessed onto either mission.
        destination = normalize_destination(row.destination)
        candidates = missions_by_destination.get(destination, ())
        if len(candidates) == 1:
            result.setdefault((candidates[0].id, door), row)
    return result


def _mission_pull_lookup_from_legacy_bundle(records, missions):
    """Convert the older destination lookup without unsafe ambiguous reuse."""
    by_destination = {}
    for mission in missions:
        destination = normalize_destination(mission.destination)
        if destination:
            by_destination.setdefault(destination, []).append(mission)
    result = {}
    for key, record in sorted(
        records.items(), key=lambda item: getattr(item[1], "sort_date_mission_id", None) is None
    ):
        mission_id = getattr(record, "sort_date_mission_id", None)
        if mission_id:
            result.setdefault((mission_id, str(record.door or "").strip().upper()), record)
            continue
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        destination, door = key
        candidates = by_destination.get(normalize_destination(destination), ())
        if len(candidates) == 1:
            result.setdefault((candidates[0].id, str(door or "").strip().upper()), record)
    return result


def _latest_actual_time(operation, values):
    if not values:
        return None
    return max(values, key=lambda value: _actual_local_datetime(operation, value))


def _actual_local_datetime(operation, value):
    return sort_datetime_for_local_time(
        operation.sort_date,
        operation.sort_name,
        value,
    )


def _local_datetime_to_utc(value, timezone_name):
    if value is None:
        return None
    try:
        localized = value.replace(tzinfo=ZoneInfo(timezone_name))
        return localized.astimezone(timezone.utc).replace(tzinfo=None)
    except ZoneInfoNotFoundError:
        return value


def _has_stronger_departure_progress(mission):
    if _normalized_status(mission.departure_status) in STRONGER_DEPARTURE_STATUSES:
        return True
    return any(
        (
            mission.ramp_load_completed_at_utc,
            mission.crew_load_completed_at_utc,
            mission.actual_block_out_datetime_utc,
        )
    )


def _normalized_status(value):
    return str(value or "").strip().lower()


def _current_operation(gateway):
    return current_operational_sort_operation(gateway)
