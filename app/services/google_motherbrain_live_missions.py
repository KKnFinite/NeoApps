"""Apply supplied Google MotherBrain live rows to a current sort operation."""

from __future__ import annotations

from datetime import datetime, time, timezone
import re
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app
from sqlalchemy import func
from sqlalchemy.orm import joinedload, load_only
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.services.arrival_eta import apply_arrival_eta
from app.extensions import db
from app.services.operator_errors import safe_mutation_error
from app.services.departure_progress import (
    recompute_departure_status_after_external_clear,
    repair_orphaned_external_departed_status,
)
from app.models import (
    SortDateGoogleMissionLink,
    SortDateMission,
    SortDateParkingAssignment,
    SortDateTailState,
)
from app.services.alp_import import normalize_alp_flight_number
from app.services.mission_identity import flight_identity, superseded_flights, superseded_source
from app.services.form_feedback import FormFieldError
from app.services.flight_rules import resolve_aircraft_type_for_tail_state
from app.services.gateway_matrix import gateway_timezone
from app.services.google_motherbrain_import import GOOGLE_CANCELLATION_MARKERS
from app.services.google_motherbrain_parking import (
    apply_google_motherbrain_parking,
    live_import_parking,
)
from app.services.night_sorting import operation_clock_bounds, operation_local_datetime
from app.services.parking_plan import (
    ParkingPlanOperationalStateBundle,
    ParkingPlanError,
    TAIL_STATUS_SPARE,
    is_hot_placeholder_mission,
    mark_arrival_tail_spare,
    set_tail_hot,
)
from app.services.sort_date_operations import (
    _planned_datetime_utc,
    create_default_crew_assignments_for_mission,
    ensure_tail_state_for_mission,
    new_sort_tail_state,
    sync_crew_sections_for_aircraft,
)


GOOGLE_MOTHERBRAIN_MISSION_SOURCE = "google_motherbrain"
GOOGLE_INBOUND_SHEET = "Inbound"
GOOGLE_OUTBOUND_SHEET = "Outbound"
GOOGLE_ARRIVAL_STATUS_RANK = {
    "scheduled": 0,
    "en_route": 1,
    "on_ground": 2,
    "arrived": 3,
    "unloaded": 4,
}
GOOGLE_ARRIVAL_STATUS_MAP = {
    "": "scheduled",
    "DEP": "en_route",
    "ON": "on_ground",
    "ARR": "arrived",
    "ARRIVED": "arrived",
    "CNL": "cancelled",
    "CANCELLED": "cancelled",
    "CANCELED": "cancelled",
    "CANX": "cancelled",
}
GOOGLE_SPECIAL_ARRIVAL_STATUSES = {"HERE", "HOT", "SPARE"}
GOOGLE_NATIVE_BLOCK_OUT_SOURCES = {
    "alp",
    "api",
    "manual",
    "neo",
    "neorain",
    "neo_rain",
    "rain",
    "google_rain",
}
_TAIL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,31}$")
_HHMM_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")
_MONTH_DAY_HHMM_PATTERN = re.compile(
    r"^(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})$"
)


class GoogleMotherBrainMissionError(ValueError):
    """A row-scoped live mission application error."""


def lock_current_departure_for_google_import(operation, mission, *, live_row=False):
    """Read current authority under the same row lock used by native edits.

    A batch's identity-map entry can predate a committed manual correction.
    Call before modifying the matched mission, inside the caller's savepoint;
    refreshing after mutation would discard this transaction's own changes.
    """
    identity_fields = (
        "flight_number", "assigned_tail_number", "destination",
        "planned_datetime_local", "planned_datetime_utc",
    )
    identity = tuple(getattr(mission, field) for field in identity_fields)
    m = SortDateMission
    stmt = db.select(m).filter_by(
        id=mission.id, sort_date_operation_id=operation.id, mission_type="departure",
    )
    if live_row:
        # The batch already read the Master template and other nodes' data.
        # Re-read only live mission authority under lock, not a second full
        # history per flight. The separate Rain writer keeps its full refresh.
        fields = (
            m.id, m.sort_date_operation_id, m.mission_type, m.mission_source,
            m.sort_date, m.gateway_code, m.sort_name,
            m.flight_number, m.assigned_tail_number, m.origin, m.destination,
            m.planned_datetime_local, m.planned_datetime_utc, m.planned_source,
            m.master_retirement, m.departure_status, m.departure_status_source,
            m.actual_block_out_datetime_utc, m.actual_block_out_source,
            m.tail_source, m.tail_updated_at, m.api_aircraft_model,
        )
        stmt = stmt.options(load_only(*fields))
    current = db.session.scalars(
        stmt.execution_options(populate_existing=True).with_for_update()
    ).one_or_none()
    if live_row and current is not None:
        # populate_existing alone leaves omitted attributes in the identity map.
        # Any later consumer must read their post-lock values.
        db.session.expire(current, set(m.__table__.columns.keys()) - {field.key for field in fields})
    if current is None or identity != tuple(
        getattr(current, field) for field in identity_fields
    ):
        raise GoogleMotherBrainMissionError(
            "Departure identity changed during Google import; retry with fresh rows."
        )


def native_block_out_is_protected(
    mission, importing_source, *, replace_neorain_owned=False,
):
    """An ordinary import cannot replace a valid higher-priority native time."""
    source = str(mission.actual_block_out_source or "unknown").strip().lower()
    return bool(
        mission.actual_block_out_datetime_utc is not None
        and source in GOOGLE_NATIVE_BLOCK_OUT_SOURCES
        and source != importing_source
        and not (replace_neorain_owned and source == "neorain")
    )


