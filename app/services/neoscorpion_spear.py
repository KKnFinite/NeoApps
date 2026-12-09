"""Deterministic NeoScorpion SPEAR fleet planning and settings."""

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from types import SimpleNamespace
from flask import current_app, has_app_context
from itsdangerous import URLSafeTimedSerializer, BadSignature

from app.extensions import db
from app.models import NeoScorpionSettings, NeoScorpionSpearAuditEntry
from app.services.form_feedback import FormFieldError, parse_form_field
from app.services.neoscorpion_dispatch_planning import assignment_mission_timing, _assignment_finished
from app.services.neoscorpion_fueling_status import aircraft_arrival_ready
from app.services.neoscorpion_spear_forecasts import physical_off_forecast
from app.services.neoscorpion_learning_vault import require_learning_vault
from app.services.neoscorpion_spear_calibration import calibrated_planning_settings
from app.services.neoscorpion_participation import owner_id as work_fueler_owner
from app.services.parking_rules import RAMP_OPTIONS, VALID_PARKING_POSITIONS
from app.services.time_display import format_local_hhmm


SPEAR_RAMP_ORDER = ("Remote", "Alpha", "Bravo", "Charlie", "Delta", "Echo")
SPEAR_PRIORITY_DEFINITIONS = (
    ("avoid_late", "Avoid completing after departure"),
    ("maximize_safe", "Maximize jobs complete by departure -20 minutes"),
    ("protect_reserve", "Protect minimum per-truck reserve"),
    ("minimize_travel", "Minimize ramp travel"),
    ("avoid_top_off", "Avoid unnecessary top-offs"),
    ("balance_workload", "Balance truck/fueler workload"),
)
SPEAR_DEFAULT_PRIORITY_ORDER = tuple(key for key, _label in SPEAR_PRIORITY_DEFINITIONS)
SPEAR_HARD_CONSTRAINTS = (
    "OOS and Needs Sump resources are unavailable",
    "Sent assignments remain locked unless a resource becomes invalid",
    "Trucks missing capacity or current gallons are excluded and flagged",
    "Truck fuel and empty-capacity feasibility",
    "Unavailable fuelers and trucks cannot be assigned",
    "DEFUEL is planned only for an existing dispatcher-created DEFUEL cycle",
)
SPEAR_READINESS_REASON_LABELS = {
    "required_fuel": "Required Fuel",
    "inbound_fuel": "Inbound Fuel",
    "parking": "Parking / Ramp",
    "arrival_timing": "Block-In / Staging Window",
}


@dataclass(frozen=True)
class SpearSettings:
    recommendations_enabled: bool = True
    automation_enabled: bool = False
    learning_capture_enabled: bool = False
    live_calibration_mode: str = "observe"
    minimum_truck_reserve_gallons: int = 500
    do_not_top_off_above_percent: int = 70
    truck_minutes_per_ramp_move: Decimal = Decimal("2")
    fueler_begins_at: str = "Remote"
    truck_begins_at: str = "Remote"
    truck_after_top_off: str = "Remote"
    incoming_early_staging_minutes: int = 15
    recalculation_interval_minutes: int = 2
    automation_stability_delay_seconds: int = 5
    priority_order: tuple[str, ...] = SPEAR_DEFAULT_PRIORITY_ORDER
    whole_sort_mode: str = 'shadow'
    top_off_roundtrip_minutes: int = 40
    use_learned_top_off: bool = False


@dataclass(frozen=True)
class SpearPlanStep:
    action_type: str
    mission_id: int | None
    flight_number: str
    ramp: str
    truck_id: int | None
    truck_number: str
    fueler_id: int | None
    fueler_name: str
    projected_start_at_utc: datetime | None
    projected_complete_at_utc: datetime | None
    risk: str
    reason: str
    automatic_eligible: bool = True
    truck_location_provenance: dict | None = None
    fueler_location_provenance: dict | None = None
    explanation: dict | None = None
    requires_resource_release: bool = False


@dataclass(frozen=True)
class SpearTruckNext:
    """Read-only forecast; never included in executable plan steps."""

    step: SpearPlanStep | None
    status: str


@dataclass(frozen=True)
class SpearPlan:
    steps: tuple[SpearPlanStep, ...]
    risks_by_mission_id: dict[int, str]
    unavailable_by_mission_id: dict[int, str]
    covered_count: int
    at_risk_count: int
    late_count: int
    unplanned_count: int
    status_text: str
    token: str
    waiting_for_data_by_mission_id: dict[int, str] = field(default_factory=dict)
    evaluated_count: int = 0
    waiting_for_data_count: int = 0
    relevant_count: int = 0
    readiness_by_mission_id: dict[int, tuple[str, ...]] = field(default_factory=dict)
    timing_unknown_count: int = 0
    occupied_truck_next: dict[int, SpearTruckNext] = field(default_factory=dict)
    algorithm_version: str = 'spear-v1'
    optimizer: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SpearSettingsSaveResult:
    changed: bool
    automation_just_enabled: bool


def spear_dispatch_status(plan, settings):
    """Return the compact Fuel Dispatch presentation state for SPEAR."""
    if not settings.recommendations_enabled:
        return {
            "state": "off",
            "label": "SPEAR · OFF",
            "detail": "Recommendations disabled",
            "automation_enabled": False,
        }
    if plan is not None and plan.late_count:
        state = "late"
    elif plan is not None and (plan.at_risk_count or plan.unplanned_count):
        state = "at-risk"
    elif plan is not None and plan.timing_unknown_count:
        state = "timing"
    elif settings.automation_enabled:
        state = "auto"
    else:
        state = "ready"
    labels = {
        "ready": "SPEAR · READY",
        "auto": "SPEAR · AUTO",
        "timing": "SPEAR · TIMING",
        "at-risk": "SPEAR · AT RISK",
        "late": "SPEAR · LATE",
    }
    return {
        "state": state,
        "label": labels[state],
        "detail": "Automation ON" if settings.automation_enabled else "Automation OFF",
        "automation_enabled": settings.automation_enabled,
    }


@dataclass
class _ResourceState:
    available_at: datetime
    ramp: str
    workload: int = 0
    location_source: str = "configured_sort_start"
    location_confidence: str = "low"
    location_recorded_at_utc: datetime | None = None


def first_automatic_step(plan):
    return next((step for step in plan.steps if step.automatic_eligible and step.action_type != "top_off"), None)


def execute_spear_step(step, *, assign_action, top_off_action, dispatcher_approved=False):
    """Route one verified recommendation through a caller's canonical workflow."""
    if step.action_type == "top_off":
        if not dispatcher_approved:
            raise ValueError("TOP OFF SENT requires Dispatcher approval.")
        return top_off_action(step)
    if step.action_type == "assign":
        return assign_action(step)
    raise ValueError("Unsupported SPEAR action.")


def attach_top_off_approvals(context, actor_id):
    """Manual rendered actions get an actor/plan-bound approval; automation never does."""
    plan = context.get('spear_plan')
    for truck in context.get('truck_visuals', ()):
        truck['spear_top_off_approval'] = ''
        step = truck.get('spear_recommendation')
        if plan and step and step.action_type == 'top_off' and actor_id:
            truck['spear_top_off_approval'] = URLSafeTimedSerializer(current_app.secret_key,
                salt='spear-top-off-approval-v1').dumps([actor_id, context['operation'].id,
                    plan.token, step.mission_id, step.truck_id])


def validate_top_off_approval(raw, actor_id, operation_id, plan, step):
    try:
        approved = URLSafeTimedSerializer(current_app.secret_key,
            salt='spear-top-off-approval-v1').loads(raw or '', max_age=1200)
        return approved == [actor_id, operation_id, plan.token, step.mission_id, step.truck_id]
    except BadSignature:
        return False


