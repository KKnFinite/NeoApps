"""Transactional primitives for SortDateOperation-scoped NeoScorpion assets.

Mutations flush child state and its revision together. The caller owns the
single outer commit, matching the application's existing service convention.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import has_request_context, request
from sqlalchemy import and_

from app.extensions import db
from app.services.form_feedback import FormFieldError
from app.models import (
    GatewayMembership,
    GatewayNodeRole,
    NeoNode,
    NeoScorpionFuelAssignment,
    NeoScorpionFuelWorkState,
    NeoScorpionFuelAuditEntry,
    NeoScorpionTruckInventoryAudit,
    NeoScorpionFuelerNickname,
    NeoScorpionFuelTruck,
    NeoScorpionSortAssetState,
    NeoScorpionSortFueler,
    NeoScorpionSortTruck,
    NeoScorpionVendorAccount,
    PortalAppAccess,
    SortDateMission,
    SortDateOperation,
    User,
)
from app.models.user import ROLE_LEVELS
from app.services.permission_rules import default_minimum_role, get_permission_rule
from app.services.request_cache import request_cached


NIGHTLY_TRUCK_STATUSES = frozenset(
    {"available", "unavailable_oos", "topping_off", "needs_sump"}
)
_UNSET = object()
FUEL_ASSIGNMENTS_PERMISSION = "neoscorpion.fuel_assignments.view"


@dataclass(frozen=True)
class NightlyAssetMutationResult:
    changed: bool
    revision: int


def nightly_asset_context(
    gateway,
    operation,
    *,
    active_users,
    fuel_trucks,
    include_choices=False,
):
    """Build the current-operation asset workspace without creating state."""
    if operation is None:
        return _empty_nightly_asset_context()

    state = NeoScorpionSortAssetState.query.filter_by(
        sort_date_operation_id=operation.id,
    ).first()
    selected_fuelers = (
        db.session.query(NeoScorpionSortFueler, User)
        .join(User, User.id == NeoScorpionSortFueler.user_id)
        .filter(NeoScorpionSortFueler.sort_date_operation_id == operation.id)
        .order_by(User.last_name, User.first_name, User.username)
        .all()
    )
    selected_truck_rows = (
        NeoScorpionSortTruck.query.filter_by(sort_date_operation_id=operation.id)
        .order_by(NeoScorpionSortTruck.id)
        .all()
    )

    truck_by_id = {truck.id: truck for truck in fuel_trucks}
    nightly_fuelers = [
        {"selection": selection, "user": user}
        for selection, user in selected_fuelers
    ]
    nightly_trucks = [
        {"selection": selection, "truck": truck_by_id[selection.fuel_truck_id]}
        for selection in selected_truck_rows
        if selection.fuel_truck_id in truck_by_id
    ]
    selected_fueler_ids = {row["user"].id for row in nightly_fuelers}
    selected_truck_ids = {row["truck"].id for row in nightly_trucks}

    eligible_fuelers = []
    available_trucks = []
    assignment_fuelers = []
    assignment_trucks = []
    if include_choices:
        all_eligible_fuelers = eligible_nightly_fueler_users(
            gateway,
            active_users=active_users,
        )
        eligible_fueler_ids = {user.id for user in all_eligible_fuelers}
        eligible_fuelers = [
            user
            for user in all_eligible_fuelers
            if user.id not in selected_fueler_ids
        ]
        assignment_fuelers = [
            row["user"]
            for row in nightly_fuelers
            if row["user"].id in eligible_fueler_ids
        ]
        available_trucks = [
            truck
            for truck in fuel_trucks
            if truck.is_active and truck.id not in selected_truck_ids
        ]
        assignment_trucks = [
            row["truck"]
            for row in nightly_trucks
            if row["selection"].status == "available"
        ]

    configured = bool(
        (state is not None and state.fuel_island_count is not None)
        or nightly_fuelers
        or nightly_trucks
    )
    ready = bool(
        state is not None
        and state.fuel_island_count is not None
        and nightly_fuelers
        and any(
            row["selection"].status == "available" for row in nightly_trucks
        )
    )
    if ready:
        readiness = "set"
        readiness_label = "ASSETS SET"
    elif configured:
        readiness = "partial"
        readiness_label = "ASSETS PARTIALLY SET"
    else:
        readiness = "not_set"
        readiness_label = "ASSETS NOT SET"

    return {
        "nightly_asset_state": state,
        "nightly_asset_revision": int(state.revision if state else 0),
        "nightly_asset_readiness": readiness,
        "nightly_asset_readiness_label": readiness_label,
        "nightly_fuelers": nightly_fuelers,
        "nightly_on_break_fueler_ids": {selection.user_id for selection, _user in selected_fuelers if selection.on_break},
        "nightly_on_deice_fueler_ids": {selection.user_id for selection, _user in selected_fuelers if selection.on_deice},
        "eligible_nightly_fuelers": eligible_fuelers,
        "nightly_trucks": nightly_trucks,
        "available_nightly_trucks": available_trucks,
        "nightly_assignment_fuelers": assignment_fuelers,
        "nightly_assignment_fueler_ids": {
            user.id for user in assignment_fuelers
        },
        "nightly_assignment_trucks": assignment_trucks,
        "nightly_assignment_truck_ids": {
            truck.id for truck in assignment_trucks
        },
    }


def eligible_nightly_fueler_users(gateway, *, active_users=None, permission_key=FUEL_ASSIGNMENTS_PERMISSION):
    """Resolve Fuel Assignments access in two bounded collection queries."""
    if active_users is None:
        active_users = (
            User.query.filter_by(is_active=True)
            .order_by(User.last_name, User.first_name, User.username)
            .all()
        )
    users_by_id = {user.id: user for user in active_users if user.is_active}
    if not users_by_id:
        return []

    rule = get_permission_rule(permission_key)
    minimum_role = (
        rule.minimum_role
        if rule is not None
        else default_minimum_role(permission_key)
    )
    from app.services.account_scope_runtime import scoped_active,owner_scope,scoped_minimum
    explicit=scoped_active()
    if explicit:
        if not gateway.is_active:return []
        scope=owner_scope(permission_key,gateway.id)
        minimum_role=scoped_minimum(scope,permission_key,minimum_role)
    minimum_level = ROLE_LEVELS.get(minimum_role, 0)

    membership_query = (
        db.session.query(
            GatewayMembership.user_id,
            GatewayNodeRole.role.label("node_role"),
            PortalAppAccess.id.label("app_access_id"),
            PortalAppAccess.status.label("app_status"),
            PortalAppAccess.is_active.label("app_is_active"),
            PortalAppAccess.role.label("app_role"),
        )
        .select_from(GatewayMembership)
        .join(
            NeoNode,
            and_(
                NeoNode.code == "scorpion",
                NeoNode.is_active.is_(True),
            ),
        )
        .outerjoin(
            GatewayNodeRole,
            and_(
                GatewayNodeRole.gateway_membership_id == GatewayMembership.id,
                GatewayNodeRole.node_id == NeoNode.id,
                GatewayNodeRole.is_active.is_(True),
            ),
        )
        .outerjoin(
            PortalAppAccess,
            and_(
                PortalAppAccess.user_id == GatewayMembership.user_id,
                PortalAppAccess.app_code == "neogateway",
            ),
        )
        .filter(
            GatewayMembership.gateway_id == gateway.id,
            GatewayMembership.status == "approved",
            GatewayMembership.is_active.is_(True),
            GatewayMembership.user_id.in_(users_by_id),
            ~NeoScorpionVendorAccount.query.filter(
                NeoScorpionVendorAccount.user_id == GatewayMembership.user_id,
            ).exists(),
        )
    )
    # The two Dispatch selectors share membership facts, but each enforces its
    # own permission threshold. Mutation paths always read current membership.
    if has_request_context() and request.method in {"GET", "HEAD"}:
        facts = request_cached("scorpion.asset_memberships", (gateway.id, frozenset(users_by_id)),
                               membership_query.all)
    else:
        facts = membership_query.all()

    eligible_ids = set()
    for fact in facts:
        if explicit and (fact.app_access_id is None or fact.node_role is None):
            continue
        if fact.app_access_id is not None and not (
            fact.app_status == "approved" and fact.app_is_active
        ):
            continue
        fallback_role = (
            fact.app_role
            if fact.app_access_id is not None
            else users_by_id[fact.user_id].role
        )
        effective_role = fact.node_role or fallback_role
        if ROLE_LEVELS.get(effective_role, 0) >= minimum_level:
            eligible_ids.add(fact.user_id)

    return [user for user in active_users if user.id in eligible_ids]


def _empty_nightly_asset_context():
    return {
        "nightly_asset_state": None,
        "nightly_asset_revision": 0,
        "nightly_asset_readiness": "not_set",
        "nightly_asset_readiness_label": "ASSETS NOT SET",
        "nightly_fuelers": [],
        "nightly_on_break_fueler_ids": set(),
        "nightly_on_deice_fueler_ids": set(),
        "eligible_nightly_fuelers": [],
        "nightly_trucks": [],
        "available_nightly_trucks": [],
        "nightly_assignment_fuelers": [],
        "nightly_assignment_fueler_ids": set(),
        "nightly_assignment_trucks": [],
        "nightly_assignment_truck_ids": set(),
    }


def lock_nightly_asset_scope_for_mutation(operation):
    """Serialize one operation's child mutations with its revision state."""
    return _lock_operation_and_state(operation)