def apply_google_motherbrain_live_rows(
    operation,
    *,
    inbound_rows=(),
    outbound_rows=(),
    user=None,
    now=None,
):
    """Apply supplied live rows without reading Google or committing the session."""
    _validate_operation(operation)
    applied_at = _utc_naive(now or datetime.utcnow())
    with live_import_parking(apply_google_motherbrain_parking) as apply_parking:
        inbound = apply_google_motherbrain_live_mission_batch(
            operation, "arrival", inbound_rows, user=user, now=applied_at, apply_parking=apply_parking,
        )
        outbound = apply_google_motherbrain_live_mission_batch(
            operation, "departure", outbound_rows, user=user, now=applied_at, apply_parking=apply_parking,
        )
    return {
        "operation_id": operation.id,
        "inbound": inbound,
        "outbound": outbound,
        "applied_count": inbound["applied_count"] + outbound["applied_count"],
        "skipped_count": inbound["skipped_count"] + outbound["skipped_count"],
    }


def apply_google_motherbrain_live_mission_batch(
    operation,
    mission_type,
    rows,
    *,
    user=None,
    now=None,
    apply_parking=None,
):
    """Apply one direction in sheet-row order with per-row savepoint isolation."""
    _validate_operation(operation)
    if apply_parking is None:
        apply_parking = apply_google_motherbrain_parking
    mission_type = _normalize_mission_type(mission_type)
    applied_at = _utc_naive(now or datetime.utcnow())
    ordered_rows = sorted(
        list(rows or ()),
        key=lambda row: (_row_number((row or {}).get("sheet_row") or (row or {}).get("row_number")) or 10**9),
    )
    from app.services.mission_removal import lock_removals, removed_flight
    bounds = operation_clock_bounds(operation) if ordered_rows else None
    receipts = lock_removals(operation) if ordered_rows else ()
    seen_flight_keys = set()
    results = []
    links = {
        (link.source_sheet, link.source_row): link
        for link in SortDateGoogleMissionLink.query.filter_by(
            sort_date_operation_id=operation.id, mission_type=mission_type,
        ).all()
    } if ordered_rows else {}
    # Initial correlation needs both directions. On recurring polls only
    # this direction is editable.
    m = SortDateMission
    scoped = db.select(m).filter_by(sort_date_operation_id=operation.id)
    recurring = bool(links)
    batch = scoped.filter_by(mission_type=mission_type) if recurring else scoped
    loaded = db.session.scalars(
        batch.execution_options(populate_existing=True)
    ).all() if ordered_rows else []
    missions = {row.id: row for row in loaded if row.mission_type == mission_type}

    @cache
    def load_crew_sections():
        # Only a changed tail can require crew reconciliation. Keep the objects
        # already held by this batch and fill their collections in one query.
        with db.session.no_autoflush:
            db.session.scalars(scoped.filter_by(mission_type=mission_type).options(
                load_only(m.id), joinedload(m.crew_assignments),
            )).unique().all()

    @cache
    def opposite_flights():
        # One batch only. A new or renumbered flight on a repeat poll still
        # requires cross-direction checks, including stationary HOT evidence.
        candidates = loaded
        if recurring:
            candidates = db.session.execute(scoped.with_only_columns(
                m.flight_number, m.mission_type, m.origin, m.planned_datetime_utc,
                m.assigned_tail_number,
            ).where(m.mission_type != mission_type))
        index = {}
        for row in candidates:
            if row.mission_type != mission_type:
                index.setdefault(flight_identity(row.flight_number), []).append(row)
        return index

    # Use the same identity as the cross-direction database invariant. An ALP
    # digit extraction would incorrectly identify HOT-N9329UP as flight UPS9329.
    flight_keys = {mission.id: flight_identity(mission.flight_number) for mission in missions.values()}
    superseded = superseded_flights(missions.values())
    flights = {}
    for mission_id, key in flight_keys.items():
        if key:
            flights.setdefault(key, {})[mission_id] = missions[mission_id]

    for batch_index, supplied_row in enumerate(ordered_rows, start=1):
        try:
            row = _normalize_live_row(supplied_row, mission_type, batch_index)
        except GoogleMotherBrainMissionError as error:
            row = _raw_row_context(supplied_row, mission_type, batch_index)
            results.append(_skipped_result(row, str(error)))
            continue
        flight_key = flight_identity(row["flight_number"])
        airport = row["origin"] if mission_type == "arrival" else ("HOT" if row["destination_mode"] == "hot" else row["destination"])
        if (superseded_source(superseded, mission_type, flight_key, airport)
                or (row["proposed_tail"] and superseded_source(superseded, mission_type,
                    row["swap_flight_number"], row["swap_destination"] or airport))):
            results.append(_skipped_result(row, "Flight number was superseded in this Sort. Review the source flight before applying."))
            continue
        if removed_flight(receipts, mission_type, flight_key, airport, google=True):
            # An intentional manual re-add may receive updates for its own route.
            existing = flights.get(flight_key, {}).values()
            if not any((m.origin if mission_type == "arrival" else m.destination).upper() == airport for m in existing):
                results.append(_skipped_result(row, "Mission removed from this Sort in MotherBrain."))
                continue
        if flight_key and flight_key in seen_flight_keys:
            results.append(
                _skipped_result(row, "Duplicate Google flight row; first row wins.")
            )
            continue
        if flight_key:
            seen_flight_keys.add(flight_key)

        try:
            with db.session.begin_nested():
                result, link, mission = _apply_live_row(
                    operation,
                    mission_type,
                    row,
                    user=user,
                    applied_at=applied_at,
                    bounds=bounds, links=links, missions=missions, flights=flights, opposite_flights=opposite_flights,
                    load_crew_sections=load_crew_sections,
                    apply_parking=apply_parking,
                )
                db.session.flush()
        except (GoogleMotherBrainMissionError, ParkingPlanError, FormFieldError, SQLAlchemyError) as error:
            if isinstance(error, IntegrityError):
                origin = getattr(error, "orig", None)
                diagnostic = getattr(origin, "diag", None)
                current_app.logger.error(
                    "Google MotherBrain integrity block constraint=%s sqlstate=%s",
                    getattr(diagnostic, "constraint_name", None) or "unknown",
                    getattr(origin, "sqlstate", None) or getattr(origin, "pgcode", None) or "unknown",
                )
            result = _skipped_result(row, safe_mutation_error(error, "apply live mission") or "Live mission application failed.")
        else:
            # Publish only after the savepoint succeeds; rolled-back creations and
            # flight renames must never leak into later rows' identity lookups.
            links[(row["source_sheet"], row["sheet_row"])] = link
            if mission is not None:
                old_key = flight_keys.get(mission.id)
                if old_key:
                    flights[old_key].pop(mission.id, None)
                key = flight_identity(mission.flight_number)
                missions[mission.id] = mission
                flight_keys[mission.id] = key
                if key:
                    flights.setdefault(key, {})[mission.id] = mission
                if result.get("rebound_from_mission_id") is not None:
                    current_app.logger.info(
                        "Google MotherBrain row identity rebound operation_id=%s old_mission_id=%s mission_id=%s",
                        operation.id, result["rebound_from_mission_id"], mission.id,
                    )
                if result.get("hot_alias_resolved"):
                    current_app.logger.info(
                        "Google MotherBrain HOT row resolved operation_id=%s mission_id=%s",
                        operation.id, mission.id,
                    )
        results.append(result)

    applied_count = sum(result["status"] in {"applied", "preserved"} for result in results)
    return {
        "mission_type": mission_type,
        "results": results,
        "applied_count": applied_count,
        "skipped_count": len(results) - applied_count,
    }