def effective_spear_settings(settings):
    processing = not has_app_context() or current_app.config["SPEAR_PROCESSING_ENABLED"]
    if settings is None:
        return SpearSettings(recommendations_enabled=processing)
    return SpearSettings(
        recommendations_enabled=processing and bool(settings.spear_recommendations_enabled),
        automation_enabled=processing and bool(settings.spear_automation_enabled),
        learning_capture_enabled=processing and bool(
            getattr(settings, "spear_learning_capture_enabled", False)
        ),
        live_calibration_mode=(
            "apply" if processing and getattr(settings, "spear_live_calibration_mode", None) == "apply"
            else "observe"
        ),
        minimum_truck_reserve_gallons=int(
            settings.spear_minimum_truck_reserve_gallons or 500
        ),
        do_not_top_off_above_percent=int(
            settings.spear_do_not_top_off_above_percent or 70
        ),
        truck_minutes_per_ramp_move=Decimal(
            settings.spear_truck_minutes_per_ramp_move if settings.spear_truck_minutes_per_ramp_move is not None else 2
        ),
        fueler_begins_at=_ramp(settings.spear_fueler_begins_at),
        truck_begins_at=_ramp(settings.spear_truck_begins_at),
        truck_after_top_off="Remote",
        incoming_early_staging_minutes=int(
            settings.spear_incoming_early_staging_minutes if settings.spear_incoming_early_staging_minutes is not None else 15
        ),
        recalculation_interval_minutes=int(
            settings.spear_recalculation_interval_minutes or 2
        ),
        automation_stability_delay_seconds=int(
            settings.spear_automation_stability_delay_seconds or 5
        ),
        priority_order=_priority_order(settings.spear_priority_order_json),
        whole_sort_mode='active' if getattr(settings, 'spear_whole_sort_mode', None) == 'active' else 'shadow',
        top_off_roundtrip_minutes=int(getattr(settings, 'spear_top_off_roundtrip_minutes', None) or 40),
        use_learned_top_off=bool(getattr(settings, 'spear_use_learned_top_off', False)),
    )


def save_spear_settings(gateway, user, form):
    requested_learning_capture = _form_bool(form, "learning_capture_enabled")
    if requested_learning_capture:
        require_learning_vault()
    settings = NeoScorpionSettings.query.filter_by(gateway_id=gateway.id).with_for_update().first()
    if settings is None:
        settings = NeoScorpionSettings(gateway_id=gateway.id)
        db.session.add(settings)
        db.session.flush()

    previous_automation = bool(settings.spear_automation_enabled)
    calibration_mode = form.get(
        "live_calibration_mode", effective_spear_settings(settings).live_calibration_mode
    )
    if calibration_mode not in ("observe", "apply"):
        raise FormFieldError("live_calibration_mode", "Live Calibration Mode must be OBSERVE or APPLY.")
    enabled = _form_bool(form, "recommendations_enabled")
    automation = _form_bool(form, "automation_enabled")
    learning_capture = requested_learning_capture
    if automation and not enabled:
        raise FormFieldError("automation_enabled", "Enable SPEAR Recommendations before enabling Automation.")
    values = {
        "spear_recommendations_enabled": enabled,
        "spear_automation_enabled": automation,
        "spear_learning_capture_enabled": learning_capture,
        "spear_live_calibration_mode": calibration_mode,
        "spear_minimum_truck_reserve_gallons": parse_form_field(
            form, "minimum_truck_reserve_gallons", _whole_number, "Minimum Truck Reserve Gallons", 0
        ),
        "spear_do_not_top_off_above_percent": parse_form_field(
            form, "do_not_top_off_above_percent", _whole_number, "Do Not Top Off Above", 1, 100
        ),
        "spear_truck_minutes_per_ramp_move": parse_form_field(
            form, "truck_minutes_per_ramp_move", _positive_decimal, "Truck Minutes Per Ramp Move"
        ),
        "spear_fueler_begins_at": parse_form_field(form, "fueler_begins_at", _ramp),
        "spear_truck_begins_at": parse_form_field(form, "truck_begins_at", _ramp),
        "spear_truck_after_top_off": parse_form_field(form, "truck_after_top_off", _ramp),
        "spear_incoming_early_staging_minutes": parse_form_field(
            form, "incoming_early_staging_minutes", _whole_number, "Incoming Aircraft Early Staging", 0
        ),
        "spear_recalculation_interval_minutes": parse_form_field(
            form, "recalculation_interval_minutes", _whole_number, "Recalculation Interval", 1
        ),
        "spear_automation_stability_delay_seconds": parse_form_field(
            form, "automation_stability_delay_seconds", _whole_number, "Automation Stability Delay", 1
        ),
        "spear_priority_order_json": json.dumps(
            list(_priority_order(form.get("priority_order")))
        ),
    }
    if form.get('whole_sort_settings_present'):
        mode = form.get('whole_sort_mode', 'shadow')
        if mode not in ('shadow', 'active'):
            raise FormFieldError("whole_sort_mode", 'Whole-sort mode must be SHADOW or ACTIVE.')
        if mode == 'active' and effective_spear_settings(settings).whole_sort_mode != 'active':
            from app.services.neoscorpion_spear_optimizer import validate_activation
            validate_activation(gateway, user)
        values.update(spear_whole_sort_mode=mode,
            spear_top_off_roundtrip_minutes=parse_form_field(
                form, 'top_off_roundtrip_minutes', _whole_number, 'Manual TOP OFF Roundtrip Minutes', 1, 1440),
            spear_use_learned_top_off=_form_bool(form, 'use_learned_top_off'))
    values['spear_truck_after_top_off'] = 'Remote'
    changed = False
    for field, value in values.items():
        if getattr(settings, field) != value:
            setattr(settings, field, value)
            changed = True
    if changed:
        settings.updated_by_user_id = getattr(user, "id", None)
        db.session.flush()
    return SpearSettingsSaveResult(
        changed=changed,
        automation_just_enabled=automation and not previous_automation,
    )