def record_nightly_operational_change(state, operation_id):
    """Advance the shared nightly revision inside the caller's transaction."""
    return _record_change(state, operation_id)


def set_nightly_fuel_island_count(operation, fuel_island_count):
    island_count = _validate_fuel_island_count(fuel_island_count)
    locked_operation, state = _lock_operation_and_state(operation)
    if state is None and island_count is None:
        return NightlyAssetMutationResult(False, 0)
    if state is not None and state.fuel_island_count == island_count:
        return _unchanged(state)

    state = _record_change(state, locked_operation.id)
    state.fuel_island_count = island_count
    db.session.flush()
    return _changed(state)


def select_nightly_fueler(operation, user):
    user_id = _entity_id(user, "fueler")
    locked_operation, state = _lock_operation_and_state(operation)
    existing = NeoScorpionSortFueler.query.filter_by(
        sort_date_operation_id=locked_operation.id,
        user_id=user_id,
    ).first()
    if existing is not None:
        return _unchanged(state)
    if db.session.get(User, user_id) is None:
        raise ValueError("Select an existing fueler.")

    db.session.add(
        NeoScorpionSortFueler(
            sort_date_operation_id=locked_operation.id,
            user_id=user_id,
        )
    )
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def fueler_on_break(operation, user_id):
    if operation is None:
        return False
    return bool(db.session.query(NeoScorpionSortFueler.on_break).filter_by(
        sort_date_operation_id=getattr(operation, "id", operation), user_id=user_id).scalar())