def _apply_live_row(
    operation, mission_type, row, *, user, applied_at, links, missions,
    flights, opposite_flights, apply_parking, bounds, load_crew_sections,
):
    if not row["sheet_row"]:
        raise GoogleMotherBrainMissionError("Google sheet row must be a positive integer.")
    link = links.get((row["source_sheet"], row["sheet_row"]))
    linked = _linked_mission(link, missions)
    mission = linked
    matches = []
    if row["flight_number"]:
        matches = list(flights.get(flight_identity(row["flight_number"]), {}).values())
        # Sheet rows move. A row correlation is not permission to rename a
        # different existing mission into a flight that already belongs to one.
        # Retain a matching link for explicitly correlated legacy duplicates.
        if linked is not None and linked in matches:
            mission = linked
        elif len(matches) > 1:
            raise GoogleMotherBrainMissionError(
                "Multiple current-sort missions share this flight number."
            )
        elif matches:
            mission = matches[0]
        elif linked is not None and linked.master_flight_schedule_id and not is_hot_placeholder_mission(linked):
            same_visit = (_normalize_tail(linked.assigned_tail_number) == row["effective_tail"]
                          and (linked.origin == row["origin"] if mission_type == "arrival"
                               else linked.destination == row["destination"]))
            if same_visit:
                raise GoogleMotherBrainMissionError("Linked Master Schedule flight differs. Correct its number in Master Schedule or add the separate flight in Planning.")
            # Retain existing inbound correction authority on untouched schedules.
            # Once a master renumber is committed, a sheet row alone cannot undo it.
            if ((mission_type == "departure" and row["destination_mode"] != "spare")
                    or (linked.master_template or {}).get("superseded_flights")):
                mission = None
        elif (mission_type == "departure" and linked is not None and row["destination_mode"] != "spare"
              and not is_hot_placeholder_mission(linked)):
            # A numbered outbound moving into an occupied sheet row is a separate flight.
            mission = None

    explicit_inbound_cancel = mission_type == "arrival" and GOOGLE_ARRIVAL_STATUS_MAP.get(row["status_raw"]) == "cancelled"
    if explicit_inbound_cancel:
        if len(matches) > 1:
            raise GoogleMotherBrainMissionError("Multiple current-sort missions share this flight number.")
        if matches:
            return _apply_existing_arrival_cancellation(operation, matches[0], link, row, applied_at)
        # A moved sheet row cannot cancel or rename the mission previously linked to it.
        mission = None

    if not row["effective_tail"]:
        if row["raw_effective_tail"]:
            raise GoogleMotherBrainMissionError("Effective tail is invalid.")
        raise GoogleMotherBrainMissionError("Effective tail is required.")

    opposite = opposite_flights().get(flight_identity(row["flight_number"]), []) if not matches else ()
    if not matches and opposite:
        # MotherBrain echoes a stationary HOT aircraft on both sheets using its
        # inbound flight number. It is NOT a second real flight. Correlate the
        # outbound echo to the already-created same-tail HOT departure without
        # renaming it, changing direction, or touching operational evidence.
        hot_matches = [candidate for candidate in missions.values()
            if not candidate.master_retirement and is_hot_placeholder_mission(candidate)
            and _normalize_tail(candidate.assigned_tail_number) == row["effective_tail"]]
        if (mission_type == "departure" and row["destination_mode"] == "hot"
            and _missing_live_time(row["planned_time"])
            and _missing_live_time(row["operational_time"])
            and len(opposite) == 1 and opposite[0].mission_type == "arrival"
            and str(opposite[0].origin or "").strip().upper() == "HOT"
            and opposite[0].planned_datetime_utc is None
            and _normalize_tail(opposite[0].assigned_tail_number) == row["effective_tail"]
            and len(hot_matches) == 1):
            mission = hot_matches[0]
            resolved = link is None or link.sort_date_mission_id != mission.id or link.last_flight_number != row["flight_number"]
            link = link or _new_link(operation,mission_type,row)
            link.sort_date_mission = mission
            _update_link_snapshot(link,row,applied_at)
            _apply_pending_tail_swap(link,row)
            db.session.flush()
            return dict(status="preserved",reason="Stationary HOT aircraft correlated; canonical mission identities preserved.",
                mission_id=mission.id,correlation_id=link.id,created=False,sheet=row["source_sheet"],
                sheet_row=row["sheet_row"],flight_number=mission.flight_number,warnings=[],parking=None,
                pending_tail_number=link.pending_tail_number,hot_alias_resolved=resolved),link,mission
        raise GoogleMotherBrainMissionError("Flight identity already belongs to another current-sort mission direction; existing missions preserved.")

    if (
        mission is None
        and mission_type == "departure"
        and row["destination_mode"] != "spare"
    ):
        hot_matches = [
            candidate
            for candidate in missions.values()
            if not candidate.master_retirement and is_hot_placeholder_mission(candidate)
            and _normalize_tail(candidate.assigned_tail_number) == row["effective_tail"]
        ]
        if len(hot_matches) > 1:
            raise GoogleMotherBrainMissionError(
                "Multiple pending HOT departures exist for this tail."
            )
        mission = hot_matches[0] if hot_matches else None

    if mission is not None and mission.master_retirement:
        raise GoogleMotherBrainMissionError("Mission retired by Master Schedule.")
    if mission_type == "departure" and row["destination_mode"] == "spare":
        link = link or _new_link(operation, mission_type, row)
        result = _apply_spare_row(
            operation,
            row,
            link=link,
            mission=mission,
            user=user,
            applied_at=applied_at,
            apply_parking=apply_parking,
        )
        return result, link, mission

    if not row["flight_number"]:
        raise GoogleMotherBrainMissionError("Flight number is required.")

    planned_local, planned_utc = _parse_optional_live_datetime(
        row["planned_time"], operation, "planned time", bounds=bounds
    )
    operational_local, operational_utc = _parse_optional_live_datetime(
        row["operational_time"], operation, "operational time", bounds=bounds
    )
    del operational_local

    created = mission is None
    if created:
        mission = _create_google_mission(
            operation,
            mission_type,
            row,
            planned_local,
            planned_utc,
        )
    else:
        if mission_type == "departure":
            lock_current_departure_for_google_import(operation, mission, live_row=True)
        if mission.master_retirement:
            raise GoogleMotherBrainMissionError("Mission retired by Master Schedule.")
        if mission_type == "departure" and mission.departure_status == "cancelled":
            return _record_status_only_row(operation, mission, link, row, applied_at, "Cancelled departure preserved.")
        if is_hot_placeholder_mission(mission):
            mission.mission_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        mission.flight_number = row["flight_number"]

    previous_tail = mission.assigned_tail_number
    link = link or _new_link(operation, mission_type, row)
    link.sort_date_mission = mission
    _update_link_snapshot(link, row, applied_at)

    if planned_local is not None:
        from app.services.neorain_overrides import observe_import
        protected = mission_type == 'arrival' and observe_import(mission, 'sta', {
            'planned_datetime_local':planned_local, 'planned_datetime_utc':planned_utc,
            'planned_source':GOOGLE_MOTHERBRAIN_MISSION_SOURCE})
        if not protected:
            mission.planned_datetime_local = planned_local
            mission.planned_datetime_utc = planned_utc
            mission.planned_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE

    if mission_type == "departure" and previous_tail and previous_tail != row["effective_tail"]:
        try:
            set_tail_hot(operation, previous_tail, False, user=user, preserve_unchanged=True)
        except ParkingPlanError:
            pass
    _apply_effective_tail(mission, row["effective_tail"], applied_at)
    tail_state = ensure_tail_state_for_mission(mission, operation=operation)
    aircraft = resolve_aircraft_type_for_tail_state(tail_state)
    if created:
        create_default_crew_assignments_for_mission(mission, aircraft)
    elif previous_tail != mission.assigned_tail_number:
        load_crew_sections()
        sync_crew_sections_for_aircraft(mission, aircraft)

    if mission_type == "arrival":
        warnings = _apply_inbound_state(
            operation,
            mission,
            link,
            row,
            operational_utc,
            user=user,
            applied_at=applied_at,
        )
    else:
        warnings = _apply_outbound_state(
            operation,
            mission,
            link,
            row,
            operational_utc,
            tail_state=tail_state,
            user=user,
            applied_at=applied_at,
        )

    db.session.flush()
    parking_result = _apply_row_parking(operation, row, user=user, apply_parking=apply_parking)
    return {
        "status": "applied",
        "reason": "",
        "mission_id": mission.id,
        "correlation_id": link.id,
        "created": created,
        "sheet": row["source_sheet"],
        "sheet_row": row["sheet_row"],
        "flight_number": mission.flight_number,
        "warnings": warnings,
        "parking": parking_result,
        "pending_tail_number": link.pending_tail_number,
        "rebound_from_mission_id": linked.id if linked is not None and linked.id != mission.id else None,
    }, link, mission