def build_spear_plan(
    rows,
    *,
    operation,
    planning_settings,
    spear_settings,
    nightly_fuelers,
    nightly_trucks,
    now_utc,
    calibrations=None,
    on_break_fueler_ids=(),
    on_deice_fueler_ids=(),
):
    """Plan the remaining sort from already-bounded canonical dispatch data."""
    now_utc = _utc_naive(now_utc) or datetime.utcnow()
    on_break_fueler_ids = frozenset(on_break_fueler_ids)
    on_deice_fueler_ids = frozenset(on_deice_fueler_ids)
    rows = tuple(rows)
    if not spear_settings.recommendations_enabled:
        return _plan((), {}, {}, status_text="SPEAR: RECOMMENDATIONS OFF")

    planning_settings = calibrated_planning_settings(
        planning_settings, calibrations or {}, mode=spear_settings.live_calibration_mode
    )

    fuelers = {
        item.id: item for item in sorted(nightly_fuelers, key=_fueler_sort_key)
    }
    fueler_state = {
        identifier: _ResourceState(now_utc, spear_settings.fueler_begins_at)
        for identifier in fuelers
    }
    truck_rows = {
        item["truck"].id: item
        for item in nightly_trucks
        if item.get("truck") is not None and item.get("selection") is not None
    }
    inventory_bases=next((r['inventory_projection_bases'] for r in rows if 'inventory_projection_bases' in r),{})
    usable_trucks = {
        identifier: item
        for identifier, item in truck_rows.items()
        if item["selection"].status == "available"
        and item["truck"].is_active
        and not item["truck"].is_out_of_service
        and item["truck"].capacity_gallons is not None
        and inventory_bases.get(identifier,item["selection"].current_gallons) is not None
        and (getattr(item["selection"], "inventory_verified", True) or
            getattr(item['selection'],'inventory_pending_epoch',None) is not None
            and item['selection'].inventory_pending_epoch==item['selection'].inventory_epoch)
    }
    truck_state = {
        identifier: _ResourceState(now_utc, spear_settings.truck_begins_at)
        for identifier in usable_trucks
    }
    truck_gallons = {
        identifier: int(inventory_bases.get(identifier,item["selection"].current_gallons))
        for identifier, item in usable_trucks.items()
    }
    _adopt_completed_locations(rows, fueler_state, truck_state)
    initial_fueler_state = {identifier: replace(state) for identifier, state in fueler_state.items()}
    initial_truck_state = {identifier: replace(state) for identifier, state in truck_state.items()}
    # Availability now is independent of departure order, readiness or predicted
    # finish. Partial assignments and holds reserve their resources too. Reuse
    # follows the same recorded release boundary as Dispatch's calendars.
    occupied_fuelers, occupied_trucks = _current_resource_owners(rows)

    steps = []
    risks = {}
    unavailable = {}
    waiting_for_data = {}
    readiness = {}
    ordered_rows = sorted(
        (row for row in rows if not row.get("administratively_complete")),
        key=lambda row: (
            _datetime_sort_key(_departure_at(row)),
            row["mission"].id,
        ),
    )
    for row in ordered_rows:
        mission = row["mission"]
        mission_id = mission.id
        demand = _decimal_or_none(row.get("planning_demand_gallons"))
        ramp = _parking_ramp(row.get("parking_position"))
        timing = _spear_timing(row, operation, planning_settings)
        readiness_reasons = _readiness_reasons(
            row,
            spear_settings=spear_settings,
            now_utc=now_utc,
        )
        readiness[mission_id] = readiness_reasons
        if readiness_reasons:
            waiting_for_data[mission_id] = " · ".join(
                SPEAR_READINESS_REASON_LABELS[reason]
                for reason in readiness_reasons
            )
            continue

        if ramp is None:
            unavailable[mission_id] = "PARKING RAMP NOT MAPPED — travel cannot be planned safely"
            continue

        assignment = row.get("assignment")
        if assignment is not None and _assignment_finished(assignment, row.get("fuel_work_state")):
            # Recorded release must not reserve resources again or trigger a
            # replacement recommendation while awaiting dispatcher completion.
            continue
        assigned_fueler = getattr(assignment, "assigned_fueler_user_id", None)
        assigned_truck = getattr(assignment, "assigned_truck_id", None)
        fueler_valid = assigned_fueler in fuelers
        truck_valid = assigned_truck in usable_trucks
        locked = bool(
            assignment
            and assigned_fueler is not None
            and assigned_truck is not None
            and fueler_valid
            and truck_valid
            and getattr(assignment, "operational_status", "active") == "active"
        )
        if locked:
            start, finish = _schedule_pair(
                ramp,
                timing,
                fueler_state[assigned_fueler],
                truck_state[assigned_truck],
                spear_settings,
                staging_allowed_at_utc=_staging_allowed_at(
                    row, spear_settings, now_utc
                ),
            )
            if row.get('resource_timing') is not None and row.get('physical_off_forecast') is not None:
                start=row['physical_off_forecast'].get('physical_start')
                finish=row['physical_off_forecast']['likely']
            elif row.get("fueling_on_trusted") and row.get("fueling_effective_on_utc"):
                start = row["fueling_effective_on_utc"]
                finish = active_fueling_finish(row, operation, planning_settings)
            risk = _risk(finish, _departure_at(row))
            risks[mission_id] = risk
            _advance_resources(
                fueler_state[assigned_fueler], truck_state[assigned_truck], ramp, finish, finishing_minutes=timing.finishing_minutes
            )
            _apply_demand(truck_gallons, assigned_truck, _decimal_or_none(row.get('inventory_demand_gallons',demand)))
            continue

        fueler_ids = tuple(identifier for identifier in
            ((assigned_fueler,) if fueler_valid else () if assigned_fueler is not None and assigned_truck is None else tuple(fuelers))
            if not occupied_fuelers.get(identifier, set()) - {mission_id}
            and identifier not in on_deice_fueler_ids
            and (identifier not in on_break_fueler_ids or identifier == assigned_fueler))
        truck_ids = tuple(identifier for identifier in
            ((assigned_truck,) if truck_valid else () if assigned_truck is not None and assigned_fueler is None else tuple(usable_trucks))
            if not occupied_trucks.get(identifier, set()) - {mission_id})
        candidates = []
        top_off_candidates = []
        for fueler_id in fueler_ids:
            for truck_id in truck_ids:
                truck = usable_trucks[truck_id]["truck"]
                remaining = truck_gallons[truck_id]
                capacity = int(truck.capacity_gallons)
                feasible, projected = (
                    (True, remaining)
                    if demand is None
                    else _fuel_feasibility(remaining, capacity, demand)
                )
                if (
                    demand is not None
                    and demand > 0
                    and capacity >= int(demand) + spear_settings.minimum_truck_reserve_gallons
                    and remaining - int(demand) < spear_settings.minimum_truck_reserve_gallons
                ):
                    percent = int(remaining * 100 / capacity) if capacity else 100
                    top_off_candidates.append(
                        (percent > spear_settings.do_not_top_off_above_percent, percent, str(truck.truck_number), truck_id)
                    )
                if not feasible:
                    continue
                start, finish = _schedule_pair(
                    ramp,
                    timing,
                    fueler_state[fueler_id],
                    truck_state[truck_id],
                    spear_settings,
                    staging_allowed_at_utc=_staging_allowed_at(
                        row, spear_settings, now_utc
                    ),
                )
                risk = _risk(finish, _departure_at(row))
                travel = _travel_minutes(
                    truck_state[truck_id].ramp,
                    ramp,
                    spear_settings.truck_minutes_per_ramp_move,
                )
                reserve_short = (
                    demand is not None
                    and demand > 0
                    and projected < spear_settings.minimum_truck_reserve_gallons
                )
                score = _candidate_score(
                    spear_settings.priority_order,
                    risk=risk,
                    reserve_short=reserve_short,
                    travel=travel,
                    workload=fueler_state[fueler_id].workload + truck_state[truck_id].workload,
                    fueler_id=fueler_id,
                    truck_id=truck_id,
                )
                candidates.append(
                    {
                        # Preserve priority scoring within each availability
                        # tier; genuinely unassigned resources come first.
                        "score": (int(fueler_state[fueler_id].workload > 0)
                                  + int(truck_state[truck_id].workload > 0), *score),
                        "fueler_id": fueler_id,
                        "truck_id": truck_id,
                        "start": start,
                        "finish": finish,
                        "risk": risk,
                        "projected": projected,
                        "travel_minutes": travel,
                        "fueler_travel_minutes": _travel_minutes(fueler_state[fueler_id].ramp,
                            ramp, spear_settings.truck_minutes_per_ramp_move) / 2,
                        "truck_gallons_before": remaining,
                        "truck_location": _location_provenance(truck_state[truck_id]),
                        "fueler_location": _location_provenance(fueler_state[fueler_id]),
                    }
                )

        if top_off_candidates and all(
            candidate["projected"] < spear_settings.minimum_truck_reserve_gallons
            for candidate in candidates
        ):
            _above, _percent, _number, truck_id = min(top_off_candidates)
            truck = usable_trucks[truck_id]["truck"]
            steps.append(
                SpearPlanStep(
                    "top_off", mission_id, mission.flight_number or "-", ramp,
                    truck_id, str(truck.truck_number), None, "", None, None,
                    "AT RISK", "Protect reserve before future assignment", automatic_eligible=False,
                    truck_location_provenance=_location_provenance(
                        truck_state[truck_id]
                    ),
                    explanation=_top_off_explanation(
                        row=row,
                        truck=truck,
                        current_gallons=truck_gallons[truck_id],
                        demand=demand,
                        settings=spear_settings,
                    ),
                )
            )
            risks[mission_id] = "AT RISK"
            continue
        if not candidates:
            unavailable[mission_id] = (
                "NO AVAILABLE FUELER — active assignment" if not fueler_ids and fuelers else
                "NO ELIGIBLE FUELER" if not fueler_ids else
                "NO AVAILABLE TRUCK — active assignment" if not truck_ids and usable_trucks else
                ("NO ELIGIBLE TRUCK — gallons unverified" if _unverified_available_trucks(truck_rows.values())
                 else "NO ELIGIBLE TRUCK") if not truck_ids else
                "NO FEASIBLE RESOURCE — truck fuel / capacity constraints"
            )
            continue

        ranked_candidates = sorted(candidates, key=lambda candidate: candidate["score"])
        selected = ranked_candidates[0]
        fueler_id = selected["fueler_id"]
        truck_id = selected["truck_id"]
        start = selected["start"]
        finish = selected["finish"]
        risk = selected["risk"]
        projected = selected["projected"]
        fueler = fuelers[fueler_id]
        truck = usable_trucks[truck_id]["truck"]
        staging_allowed_at = _staging_allowed_at(row, spear_settings, now_utc)
        invalid_sent_resource = bool(
            assignment
            and ((assigned_fueler is not None and not fueler_valid) or (assigned_truck is not None and not truck_valid))
        )
        requires_resource_release = bool(fueler_state[fueler_id].workload or truck_state[truck_id].workload)
        steps.append(
            SpearPlanStep(
                "assign", mission_id, mission.flight_number or "-", ramp,
                truck_id, str(truck.truck_number), fueler_id,
                getattr(fueler, "display_name", None) or getattr(fueler, "full_name", None) or str(fueler_id),
                start, finish, risk,
                "Future plan — resource release required" if requires_resource_release else
                "Replace invalid sent resource" if invalid_sent_resource else "Minimum-delay deterministic assignment",
                automatic_eligible=(
                    demand is not None
                    and timing is not None
                    and timing.total_duration_minutes is not None
                    and _departure_at(row) is not None
                    and not invalid_sent_resource
                    and not bool(row.get("work_has_begun"))
                    and fueler_state[fueler_id].workload == 0
                    and truck_state[truck_id].workload == 0
                    and now_utc >= staging_allowed_at
                ),
                truck_location_provenance=_location_provenance(
                    truck_state[truck_id]
                ),
                fueler_location_provenance=_location_provenance(
                    fueler_state[fueler_id]
                ),
                explanation=_assignment_explanation(
                    row=row,
                    timing=timing,
                    selected=selected,
                    ranked_candidates=ranked_candidates,
                    fuelers=fuelers,
                    trucks=usable_trucks,
                    truck_rows=truck_rows,
                    settings=spear_settings,
                    staging_allowed_at_utc=staging_allowed_at,
                    calibrations=calibrations or {},
                ),
                requires_resource_release=requires_resource_release,
            )
        )
        risks[mission_id] = risk
        _advance_resources(fueler_state[fueler_id], truck_state[truck_id], ramp, finish, finishing_minutes=timing.finishing_minutes)
        truck_gallons[truck_id] = projected

    occupied_truck_next = _occupied_truck_recommendations(
        rows, steps=steps, operation=operation, planning_settings=planning_settings,
        spear_settings=spear_settings, fuelers=fuelers, usable_trucks=usable_trucks,
        on_break_fueler_ids=on_break_fueler_ids | on_deice_fueler_ids,
        fueler_state=initial_fueler_state, truck_state=initial_truck_state,
        occupied_fuelers=occupied_fuelers, occupied_trucks=occupied_trucks,
        now_utc=now_utc,
    )
    return _plan(
        tuple(steps),
        risks,
        unavailable,
        waiting_for_data=waiting_for_data,
        relevant_count=len(ordered_rows),
        readiness_by_mission_id=readiness,
        live_calibration_mode=spear_settings.live_calibration_mode,
        occupied_truck_next=occupied_truck_next,
    )