def set_nightly_fueler_break(operation, user, on_break, expected_on_break):
    return _set_nightly_fueler_availability(operation, user, "on_break", "break", on_break, expected_on_break)


def set_nightly_fueler_deice(operation, user, on_deice, expected_on_deice, expected_row_version):
    return _set_nightly_fueler_availability(
        operation, user, "on_deice", "DEICE", on_deice, expected_on_deice,
        expected_row_version=expected_row_version or "",
    )


def _set_nightly_fueler_availability(operation, user, field, label, desired, expected, *, expected_row_version=None):
    """Change availability only; existing physical work and personnel stay intact."""
    if desired not in {"0", "1"} or expected not in {"0", "1"}:
        raise ValueError(f"Refresh the Fueler {label} controls before continuing.")
    locked, state = _lock_operation_and_state(operation)
    selected = NeoScorpionSortFueler.query.filter_by(sort_date_operation_id=locked.id,
        user_id=_entity_id(user, "fueler")).populate_existing().first()
    if selected is None:
        raise ValueError("That Fueler is no longer selected for tonight.")
    requested = desired == "1"
    current = getattr(selected, field)
    if current == requested:
        return _unchanged(state)
    if current != (expected == "1") or (
        expected_row_version is not None and expected_row_version != selected.availability_version
    ):
        raise ValueError(f"Fueler {label} status changed. Refresh and try again.")
    setattr(selected, field, requested)
    state = _record_change(state, locked.id)
    db.session.flush()
    return _changed(state)