def _apply_existing_arrival_cancellation(operation, mission, link, row, applied_at):
    mission = SortDateMission.query.filter_by(
        id=mission.id, sort_date_operation_id=operation.id, mission_type="arrival",
    ).populate_existing().with_for_update().one_or_none()
    if mission is None or flight_identity(mission.flight_number) != flight_identity(row["flight_number"]):
        raise GoogleMotherBrainMissionError("Arrival identity changed during Google cancellation; retry with fresh rows.")
    if mission.master_retirement:
        raise GoogleMotherBrainMissionError("Mission retired by Master Schedule.")
    if (
        row["source_sheet"] == "Inbound source" and link is not None
        and link.sort_date_mission_id == mission.id
        and link.last_status_raw == row["status_raw"] and mission.arrival_status != "cancelled"
    ):
        return _record_status_only_row(operation, mission, link, row, applied_at, "Reopened arrival preserved.")
    mission.arrival_status = _arrival_status_after_update(mission.arrival_status, "cancelled")
    reason = "Unloaded arrival preserved." if mission.arrival_status == "unloaded" else "Explicit arrival cancellation applied."
    return _record_status_only_row(operation, mission, link, row, applied_at, reason)


def _record_status_only_row(operation, mission, link, row, applied_at, reason):
    previous_id = link.sort_date_mission_id if link else None
    link = link or _new_link(operation, mission.mission_type, row)
    link.sort_date_mission = mission
    _update_link_snapshot(link, row, applied_at)
    db.session.flush()
    return dict(status="applied", reason=reason, mission_id=mission.id, correlation_id=link.id,
                created=False, sheet=row["source_sheet"], sheet_row=row["sheet_row"],
                flight_number=mission.flight_number, warnings=[], parking=None,
                pending_tail_number=link.pending_tail_number,
                rebound_from_mission_id=previous_id if previous_id != mission.id else None), link, mission