def record_spear_execution(operation, step, user, *, automatic, assignment_id=None):
    payload = asdict(step)
    for key in ("projected_start_at_utc", "projected_complete_at_utc"):
        value = payload.get(key)
        payload[key] = value.isoformat() if value else None
    entry = NeoScorpionSpearAuditEntry(
        sort_date_operation_id=operation.id,
        sort_date_mission_id=step.mission_id,
        fuel_assignment_id=assignment_id,
        action_type=step.action_type,
        execution_mode="automatic" if automatic else "dispatcher_approved",
        reason=step.reason,
        fuel_truck_id=step.truck_id,
        fueler_user_id=step.fueler_id,
        projected_start_at_utc=step.projected_start_at_utc,
        projected_complete_at_utc=step.projected_complete_at_utc,
        risk_classification=step.risk.lower().replace(" ", "_"),
        recommendation_json=json.dumps(payload, sort_keys=True),
        executed_by_user_id=getattr(user, "id", None),
    )
    db.session.add(entry)
    db.session.flush()
    return entry


def record_spear_completion(operation, assignment, user):
    """Identify an automatic canonical COMPLETE as a SPEAR action."""
    entry = NeoScorpionSpearAuditEntry(
        sort_date_operation_id=operation.id,
        sort_date_mission_id=assignment.sort_date_mission_id,
        fuel_assignment_id=assignment.id,
        action_type="complete",
        execution_mode="automatic",
        reason="Fueler marked OFF with valid completed fuel data",
        fuel_truck_id=assignment.assigned_truck_id,
        fueler_user_id=assignment.assigned_fueler_user_id,
        risk_classification=None,
        recommendation_json="{}",
        executed_by_user_id=getattr(user, "id", None),
    )
    db.session.add(entry)
    db.session.flush()
    return entry


def priority_rows(settings):
    labels = dict(SPEAR_PRIORITY_DEFINITIONS)
    return tuple((key, labels[key]) for key in settings.priority_order)