def set_nightly_fueler_nickname(operation, gateway, user, nickname, expected_nickname=""):
    """Edit a persistent gateway preference from a selected nightly fueler row."""
    user_id = _entity_id(user, "fueler")
    requested = str(nickname or "").strip()
    nickname_key = requested.casefold()
    if len(requested) > 80 or len(nickname_key) > 80 or any(ord(char) < 32 for char in requested):
        raise ValueError("Nickname must be 80 characters or fewer and contain no control characters.")
    locked_operation, state = _lock_operation_and_state(operation)
    if locked_operation.gateway_id != gateway.id:
        raise ValueError("Sort operation does not belong to this gateway.")
    selected = NeoScorpionSortFueler.query.filter_by(
        sort_date_operation_id=locked_operation.id, user_id=user_id,
    ).first()
    if selected is None:
        raise ValueError("Select this fueler for tonight before editing a nickname.")
    if User.query.filter_by(id=user_id).with_for_update().first() is None:
        raise ValueError("Select an existing fueler.")
    existing = NeoScorpionFuelerNickname.query.filter_by(
        gateway_id=gateway.id, user_id=user_id,
    ).with_for_update().first()
    current = existing.nickname if existing else ""
    if current != str(expected_nickname or ""):
        raise ValueError("Nickname changed. Reload Fuel Dispatch and try again.")
    if requested == current:
        return _unchanged(state)
    if not requested:
        db.session.delete(existing)
    elif existing is None:
        db.session.add(NeoScorpionFuelerNickname(
            gateway_id=gateway.id, user_id=user_id,
            nickname=requested, nickname_key=nickname_key,
        ))
    else:
        existing.nickname = requested
        existing.nickname_key = nickname_key
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def remove_nightly_fueler(operation, user, *, changed_by_user=None, now_utc=None):
    user_id = _entity_id(user, "fueler")
    locked_operation, state = _lock_operation_and_state(operation)
    existing = NeoScorpionSortFueler.query.filter_by(
        sort_date_operation_id=locked_operation.id,
        user_id=user_id,
    ).first()
    if existing is None:
        return _unchanged(state)

    assignments = _active_assignments_for_resource(
        locked_operation.id,
        NeoScorpionFuelAssignment.assigned_fueler_user_id,
        user_id,
    )
    _hold_assignments(
        assignments,
        "Nightly fueler was removed.",
        changed_by_user,
        now_utc=now_utc,
    )
    db.session.delete(existing)
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def select_nightly_truck(
    operation,
    fuel_truck,
    *,
    status,
    starting_gallons=None,
    current_gallons=None,
    changed_by_user=None,
    now_utc=None,
):
    status = _validate_truck_status(status)
    if status == "needs_sump":
        raise ValueError("NEEDS SUMP is set only by a completed defuel.")
    current_gallons = _validate_gallons(current_gallons, "Current gallons")
    starting_gallons = current_gallons  # Capture one opening reading on first selection.
    locked_operation, state = _lock_operation_and_state(operation)
    truck = _truck_for_operation(locked_operation, fuel_truck)
    _validate_truck_state(
        truck,
        status,
        starting_gallons,
        current_gallons,
    )

    nightly_truck = NeoScorpionSortTruck.query.filter_by(
        sort_date_operation_id=locked_operation.id,
        fuel_truck_id=truck.id,
    ).first()
    if nightly_truck is None:
        nightly_truck = NeoScorpionSortTruck(
            sort_date_operation_id=locked_operation.id,
            fuel_truck_id=truck.id,
            status=status,
            starting_gallons=starting_gallons,
            current_gallons=current_gallons,
        )
        db.session.add(nightly_truck)
    else:
        # Opening gallons are historical, not another live inventory input.
        starting_gallons = nightly_truck.starting_gallons
        if _truck_values(nightly_truck) == (
            status,
            starting_gallons,
            current_gallons,
        ):
            return _unchanged(state)
        raise ValueError('Truck already configured tonight. Use its dedicated status or inventory controls.')

    from app.services.neoscorpion_resource_timing import record_truck_availability
    record_truck_availability(nightly_truck,truck,changed_by_user,'nightly_setup',now_utc or datetime.utcnow())
    if status != "available":
        _hold_assignments_for_truck_status(
            locked_operation.id,
            truck.id,
            status,
            changed_by_user,
            now_utc=now_utc,
        )

    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def update_nightly_truck(
    operation,
    fuel_truck,
    *,
    status=_UNSET,
    starting_gallons=_UNSET,
    current_gallons=_UNSET,
    changed_by_user=None,
    now_utc=None,
):
    locked_operation, state = _lock_operation_and_state(operation)
    truck = _truck_for_operation(locked_operation, fuel_truck)
    nightly_truck = _selected_truck(locked_operation.id, truck.id)

    final_status = (
        nightly_truck.status if status is _UNSET else _validate_truck_status(status)
    )
    final_starting = nightly_truck.starting_gallons  # Permanent opening snapshot.
    final_current = (
        nightly_truck.current_gallons
        if current_gallons is _UNSET
        else _validate_gallons(current_gallons, "Current gallons")
    )
    _validate_truck_state(truck, final_status, final_starting, final_current)

    final_values = (final_status, final_starting, final_current)
    if not nightly_truck.inventory_verified and final_current != nightly_truck.current_gallons:
        raise ValueError("Use VERIFY INVENTORY to confirm new actual truck gallons.")
    if _truck_values(nightly_truck) == final_values:
        return _unchanged(state)
    if nightly_truck.status == "topping_off" and final_status == "available":
        raise ValueError("Use Top Off Complete to make this truck available.")
    if nightly_truck.status == "needs_sump":
        raise ValueError("Use MARK SUMPED to return this truck to service.")
    if nightly_truck.status != "needs_sump" and final_status == "needs_sump":
        raise ValueError("NEEDS SUMP is set only by a completed defuel.")

    inventory_changed = final_current != nightly_truck.current_gallons
    if inventory_changed:
        _assert_inventory_measurement_safe(locked_operation.id, truck.id)
        _verify_inventory(locked_operation, nightly_truck, final_current, changed_by_user,
                          "Dispatcher entered a new confirmed truck reading.", now_utc=now_utc)
    _set_truck_values(nightly_truck, *final_values)
    from app.services.neoscorpion_resource_timing import record_truck_availability
    record_truck_availability(nightly_truck,truck,changed_by_user,'nightly_status_update',now_utc or datetime.utcnow())
    if final_status != "available":
        _hold_assignments_for_truck_status(
            locked_operation.id,
            truck.id,
            final_status,
            changed_by_user,
            now_utc=now_utc,
        )
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def remove_nightly_truck(operation, fuel_truck):
    truck_id = _entity_id(fuel_truck, "fuel truck")
    locked_operation, state = _lock_operation_and_state(operation)
    nightly_truck = NeoScorpionSortTruck.query.filter_by(
        sort_date_operation_id=locked_operation.id,
        fuel_truck_id=truck_id,
    ).first()
    if nightly_truck is None:
        return _unchanged(state)

    if _active_assignments_for_resource(
        locked_operation.id,
        NeoScorpionFuelAssignment.assigned_truck_id,
        truck_id,
    ):
        raise ValueError(
            "This truck is assigned to active fuel work. Swap or clear the assignment first."
        )

    from app.models import NeoScorpionTruckDriver
    if NeoScorpionTruckDriver.query.filter_by(sort_date_operation_id=locked_operation.id,
            fuel_truck_id=truck_id).filter(NeoScorpionTruckDriver.driver_user_id.is_not(None)).first():
        raise ValueError("Clear this truck's driver before removing it from tonight's roster.")
    db.session.delete(nightly_truck)
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def top_off_action_state(selection):
    """Optimistic trip identity; compare only after taking the operation lock."""
    return '|'.join(str(value) for value in (
        selection.id, selection.status, selection.inventory_epoch,
        selection.top_off_sent_at_utc.isoformat() if selection.top_off_sent_at_utc else '',
    ))