def _apply_spare_row(
    operation,
    row,
    *,
    link,
    mission,
    user,
    applied_at,
    apply_parking,
):
    link = link or _new_link(operation, "departure", row)
    _update_link_snapshot(link, row, applied_at)
    if mission is not None:
        link.sort_date_mission = mission
        parking_result = _apply_row_parking(operation, row, user=user, apply_parking=apply_parking)
        return {
            "status": "preserved",
            "reason": "Existing departure preserved; SPARE did not delete or transform it.",
            "mission_id": mission.id,
            "correlation_id": link.id,
            "created": False,
            "sheet": row["source_sheet"],
            "sheet_row": row["sheet_row"],
            "flight_number": mission.flight_number,
            "warnings": [],
            "parking": parking_result,
            "pending_tail_number": link.pending_tail_number,
        }

    tail_number = row["effective_tail"]
    departures = _missions_for_tail(operation, tail_number, "departure")
    if departures:
        raise GoogleMotherBrainMissionError(
            "A tail with a departure mission cannot be marked SPARE."
        )
    arrivals = _missions_for_tail(operation, tail_number, "arrival")
    if arrivals:
        mark_arrival_tail_spare(operation, tail_number, user=user, preserve_unchanged=True)
    else:
        _ensure_standalone_google_spare(operation, tail_number)

    parking_result = _apply_row_parking(operation, row, user=user, apply_parking=apply_parking)
    return {
        "status": "applied",
        "reason": "",
        "mission_id": None,
        "correlation_id": link.id,
        "created": False,
        "sheet": row["source_sheet"],
        "sheet_row": row["sheet_row"],
        "flight_number": row["flight_number"],
        "warnings": [],
        "parking": parking_result,
        "pending_tail_number": None,
    }


def _create_google_mission(
    operation,
    mission_type,
    row,
    planned_local,
    planned_utc,
):
    if mission_type == "arrival":
        if not row["origin"]:
            raise GoogleMotherBrainMissionError("Inbound origin is required.")
        origin = row["origin"]
        destination = str(operation.gateway_code or "").strip().upper()
    else:
        if row["destination_mode"] == "normal" and not row["destination"]:
            raise GoogleMotherBrainMissionError("Outbound destination is required.")
        origin = str(operation.gateway_code or "").strip().upper()
        destination = "HOT" if row["destination_mode"] == "hot" else row["destination"]

    mission = SortDateMission(
        sort_date_operation=operation,
        sort_date=operation.sort_date,
        gateway_code=operation.gateway_code,
        sort_name=operation.sort_name,
        mission_type=mission_type,
        mission_source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
        flight_number=row["flight_number"],
        origin=origin,
        destination=destination,
        timezone=gateway_timezone(operation.gateway),
        planned_datetime_local=planned_local,
        planned_datetime_utc=planned_utc,
        planned_source=(
            GOOGLE_MOTHERBRAIN_MISSION_SOURCE if planned_local is not None else "unknown"
        ),
        assigned_tail_number=row["effective_tail"],
        tail_source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
        tail_updated_at=datetime.utcnow(),
        fuel_status="waiting",
        arrival_status="scheduled" if mission_type == "arrival" else None,
        departure_status="scheduled" if mission_type == "departure" else None,
    )
    db.session.add(mission)
    db.session.flush()
    return mission