def _occupied_truck_recommendations(
    rows, *, steps, operation, planning_settings, spear_settings, fuelers,
    usable_trucks, fueler_state, truck_state, occupied_fuelers,
    occupied_trucks, now_utc, on_break_fueler_ids=(),
):
    """Forecast one non-executable next job per occupied truck from this sort."""
    result = {
        truck_id: SpearTruckNext(None, "NEXT PENDING · CURRENT WORK")
        for truck_id in occupied_trucks
    }
    if not result:
        return result

    rows_by_mission = {row["mission"].id: row for row in rows}
    forecast_fuelers = {}
    forecast_trucks = {}
    gallons_after_current = {}
    for truck_id, owners in occupied_trucks.items():
        if len(owners) != 1 or truck_id not in usable_trucks:
            continue
        row = rows_by_mission.get(next(iter(owners)))
        assignment = row.get("assignment") if row else None
        fueler_id = getattr(assignment, "assigned_fueler_user_id", None)
        if (
            assignment is None or fueler_id not in fuelers
            or occupied_fuelers.get(fueler_id) != owners
            or getattr(assignment, "operational_status", "active") != "active"
            or not row.get("parking_valid")
        ):
            continue
        ramp = _parking_ramp(row.get("parking_position"))
        timing = _spear_timing(row, operation, planning_settings)
        demand = _decimal_or_none(row.get("planning_demand_gallons"))
        if ramp is None or timing.total_duration_minutes is None or demand is None:
            continue
        truck = usable_trucks[truck_id]["truck"]
        # The same canonical reservations used by the executable planner apply
        # to advisory NEXT. Raw readings can include fuel already committed to
        # OFF/retained visits; do not spend it twice or reserve it twice.
        inventory_bases = row.get('inventory_projection_bases', {})
        current_gallons = inventory_bases.get(truck_id, usable_trucks[truck_id]['selection'].current_gallons)
        inventory_demand = _decimal_or_none(row.get('inventory_demand_gallons', demand))
        if current_gallons is None or inventory_demand is None:
            continue
        feasible, remaining = _fuel_feasibility(int(current_gallons), int(truck.capacity_gallons), inventory_demand)
        if not feasible:
            continue
        work = row.get("fuel_work_state")
        if getattr(work, "manual_on_at_utc", None) is not None or getattr(work, "on_at_utc", None) is not None:
            finish = active_fueling_finish(row, operation, planning_settings)
        elif row.get("work_has_begun"):
            finish = None
        else:
            _, finish = _schedule_pair(
                ramp, timing, fueler_state[fueler_id], truck_state[truck_id],
                spear_settings, staging_allowed_at_utc=_staging_allowed_at(
                    row, spear_settings, now_utc,
                ),
            )
        # A forecast that has already elapsed while the job is still open is
        # not release evidence. Wait for the canonical OFF/complete transition.
        if finish is None or finish <= now_utc:
            continue
        forecast_fuelers[fueler_id] = replace(fueler_state[fueler_id])
        forecast_trucks[truck_id] = replace(truck_state[truck_id])
        _advance_resources(forecast_fuelers[fueler_id], forecast_trucks[truck_id], ramp, finish, finishing_minutes=timing.finishing_minutes)
        gallons_after_current[truck_id] = remaining

    planned_missions = {step.mission_id for step in steps}
    planned_fuelers = {step.fueler_id for step in steps if step.fueler_id is not None}
    current_missions = {owner for owners in occupied_trucks.values() for owner in owners}
    eligible_rows = []
    pending_data = False
    for row in rows:
        mission_id = row["mission"].id
        assignment = row.get("assignment")
        if (
            row.get("administratively_complete") or mission_id in planned_missions
            or mission_id in current_missions
            or row.get("work_has_begun")
            or (assignment and (assignment.assigned_truck_id or assignment.assigned_fueler_user_id))
        ):
            continue
        timing = _spear_timing(row, operation, planning_settings)
        departure = _departure_at(row)
        demand = _decimal_or_none(row.get("planning_demand_gallons"))
        ramp = _parking_ramp(row.get("parking_position")) if row.get("parking_valid") else None
        if (
            _readiness_reasons(row, spear_settings=spear_settings, now_utc=now_utc)
            or ramp is None or departure is None or demand is None
            or timing.total_duration_minutes is None
        ):
            pending_data = True
            continue
        eligible_rows.append((row, timing, departure, demand, ramp))

    candidates = []
    fuel_short = set()
    for truck_id, truck in usable_trucks.items():
        if truck_id not in forecast_trucks:
            continue
        state = forecast_trucks[truck_id]
        for row, timing, departure, demand, ramp in eligible_rows:
            feasible, projected = _fuel_feasibility(
                gallons_after_current[truck_id], int(truck["truck"].capacity_gallons), demand,
            )
            if not feasible or projected < spear_settings.minimum_truck_reserve_gallons:
                fuel_short.add(truck_id)
                continue
            for fueler_id in fuelers:
                if fueler_id in planned_fuelers or fueler_id in on_break_fueler_ids:
                    continue
                if fueler_id in occupied_fuelers:
                    fueler = forecast_fuelers.get(fueler_id)
                    if fueler is None:
                        continue
                else:
                    fueler = fueler_state[fueler_id]
                start, finish = _schedule_pair(
                    ramp, timing, fueler, state, spear_settings,
                    staging_allowed_at_utc=_staging_allowed_at(row, spear_settings, now_utc),
                )
                risk = _risk(finish, departure)
                travel = _travel_minutes(state.ramp, ramp, spear_settings.truck_minutes_per_ramp_move)
                score = _candidate_score(
                    spear_settings.priority_order, risk=risk, reserve_short=False,
                    travel=travel, workload=fueler.workload + state.workload,
                    fueler_id=fueler_id, truck_id=truck_id,
                )
                candidates.append((departure, score, row, truck_id, fueler_id, start, finish, risk))

    claimed_missions = set(planned_missions)
    claimed_fuelers = set(planned_fuelers)
    for _departure, _score, row, truck_id, fueler_id, start, finish, risk in sorted(
        candidates, key=lambda item: (item[0], item[1], item[2]["mission"].id),
    ):
        mission = row["mission"]
        if (
            result[truck_id].step is not None or mission.id in claimed_missions
            or fueler_id in claimed_fuelers
        ):
            continue
        fueler = fuelers[fueler_id]
        truck = usable_trucks[truck_id]["truck"]
        result[truck_id] = SpearTruckNext(
            SpearPlanStep(
                "assign", mission.id, mission.flight_number or "-",
                _parking_ramp(row.get("parking_position")), truck_id,
                str(truck.truck_number), fueler_id, _fueler_name(fueler),
                start, finish, risk, "Future plan — current assignment release required",
                automatic_eligible=False, requires_resource_release=True,
            ),
            "NEXT AFTER CURRENT",
        )
        claimed_missions.add(mission.id)
        claimed_fuelers.add(fueler_id)

    for truck_id in forecast_trucks:
        if result[truck_id].step is None:
            result[truck_id] = SpearTruckNext(
                None,
                "NEXT PENDING · FUEL / CAPACITY" if truck_id in fuel_short else
                "NEXT PENDING · MISSION DATA" if pending_data else
                "NO NEXT MISSION" if not eligible_rows else "NEXT UNAVAILABLE",
            )
    return result


def _plan(
    steps,
    risks,
    unavailable,
    status_text=None,
    *,
    waiting_for_data=None,
    relevant_count=None,
    readiness_by_mission_id=None,
    live_calibration_mode="observe",
    occupied_truck_next=None,
):
    waiting_for_data = dict(waiting_for_data or {})
    covered = sum(value == "COVERED" for value in risks.values())
    at_risk = sum(value == "AT RISK" for value in risks.values())
    late = sum(value == "LATE" for value in risks.values())
    unplanned = len(unavailable)
    waiting_count = len(waiting_for_data)
    timing_unknown = sum(value == "TIMING UNKNOWN" for value in risks.values())
    evaluated = len(risks) + unplanned
    if status_text is None:
        if covered and not late and not at_risk and not timing_unknown and not waiting_count and not unplanned:
            status_text = "SPEAR: ALL LOADS COVERED"
        else:
            status_parts = []
            if late:
                status_parts.append(f"{late} LATE")
            if covered:
                status_parts.append(f"{covered} COVERED")
            if at_risk:
                status_parts.append(f"{at_risk} AT RISK")
            if timing_unknown:
                status_parts.append(f"{timing_unknown} TIMING UNKNOWN")
            if waiting_count:
                status_parts.append(f"{waiting_count} WAITING FOR DATA")
            if unplanned:
                status_parts.append(f"{unplanned} NO FEASIBLE RESOURCE")
            status_text = (
                "SPEAR: " + " · ".join(status_parts)
                if status_parts
                else "SPEAR: NO REMAINING LOADS"
            )
    token_payload = [
        (
            step.action_type, step.mission_id, step.truck_id, step.fueler_id,
            step.risk, step.requires_resource_release,
        )
        for step in steps
    ]
    token = hashlib.sha256(json.dumps(
        {"steps": token_payload, "live_calibration_mode": live_calibration_mode},
        sort_keys=True,
    ).encode()).hexdigest()[:24]
    return SpearPlan(
        tuple(steps), dict(risks), dict(unavailable), covered, at_risk, late,
        unplanned, status_text, token, waiting_for_data, evaluated,
        waiting_count,
        relevant_count if relevant_count is not None else evaluated + waiting_count,
        dict(readiness_by_mission_id or {}),
        timing_unknown,
        dict(occupied_truck_next or {}),
    )