def _check_top_off_action_state(selection, expected_state):
    if expected_state is not None and expected_state != top_off_action_state(selection):
        raise ValueError("Truck / TOP OFF trip changed. Check the refreshed truck status before submitting again.")


def mark_nightly_truck_topping_off(
    operation,
    fuel_truck,
    *,
    changed_by_user=None,
    now_utc=None,
    expected_state=None,
):
    locked_operation, state = _lock_operation_and_state(operation)
    truck = _truck_for_operation(locked_operation, fuel_truck)
    nightly_truck = _selected_truck(locked_operation.id, truck.id)
    db.session.refresh(nightly_truck)
    _check_top_off_action_state(nightly_truck, expected_state)
    if nightly_truck.status == "needs_sump":
        raise ValueError("MARK SUMPED before changing this truck's status.")
    if (
        nightly_truck.status == "unavailable_oos"
        or not truck.is_active
        or truck.is_out_of_service
    ):
        raise ValueError("Truck is unavailable / OOS.")
    if nightly_truck.status == "topping_off":
        return _unchanged(state)
    _assert_inventory_measurement_safe(locked_operation.id, truck.id)
    active_assignments = _active_assignments_for_resource(
        locked_operation.id,
        NeoScorpionFuelAssignment.assigned_truck_id,
        truck.id,
    )
    active_assignment_ids = [assignment.id for assignment in active_assignments]
    if active_assignment_ids and NeoScorpionFuelWorkState.query.filter(
        NeoScorpionFuelWorkState.fuel_assignment_id.in_(active_assignment_ids),
        db.or_(
            NeoScorpionFuelWorkState.manual_on_at_utc.is_not(None),
            NeoScorpionFuelWorkState.on_at_utc.is_not(None),
        ),
        NeoScorpionFuelWorkState.off_at_utc.is_(None),
        NeoScorpionFuelWorkState.ended_early_at_utc.is_(None),
        NeoScorpionFuelWorkState.physical_finalized_at_utc.is_(None),
    ).first() is not None:
        raise ValueError("Truck is actively fueling.")
    if active_assignments:
        raise ValueError("Truck has a future assigned job.")

    nightly_truck.status = "topping_off"
    nightly_truck.top_off_sent_at_utc = now_utc or datetime.utcnow()
    from app.models import NeoScorpionTopOffEvent
    from app.services.neoscorpion_vendors import driver_name
    from app.services.neoscorpion_inventory import transfer_covered
    pending_work = NeoScorpionFuelWorkState.query.join(NeoScorpionFuelAssignment,
        NeoScorpionFuelAssignment.id == NeoScorpionFuelWorkState.fuel_assignment_id).filter(
            NeoScorpionFuelAssignment.sort_date_operation_id == locked_operation.id,
            NeoScorpionFuelWorkState.physical_finalized_at_utc.is_(None),
            db.or_(NeoScorpionFuelWorkState.off_at_utc.is_not(None), NeoScorpionFuelWorkState.ended_early_at_utc.is_not(None)),
            db.or_(NeoScorpionFuelWorkState.physical_truck_id == truck.id,
                db.and_(NeoScorpionFuelWorkState.physical_truck_id.is_(None), NeoScorpionFuelAssignment.assigned_truck_id == truck.id))).all()
    # A pre-transfer baseline is not a measured departure balance while an
    # uncovered, already-OFF transfer still awaits posting. Snapshot uncertainty
    # without changing inventory or its existing reconciliation behavior.
    departure_verified = bool(nightly_truck.inventory_verified) and all(
        transfer_covered(locked_operation, nightly_truck, work,
            work.off_inventory_epoch is not None and work.off_inventory_epoch != nightly_truck.inventory_epoch)
        for work in pending_work)
    from app.services.neoscorpion_spear_replanning import freeze_sent_forecast
    predicted_return,roundtrip_policy=freeze_sent_forecast(locked_operation,truck.id,nightly_truck.top_off_sent_at_utc)
    db.session.add(NeoScorpionTopOffEvent(spear_predicted_return_at_utc=predicted_return,spear_roundtrip_policy=roundtrip_policy,
        sort_date_operation_id=locked_operation.id,
        fuel_truck_id=truck.id, kind='sent', occurred_at_utc=nightly_truck.top_off_sent_at_utc,
        gallons=nightly_truck.current_gallons, inventory_verified=departure_verified,
        inventory_epoch=nightly_truck.inventory_epoch, actor_user_id=changed_by_user.id if changed_by_user else None,
        driver_name=driver_name(locked_operation.gateway, locked_operation, truck.id)))
    from app.services.neoscorpion_resource_timing import record_truck_availability
    record_truck_availability(nightly_truck,truck,changed_by_user,'top_off_sent',nightly_truck.top_off_sent_at_utc)
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def _assert_inventory_measurement_safe(operation_id, truck_id):
    active = NeoScorpionFuelWorkState.query.join(NeoScorpionFuelAssignment,
        NeoScorpionFuelAssignment.id == NeoScorpionFuelWorkState.fuel_assignment_id).join(
        SortDateMission,SortDateMission.id == NeoScorpionFuelAssignment.sort_date_mission_id).filter(
        NeoScorpionFuelAssignment.sort_date_operation_id == operation_id,
        NeoScorpionFuelWorkState.off_at_utc.is_(None), NeoScorpionFuelWorkState.ended_early_at_utc.is_(None),
        NeoScorpionFuelWorkState.physical_finalized_at_utc.is_(None),
        db.or_(
            db.and_(NeoScorpionFuelWorkState.manual_on_truck_id == truck_id,NeoScorpionFuelWorkState.manual_on_at_utc.is_not(None)),
            db.and_(NeoScorpionFuelWorkState.performance_context["truck_id"].as_integer() == truck_id,
                    NeoScorpionFuelWorkState.performance_context["on_source"].as_string() == "trusted automatic",
                    NeoScorpionFuelWorkState.confirmed_on_at_utc.is_not(None)),
            db.and_(NeoScorpionFuelAssignment.assigned_truck_id == truck_id,
                    NeoScorpionFuelWorkState.tail_number == SortDateMission.assigned_tail_number,
                    NeoScorpionFuelWorkState.on_at_utc.is_not(None)),
        )).first()
    if active:
        raise ValueError("Truck is actively fueling. Record physical TRUCK OFF before verifying inventory or TOP OFF.")