def _apply_inbound_state(
    operation,
    mission,
    link,
    row,
    operational_utc,
    *,
    user,
    applied_at,
):
    warnings = []
    if row["origin"]:
        mission.origin = row["origin"]
    raw_status = row["status_raw"]
    if raw_status in GOOGLE_SPECIAL_ARRIVAL_STATUSES:
        if raw_status == "HOT":
            set_tail_hot(
                operation,
                row["effective_tail"],
                True,
                user=user,
                mission_source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
                preserve_unchanged=True,
            )
        elif raw_status == "SPARE":
            try:
                mark_arrival_tail_spare(operation, row["effective_tail"], user=user, preserve_unchanged=True)
            except ParkingPlanError as error:
                warnings.append(str(error))
        return warnings

    proposed_status = GOOGLE_ARRIVAL_STATUS_MAP.get(raw_status)
    if proposed_status is None:
        warnings.append(f"Unsupported inbound status preserved: {raw_status}.")
        return warnings

    current_status = str(mission.arrival_status or "scheduled").strip().lower()
    if (
        proposed_status == "arrived" and current_status not in {"arrived", "unloaded"}
        and operational_utc is None and mission.actual_block_in_datetime_utc is not None
    ):
        warnings.append("Arrival completion ignored without a new Block-In; existing evidence preserved.")
        return warnings
    mission.arrival_status = _arrival_status_after_update(current_status, proposed_status)

    if proposed_status == "cancelled":
        return warnings
    if proposed_status in {"en_route", "on_ground"} and operational_utc is not None:
        link.google_eta_datetime_utc = operational_utc
        apply_arrival_eta(mission, operational_utc, GOOGLE_MOTHERBRAIN_MISSION_SOURCE)
    elif proposed_status == "arrived" and operational_utc is not None:
        from app.services.neorain_overrides import observe_import
        if not observe_import(mission, 'block_in', {'actual_block_in_datetime_utc':operational_utc,
                'actual_block_in_source':GOOGLE_MOTHERBRAIN_MISSION_SOURCE}):
            mission.actual_block_in_datetime_utc = operational_utc
            mission.actual_block_in_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
    return warnings


def _apply_outbound_state(
    operation,
    mission,
    link,
    row,
    operational_utc,
    *,
    tail_state,
    user,
    applied_at,
):
    warnings = []
    new_tail = row["effective_tail"]
    if row["destination_mode"] == "hot":
        mission.destination = "HOT"
        set_tail_hot(
            operation,
            new_tail,
            True,
            user=user,
            mission_source=GOOGLE_MOTHERBRAIN_MISSION_SOURCE,
            preserve_unchanged=True,
        )
    else:
        mission.destination = row["destination"] or mission.destination
        # Clearing HOT only needs this departure, its just-resolved aircraft
        # and the current parking record. Keep the standard mutation and its
        # attribution rules. Never reuse placement data across sheet rows.
        bundle = None
        if (tail_state is not None and mission.assigned_tail_number == new_tail
                and tail_state.tail_number == new_tail):
            assignments = db.session.scalars(
                db.select(SortDateParkingAssignment)
                .filter_by(sort_date_operation_id=operation.id)
                .where(func.upper(SortDateParkingAssignment.tail_number).contains(new_tail, autoescape=True))
                .order_by(SortDateParkingAssignment.id)
            ).all()
            # Bundle indexing performs the same exact normalized match for
            # legacy padded/case variants and tails with common prefixes.
            bundle = ParkingPlanOperationalStateBundle(
                operation.gateway, operation, assignments=assignments,
                tail_states=[tail_state], missions=[mission],
            )
        set_tail_hot(operation, new_tail, False, user=user, preserve_unchanged=True, bundle=bundle)

    if mission.departure_status is None:
        mission.departure_status = "scheduled"

    if _clear_future_google_block_out(mission, applied_at):
        warnings.append("Future Google block-out state cleared.")

    if operational_utc is None:
        if _clear_google_block_out(mission):
            warnings.append("Cleared Google block-out no longer present in the sheet.")
        elif repair_orphaned_external_departed_status(mission):
            warnings.append("Stale Google departure status repaired.")

    if operational_utc is not None:
        if operational_utc > applied_at:
            warnings.append("Future Google block-out ignored.")
        else:
            if native_block_out_is_protected(mission, GOOGLE_MOTHERBRAIN_MISSION_SOURCE):
                warnings.append("Native Neo block-out preserved over Google block-out.")
            else:
                mission.actual_block_out_datetime_utc = operational_utc
                mission.actual_block_out_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
                mission.departure_status = "departed"

    _apply_pending_tail_swap(link, row)
    return warnings


def _clear_future_google_block_out(mission, applied_at):
    source = str(mission.actual_block_out_source or "unknown").strip().lower()
    block_out_utc = mission.actual_block_out_datetime_utc
    if (
        source != GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        or block_out_utc is None
        or _utc_naive(block_out_utc) <= applied_at
    ):
        return False

    mission.actual_block_out_datetime_utc = None
    mission.actual_block_out_source = "unknown"
    recompute_departure_status_after_external_clear(mission, "departed")
    return True


def _clear_google_block_out(mission):
    source = str(mission.actual_block_out_source or "unknown").strip().lower()
    if (
        source != GOOGLE_MOTHERBRAIN_MISSION_SOURCE
        or mission.actual_block_out_datetime_utc is None
    ):
        return False

    mission.actual_block_out_datetime_utc = None
    mission.actual_block_out_source = "unknown"
    recompute_departure_status_after_external_clear(mission, "departed")
    return True


def _apply_pending_tail_swap(link, row):
    proposed = row["proposed_tail"]
    effective = row["effective_tail"]
    if proposed and proposed != effective and proposed not in GOOGLE_CANCELLATION_MARKERS:
        link.pending_tail_number = proposed
        link.pending_swap_flight_number = row["swap_flight_number"] or row["flight_number"]
        link.pending_swap_destination = row["swap_destination"] or row["destination"]
        link.pending_swap_acknowledgment = row["swap_acknowledgment"]
        return
    link.pending_tail_number = None
    link.pending_swap_flight_number = None
    link.pending_swap_destination = None
    link.pending_swap_acknowledgment = None


def _arrival_status_after_update(current_status, proposed_status):
    if current_status == "unloaded":
        return current_status
    if current_status == "cancelled":
        if proposed_status in {"en_route", "on_ground", "arrived"}:
            return proposed_status
        return current_status
    if proposed_status == "cancelled":
        return proposed_status
    current_rank = GOOGLE_ARRIVAL_STATUS_RANK.get(current_status, 0)
    proposed_rank = GOOGLE_ARRIVAL_STATUS_RANK.get(proposed_status, 0)
    return proposed_status if proposed_rank >= current_rank else current_status


