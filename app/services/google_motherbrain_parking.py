"""Apply Google MotherBrain parking values through Neo parking services."""

import re
from contextlib import contextmanager

from flask import current_app
from sqlalchemy import String, event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.expression import ReleaseSavepointClause, SavepointClause

from app.extensions import db
from app.models import SortDateGoogleMissionLink, SortDateParkingAssignment
from app.services.operator_errors import safe_mutation_error
from app.services.parking_physical_validator import (
    parking_physical_validation_context,
    sync_parking_physical_alerts,
)
from app.services.parking_plan import (
    ParkingPlanError,
    assign_tail_to_lane,
    tail_rows_for_operation,
)
from app.services.parking_rules import normalize_parking_position_code


_TAIL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,31}$")


@contextmanager
def live_import_parking(apply_one):
    """Reuse proven no-ops only inside this import's PostgreSQL transaction."""
    connection = db.session.connection()
    if connection.dialect.name != "postgresql" or (connection.dialect.server_version_info or ()) < (13,):
        yield apply_one
        return

    validated_snapshot = None
    locations = {}
    validation = None
    active_keys = None
    snapshot_query = select(func.pg_current_snapshot().cast(String))

    def invalidate_on_write(conn, cursor, sql, parameters, context, many):
        nonlocal validated_snapshot
        statement = context.compiled.statement if context.compiled else None
        # The sheet-link heartbeat is not an input to physical parking. Every
        # other write, unknown statement or savepoint rollback invalidates reuse.
        if (
            getattr(statement, "is_select", False)
            or isinstance(statement, (SavepointClause, ReleaseSavepointClause))
            or (context.isupdate and getattr(statement, "table", None) is SortDateGoogleMissionLink.__table__)
        ):
            return
        validated_snapshot = None

    def apply(operation, effective_tail, google_parking_value, *, user, source_sheet, source_row):
        nonlocal validated_snapshot, locations, validation, active_keys
        db.session.flush()
        # Under READ COMMITTED a new visible writer changes this snapshot, even
        # when the writer is another process. Take it BEFORE reading placements.
        snapshot = (operation.id, connection.scalar(snapshot_query))
        tail = _normalize_effective_tail(effective_tail)
        location = normalize_google_motherbrain_parking(google_parking_value)
        effective_lane = locations.get((tail, location["position_code"], location["lane_number"])) if location else None
        if snapshot == validated_snapshot and effective_lane is not None:
            return {
                **_applied_result(1, tail, google_parking_value, location["position_code"],
                                  effective_lane, source_sheet, source_row),
                "physical_validation": {
                    **validation, "conflicts": [dict(conflict) for conflict in validation["conflicts"]],
                },
                "alert_sync": {"changed": False, "active_keys": list(active_keys)},
            }

        validated_snapshot = None
        result = apply_one(
            operation, effective_tail, google_parking_value, user=user,
            source_sheet=source_sheet, source_row=source_row,
        )
        if result["status"] == "applied":
            locations = _verified_locations(operation.id)
            validation = result["physical_validation"]
            active_keys = result["alert_sync"]["active_keys"]
            validated_snapshot = snapshot
        return result

    event.listen(connection, "after_cursor_execute", invalidate_on_write)
    try:
        yield apply
    finally:
        event.remove(connection, "after_cursor_execute", invalidate_on_write)


def _verified_locations(operation_id):
    # Use scalar database values, never ORM objects retained across row savepoints.
    slots = SortDateParkingAssignment.__table__.alias("p").c
    rows = db.session.execute(
        select(slots.tail_number, slots.ramp_code, slots.position_code, slots.lane_number)
        .where(slots.sort_date_operation_id == operation_id)
    )
    locations = {}
    occupied = set()
    for tail, ramp, position, lane in rows:
        if tail != _normalize_effective_tail(tail) or not tail:
            return {}  # Legacy noncanonical identities need the regular lookup.
        if position is None:
            continue
        if (position != normalize_parking_position_code(position) or ramp != position[:1]
                or lane not in (1, 2)):
            return {}
        locations[tail, position, lane] = lane
        occupied.add((position, lane))
    if any(lane == 2 and (position, 1) not in occupied for position, lane in occupied):
        return {}  # The canonical assignment path also repairs orphan Slot 2s.
    # A lone secondary requested by Google is kept in the effective primary
    # lane. An occupied secondary still requires the real replacement workflow.
    locations.update({
        (tail, position, 2): 1 for tail, position, lane in locations
        if lane == 1 and (position, 2) not in occupied
    })
    return locations


def normalize_google_motherbrain_parking(value):
    """Return Neo's physical position and slot for a Google parking value."""
    raw_value = str(value or "").strip().upper().replace(" ", "")
    lane_number = 2 if raw_value.endswith("-B") else 1
    position_value = raw_value[:-2] if lane_number == 2 else raw_value
    position_code = normalize_parking_position_code(position_value)
    if not position_code:
        return None
    return {
        "ramp_code": position_code[0],
        "position_code": position_code,
        "lane_number": lane_number,
    }