def _verify_inventory(locked_operation, nightly_truck, current_gallons, user, reason, *, now_utc=None):
    from app.services.neoscorpion_inventory import expire_pending
    expire_pending(locked_operation, nightly_truck.fuel_truck_id, reason='confirmed_inventory_reading', actor=user)
    if user is not None:
        db.session.add(NeoScorpionTruckInventoryAudit(
            sort_date_operation_id=locked_operation.id,
            fuel_truck_id=nightly_truck.fuel_truck_id,
            action="verified",
            prior_recorded_gallons=nightly_truck.current_gallons,
            confirmed_gallons=current_gallons,
            reason=reason,
            actor_user_id=user.id,
            created_at=now_utc or datetime.utcnow(),
        ))
    nightly_truck.current_gallons = current_gallons
    nightly_truck.inventory_verified = current_gallons is not None
    nightly_truck.inventory_epoch = int(nightly_truck.inventory_epoch or 0) + 1
    nightly_truck.inventory_pending_epoch = None


def verify_nightly_truck_inventory(operation, fuel_truck, current_gallons, *,
                                   changed_by_user, now_utc=None):
    if current_gallons is None or str(current_gallons).strip() == "":
        raise ValueError("Enter newly verified actual truck gallons.")
    value = _validate_gallons(current_gallons, "Current gallons")
    locked_operation, state = _lock_operation_and_state(operation)
    truck = _truck_for_operation(locked_operation, fuel_truck)
    selection = _selected_truck(locked_operation.id, truck.id)
    _assert_inventory_measurement_safe(locked_operation.id, truck.id)
    _validate_truck_state(truck, selection.status, selection.starting_gallons, value)
    if selection.status in {"topping_off", "needs_sump"}:
        raise ValueError("Use the Top Off Complete or MARK SUMPED confirmation.")
    if selection.inventory_verified and selection.current_gallons == value:
        return _unchanged(state)
    _verify_inventory(locked_operation, selection, value, changed_by_user,
                      "Dispatcher confirmed a new physical truck inventory reading.", now_utc=now_utc)
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def complete_nightly_truck_top_off(operation, fuel_truck, current_gallons, *, changed_by_user=None, now_utc=None, expected_state=None):
    if current_gallons is None or str(current_gallons).strip() == "":
        raise ValueError("Enter current gallons to complete the top off.")
    current_gallons = _validate_gallons(current_gallons, "Current gallons")
    locked_operation, state = _lock_operation_and_state(operation)
    truck = _truck_for_operation(locked_operation, fuel_truck)
    nightly_truck = _selected_truck(locked_operation.id, truck.id)
    db.session.refresh(nightly_truck)
    _check_top_off_action_state(nightly_truck, expected_state)
    if nightly_truck.status != "topping_off":
        raise ValueError("The selected truck is not currently topping off.")

    _validate_truck_state(
        truck,
        "available",
        nightly_truck.starting_gallons,
        current_gallons,
    )
    from app.models import NeoScorpionTopOffEvent
    from app.services.neoscorpion_vendors import driver_name
    sent = NeoScorpionTopOffEvent.query.filter_by(sort_date_operation_id=locked_operation.id,
        fuel_truck_id=truck.id, kind='sent', occurred_at_utc=nightly_truck.top_off_sent_at_utc).order_by(
            NeoScorpionTopOffEvent.id.desc()).first()
    returned_at = now_utc or datetime.utcnow()
    if sent and returned_at < sent.occurred_at_utc:
        raise ValueError('TOP OFF return cannot precede its sent time.')
    # A legacy in-progress trip has no new SENT snapshot. Record the genuine
    # future RETURN, but never fabricate a previous sent timestamp or balance.
    db.session.add(NeoScorpionTopOffEvent(sort_date_operation_id=locked_operation.id,
        fuel_truck_id=truck.id, kind='returned', sent_event_id=sent.id if sent else None,
        occurred_at_utc=returned_at, gallons=current_gallons, inventory_verified=True,
        inventory_epoch=nightly_truck.inventory_epoch+1, actor_user_id=changed_by_user.id if changed_by_user else None,
        driver_name=driver_name(locked_operation.gateway, locked_operation, truck.id)))
    nightly_truck.status = "available"
    _verify_inventory(locked_operation, nightly_truck, current_gallons, changed_by_user,
                      "Top Off Complete confirmed a new physical truck reading.", now_utc=returned_at)
    from app.services.neoscorpion_resource_timing import record_truck_availability
    record_truck_availability(nightly_truck,truck,changed_by_user,'top_off_returned',returned_at)
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def mark_nightly_truck_sumped(operation, fuel_truck, current_gallons, *, changed_by_user=None, now_utc=None):
    if current_gallons is None or str(current_gallons).strip() == "":
        raise ValueError("Enter confirmed current gallons after sumping.")
    current_gallons = _validate_gallons(current_gallons, "Current gallons")
    locked_operation, state = _lock_operation_and_state(operation)
    truck = _truck_for_operation(locked_operation, fuel_truck)
    nightly_truck = _selected_truck(locked_operation.id, truck.id)
    if nightly_truck.status != "needs_sump":
        raise ValueError("The selected truck does not need sumping.")
    if not truck.is_active or truck.is_out_of_service:
        raise ValueError(
            "The persistent truck must be active and not OOS before MARK SUMPED."
        )
    _validate_truck_state(
        truck,
        "available",
        nightly_truck.starting_gallons,
        current_gallons,
    )
    nightly_truck.status = "available"
    _verify_inventory(locked_operation, nightly_truck, current_gallons, changed_by_user,
                      "MARK SUMPED confirmed a new physical truck reading.", now_utc=now_utc)
    from app.services.neoscorpion_resource_timing import record_truck_availability
    record_truck_availability(nightly_truck,truck,changed_by_user,'sumped',now_utc or datetime.utcnow())
    state = _record_change(state, locked_operation.id)
    db.session.flush()
    return _changed(state)