def _readiness_reasons(row, *, spear_settings, now_utc):
    """Return only the canonical basic SPEAR readiness gate."""
    reasons = []
    mission = row["mission"]
    cycle_type = str(row.get("cycle_type") or "fuel").lower()

    if cycle_type != "defuel":
        required_fuel_lbs = row.get(
            "required_fuel_lbs",
            getattr(mission, "planned_fuel_load", None),
        )
        if required_fuel_lbs is None:
            reasons.append("required_fuel")
        if (
            row.get("measured_inbound_fuel_lbs") is None
            and row.get("inbound_fuel_lbs") is None
        ):
            reasons.append("inbound_fuel")

    if not row.get("parking_valid"):
        reasons.append("parking")

    arrival = row.get("arrival_mission")
    arrival_ready = aircraft_arrival_ready(row)
    if not arrival_ready and arrival is not None:
        actual_block_in = _utc_naive(
            getattr(arrival, "actual_block_in_datetime_utc", None)
        )
        if actual_block_in is not None:
            arrival_ready = True
        else:
            arrival_eta = _utc_naive(
                getattr(arrival, "eta_datetime_utc", None)
                or getattr(arrival, "planned_datetime_utc", None)
            )
            if arrival_eta is not None:
                staging_opens_at = arrival_eta - timedelta(
                    minutes=spear_settings.incoming_early_staging_minutes
                )
                arrival_ready = now_utc >= staging_opens_at
    if not arrival_ready:
        reasons.append("arrival_timing")

    return tuple(dict.fromkeys(reasons))


def _assignment_explanation(
    *,
    row,
    timing,
    selected,
    ranked_candidates,
    fuelers,
    trucks,
    truck_rows,
    settings,
    staging_allowed_at_utc,
    calibrations,
):
    mission = row["mission"]
    departure = _departure_at(row)
    alternatives = []
    for rank, candidate in enumerate(ranked_candidates[:3], start=1):
        truck = trucks[candidate["truck_id"]]["truck"]
        fueler = fuelers[candidate["fueler_id"]]
        alternatives.append(
            {
                "rank": rank,
                "fueler_id": candidate["fueler_id"],
                "truck_id": candidate["truck_id"],
                "truck_number": str(truck.truck_number),
                "fueler_name": _fueler_name(fueler),
                "complete": _display_time(candidate["finish"], mission),
                "risk": candidate["risk"],
                "reason": _candidate_explanation_reason(candidate, selected),
            }
        )
    return {
        "kind": "assignment",
        "mission_ramp": row.get("parking_position"),
        "departure": _display_time(departure, mission),
        "safe_completion_target": _display_time(
            departure - timedelta(minutes=20) if departure else None, mission
        ),
        "aircraft_ready": _display_time(timing.aircraft_ready_utc, mission),
        "aircraft_ready_source": (
            "Block-In" if timing.aircraft_ready_source == "actual_block_in" else
            "ETA + 5" if timing.aircraft_ready_source == "eta_plus_buffer" else "Unknown"
        ),
        "truck_travel_minutes": _minutes_display(selected["travel_minutes"]),
        "fueler_travel_minutes": _minutes_display(selected["fueler_travel_minutes"]),
        "setup_minutes": _minutes_display(timing.setup_minutes),
        "pump_minutes": _minutes_display(timing.pump_minutes),
        "finishing_minutes": _minutes_display(timing.finishing_minutes),
        "service_prediction_minutes": _minutes_display(getattr(timing,'physical_service_minutes',None)),
        "projected_completion": _display_time(selected["finish"], mission),
        "risk": selected["risk"],
        "truck_gallons_before": int(selected["truck_gallons_before"]),
        "estimated_gallons": (
            int(abs(timing.planning_demand_gallons))
            if timing.planning_demand_gallons is not None
            else "unknown"
        ),
        "truck_gallons_after": int(selected["projected"]),
        "reserve_gallons": settings.minimum_truck_reserve_gallons,
        "truck_location": selected["truck_location"],
        "fueler_location": selected["fueler_location"],
        "early_staging_available": bool(
            timing.aircraft_ready_utc
            and staging_allowed_at_utc < timing.aircraft_ready_utc
        ),
        "alternatives": alternatives,
        "hard_constraint_notes": _truck_constraint_notes(truck_rows) + (
            ("Fuel demand unavailable: truck fuel feasibility is unverified",)
            if timing.planning_demand_gallons is None
            else ()
        ),
        "live_calibration_mode": settings.live_calibration_mode,
        "live_calibration": _live_calibration_notes(
            calibrations, row.get("detailed_aircraft_type"), settings.live_calibration_mode
        ),
    }


def _live_calibration_notes(calibrations, aircraft_type, mode):
    """Presentation metadata comes from the same calibration objects as planning."""
    notes = []
    for metric, scope in (
        ("setup_minutes", aircraft_type),
        ("finishing_minutes", aircraft_type),
        ("pump_rate", aircraft_type),
        ("service_ratio", aircraft_type),
        ("preparation_minutes", aircraft_type),
        ("actual_wrapup_minutes", aircraft_type),
        ("truck_travel_minutes", aircraft_type),
        ("fueler_travel_minutes", aircraft_type),
    ):
        item = calibrations.get((metric, scope))
        if item is not None:
            notes.append({
                "metric": metric.replace("_", " ").title(),
                "scope": scope,
                "configured": _calibration_value_display(item.configured, metric),
                "observed": _calibration_value_display(item.observed, metric),
                "candidate": _calibration_value_display(item.effective, metric),
                "using": _calibration_value_display(item.recommendation_using(mode), metric),
                "mode": mode.upper(),
                "samples": item.samples,
                "excluded_samples": item.excluded_samples,
                "confidence": item.confidence,
                "reason": getattr(item,'explanation',''),
            })
    return notes


def _calibration_value_display(value, metric):
    if metric == 'service_ratio':
        return f'{float(value):g}× service' if value is not None else '-'
    if metric == "pump_rate":
        return f"{float(value):g} gal/min" if value is not None else "-"
    return _minutes_display(value)


def _top_off_explanation(*, row, truck, current_gallons, demand, settings):
    capacity = int(truck.capacity_gallons or 0)
    return {
        "kind": "top_off",
        "current_gallons": int(current_gallons),
        "capacity_gallons": capacity,
        "current_percent": int(current_gallons * 100 / capacity) if capacity else None,
        "estimated_gallons": int(abs(demand)),
        "reserve_gallons": settings.minimum_truck_reserve_gallons,
        "return_location": settings.truck_after_top_off,
        "protected_mission": row["mission"].flight_number or "-",
        "reason": "Reserve would fall below the configured minimum.",
    }


def _candidate_explanation_reason(candidate, selected):
    if candidate is selected:
        return "Selected: best deterministic priority result"
    if candidate["risk"] != selected["risk"]:
        return f"{candidate['risk']}: worse completion risk"
    if candidate["finish"] is None or selected["finish"] is None:
        return "Timing incomplete; ranked by deterministic resource priorities"
    minutes_later = int(
        (candidate["finish"] - selected["finish"]).total_seconds() / 60
    )
    if minutes_later > 0:
        return f"{minutes_later} min later projected completion"
    if candidate["travel_minutes"] > selected["travel_minutes"]:
        return "Longer travel"
    return "Lower deterministic priority after workload and travel"


def _unverified_available_trucks(truck_rows):
    """Inventory uncertainty is not a physical serviceability restriction."""
    return any(item.get("truck") and item.get("selection")
        and item["truck"].is_active and not item["truck"].is_out_of_service
        and item["selection"].status == "available"
        and (item["selection"].current_gallons is None
             or not getattr(item["selection"], "inventory_verified", True))
        for item in truck_rows)


def _truck_constraint_notes(truck_rows):
    notes = []
    for item in truck_rows.values():
        truck = item["truck"]
        selection = item["selection"]
        number = str(getattr(truck, "truck_number", "-"))
        if getattr(selection, "status", None) != "available":
            notes.append(f"Truck {number}: unavailable hard constraint")
        elif getattr(truck, "capacity_gallons", None) is None:
            notes.append(f"Truck {number}: capacity missing hard constraint")
        elif getattr(selection, "current_gallons", None) is None:
            notes.append(f"Truck {number}: current gallons missing hard constraint")
        elif not getattr(selection, "inventory_verified", True):
            notes.append(f"Truck {number}: gallons unverified; physically available")
    return tuple(notes[:3])