def apply_google_motherbrain_parking(
    operation,
    effective_tail,
    google_parking_value,
    *,
    user=None,
    source_sheet="",
    source_row=None,
):
    """Apply one Google parking value; the caller owns the transaction commit."""
    batch_result = apply_google_motherbrain_parking_batch(
        operation,
        [
            {
                "effective_tail": effective_tail,
                "parking_value": google_parking_value,
                "source_sheet": source_sheet,
                "source_row": source_row,
            }
        ],
        user=user,
    )
    result = dict(batch_result["results"][0])
    result["physical_validation"] = batch_result["physical_validation"]
    result["alert_sync"] = batch_result["alert_sync"]
    return result


def apply_google_motherbrain_parking_batch(operation, rows, *, user=None):
    """Apply valid Google parking rows while isolating invalid rows.

    Rows are dictionaries containing ``effective_tail`` and ``parking_value``.
    Optional ``source_sheet`` and ``source_row`` values are preserved in each
    result and in skip logging. The caller commits or rolls back the batch.
    """
    if not operation or not getattr(operation, "gateway", None):
        raise ValueError("A current sort operation with a gateway is required.")

    results = []
    applied_count = 0
    for index, row in enumerate(rows or (), start=1):
        row = row or {}
        source_sheet = str(row.get("source_sheet") or "").strip()
        source_row = row.get("source_row")
        raw_tail = row.get("effective_tail")
        raw_parking = row.get("parking_value")
        tail_number = _normalize_effective_tail(raw_tail)
        location = normalize_google_motherbrain_parking(raw_parking)

        if not tail_number:
            results.append(
                _skipped_result(
                    index,
                    raw_tail,
                    raw_parking,
                    source_sheet,
                    source_row,
                    "Missing or unusable effective tail.",
                )
            )
            continue
        if not location:
            results.append(
                _skipped_result(
                    index,
                    tail_number,
                    raw_parking,
                    source_sheet,
                    source_row,
                    "Missing or unusable parking value.",
                )
            )
            continue

        try:
            with db.session.begin_nested():
                assignment = assign_tail_to_lane(
                    operation,
                    tail_number,
                    location["ramp_code"],
                    location["position_code"],
                    location["lane_number"],
                    user=user,
                    replace_occupied=True,
                    confirm_rule_override=True,
                    preserve_unchanged=True,
                )
                db.session.flush()
        except (ParkingPlanError, SQLAlchemyError) as error:
            results.append(
                _skipped_result(
                    index,
                    tail_number,
                    raw_parking,
                    source_sheet,
                    source_row,
                    safe_mutation_error(error, "apply parking") or "Parking application failed.",
                )
            )
            continue

        applied_count += 1
        results.append(_applied_result(
            index, assignment.tail_number, raw_parking, assignment.position_code,
            assignment.lane_number, source_sheet, source_row,
        ))

    physical_validation = parking_physical_validation_context(
        operation,
        tail_rows=tail_rows_for_operation(operation.gateway, operation),
    )
    alert_sync = sync_parking_physical_alerts(
        operation.gateway,
        operation,
        physical_validation,
    )
    db.session.flush()
    return {
        "results": results,
        "applied_count": applied_count,
        "skipped_count": len(results) - applied_count,
        "physical_validation": physical_validation,
        "alert_sync": alert_sync,
    }


def _applied_result(index, tail, value, position, lane, sheet, row):
    return {
        "index": index, "status": "applied", "reason": "",
        "tail_number": tail, "parking_value": str(value or "").strip(),
        "position_code": position, "lane_number": lane,
        "source_sheet": sheet, "source_row": row,
    }


def _normalize_effective_tail(value):
    tail_number = str(value or "").strip().upper()
    if not _TAIL_PATTERN.fullmatch(tail_number):
        return ""
    return tail_number


def _skipped_result(
    index,
    tail_number,
    parking_value,
    source_sheet,
    source_row,
    reason,
):
    result = {
        "index": index,
        "status": "skipped",
        "tail_number": str(tail_number or "").strip().upper(),
        "parking_value": str(parking_value or "").strip(),
        "position_code": "",
        "lane_number": None,
        "source_sheet": source_sheet,
        "source_row": source_row,
        "reason": reason,
    }
    current_app.logger.warning(
        "Skipped Google MotherBrain parking row sheet=%s row=%s "
        "tail=%s parking=%r reason=%s",
        source_sheet or "unknown",
        source_row if source_row is not None else index,
        result["tail_number"] or "missing",
        result["parking_value"],
        reason,
    )
    return result