def hold_active_assignments_for_truck(
    operation,
    fuel_truck,
    changed_by_user,
    reason,
    *,
    now_utc=None,
    exclude_assignment_id=None,
):
    """Place matching active assignments on HOLD inside a caller-owned scope."""
    truck_id = _entity_id(fuel_truck, "fuel truck")
    assignments = _active_assignments_for_resource(
        operation.id,
        NeoScorpionFuelAssignment.assigned_truck_id,
        truck_id,
        exclude_assignment_id=exclude_assignment_id,
    )
    return _hold_assignments(
        assignments,
        reason,
        changed_by_user,
        now_utc=now_utc,
    )


def _hold_assignments_for_truck_status(
    operation_id,
    truck_id,
    status,
    changed_by_user,
    *,
    now_utc=None,
):
    reason = (
        "Assigned nightly truck is topping off."
        if status == "topping_off"
        else "Assigned nightly truck requires sumping."
        if status == "needs_sump"
        else "Assigned nightly truck is unavailable / OOS."
    )
    assignments = _active_assignments_for_resource(
        operation_id,
        NeoScorpionFuelAssignment.assigned_truck_id,
        truck_id,
    )
    return _hold_assignments(
        assignments,
        reason,
        changed_by_user,
        now_utc=now_utc,
    )


def _active_assignments_for_resource(
    operation_id,
    field,
    resource_id,
    *,
    exclude_assignment_id=None,
):
    query = (
        NeoScorpionFuelAssignment.query.join(SortDateMission)
        .filter(
            NeoScorpionFuelAssignment.sort_date_operation_id == operation_id,
            field == resource_id,
            NeoScorpionFuelAssignment.fuel_on_board_at_utc.is_(None),
            NeoScorpionFuelAssignment.completed_at_utc.is_(None),
            NeoScorpionFuelAssignment.review_status != "complete",
            SortDateMission.sort_date_operation_id == operation_id,
            db.or_(
                SortDateMission.fuel_status.is_(None),
                SortDateMission.fuel_status != "complete",
            ),
        )
    )
    if exclude_assignment_id is not None:
        query = query.filter(
            NeoScorpionFuelAssignment.id != int(exclude_assignment_id)
        )
    if getattr(field, "key", None) == "assigned_truck_id":
        released = db.session.query(NeoScorpionFuelWorkState.id).filter(
            NeoScorpionFuelWorkState.fuel_assignment_id == NeoScorpionFuelAssignment.id,
            db.or_(NeoScorpionFuelWorkState.id == NeoScorpionFuelAssignment.active_work_state_id,
                   db.and_(NeoScorpionFuelAssignment.active_work_state_id.is_(None), NeoScorpionFuelWorkState.visit_number.is_(None))),
            NeoScorpionFuelWorkState.tail_number == SortDateMission.assigned_tail_number,
            NeoScorpionFuelWorkState.off_at_utc.is_not(None),
        ).correlate(NeoScorpionFuelAssignment, SortDateMission).exists()
        query = query.filter(~released)
    return query.with_for_update().all()