def _fueler_name(fueler):
    return (
        getattr(fueler, "display_name", None)
        or getattr(fueler, "full_name", None)
        or str(getattr(fueler, "id", "-"))
    )


def _display_time(value, mission):
    return format_local_hhmm(value, getattr(mission, "timezone", None)) if value else "-"


def _minutes_display(value):
    return f"{float(value):g} min" if value is not None else "-"


def _spear_timing(row, operation, planning_settings):
    mission = row["mission"]
    arrival = row.get("arrival_mission")
    if arrival is None:
        return _unknown_spear_timing(row)

    actual_block_in = _utc_naive(
        getattr(arrival, "actual_block_in_datetime_utc", None)
    )
    arrival_eta = _utc_naive(
        getattr(arrival, "eta_datetime_utc", None)
        or getattr(arrival, "planned_datetime_utc", None)
    )
    if actual_block_in is None and arrival_eta is None:
        return _unknown_spear_timing(row)

    departure = _departure_at(row)
    timing_mission = SimpleNamespace(
        actual_block_in_datetime_utc=actual_block_in,
        eta_datetime_utc=arrival_eta,
        planned_datetime_utc=departure,
    )
    spear_planning_settings = SimpleNamespace(
        setup_minutes=planning_settings.setup_minutes,
        finishing_minutes=planning_settings.finishing_minutes,
        eta_safety_buffer_minutes=Decimal("5"),
        pump_rate_for=planning_settings.pump_rate_for,
        setup_for=getattr(
            planning_settings,
            "setup_for",
            lambda _type: planning_settings.setup_minutes,
        ),
        finishing_for=getattr(
            planning_settings,
            "finishing_for",
            lambda _type: planning_settings.finishing_minutes,
        ),
        is_complete_for=lambda aircraft_type: (
            planning_settings.setup_minutes is not None
            and planning_settings.finishing_minutes is not None
            and planning_settings.pump_rate_for(aircraft_type) is not None
        ),
    )
    timing = assignment_mission_timing(
        mission=timing_mission,
        operation=SimpleNamespace(window_minutes=0),
        aircraft_type=row.get("detailed_aircraft_type"),
        planning_demand_gallons=row.get("planning_demand_gallons"),
        planning_settings=spear_planning_settings,
    )
    if timing.available:
        factor = getattr(planning_settings,'service_factor_for',lambda _:Decimal(1))(row.get('detailed_aircraft_type'))
        if row.get('cycle_type')=='defuel':factor=Decimal(1)
        return SimpleNamespace(**asdict(timing),physical_service_minutes=(timing.setup_minutes+timing.pump_minutes)*factor)

    aircraft_ready_utc = (
        actual_block_in
        if actual_block_in is not None
        else arrival_eta + timedelta(minutes=5)
    )
    aircraft_ready_source = (
        "actual_block_in" if actual_block_in is not None else "eta_plus_buffer"
    )
    demand = _decimal_or_none(row.get("planning_demand_gallons"))
    setup_minutes = _decimal_or_none(timing.setup_minutes)
    finishing_minutes = _decimal_or_none(timing.finishing_minutes)
    pump_rate = _decimal_or_none(timing.pump_rate_gallons_per_minute)
    pump_minutes = (
        abs(demand) / pump_rate
        if demand is not None and pump_rate is not None and pump_rate > 0
        else None
    )
    total_duration_minutes = (
        setup_minutes + pump_minutes + finishing_minutes
        if setup_minutes is not None
        and pump_minutes is not None
        and finishing_minutes is not None
        else None
    )
    return SimpleNamespace(
        available=total_duration_minutes is not None,
        aircraft_type=row.get("detailed_aircraft_type"),
        planning_demand_gallons=demand,
        setup_minutes=setup_minutes,
        pump_rate_gallons_per_minute=pump_rate,
        pump_minutes=pump_minutes,
        finishing_minutes=finishing_minutes,
        total_duration_minutes=total_duration_minutes,
        physical_service_minutes=((setup_minutes+pump_minutes)*(Decimal(1) if row.get('cycle_type')=='defuel' else
            getattr(planning_settings,'service_factor_for',lambda _:Decimal(1))(row.get('detailed_aircraft_type')))
            if total_duration_minutes is not None else None),
        aircraft_ready_utc=aircraft_ready_utc,
        aircraft_ready_source=aircraft_ready_source,
        fuel_complete_deadline_utc=None,
        earliest_possible_finish_utc=(
            aircraft_ready_utc
            + timedelta(minutes=float(total_duration_minutes))
            if total_duration_minutes is not None
            else None
        ),
        deadline_feasible=None,
        unavailable_reason=timing.unavailable_reason,
    )


def _unknown_spear_timing(row):
    """Keep a data-ready arrival evaluable without inventing timing evidence."""
    return SimpleNamespace(
        aircraft_ready_utc=None,
        aircraft_ready_source="unknown",
        planning_demand_gallons=_decimal_or_none(row.get("planning_demand_gallons")),
        setup_minutes=None,
        pump_minutes=None,
        finishing_minutes=None,
        total_duration_minutes=None,
    )


def _departure_at(row):
    mission = row["mission"]
    return _utc_naive(mission.eta_datetime_utc or mission.planned_datetime_utc)