def _apply_effective_tail(mission, tail_number, applied_at):
    # Every Google heartbeat used to rewrite this stamp even when the aircraft
    # never changed, invalidating legitimate concurrent MotherBrain edits.
    if (mission.assigned_tail_number == tail_number
            and mission.tail_source == GOOGLE_MOTHERBRAIN_MISSION_SOURCE):
        return
    mission.assigned_tail_number = tail_number
    mission.tail_source = GOOGLE_MOTHERBRAIN_MISSION_SOURCE
    mission.tail_updated_at = applied_at


def _apply_row_parking(operation, row, *, user, apply_parking):
    if not str(row["parking_value"] or "").strip():
        return None
    return apply_parking(
        operation,
        row["effective_tail"],
        row["parking_value"],
        user=user,
        source_sheet=row["source_sheet"],
        source_row=row["sheet_row"],
    )


def _ensure_standalone_google_spare(operation, tail_number):
    state = SortDateTailState.query.filter_by(
        sort_date=operation.sort_date,
        gateway_code=operation.gateway_code,
        sort_name=operation.sort_name,
        tail_number=tail_number,
    ).first()
    if state is None:
        state = new_sort_tail_state(operation, tail_number)
    state.operational_status = TAIL_STATUS_SPARE
    state.is_out_of_service = False
    assignment = SortDateParkingAssignment.query.filter_by(
        sort_date_operation_id=operation.id,
        tail_number=tail_number,
    ).first()
    if assignment:
        assignment.is_hot = False
    db.session.flush()
    return state


def _new_link(operation, mission_type, row):
    link = SortDateGoogleMissionLink(
        sort_date_operation=operation,
        mission_type=mission_type,
        source_sheet=row["source_sheet"],
        source_row=row["sheet_row"],
    )
    db.session.add(link)
    return link


def _linked_mission(link, missions):
    if link is None or link.sort_date_mission_id is None:
        return None
    mission = missions.get(link.sort_date_mission_id)
    if mission is None:
        link.sort_date_mission = None
        return None
    return mission


def _missions_for_tail(operation, tail_number, mission_type):
    return SortDateMission.query.filter(
        SortDateMission.sort_date_operation_id == operation.id,
        SortDateMission.mission_type == mission_type,
        func.upper(SortDateMission.assigned_tail_number) == tail_number,
    ).all()


def _update_link_snapshot(link, row, applied_at):
    link.last_flight_number = row["flight_number"] or None
    link.last_tail_number = row["effective_tail"] or None
    link.last_status_raw = row["status_raw"] or None
    link.last_applied_at_utc = applied_at


def _normalize_live_row(supplied_row, mission_type, batch_index):
    row = dict(supplied_row or {})
    default_sheet = GOOGLE_INBOUND_SHEET if mission_type == "arrival" else GOOGLE_OUTBOUND_SHEET
    source_sheet = str(row.get("source_sheet") or row.get("sheet") or default_sheet).strip()
    source_sheet = default_sheet if source_sheet.lower() == default_sheet.lower() else source_sheet
    sheet_row = _row_number(row.get("sheet_row") or row.get("row_number"))
    raw_flight = row.get("flight_number", row.get("P", ""))
    raw_tail = row.get("effective_tail", row.get("tail_number", row.get("Q", "")))
    raw_tail_text = str(raw_tail or "").strip()
    if mission_type == "departure" and raw_tail_text.upper() in GOOGLE_CANCELLATION_MARKERS:
        raise GoogleMotherBrainMissionError(
            "Cancellation marker is not an aircraft tail; existing outbound mission preserved."
        )
    raw_airport = row.get(
        "origin" if mission_type == "arrival" else "destination",
        row.get("R", ""),
    )
    raw_parking = row.get("parking", row.get("current_parking", row.get("S", "")))
    raw_planned = row.get("planned_time", row.get("scheduled_time", row.get("T", "")))
    raw_operational = row.get("operational_time", row.get("U", ""))
    raw_status = str(row.get("status", row.get("W", "")) or "").strip().upper() if mission_type == "arrival" else ""
    inbound_cancel = GOOGLE_ARRIVAL_STATUS_MAP.get(raw_status) == "cancelled"
    if inbound_cancel and GOOGLE_ARRIVAL_STATUS_MAP.get(raw_tail_text.upper()) == "cancelled":
        raw_tail_text = ""
    airport_text = str(raw_airport or "").strip().upper()
    destination_mode = "normal"
    if mission_type == "departure":
        if airport_text == "HOT":
            destination_mode = "hot"
        elif airport_text == "SPARE":
            destination_mode = "spare"
        elif airport_text in GOOGLE_CANCELLATION_MARKERS:
            raise GoogleMotherBrainMissionError(
                "Outbound cancellation is unsupported until its Google column is verified."
            )

    airport = _normalize_airport(airport_text)
    if airport_text and destination_mode == "normal" and not airport and not inbound_cancel:
        raise GoogleMotherBrainMissionError(
            f"{'Origin' if mission_type == 'arrival' else 'Destination'} must be three letters."
        )

    return {
        "batch_index": batch_index,
        "source_sheet": source_sheet,
        "sheet_row": sheet_row,
        "flight_number": normalize_alp_flight_number(raw_flight),
        "effective_tail": _normalize_tail(raw_tail_text),
        "raw_effective_tail": raw_tail_text,
        "origin": airport if mission_type == "arrival" else "",
        "destination": airport if mission_type == "departure" and destination_mode == "normal" else "",
        "destination_mode": destination_mode,
        "parking_value": str(raw_parking or "").strip(),
        "planned_time": raw_planned,
        "operational_time": raw_operational,
        "status_raw": raw_status,
        "swap_flight_number": normalize_alp_flight_number(
            row.get("swap_flight_number", row.get("W", ""))
        ) if mission_type == "departure" else None,
        "swap_destination": _normalize_airport(
            row.get("swap_destination", row.get("X", ""))
        ) if mission_type == "departure" else None,
        "proposed_tail": _normalize_tail(
            row.get("proposed_tail", row.get("new_tail", row.get("Y", "")))
        ) if mission_type == "departure" else None,
        "swap_acknowledgment": str(
            row.get("swap_acknowledgment", row.get("Z", "")) or ""
        ).strip().upper() if mission_type == "departure" else "",
    }