def _hold_assignments(assignments, reason, changed_by_user, *, now_utc=None):
    changed_assignments = [
        assignment
        for assignment in assignments
        if assignment.operational_status != "hold_review"
    ]
    if not changed_assignments:
        return 0
    changed_by_user_id = _entity_id(changed_by_user, "user")
    now_utc = now_utc or datetime.utcnow()
    for assignment in changed_assignments:
        assignment.operational_status = "hold_review"
        assignment.hold_reason = reason
        assignment.hold_at_utc = now_utc
        assignment.hold_by_user_id = changed_by_user_id
        db.session.add(
            NeoScorpionFuelAuditEntry(
                sort_date_operation_id=assignment.sort_date_operation_id,
                fuel_assignment_id=assignment.id,
                action="auto_hold",
                field_name="operational_status",
                old_value="active",
                new_value="hold_review",
                reason=reason,
                changed_by_user_id=changed_by_user_id,
                created_at=now_utc,
            )
        )
    return len(changed_assignments)


def _lock_operation_and_state(operation):
    operation_id = _entity_id(operation, "sort operation")
    # The always-present operation row serializes both first state creation and
    # every later child/revision mutation for this operational scope.
    locked_operation = (
        SortDateOperation.query.filter_by(id=operation_id).with_for_update().populate_existing().first()
    )
    if locked_operation is None:
        raise ValueError("Select an existing sort operation.")
    state = (
        NeoScorpionSortAssetState.query.filter_by(
            sort_date_operation_id=locked_operation.id
        )
        .with_for_update()
        .populate_existing()
        .first()
    )
    return locked_operation, state


def _record_change(state, operation_id):
    if state is None:
        state = NeoScorpionSortAssetState(
            sort_date_operation_id=operation_id,
            revision=0,
        )
        db.session.add(state)
    state.revision = int(state.revision or 0) + 1
    return state


def _unchanged(state):
    return NightlyAssetMutationResult(False, int(state.revision if state else 0))


def _changed(state):
    return NightlyAssetMutationResult(True, int(state.revision))


def _entity_id(entity, label):
    value = getattr(entity, "id", entity)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Select a valid {label}.")
    if value <= 0:
        raise ValueError(f"Select a valid {label}.")
    return value


def _validate_fuel_island_count(value):
    if value is None or str(value).strip() == "":
        return None
    value = _integer_value(value, "Fuel island count")
    if value < 0 or value > 4:
        raise ValueError("Fuel island count must be between 0 and 4.")
    return value


def _validate_truck_status(status):
    status = str(status or "").strip().lower()
    if status not in NIGHTLY_TRUCK_STATUSES:
        raise ValueError("Select a valid nightly truck status.")
    return status


def _validate_gallons(value, label):
    if value is None or str(value).strip() == "":
        return None
    try:
        value = _integer_value(value, label)
    except ValueError as error:
        raise FormFieldError("current_gallons", str(error)) from error
    if value < 0:
        raise FormFieldError("current_gallons", f"{label} cannot be negative.")
    return value


def _integer_value(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a whole number.")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{label} must be a whole number.")
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise ValueError(f"{label} must be a whole number.")
    return int(parsed)


def _truck_for_operation(operation, fuel_truck):
    truck_id = _entity_id(fuel_truck, "fuel truck")
    gateway_id = operation.gateway_id
    if gateway_id is None:
        raise ValueError("The sort operation is not linked to a gateway.")
    truck = NeoScorpionFuelTruck.query.filter_by(
        id=truck_id,
        gateway_id=gateway_id,
    ).with_for_update().populate_existing().first()
    if truck is None:
        raise ValueError("Select a fuel truck for this gateway.")
    return truck


def _selected_truck(operation_id, truck_id):
    nightly_truck = NeoScorpionSortTruck.query.filter_by(
        sort_date_operation_id=operation_id,
        fuel_truck_id=truck_id,
    ).first()
    if nightly_truck is None:
        raise ValueError("Select this truck for the nightly operation first.")
    return nightly_truck


def _validate_truck_state(truck, status, starting_gallons, current_gallons):
    if status == "available" and (
        starting_gallons is None or current_gallons is None
    ):
        raise ValueError("Available trucks require starting and current gallons.")
    capacity = truck.capacity_gallons
    if capacity is None:
        return
    if capacity < 0:
        raise ValueError("The fuel truck has an invalid configured capacity.")
    for value, label in (
        (starting_gallons, "Starting gallons"),
        (current_gallons, "Current gallons"),
    ):
        if value is not None and value > capacity:
            if label == 'Starting gallons':
                raise ValueError('Starting gallons cannot exceed truck capacity. Restore the correct master capacity in Fuel Trucks before RETURN; the historical opening snapshot cannot be reduced.')
            raise FormFieldError("current_gallons", f"{label} cannot exceed truck capacity. Check the reading and the master capacity in Fuel Trucks; no gallons were changed.")


def _truck_values(nightly_truck):
    return (
        nightly_truck.status,
        nightly_truck.starting_gallons,
        nightly_truck.current_gallons,
    )


def _set_truck_values(nightly_truck, status, starting_gallons, current_gallons):
    nightly_truck.status = status
    nightly_truck.starting_gallons = starting_gallons
    nightly_truck.current_gallons = current_gallons