def _utc_naive(value):
    """Normalize legacy aware values to the app's UTC-naive model contract."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _datetime_sort_key(value):
    """Keep missing and aware legacy mission times safe in one sort domain."""
    normalized = _utc_naive(value)
    return (normalized is None, normalized or datetime.max)


def _schedule_pair(
    ramp,
    timing,
    fueler,
    truck,
    settings,
    *,
    staging_allowed_at_utc,
):
    truck_arrival = max(truck.available_at,staging_allowed_at_utc) + timedelta(
        minutes=float(_travel_minutes(truck.ramp, ramp, settings.truck_minutes_per_ramp_move))
    )
    fueler_arrival = fueler.available_at + timedelta(
        minutes=float(_travel_minutes(fueler.ramp, ramp, settings.truck_minutes_per_ramp_move) / 2)
    )
    truck_ready = max(truck_arrival, staging_allowed_at_utc)
    fueler_ready = max(fueler_arrival, staging_allowed_at_utc)
    start = max(truck_ready, fueler_ready, timing.aircraft_ready_utc or truck_ready)
    finish = (
        start + timedelta(minutes=float(getattr(timing,'physical_service_minutes',
            timing.total_duration_minutes-(timing.finishing_minutes or 0))))
        if timing.total_duration_minutes is not None
        else None
    )
    return start, finish


def _staging_allowed_at(row, settings, now_utc):
    from app.services.neoscorpion_resource_timing import aircraft_evidence, stamp
    arrival = row.get("arrival_mission")
    evidence=aircraft_evidence(arrival,None,settings.incoming_early_staging_minutes)
    return stamp(evidence['aircraft_staging_at']) or now_utc


def _current_resource_owners(rows):
    """Snapshot committed resources from bounded current-sort/cycle rows only."""
    fuelers, trucks = {}, {}
    from app.services.neoscorpion_resource_timing import fueler_work_end
    for row in rows:
        outstanding=row.get('outstanding_segments')
        pending=(work_fueler_owner(item) for item in outstanding if fueler_work_end(item) is None) if outstanding is not None else row.get('pending_segment_fuelers',())
        for fueler_id in pending:
            if fueler_id is not None:
                fuelers.setdefault(fueler_id, set()).add(row["mission"].id)
        assignment = row.get("assignment")
        if assignment is not None:
            for fueler_id,truck_id in row.get("physical_segment_resources", ()):
                if fueler_id is not None: fuelers.setdefault(fueler_id,set()).add(row["mission"].id)
                if truck_id is not None: trucks.setdefault(truck_id,set()).add(row["mission"].id)
        work = row.get("fuel_work_state")
        # A completion flag cannot free a truck with a trusted open physical ON.
        if (assignment is not None and work is not None and row.get("fueling_on_trusted")
                and not getattr(work, "off_at_utc", None) and not getattr(work, "ended_early_at_utc", None)):
            truck_id = getattr(work, "physical_truck_id", None) or assignment.assigned_truck_id
            fueler_id = work_fueler_owner(work) or assignment.assigned_fueler_user_id
            if truck_id is not None: trucks.setdefault(truck_id, set()).add(row["mission"].id)
            if fueler_id is not None and fueler_work_end(work) is None:
                fuelers.setdefault(fueler_id, set()).add(row["mission"].id)
        if (assignment is None or row.get("administratively_complete") or getattr(assignment,"completed_at_utc",None)
                or getattr(assignment,"fuel_on_board_at_utc",None)):
            continue
        released = _assignment_finished(assignment, work)
        for owners, identifier in (
            (fuelers, getattr(assignment, "assigned_fueler_user_id", None)),
            (trucks, getattr(assignment, "assigned_truck_id", None)),
        ):
            if released and owners is trucks:
                continue
            if released and owners is fuelers and fueler_work_end(work) is not None:
                continue
            if getattr(work, "ended_early_at_utc", None):
                continue
            if identifier is not None:
                owners.setdefault(identifier, set()).add(row["mission"].id)
    return fuelers, trucks


def _advance_resources(fueler, truck, ramp, finish, *, finishing_minutes=0):
    for state in (fueler, truck):
        if finish is not None:
            state.available_at = finish+timedelta(minutes=float(finishing_minutes or 0)) if state is fueler else finish
        state.ramp = ramp
        state.workload += 1
        state.location_source = "planned_assignment"
        state.location_confidence = "projected"
        state.location_recorded_at_utc = finish


def _adopt_completed_locations(rows, fueler_state, truck_state):
    from app.services.neoscorpion_resource_timing import fueler_work_end, stamp
    def released_at(row):
        assignment = row["assignment"]
        work = row.get("fuel_work_state")
        return _utc_naive(
            getattr(work, "off_at_utc", None)
            or getattr(assignment, "completed_at_utc", None)
            or getattr(assignment, "fuel_on_board_at_utc", None)
            or getattr(work, "ended_early_at_utc", None)
        )

    completed = sorted(
        (
            row for row in rows
            if row.get("assignment") is not None and (row.get("administratively_complete")
                or _assignment_finished(row["assignment"], row.get("fuel_work_state")))
        ),
        key=lambda row: (
            _datetime_sort_key(released_at(row)),
            row["mission"].id,
        ),
    )
    for row in completed:
        work=row.get('fuel_work_state')
        facts=getattr(work,'performance_context',None) or {}
        ramp = _parking_ramp((facts.get('resource_timing') or {}).get('parking'))
        if ramp not in SPEAR_RAMP_ORDER:
            continue
        assignment = row["assignment"]
        for mapping, identifier in (
            (fueler_state, work_fueler_owner(work) or assignment.assigned_fueler_user_id),
            (truck_state, getattr(work,'physical_truck_id',None) or assignment.assigned_truck_id),
        ):
            end=fueler_work_end(work) if mapping is fueler_state else released_at(row)
            if end is None:
                continue
            if identifier in mapping:
                mapping[identifier].ramp = ramp
                mapping[identifier].location_source = "last_confirmed_fueler_work_end" if mapping is fueler_state else "last_physical_release"
                mapping[identifier].location_confidence = "high"
                mapping[identifier].location_recorded_at_utc = end
                mapping[identifier].available_at=max(mapping[identifier].available_at,end)


def _location_provenance(state):
    return {
        "location": state.ramp,
        "recorded_at_utc": (
            state.location_recorded_at_utc.isoformat()
            if state.location_recorded_at_utc
            else None
        ),
        "source": state.location_source,
        "confidence": state.location_confidence,
    }


def _fuel_feasibility(current, capacity, demand):
    amount = int(abs(demand))
    if demand > 0:
        return current >= amount, current - amount
    return capacity - current >= amount, current + amount


def _apply_demand(gallons_by_truck, truck_id, demand):
    if truck_id not in gallons_by_truck or demand is None:
        return
    gallons_by_truck[truck_id] += -int(abs(demand)) if demand > 0 else int(abs(demand))


def active_fueling_finish(row, operation, planning_settings):
    """Same physical OFF source used by Dispatch and Fueler, without wrap-up."""
    if row.get("physical_off_forecast") is not None:
        return row["physical_off_forecast"]["likely"]
    return physical_off_forecast(row, planning_settings)["likely"]


def active_fueler_off(row, operation, planning_settings):
    return active_fueling_finish(row, operation, planning_settings)


def _risk(finish, departure):
    if finish is None or departure is None:
        return "TIMING UNKNOWN"
    if finish > departure:
        return "LATE"
    if finish > departure - timedelta(minutes=20):
        return "AT RISK"
    return "COVERED"


def _candidate_score(priority_order, *, risk, reserve_short, travel, workload, fueler_id, truck_id):
    factors = {
        "avoid_late": 1 if risk == "LATE" else 0,
        "maximize_safe": 0 if risk == "COVERED" else 1,
        "protect_reserve": 1 if reserve_short else 0,
        "minimize_travel": float(travel),
        "avoid_top_off": 0,
        "balance_workload": workload,
    }
    return tuple(factors[key] for key in priority_order) + (fueler_id, truck_id)


def _travel_minutes(origin, destination, minutes_per_move):
    return Decimal(abs(SPEAR_RAMP_ORDER.index(_ramp(origin)) - SPEAR_RAMP_ORDER.index(_ramp(destination)))) * Decimal(minutes_per_move)


def _fueler_sort_key(user):
    return (
        (getattr(user, "last_name", None) or "").casefold(),
        (getattr(user, "first_name", None) or "").casefold(),
        (getattr(user, "username", None) or "").casefold(),
        user.id,
    )


def _parking_ramp(value):
    """Resolve only established parking positions, including canonical lane 2."""
    match = re.fullmatch(r"([ABCDER])(\d{1,2})(?: / S2)?", str(value or "").strip().upper())
    if not match:
        return None
    code, number = match.groups()
    if f"{code}{int(number):02d}" not in VALID_PARKING_POSITIONS:
        return None
    return dict(RAMP_OPTIONS).get(code)


def _ramp(value, *, allow_unknown=False):
    text = str(value or "").strip()
    for ramp in SPEAR_RAMP_ORDER:
        if text.casefold().startswith(ramp.casefold()):
            return ramp
    if allow_unknown:
        return text or "-"
    raise ValueError("Choose a valid SPEAR ramp.")


def _priority_order(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            parsed = [item.strip() for item in value.split(",") if item.strip()]
    elif value is None:
        parsed = []
    else:
        parsed = list(value)
    return tuple(parsed) if set(parsed) == set(SPEAR_DEFAULT_PRIORITY_ORDER) and len(parsed) == len(SPEAR_DEFAULT_PRIORITY_ORDER) else SPEAR_DEFAULT_PRIORITY_ORDER


def _form_bool(form, name):
    return str(form.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def _whole_number(value, label, minimum, maximum=None):
    try:
        text = str(value).strip()
        if not text or "." in text:
            raise ValueError
        parsed = int(text)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number.") from None
    if parsed < minimum or maximum is not None and parsed > maximum:
        suffix = f" between {minimum} and {maximum}" if maximum is not None else f" at least {minimum}"
        raise ValueError(f"{label} must be{suffix}.")
    return parsed


def _positive_decimal(value, label):
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        parsed = None
    if parsed is None or not parsed.is_finite() or parsed <= 0:
        raise ValueError(f"{label} must be greater than zero.")
    return parsed


def _decimal_or_none(value):
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None