def _raw_row_context(supplied_row, mission_type, batch_index):
    row = dict(supplied_row or {})
    default_sheet = GOOGLE_INBOUND_SHEET if mission_type == "arrival" else GOOGLE_OUTBOUND_SHEET
    return {
        "batch_index": batch_index,
        "source_sheet": str(row.get("source_sheet") or row.get("sheet") or default_sheet).strip(),
        "sheet_row": _row_number(row.get("sheet_row") or row.get("row_number")),
        "flight_number": normalize_alp_flight_number(
            row.get("flight_number", row.get("P", ""))
        ),
    }


def _missing_live_time(value):
    return value is None or (
        isinstance(value, str)
        and value.strip() in {"", "-"}
    )


def _parse_optional_live_datetime(value, operation, field_name, *, bounds=None):
    if _missing_live_time(value):
        return None, None
    timezone_name = gateway_timezone(operation.gateway)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            utc_value = value.astimezone(timezone.utc).replace(tzinfo=None)
            try:
                local_value = value.astimezone(ZoneInfo(timezone_name)).replace(tzinfo=None)
            except ZoneInfoNotFoundError:
                local_value = value.replace(tzinfo=None)
            return local_value, utc_value
        local_value = operation_local_datetime(operation, value.time(), bounds=bounds, supplied=value)
        return local_value, _planned_datetime_utc(local_value, timezone_name)
    if isinstance(value, time):
        local_value = operation_local_datetime(operation, value, bounds=bounds)
        return local_value, _planned_datetime_utc(local_value, timezone_name)

    text = str(value).strip()
    dated_match = _MONTH_DAY_HHMM_PATTERN.fullmatch(text)
    if dated_match:
        month, day, hour, minute = (
            int(part) for part in dated_match.groups()
        )
        if hour > 23 or minute > 59:
            raise GoogleMotherBrainMissionError(f"Invalid {field_name}: {text}.")
        local_value = _formatted_live_datetime(
            operation.sort_date,
            month,
            day,
            hour,
            minute,
            field_name,
            text,
        )
        local_value = operation_local_datetime(
            operation, local_value.time(), bounds=bounds, supplied=local_value
        )
        return local_value, _planned_datetime_utc(local_value, timezone_name)

    match = _HHMM_PATTERN.fullmatch(text)
    if match:
        hour, minute = (int(part) for part in match.groups())
        if hour > 23 or minute > 59:
            raise GoogleMotherBrainMissionError(f"Invalid {field_name}: {text}.")
        local_value = operation_local_datetime(operation, time(hour, minute), bounds=bounds)
        return local_value, _planned_datetime_utc(local_value, timezone_name)

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise GoogleMotherBrainMissionError(f"Invalid {field_name}: {text}.") from None
    return _parse_optional_live_datetime(parsed, operation, field_name, bounds=bounds)


def _formatted_live_datetime(
    sort_date,
    month,
    day,
    hour,
    minute,
    field_name,
    text,
):
    candidates = []
    for year in (sort_date.year - 1, sort_date.year, sort_date.year + 1):
        try:
            candidates.append(datetime(year, month, day, hour, minute))
        except ValueError:
            continue
    if not candidates:
        raise GoogleMotherBrainMissionError(f"Invalid {field_name}: {text}.")

    return min(
        candidates,
        key=lambda candidate: (
            abs((candidate.date() - sort_date).days),
            candidate.year != sort_date.year,
        ),
    )


def _normalize_mission_type(value):
    mission_type = str(value or "").strip().lower()
    if mission_type not in {"arrival", "departure"}:
        raise ValueError("Google live mission type must be arrival or departure.")
    return mission_type


def _normalize_tail(value):
    tail = str(value or "").strip().upper()
    return tail if _TAIL_PATTERN.fullmatch(tail) else ""


def _normalize_airport(value):
    airport = str(value or "").strip().upper()
    return airport if re.fullmatch(r"[A-Z]{3}", airport) else ""


def _row_number(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _validate_operation(operation):
    if operation is None or not getattr(operation, "id", None):
        raise ValueError("A persisted current sort operation is required.")
    if not getattr(operation, "gateway", None):
        raise ValueError("The current sort operation must belong to a gateway.")


def _skipped_result(row, reason):
    log = (
        current_app.logger.debug
        if _is_expected_transient_row(row, reason)
        else current_app.logger.warning
    )
    # Keep input values and detailed reasons in the authorized row receipt.
    log("Skipped Google MotherBrain live mission row")
    return {
        "status": "skipped",
        "reason": reason,
        "mission_id": None,
        "correlation_id": None,
        "created": False,
        "sheet": row.get("source_sheet"),
        "sheet_row": row.get("sheet_row"),
        "flight_number": row.get("flight_number"),
        "warnings": [],
        "parking": None,
        "pending_tail_number": None,
    }


def _is_expected_transient_row(row, reason):
    """Keep expected sheet-fill gaps out of production warning noise."""
    return reason == "Effective tail is required." and not row.get("raw_effective_tail")


def _utc_naive(value):
    if value is None:
        return datetime.utcnow()
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value
